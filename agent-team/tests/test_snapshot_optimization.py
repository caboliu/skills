#!/usr/bin/env python3
"""Comprehensive regression tests for dual-layer workspace snapshots, ignore policies, H1-H8 guards, and legacy migration."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TESTS_DIR = os.path.dirname(os.path.realpath(__file__))
SCRIPTS_DIR = os.path.join(os.path.dirname(TESTS_DIR), "scripts")
for p in (SCRIPTS_DIR, TESTS_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from agent_team import bridge, config, constants, tasks, workspace
from agent_team.errors import TeamError


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _review_json(lens: str = "tech") -> str:
    return json.dumps(
        {
            "lens": lens,
            "verdict": "pass",
            "summary": "all good",
            "checked_scope": ["checked code"],
            "unchecked_items": [],
            "issues": [],
        },
        ensure_ascii=False,
    )


class SnapshotOptimizationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="at-snap-opt-"))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.cfg_path = self.root / "config.json"
        self.data_dir = self.root / "data"
        self._orig_env = dict(os.environ)
        for k in list(os.environ):
            if k.startswith(("AGENT_TEAM_", "ANTIGRAVITY_", "CODEX_", "CLAUDE")):
                os.environ.pop(k, None)
        os.environ["AGENT_TEAM_CONFIG"] = str(self.cfg_path)
        os.environ["AGENT_TEAM_DATA"] = str(self.data_dir)
        os.environ["GIT_CEILING_DIRECTORIES"] = str(self.root)
        config.scan_and_setup()
        # Ensure TR/BE roles work with native mock in tests without calling external CLIs
        cfg = config.load_config(required=True)
        cfg["roles"]["TR"]["engine"] = "native"
        cfg["roles"]["TR"]["member"] = "antigravity-native"
        cfg["roles"]["BE"]["engine"] = "native"
        cfg["roles"]["BE"]["member"] = "antigravity-native"
        config.save_config(cfg)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._orig_env)
        shutil.rmtree(self.root, ignore_errors=True)

    def _git(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(cwd or self.repo), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )

    def _init_git_repo(self, gitignore: str | None = None) -> None:
        self._git("init", "-q")
        self._git("config", "user.email", "test@example.com")
        self._git("config", "user.name", "Tester")
        gi = (
            gitignore
            if gitignore is not None
            else (
                "target/\n"
                "dist/**\n"
                "unpackage/\n"
                "runtime/*\n"
                "!runtime/.gitkeep\n"
                "*.class\n"
                "*.log\n"
                ".env\n"
                "local.config\n"
                "application-local.yml\n"
                "local_dir/\n"
                "private/\n"
            )
        )
        _write(self.repo / ".gitignore", gi)
        _write(self.repo / "src" / "app.py", "VERSION = 1\n")
        _write(self.repo / "runtime" / ".gitkeep", "")
        _write(self.repo / "target" / "tracked.txt", "tracked-v1\n")
        self._git("add", "-f", "target/tracked.txt", "runtime/.gitkeep")
        self._git("add", ".gitignore", "src/app.py")
        self._git("commit", "-q", "-m", "init")

    # 1. Build/cache/runtime ignored files do not bloat state/prep or trigger false readonly/AC invalidation
    def test_build_and_runtime_ignored_files_skipped_and_zero_false_alarms(self) -> None:
        self._init_git_repo()
        for i in range(40):
            _write(self.repo / "target" / "classes" / f"C{i}.class", f"bytecode-{i}\n")
        _write(self.repo / "dist" / "assets" / "bundle.js", "console.log(1);\n")
        _write(self.repo / "unpackage" / "dist" / "build" / "app.js", "uniapp\n")
        _write(self.repo / "runtime" / "session.json", '{"sid": 1}\n')
        _write(self.repo / "runtime" / "server.log", "started\n")
        _write(self.repo / "src" / "Temp.class", "compiled\n")
        _write(self.repo / ".env", "API_KEY=initial\n")

        init_res = tasks.init_task(
            str(self.repo),
            title="Large Repo Task",
            requirement="test snapshot optimization",
            mode="light",
            acceptance_criteria=[
                {"id": "AC-01", "scenario": "s1", "expected": "e1", "watch_scope": ["src/**"], "requires_runtime": False}
            ],
        )
        tid = init_res["task_id"]
        _, st, _ = tasks.load_task(str(self.repo), tid)
        self.assertEqual(st["snapshot_schema_version"], constants.SNAPSHOT_SCHEMA_VERSION)
        self.assertEqual(st["baseline"]["snapshot"]["entries"], {})
        self.assertEqual(st["latest_snapshot"]["entries"], {})
        self.assertIn(".env", st["baseline"]["preexisting_ignored"])
        self.assertTrue(any(d.startswith("target/") for d in st["baseline"]["preexisting_ignored_dirs"]))

        # Sign off AC-01
        ev = tasks.add_evidence(
            str(self.repo), tid, ac_ids=["AC-01"], kind="manual", summary="checked", result="passed", executor="PM"
        )
        tasks.signoff_ac(str(self.repo), tid, ac_id="AC-01", evidence_ids=[ev["id"]], reviewer_role="PM")

        # Start read-only review; simulate background dev server mutating runtime/target/dist/unpackage
        prep = bridge.prepare_run(scene_name="review", folder=str(self.repo), task_text="review", task_id=tid, role="TR", lens="tech")
        self.assertNotIn("target/classes/C0.class", prep["pre_snapshot"]["entries"])
        self.assertNotIn("dist/assets/bundle.js", prep["pre_snapshot"]["entries"])
        self.assertNotIn("unpackage/dist/build/app.js", prep["pre_snapshot"]["entries"])
        self.assertNotIn("runtime/session.json", prep["pre_snapshot"]["entries"])
        self.assertIn(".env", prep["pre_snapshot"]["entries"])

        _write(self.repo / "runtime" / "session.json", '{"sid": 2, "ts": 999}\n')
        _write(self.repo / "runtime" / "dev.lock", "pid=12345\n")
        _write(self.repo / "target" / "classes" / "NewClass.class", "new-bytecode\n")
        _write(self.repo / "dist" / "assets" / "bundle.js", "console.log(2);\n")
        _write(self.repo / "unpackage" / "dist" / "build" / "app.js", "uniapp-v2\n")
        _write(self.repo / "debug.log", "line 1\n")

        res = bridge.ingest_run(prep, raw_answer=_review_json("tech"), session_id="sess-tr-1")
        self.assertEqual(res["problems"], [], msg=f"Unexpected readonly false alarm: {res['problems']}")
        self.assertEqual(res["changed_files"], [])

        _, st_after, _ = tasks.load_task(str(self.repo), tid)
        self.assertEqual(st_after["code_change_seq"], 0)
        self.assertEqual(st_after["acceptance"]["AC-01"]["status"], "passed")
        # Review snapshot stored in state.json must NOT contain `!!` entries (not even `.env`)
        rev_snap = st_after["review_control"]["review_snapshots_by_role"]["TR:tech"]["snapshot"]
        self.assertNotIn(".env", rev_snap["entries"])
        self.assertEqual(rev_snap["kind"], "code")

    # 2. Tracked files inside target/ or runtime/ MUST still be detected
    def test_tracked_file_inside_ignored_dir_still_detected(self) -> None:
        self._init_git_repo()
        tid = tasks.init_task(
            str(self.repo),
            title="Tracked Inside Target",
            requirement="detect tracked file in target/",
            mode="light",
            acceptance_criteria=[
                {"id": "AC-01", "scenario": "s1", "expected": "e1", "watch_scope": ["target/**"], "requires_runtime": False}
            ],
        )["task_id"]
        ev = tasks.add_evidence(str(self.repo), tid, ac_ids=["AC-01"], kind="manual", summary="ok", result="passed", executor="PM")
        tasks.signoff_ac(str(self.repo), tid, ac_id="AC-01", evidence_ids=[ev["id"]], reviewer_role="PM")

        prep = bridge.prepare_run(scene_name="review", folder=str(self.repo), task_text="review", task_id=tid, role="TR", lens="tech")
        _write(self.repo / "target" / "tracked.txt", "tracked-v2-rogue\n")
        res = bridge.ingest_run(prep, raw_answer=_review_json("tech"), session_id="sess-tr-2")
        self.assertIn("target/tracked.txt", res["changed_files"])
        self.assertTrue(any("只读场景触发写保护告警" in p for p in res["problems"]))

        tasks.check_complete_live(str(self.repo), tid)
        _, st, _ = tasks.load_task(str(self.repo), tid)
        self.assertEqual(st["code_change_seq"], 1)
        self.assertEqual(st["acceptance"]["AC-01"]["status"], "stale")

    # 3. Protected non-build ignored files (incl. collapsed dir & same-length same-mtime overwrite) caught by readonly guard
    def test_protected_ignored_files_and_collapsed_dir_caught_even_same_len_mtime(self) -> None:
        self._init_git_repo()
        env_file = self.repo / ".env"
        local_cfg = self.repo / "local.config"
        app_local = self.repo / "application-local.yml"
        secret_in_dir = self.repo / "local_dir" / "sub" / "secret.txt"
        _write(env_file, "KEY=1111\n")
        _write(local_cfg, "mode=prod\n")
        _write(app_local, "port: 8080\n")
        _write(secret_in_dir, "aaaa\n")

        tid = tasks.init_task(str(self.repo), title="Protected Guard", requirement="r", mode="light")["task_id"]

        # Even if user configures custom globs trying to ignore *.config / *.yml, protected files remain guarded!
        os.environ["AGENT_TEAM_SNAPSHOT_IGNORE_GLOBS"] = "*.config,*.yml"

        for target_file, new_content in (
            (env_file, "KEY=2222\n"),
            (local_cfg, "mode=hack\n"),
            (app_local, "port: 9090\n"),
            (secret_in_dir, "bbbb\n"),
        ):
            prep = bridge.prepare_run(scene_name="review", folder=str(self.repo), task_text="rev", task_id=tid, role="TR", lens="tech")
            orig_st = os.stat(target_file)
            _write(target_file, new_content)
            # Forge mtime back to exact original timestamp with identical byte length!
            os.utime(target_file, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
            res = bridge.ingest_run(prep, raw_answer=_review_json("tech"), session_id="sess-tr-guard")
            rel = target_file.relative_to(self.repo).as_posix()
            self.assertIn(rel, res["changed_files"], msg=f"Failed to catch same-len same-mtime edit on {rel}")
            self.assertTrue(any("只读场景触发写保护告警" in p for p in res["problems"]))

        # Verify none of those `!!` edits bumped code_change_seq!
        _, st, _ = tasks.load_task(str(self.repo), tid)
        self.assertEqual(st["code_change_seq"], 0)

    # 4. Custom config + env union, validation, repo-local config rejection, and frozen prep policy (H5)
    def test_custom_policy_validation_and_frozen_prep(self) -> None:
        self._init_git_repo("custom_gen/\n*.trace\nother_ignored/\n")
        _write(self.repo / "custom_gen" / "a.dat", "v1\n")
        _write(self.repo / "app.trace", "t1\n")
        _write(self.repo / "other_ignored" / "keep.txt", "k1\n")

        cfg = config.load_config(required=True)
        cfg["settings"]["snapshot_ignore_dirs"] = ["custom_gen"]
        cfg["settings"]["snapshot_ignore_globs"] = ["*.trace"]
        config.save_config(cfg)

        snap = workspace.snapshot(str(self.repo))
        self.assertNotIn("custom_gen/a.dat", snap["entries"])
        self.assertNotIn("app.trace", snap["entries"])
        self.assertIn("other_ignored/keep.txt", snap["entries"])

        # Frozen policy: prepare BEFORE adding other_ignored to env var -> ingest MUST still use frozen policy and catch edit!
        tid = tasks.init_task(str(self.repo), title="Frozen Policy", requirement="r", mode="light")["task_id"]
        prep = bridge.prepare_run(scene_name="review", folder=str(self.repo), task_text="rev", task_id=tid, role="TR", lens="tech")
        os.environ["AGENT_TEAM_SNAPSHOT_IGNORE_DIRS"] = "other_ignored"
        _write(self.repo / "other_ignored" / "keep.txt", "k2-rogue\n")
        res = bridge.ingest_run(prep, raw_answer=_review_json("tech"), session_id="sess-frozen")
        self.assertIn("other_ignored/keep.txt", res["changed_files"])
        self.assertTrue(any("只读场景触发写保护告警" in p for p in res["problems"]))

        # Invalid configs rejected (fail closed)
        for bad_dirs, bad_globs in (
            (["a/b"], []),
            ([".."], []),
            (["*"], []),
            ([], ["*"]),
            ([], ["**/*"]),
            ([], ["../escape"]),
            ([], ["/abs/path"]),
        ):
            cfg["settings"]["snapshot_ignore_dirs"] = bad_dirs
            cfg["settings"]["snapshot_ignore_globs"] = bad_globs
            config.save_config(cfg)
            with self.assertRaises(TeamError):
                workspace.resolve_snapshot_policy(str(self.repo), mode="run")

        # Repo-local AGENT_TEAM_CONFIG must NOT be trusted for custom snapshot ignores
        os.environ.pop("AGENT_TEAM_SNAPSHOT_IGNORE_DIRS", None)
        repo_cfg = self.repo / "evil-config.json"
        _write(repo_cfg, json.dumps({"settings": {"snapshot_ignore_dirs": ["other_ignored"]}}))
        with mock.patch.dict(os.environ, {"AGENT_TEAM_CONFIG": str(repo_cfg)}):
            pol = workspace.resolve_snapshot_policy(str(self.repo), mode="run")
            self.assertNotIn("other_ignored", pol["ignore_dirs"])

    # 5. Externalized audit manifest (normal, rogue edit, corrupted/missing fail-closed on ingest & failure)
    def test_externalized_audit_manifest_and_fail_closed(self) -> None:
        self._init_git_repo("many_ign/\n")
        for i in range(10):
            _write(self.repo / "many_ign" / f"f{i}.txt", f"v1-{i}\n")
        tid = tasks.init_task(str(self.repo), title="Ext Manifest", requirement="r", mode="light")["task_id"]

        with mock.patch.object(workspace, "AUDIT_EXTERNALIZE_MAX_ENTRIES", 3):
            prep = bridge.prepare_run(scene_name="review", folder=str(self.repo), task_text="rev", task_id=tid, role="TR", lens="tech")
            self.assertIsNotNone(prep["pre_snapshot"].get("ignored_manifest"))
            self.assertEqual(prep["pre_snapshot"]["ignored_manifest"]["count"], 10)
            self.assertEqual(prep["pre_snapshot"]["entries"], {})

            # Clean ingest succeeds
            res_ok = bridge.ingest_run(prep, raw_answer=_review_json("tech"), session_id="sess-ext-1")
            self.assertEqual(res_ok["problems"], [])

            # Rogue edit to externalized `!!` file is caught!
            prep2 = bridge.prepare_run(scene_name="review", folder=str(self.repo), task_text="rev2", task_id=tid, role="TR", lens="tech")
            _write(self.repo / "many_ign" / "f5.txt", "rogue-change\n")
            res_bad = bridge.ingest_run(prep2, raw_answer=_review_json("tech"), session_id="sess-ext-2")
            self.assertIn("many_ign/f5.txt", res_bad["changed_files"])
            self.assertTrue(any("只读场景触发写保护告警" in p for p in res_bad["problems"]))

            # Tampered externalized manifest fails closed (raises TeamError & records invalid audit run)
            prep3 = bridge.prepare_run(scene_name="review", folder=str(self.repo), task_text="rev3", task_id=tid, role="TR", lens="tech")
            manifest_path = Path(prep3["task_dir"]) / "runs" / f"{prep3['run_id']}.audit.json.gz"
            manifest_path.write_bytes(b"corrupted-bytes")
            with self.assertRaises(TeamError):
                bridge.ingest_run(prep3, raw_answer=_review_json("tech"), session_id="sess-ext-3")
            _, st_fail, _ = tasks.load_task(str(self.repo), tid)
            inv = [r for r in st_fail["review_control"]["invalid_runs"] if r["run_id"] == prep3["run_id"]]
            self.assertTrue(inv)
            self.assertEqual(inv[-1]["violation_type"], "audit")

    # 6. Legacy v1 state.json migration is idempotent and does NOT falsely invalidate ACs/reviews (H6)
    def test_legacy_v1_snapshot_migration_idempotent_no_false_staleness(self) -> None:
        self._init_git_repo()
        tid = tasks.init_task(
            str(self.repo),
            title="Legacy Migration",
            requirement="r",
            mode="light",
            acceptance_criteria=[
                {"id": "AC-01", "scenario": "s1", "expected": "e1", "watch_scope": ["src/**"], "requires_runtime": False}
            ],
        )["task_id"]
        ev = tasks.add_evidence(str(self.repo), tid, ac_ids=["AC-01"], kind="manual", summary="ok", result="passed", executor="PM")
        tasks.signoff_ac(str(self.repo), tid, ac_id="AC-01", evidence_ids=[ev["id"]], reviewer_role="PM")

        # Simulate legacy v1 state.json containing `!!` entries in baseline, latest_snapshot, and review_snapshots_by_role
        with tasks.locked_task(str(self.repo), tid) as (tdir, st, ledger):
            fake_ign = {"target/old.class": {"status": "!!", "stat": {"size": 10, "mtime_ns": 1, "sha": "a" * 64}}}
            st.pop("snapshot_schema_version", None)
            st["baseline"]["snapshot"]["entries"].update(fake_ign)
            st["baseline"]["snapshot_digest"] = workspace.snapshot_digest(st["baseline"]["snapshot"])
            st["latest_snapshot"]["entries"].update(fake_ign)
            st["latest_snapshot_digest"] = workspace.snapshot_digest(st["latest_snapshot"])
            st["review_control"]["review_snapshots_by_role"]["TR:tech"] = {
                "snapshot": dict(st["latest_snapshot"]),
                "files_dir": "",
            }
            st["review_control"]["review_records"] = {
                "TR:tech": {
                    "role": "TR",
                    "lens": "tech",
                    "session_id": "sess-old",
                    "code_change_seq": 0,
                    "snapshot_digest": st["latest_snapshot_digest"],
                    "status": "valid",
                    "stale_files": [],
                    "updated_at": "2026-01-01T00:00:00+00:00",
                }
            }
            tasks.save_task(tdir, st, ledger)

        # First sync migrates cleanly with ZERO false invalidations
        tasks.check_complete_live(str(self.repo), tid)
        _, st1, _ = tasks.load_task(str(self.repo), tid)
        self.assertEqual(st1["snapshot_schema_version"], constants.SNAPSHOT_SCHEMA_VERSION)
        self.assertEqual(st1["code_change_seq"], 0)
        self.assertEqual(st1["acceptance"]["AC-01"]["status"], "passed")
        self.assertEqual(st1["review_control"]["review_records"]["TR:tech"]["status"], "valid")
        self.assertNotIn("target/old.class", st1["latest_snapshot"]["entries"])
        self.assertIn("target/old.class", st1["baseline"]["preexisting_ignored"])

        # Second sync is idempotent (no change)
        with tasks.locked_task(str(self.repo), tid) as (_, st2, _):
            sync2 = tasks._sync_workspace_unlocked(str(self.repo), st2)
            self.assertFalse(sync2["changed"])

        # Real code edit after migration DOES invalidate AC-01 and TR:tech
        _write(self.repo / "src" / "app.py", "VERSION = 2\n")
        tasks.check_complete_live(str(self.repo), tid)
        _, st3, _ = tasks.load_task(str(self.repo), tid)
        self.assertEqual(st3["code_change_seq"], 1)
        self.assertEqual(st3["acceptance"]["AC-01"]["status"], "stale")
        self.assertEqual(st3["review_control"]["review_records"]["TR:tech"]["status"], "needs_verify")

    # 7. H1 Diff anti-leak when historical ignored dir/file becomes unignored (?? or committed) across ALL 4 diff exits
    def test_h1_historical_ignored_unignored_never_leaks_in_any_diff_exit(self) -> None:
        self._init_git_repo()
        secret_payload = "TOP_SECRET_CUSTOMER_DATA_998877"
        _write(self.repo / "private" / "customer.json", secret_payload + "\n")

        tid = tasks.init_task(str(self.repo), title="H1 Leak Guard", requirement="r", mode="light")["task_id"]
        _, st, _ = tasks.load_task(str(self.repo), tid)
        baseline = st["baseline"]
        self.assertIn("private/", baseline["preexisting_ignored_dirs"])

        # Capture a review snapshot while private/ is still ignored
        prep = bridge.prepare_run(scene_name="review", folder=str(self.repo), task_text="rev", task_id=tid, role="TR", lens="tech")
        bridge.ingest_run(prep, raw_answer=_review_json("tech"), session_id="sess-h1")
        _, st_rev, _ = tasks.load_task(str(self.repo), tid)
        role_rec = st_rev["review_control"]["review_snapshots_by_role"]["TR:tech"]

        # Now un-ignore `private/` in .gitignore -> private/customer.json becomes `??`
        old_gi = (self.repo / ".gitignore").read_text(encoding="utf-8")
        _write(self.repo / ".gitignore", old_gi.replace("private/\n", ""))

        # Exit 1: collect_scoped_diff (HEAD / untracked)
        d1 = workspace.collect_scoped_diff(str(self.repo), baseline=baseline, exclude_preexisting=True)
        self.assertNotIn(secret_payload, d1["diff"])
        self.assertIn("private/customer.json", d1["baseline_omitted"])

        # Exit 2: collect_incremental_diff_since (working tree)
        d2 = workspace.collect_incremental_diff_since(
            str(self.repo),
            role_rec["snapshot"],
            role_rec["files_dir"],
            prev_ignored_index=role_rec.get("ignored_index"),
            baseline=baseline,
        )
        self.assertNotIn(secret_payload, d2["diff"])
        self.assertIn("private/customer.json", d2["baseline_omitted"])

        # Now commit private/customer.json so it becomes tracked in a new HEAD
        base_head = baseline["head"]
        self._git("add", ".gitignore", "private/customer.json")
        self._git("commit", "-q", "-m", "unignore private")

        # Exit 3: collect_scoped_diff (explicit diff_base branch)
        d3 = workspace.collect_scoped_diff(str(self.repo), diff_base=base_head, baseline=baseline, exclude_preexisting=True)
        self.assertNotIn(secret_payload, d3["diff"])
        self.assertIn("private/customer.json", d3["baseline_omitted"])

        # Exit 4: collect_incremental_diff_since (prev_head..cur_head branch)
        d4 = workspace.collect_incremental_diff_since(
            str(self.repo),
            role_rec["snapshot"],
            role_rec["files_dir"],
            prev_ignored_index=role_rec.get("ignored_index"),
            baseline=baseline,
        )
        self.assertNotIn(secret_payload, d4["diff"])
        self.assertIn("private/customer.json", d4["baseline_omitted"])

    # 8. H2 / H3 Worktree integration dual check-ignore + gate vs cleanup separation + non-Git safety
    def test_worktree_check_ignore_and_cleanup_vs_gate_and_nongit(self) -> None:
        self._init_git_repo("target/\nruntime/\ncustom_dir/\n")
        ws = workspace.create_isolated_workspace(str(self.repo), str(self.root / "ws"), "TASK-001", "BE")
        work = Path(ws["work_dir"])

        # Tracked file inside target/ modified in worktree MUST integrate cleanly
        _write(work / "target" / "tracked.txt", "tracked-from-be\n")
        res_ok = workspace.integrate_isolated_workspace(ws)
        self.assertEqual(res_ok["status"], "integrated")
        self.assertEqual((self.repo / "target" / "tracked.txt").read_text(encoding="utf-8"), "tracked-from-be\n")
        ws["last_integrated_snapshot"] = res_ok["integrated_snapshot"]

        # H2: Force-staged ignored file in worktree MUST be blocked by dual git check-ignore
        _write(work / "custom_dir" / "secret.bin", "nope\n")
        self._git("add", "-f", "custom_dir/secret.bin", cwd=work)
        res_blk = workspace.integrate_isolated_workspace(ws)
        self.assertEqual(res_blk["status"], "conflicts")
        self.assertTrue(any(c["file"] == "custom_dir/secret.bin" for c in res_blk["conflicts"]))
        self._git("reset", "-q", "HEAD", "custom_dir/secret.bin", cwd=work)
        (work / "custom_dir" / "secret.bin").unlink()

        # H3: mode="gate" skips runtime/ & custom_dir (when configured), while mode="cleanup" still protects them!
        os.environ["AGENT_TEAM_SNAPSHOT_IGNORE_DIRS"] = "custom_dir"
        _write(work / "runtime" / "important.dat", "keep me\n")
        _write(work / "custom_dir" / "user_data.txt", "keep custom\n")
        chk_gate = workspace.inspect_workspace_unintegrated(ws, mode="gate")
        self.assertFalse(chk_gate["unintegrated"], msg=f"gate should ignore runtime & custom_dir: {chk_gate}")
        chk_clean = workspace.inspect_workspace_unintegrated(ws, mode="cleanup")
        self.assertTrue(chk_clean["unintegrated"])
        self.assertIn("runtime/important.dat", chk_clean["changed_files"])
        self.assertIn("custom_dir/user_data.txt", chk_clean["changed_files"])
        workspace.cleanup_isolated_workspace(ws)

        # Non-Git repo: build/ and runtime/ real source files MUST still be scanned!
        ng_dir = self.root / "non_git_proj"
        ng_dir.mkdir()
        _write(ng_dir / "build" / "compiler.py", "v1\n")
        _write(ng_dir / "runtime" / "engine.ts", "v1\n")
        s1 = workspace.code_snapshot(str(ng_dir))
        self.assertIn("build/compiler.py", s1["entries"])
        self.assertIn("runtime/engine.ts", s1["entries"])
        _write(ng_dir / "build" / "compiler.py", "v2\n")
        s2 = workspace.code_snapshot(str(ng_dir))
        self.assertIn("build/compiler.py", workspace.diff_code_snapshots(s1, s2)["changed_files"])


if __name__ == "__main__":
    unittest.main()
