"""Final review regressions. Native runs use real manifests, schemas and task locks."""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import unittest
from unittest import mock

from git_fixture import fixture_directory, load_fixture_head

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import team
from agent_team import adapters, bridge, tasks, workspace
from agent_team.config import add_member, scan_and_setup
from agent_team.constants import ALL_TASK_STATES
from agent_team.errors import TeamError
from agent_team.fs_utils import copy_file_atomic, redact_secrets


def review(lens="tech"):
    return dict(verdict="pass", lens=lens, summary="ok", checked_scope=["L1"], unchecked_items=[], issues=[])


def verify(*results):
    return dict(verdict="all_verified", summary="checked", unchecked_items=[], new_issues=[], checked_issues=[
        dict(issue_id="BUG-001", result=result, evidence="test", remaining_risk="") for result in results
    ])


def accepted(*refs):
    return dict(verdict="accepted", summary="ok", issues=[], requested_evidence=[], residual_risks=[],
                ac_results=[dict(ac_id="AC-01", implemented="yes", runtime_verified="verified", status="passed",
                                 evidence_refs=list(refs), notes="")])


class FinalReviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(fixture_directory()))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.folder = str(self.repo)
        self.enterContext(mock.patch.dict(os.environ, {
            "AGENT_TEAM_CONFIG": str(self.root / "cfg" / "config.json"),
            "AGENT_TEAM_DATA": str(self.root / "data"),
            "TEMP": str(self.root), "TMP": str(self.root),
        }))
        for key in list(os.environ):
            if key.startswith("GIT_") or key in ("AGENT_TEAM_ACTIVE", "AGENT_CAST_ACTIVE"):
                os.environ.pop(key)
        os.environ["GIT_CEILING_DIRECTORIES"] = str(self.root)
        scan_and_setup()

    def init(self, **options):
        self.tid = tasks.init_task(self.folder, title="test", requirement="req", mode=options.pop("mode", "light"),
                                   **options)["task_id"]
        self.args = self.folder, self.tid

    def prep(self, scene="verify", role="TR", lens="tech", **kwargs):
        return bridge.prepare_run(folder=self.folder, task_text="check", task_id=self.tid, scene_name=scene,
                                  role=role, lens=lens, to_member="antigravity-native", host="antigravity", **kwargs)

    def ingest(self, prep, payload, sid="tr"):
        res = bridge.ingest_run(prep, raw_answer=json.dumps(payload), session_id=sid)
        self.assertTrue(res["schema_valid"], res["schema_errors"])
        return res

    def cli(self, *args):
        return subprocess.run([sys.executable, str(SCRIPTS / "team.py"), *args], capture_output=True,
                              text=True, encoding="utf-8")

    def state(self):
        return tasks.load_task(*self.args)[1]

    def rc(self):
        return self.state()["review_control"]

    def pending(self):
        self.init(review_verify_budget=8)
        tasks.ingest_review_issues(*self.args, source_role="TR", source_session="tr",
                                   raw_issues=[dict(title="bug", severity="P0", suggested_owner="BE")])
        tasks.update_issue_status(*self.args, "BUG-001", status="fixed_pending_verify")

    def test_h01_current_cycle_and_original_session_only(self):
        self.pending()
        payload = verify("verified_fixed")
        stale = self.prep()
        self.assertFalse(self.ingest(self.prep(), payload, " tr ")["problems"])
        self.assertTrue(tasks.check_complete_live(*self.args)["can_complete"])
        for status in ("reopened", "fixed_pending_verify"):
            tasks.update_issue_status(*self.args, "BUG-001", status=status)
        with self.assertRaises(TeamError):
            tasks.update_issue_status(*self.args, "BUG-001", status="verified_closed",
                                      verifier_role="TR", verifier_session="tr")
        for prep, sid in [(stale, "tr"), (self.prep(), "other"), (self.prep(role="QA"), "qa")]:
            self.assertTrue(self.ingest(prep, payload, sid)["problems"])
            self.assertEqual(self.state()["issues_ledger"]["issues"][0]["status"], "fixed_pending_verify")
        self.assertFalse(self.ingest(self.prep(), payload)["problems"])
        self.assertEqual(self.state()["issues_ledger"]["issues"][0]["status"], "verified_closed")

    def test_h02_contradiction_rejects_both_orders(self):
        self.pending()
        for results in [("verified_fixed", "regressed"), ("regressed", "verified_fixed")]:
            payload = verify(*results)
            payload["checked_issues"][1]["issue_id"] = " bug-001 "
            res = self.ingest(self.prep(), payload)
            self.assertTrue(res["problems"])
            issue = self.state()["issues_ledger"]["issues"][0]
            self.assertEqual(issue["status"], "reopened")
            self.assertFalse(any(x["accepted_for_close"] for x in issue["verify_history"]))
            self.assertFalse(tasks.check_complete_live(*self.args)["can_complete"])
            tasks.update_issue_status(*self.args, "BUG-001", status="fixed_pending_verify")

    def test_h03_blocking_intake_and_duplicate_destination(self):
        self.init()
        issue = dict(title="legacy", category="legacy_issue", severity="P0", scope_level="L4",
                     file="order.py", line=1, symbol="", ac_id="", trigger="", actual="", expected="",
                     evidence="test", evidence_type="verified_code", root_cause="", suggested_owner="BE")
        payload = review()
        payload.update(verdict="issues_found", issues=[dict(issue, blocks_delivery=False)])
        self.assertEqual(len(self.ingest(self.prep("review"), payload)["ingestion"]["added_active"]), 1)
        payload = verify()
        payload["new_issues"] = [dict(issue, severity=sev, category=cat, caused_by_fix=False,
                                      violates_ac=False, blocks_core_flow=False)
                                 for sev, cat in [("P0", "legacy_issue"), ("P1", "optimization"),
                                                  ("P2", "missing_requirement")]]
        res = self.ingest(self.prep(), payload)
        self.assertEqual(len(res["ingestion"]["new_issues"]["added_active"]), 3)
        tasks.ingest_review_issues(*self.args, source_role="TR", source_session="tr",
                                   raw_issues=[dict(title="minor", severity="P2")])
        with self.assertRaises(TeamError):
            tasks.update_issue_status(*self.args, "BUG-004", status="deferred", duplicate_of="BUG-005")
        self.assertFalse(tasks.check_complete_live(*self.args)["can_complete"])

    def test_h04_native_cli_manifest_tamper_no_write_no_cleanup(self):
        self.init()
        prep = self.prep("review")
        path = Path(prep["prep_path"])
        marker = self.repo / ".agent-team-runtime" / prep["run_id"] / "marker"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("keep")
        output = Path(prep["expected_output_path"])
        output.write_text("original")
        path.write_text(json.dumps(dict(prep, scene_write=True)), encoding="utf-8")
        proc = self.cli("ingest", str(path), json.dumps(review()), "--session-id", "tr")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        for name, value in [("run_id", "run-unregistered"), ("run_id", "../unsafe"), ("force", True),
                            ("folder", str(self.root)), ("task_id", None), ("role", "PR"), ("schema", ""),
                            ("pre_snapshot", {}), ("scene", "ask"), ("ownership", {"owned": ["**"]}),
                            ("expected_output_path", str(marker)), ("prep_path", str(marker))]:
            with self.subTest(name=name), self.assertRaises(TeamError):
                bridge.ingest_run(dict(prep, **{name: value}), raw_answer=json.dumps(review()), session_id="tr")
        self.assertEqual(marker.read_text(), "keep")
        self.assertEqual(output.read_text(), "original")
        self.assertEqual(self.rc()["full_reviews_done"], {})
        path.write_text(json.dumps(prep), encoding="utf-8")
        proc = self.cli("ingest", str(path), json.dumps(review()), "--session-id", "tr")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.rc()["full_reviews_done"], {"TR:tech": "tr"})
        self.assertFalse(marker.exists())

    def test_h07_overwritten_history_and_standard_qa(self):
        self.init(mode="standard")
        self.ingest(self.prep("review"), review(), " old ")
        self.ingest(self.prep("review"), review(), "new")
        res = self.ingest(self.prep("review", "PR", "product"), review("product"), "old ")
        self.assertTrue(res["problems"])
        self.ingest(self.prep("review", "PR", "product"), review("product"), "pr")
        self.assertEqual(self.rc()["invalid_runs"][-1]["violation_type"], "identity")
        self.assertFalse(self.rc()["invalid_runs"][-1]["superseded_by"])
        legacy = self.state()
        legacy["review_control"]["invalid_runs"] = []
        self.assertIn("历史评审角色", str(tasks.evaluate_completion(legacy, {})["blockers"]))
        self.init(mode="standard", acceptance_criteria=[{"id": "AC-01", "scenario": "core", "expected": "ok"}])
        tasks.update_contract(*self.args, content="v1", summary="init")
        for role in ("FE", "BE"):
            tasks.confirm_contract_adoption(*self.args, role)
        self.ingest(self.prep("review"), review())
        bridge.ingest_run(self.prep("implement", "BE", ""), raw_answer="done", session_id=" dev ")
        ev_std = tasks.add_evidence(*self.args, ac_ids=["AC-01"], kind="unit_test", summary="std pass", command="python -m unittest test_core")
        tasks.signoff_ac(*self.args, ac_id="AC-01", reviewer_role="PM", evidence_ids=[ev_std["id"]])
        self.assertTrue(tasks.check_complete_live(*self.args)["can_complete"])
        qa = accepted(ev_std["id"])
        res = self.ingest(self.prep("accept", "QA", "business"), qa, "dev")
        self.assertTrue(res["problems"])
        self.assertEqual(self.rc()["invalid_runs"][-1]["lens"], "business")
        self.assertFalse(tasks.check_complete_live(*self.args)["can_complete"])

    def test_h08_m15_unchanged_workspace_cooldown_failure(self):
        self.init()
        self.ingest(self.prep("review"), review())
        tasks.set_task_state(*self.args, "completed")
        add_member("mock-tr", kind="codex", cmd=[sys.executable])
        with mock.patch.object(bridge, "dispatch_cli_member", side_effect=TeamError("failed", 2)), \
                mock.patch.object(bridge, "note_member_failure", side_effect=OSError("disk")):
            with self.assertRaisesRegex(TeamError, "failed"):
                bridge.execute_cli_run(folder=self.folder, task_id=self.tid, scene_name="review", role="TR",
                                       task_text="check", lens="tech", to_member="mock-tr")
        self.assertEqual(len(self.rc()["invalid_runs"]), 1)
        self.assertEqual(self.state()["state"], "fixing")
        self.assertFalse(tasks.check_complete_live(*self.args)["can_complete"])

    def test_h08_prepare_and_native_ingest_exceptions(self):
        self.init()
        with mock.patch.object(bridge, "snapshot", side_effect=OSError("pre")):
            with self.assertRaises(OSError):
                self.prep("review")
        with mock.patch.object(bridge, "compose_full_prompt", side_effect=OSError("prompt")):
            with self.assertRaises(OSError):
                self.prep("review")
        prep = self.prep("review")
        with mock.patch.object(bridge, "snapshot", side_effect=OSError("post")):
            with self.assertRaises(OSError):
                self.ingest(prep, review())
        self.assertEqual([r["violation_type"] for r in self.rc()["invalid_runs"]], ["audit", "schema_or_adapter", "audit"])
        self.assertFalse((self.repo / ".agent-team-runtime").exists())

    def test_h10_m16_omission_and_lens_isolation(self):
        self.git_repo()
        target = self.repo / "one"
        target.write_text("private original\n")
        self.init()
        self.ingest(self.prep("review"), review())
        first = self.rc()["review_snapshots_by_role"]["TR:tech"]
        target.write_text("private original\nfix one\n")
        self.ingest(self.prep("review", lens="business"), review("business"), "business")
        self.assertEqual(set(self.rc()["review_snapshots_by_role"]), {"TR:business", "TR:tech"})
        with self.assertRaises(TeamError):
            self.prep(lens="")
        prep = self.prep(resume_session="auto")
        self.assertEqual(prep["resume_session"], "tr")
        self.assertIn("fix one", Path(prep["prompt_path"]).read_text(encoding="utf-8"))
        (Path(first["files_dir"]) / "one").unlink()
        with mock.patch.object(bridge, "collect_scoped_diff", side_effect=AssertionError("full fallback")):
            prep = self.prep()
        prompt = Path(prep["prompt_path"]).read_text(encoding="utf-8")
        self.assertNotIn("private original", prompt)
        self.assertIn("快照副本缺失", prompt)

    def test_m01_lock_budget_prepared_together_and_force(self):
        self.init(review_verify_budget=1)
        first, second = self.prep(), self.prep()
        self.assertFalse(self.ingest(first, verify())["problems"])
        old = self.rc()["review_snapshots_by_role"]
        res = self.ingest(second, verify())
        self.assertTrue(res["problems"])
        self.assertEqual(self.rc()["verify_rounds"], 1)
        self.assertEqual(self.rc()["review_snapshots_by_role"], old)
        self.assertEqual(self.ingest(second, verify()), res)
        self.assertFalse(self.ingest(self.prep(force=True), verify())["problems"])
        self.assertEqual(self.rc()["verify_rounds"], 2)

    def test_m02_m04_invalid_identity_idempotent_and_cli_fails(self):
        self.init()
        self.ingest(self.prep("review"), review())
        old = self.rc()["review_snapshots_by_role"]
        prep = self.prep()
        result = self.cli("ingest", prep["prep_path"], json.dumps(verify()), "--session-id", "   ")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertTrue(json.loads(result.stdout)["problems"])
        self.assertEqual(self.rc()["review_snapshots_by_role"], old)
        replay = tasks.apply_verify_results(*self.args, verifier_role="TR", verifier_session=" ",
                                            verify_payload=verify(), source_run_id=prep["run_id"])
        self.assertTrue(replay["duplicate_run_ignored"])
        self.assertEqual(len(self.rc()["invalid_runs"]), 1)
        self.assertEqual(self.rc()["invalid_runs"][0]["lens"], "tech")
        self.assertEqual(self.rc()["verify_rounds"], 0)

    def test_m03_wrong_lens_cannot_supersede(self):
        self.init()
        bridge.ingest_run(self.prep("review"), raw_answer="invalid", session_id="tr")
        res = self.ingest(self.prep("review"), review("business"))
        self.assertTrue(res["problems"])
        self.assertFalse(self.rc()["invalid_runs"][0]["superseded_by"])
        self.assertFalse(self.rc()["full_reviews_done"])
        valid = self.ingest(self.prep("review"), review())
        self.assertEqual(self.rc()["invalid_runs"][0]["superseded_by"], valid["run_id"])

    def test_m05_m06_legal_demotion_on_evidence_issues_and_status(self):
        self.init(acceptance_criteria=[{"id": "AC-01"}])
        ev = tasks.add_evidence(*self.args, ac_ids=["AC-01"], kind="unit_test", summary="ok", command="pytest -q tests/test_ac01.py")
        self.ingest(self.prep("accept", "QA", ""), accepted(ev["id"]), "qa")
        tasks.set_task_state(*self.args, "completed")
        tasks.add_evidence(*self.args, ac_ids=["AC-01"], kind="unit_test", summary="fail", command="pytest -q tests/test_ac01.py", result="failed")
        self.assertIn(self.state()["state"], ALL_TASK_STATES)
        self.assertNotEqual(self.state()["state"], "completed")
        tdir, state, _ = tasks.load_task(*self.args)
        for bad in ("blocked", "completed"):
            state["state"] = bad
            Path(tdir, "state.json").write_text(json.dumps(state), encoding="utf-8")
            proc = self.cli("task", "status", *self.args)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["state"], "fixing")
            self.assertEqual(self.state()["state"], "fixing")
        self.init()
        tasks.set_task_state(*self.args, "reviewing")
        tasks.set_task_state(*self.args, "completed")
        tasks.ingest_review_issues(*self.args, source_role="TR", source_session="tr",
                                   raw_issues=[dict(title="late", severity="P1")])
        self.assertEqual(self.state()["state"], "fixing")

    def test_m07_invalid_or_unrelated_evidence_cannot_clear_requests(self):
        self.init(acceptance_criteria=[{"id": "AC-01"}])
        def submit(payload):
            return self.ingest(self.prep("accept", "QA", ""), payload, "qa")["ingestion"]
        old = tasks.add_evidence(*self.args, ac_ids=["AC-01"], kind="unit_test", summary="first", command="pytest -q tests/test_ac01.py")["id"]
        submit(dict(accepted(old), verdict="needs_more_evidence", requested_evidence=["AC-01 concurrency"]))
        prompt = Path(self.prep("accept", "QA", "")["prompt_path"]).read_text(encoding="utf-8")
        self.assertIn("AC-01 concurrency", prompt)
        tasks.add_evidence(*self.args, ac_ids=["AC-02"], kind="unit_test", summary="unrelated", command="pytest -q tests/test_ac02.py")
        failed = accepted(old)
        failed["ac_results"][0]["status"] = "failed"
        for payload in [failed, accepted(), accepted(old), dict(accepted(old), requested_evidence=["new"])]:
            result = submit(payload)
            self.assertNotEqual(result["verdict"], "accepted")
            self.assertIn("AC-01 concurrency", result["requested_evidence"])
        fresh = tasks.add_evidence(*self.args, ac_ids=["AC-01"], kind="unit_test", summary="concurrency", command="pytest -q tests/test_ac01_concurrent.py")["id"]
        self.assertNotEqual(submit(accepted(old))["verdict"], "accepted")
        self.assertEqual(submit(accepted(fresh))["requested_evidence"], [])
        self.assertTrue(tasks.check_complete_live(*self.args)["can_complete"])

    def test_m08_duplicate_ac_rejected_before_baseline(self):
        for second in (" ac-01 ", " "):
            with self.assertRaises(TeamError), mock.patch.object(tasks, "capture_baseline",
                                                               side_effect=AssertionError("too late")):
                self.init(acceptance_criteria=[dict(id="AC-01"), dict(id=second)])

    def test_m14_static_ac_cannot_drop_failed_evidence(self):
        self.init(acceptance_criteria=[dict(id="AC-01", requires_runtime=False)])
        tasks.add_evidence(*self.args, ac_ids=["AC-01"], kind="unit_test", summary="fail", command="pytest -q tests/test_static.py", result="failed")
        result = self.ingest(self.prep("accept", "QA", ""), accepted(), "qa")
        self.assertTrue(result["problems"])
        self.assertFalse(tasks.check_complete_live(*self.args)["can_complete"])
        fresh = tasks.add_evidence(*self.args, ac_ids=["AC-01"], kind="unit_test", summary="ok", command="pytest -q tests/test_static.py")["id"]
        self.ingest(self.prep("accept", "QA", ""), accepted(fresh), "qa")
        self.assertTrue(tasks.check_complete_live(*self.args)["can_complete"])

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.folder, *args], text=True)

    def git_repo(self):
        self.git("init", "-q")
        (self.repo / ".gitignore").write_text("local.config\n")
        (self.repo / "one").write_text("old")
        self.git("add", "-A")
        load_fixture_head(self.folder)

    def test_m11_m12_branch_and_ignored_file_audit_without_content(self):
        self.git_repo()
        secret = self.repo / "local.config"
        secret.write_text("not for prompt")
        self.init()
        prep = self.prep("review")
        self.git("switch", "-q", "-c", "same-head")
        res = self.ingest(prep, review())
        self.assertEqual(res["changed_files"], [])
        self.assertIn("branch_changed=True", str(res["problems"]))
        prep = self.prep("review")
        secret.write_text("updated private configuration")
        res = self.ingest(prep, review())
        self.assertIn(secret.name, res["changed_files"])
        self.assertTrue(res["problems"])
        self.assertFalse((Path(self.state()["baseline"]["baseline_files_dir"]) / secret.name).exists())
        diff = workspace.collect_incremental_diff_since(self.folder, prep["pre_snapshot"])
        self.assertNotIn("private configuration", diff["diff"])

    def test_m10_preflight_and_failed_registration_cleanup(self):
        self.init()
        root = self.root / "data" / "worktrees"
        for rel in ("missing", ".", ".git/config"):
            with self.assertRaises(TeamError):
                workspace.create_isolated_workspace(self.folder, str(root), self.tid, "BE", [rel])
        args = team.build_parser().parse_args(["workspace", "create", *self.args, "BE"])
        with mock.patch.object(team, "save_task", side_effect=OSError("disk full")), self.assertRaises(OSError):
            team.cmd_workspace(args)
        self.assertFalse(list(root.glob("*/*")))
        with mock.patch.object(workspace.shutil, "copytree", side_effect=OSError("copy")), self.assertRaises(OSError):
            team.cmd_workspace(args)
        self.assertFalse(list(root.glob("*/*")))
        self.git_repo()
        with mock.patch.object(workspace, "_exclude_internal_in_worktree", side_effect=OSError("exclude")), \
                self.assertRaises(OSError):
            team.cmd_workspace(args)
        self.assertFalse(list(root.glob("*/*")))
        self.assertEqual(self.git("worktree", "list", "--porcelain").count("worktree "), 1)

    def work(self):
        (self.repo / "one").write_text("old")
        meta = workspace.create_isolated_workspace(self.folder, str(self.root / "ws"), "TASK-001", "BE")
        src = Path(meta["work_dir"]) / "one"
        src.write_text("new")
        return meta, src, self.repo / "one"

    def test_h05_source_io_failure_and_real_deletion(self):
        meta, src, dst = self.work()
        sha = workspace.file_sha256
        def unreadable(path):
            return None if Path(path) == src else sha(path)
        with mock.patch.object(workspace, "file_sha256", side_effect=unreadable), self.assertRaises(TeamError):
            workspace.integrate_isolated_workspace(meta)
        self.assertEqual(dst.read_text(), "old")
        src.unlink()
        self.assertEqual(workspace.integrate_isolated_workspace(meta)["deleted"], ["one"])
        self.assertFalse(dst.exists())

    def test_h06_last_moment_edit_during_staging(self):
        meta, src, dst = self.work()
        original = os.fsync
        def race(fd):
            original(fd)
            if list(self.repo.glob(".team-copy-*")):
                dst.write_text("new user edit")
        with mock.patch("os.fsync", side_effect=race), self.assertRaises(TeamError):
            workspace.integrate_isolated_workspace(meta)
        self.assertEqual(dst.read_text(), "new user edit")
        self.assertFalse(list(self.repo.glob(".team-copy-*")))

    def test_h06_git_clean_edit_during_snapshot(self):
        self.git_repo()
        meta = workspace.create_isolated_workspace(self.folder, str(self.root / "ws"), "TASK-001", "BE")
        (Path(meta["work_dir"]) / "one").write_text("new")
        snapshot = workspace.snapshot
        def edit_after_snapshot(path):
            snap = snapshot(path)
            if Path(path) == self.repo:
                self.assertNotIn("one", snap["entries"])
                (self.repo / "one").write_text("user")
            return snap
        with mock.patch.object(workspace, "snapshot", side_effect=edit_after_snapshot), self.assertRaises(TeamError):
            workspace.integrate_isolated_workspace(meta)
        self.assertEqual((self.repo / "one").read_text(), "user")

    def test_h06_copy_failure_preserves_edit_and_rollback_keeps_backup(self):
        meta, src, dst = self.work()
        def fail_current(source, target, **kwargs):
            if Path(target) == dst:
                dst.write_text("user")
                raise OSError("disk full")
            copy_file_atomic(source, target, **kwargs)
        with mock.patch.object(workspace, "copy_file_atomic", side_effect=fail_current), self.assertRaises(OSError):
            workspace.integrate_isolated_workspace(meta)
        self.assertEqual(dst.read_text(), "user")
        dst.write_text("old")
        (src.parent / "two").write_text("second")
        def fail_second(source, target, **kwargs):
            if Path(target).name == "two":
                dst.write_text("user after write")
                raise OSError("disk full")
            copy_file_atomic(source, target, **kwargs)
        with mock.patch.object(workspace, "copy_file_atomic", side_effect=fail_second), self.assertRaises(TeamError):
            workspace.integrate_isolated_workspace(meta)
        self.assertEqual(dst.read_text(), "user after write")
        backup, = self.root.glob("agent-team-rollback-*/one")
        self.assertEqual(backup.read_text(), "old")

    def test_low1_low3_fd_cleanup_permissions_and_full_hash(self):
        src, dst = self.repo / "src", self.repo / "dst"
        src.write_bytes(b"source")
        self.assertEqual(workspace.file_sha256(src), hashlib.sha256(b"source").hexdigest())
        dst.write_bytes(b"original")
        fds = []
        def fail_fd(fd, *args):
            fds.append(fd)
            raise OSError("fdopen failed")
        with mock.patch("os.fdopen", side_effect=fail_fd), self.assertRaises(OSError):
            copy_file_atomic(str(src), str(dst))
        self.assertEqual(len(fds), 1)
        with self.assertRaises(OSError):
            os.fstat(fds[0])
        with mock.patch("os.chmod", side_effect=PermissionError("chmod")), self.assertRaises(PermissionError):
            copy_file_atomic(str(src), str(dst))
        self.assertEqual(dst.read_bytes(), b"original")
        self.assertFalse(list(self.repo.glob(".team-copy-*")))
        src.chmod(0o444)
        copy_file_atomic(str(src), str(dst))
        self.assertEqual(stat.S_IMODE(dst.stat().st_mode), stat.S_IMODE(src.stat().st_mode))

    def test_h09_multi_glob_and_hidden_names(self):
        owned = ["src/**/public/**"]
        good = ["src/public/a", "src/x/y/public/z/a"]
        bad = ["src/private/key.ts", "src/publicity/a", ".src/public/a"]
        result = workspace.check_file_ownership(good + bad, owned_globs=owned, excluded_globs=[".env"])
        self.assertEqual(result["allowed"], good)
        self.assertEqual(result["outside_owned"], bad)
        self.assertEqual(workspace.check_file_ownership([".env"], excluded_globs=[".env"])["excluded_violations"],
                         [".env"])

    def test_m13_diff_assignment_redaction(self):
        for prefix in ("+", "-", " ", "+  export ", "-\t"):
            for key in ("DB_PASSWORD=", '"token": ', "secret = "):
                self.assertNotIn("private", redact_secrets(prefix + key + "private#private"))

    def test_low2_openclaw_error_string(self):
        for code in (0, 2):
            with mock.patch.object(adapters, "_run_subprocess", return_value=(code, '{"error":"quota"}')), \
                    self.assertRaisesRegex(TeamError, "quota"):
                adapters.call_openclaw({"cmd": ["mock"]}, model="", effort="", folder=self.folder, prompt="test",
                                       write=False, exec_allowed=False, resume=None, schema_path=None, images=[],
                                       log=io.StringIO(), deadline=9999999999)
