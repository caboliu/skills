#!/usr/bin/env python3
"""Adversarial regression tests verifying all Round 2 GPT re-review findings (H01-H09 & M01-M14)."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")
TEAM_PY = os.path.join(SCRIPTS, "team.py")
sys.path.insert(0, SCRIPTS)

from agent_team import adapters, tasks as tasks_mod, workspace as ws_mod
from git_fixture import fixture_directory, load_fixture_head
from agent_team.bridge import execute_cli_run, ingest_run, prepare_run
from agent_team.config import add_member, scan_and_setup
from agent_team.errors import TeamError
from agent_team.fs_utils import copy_file_atomic, redact_secrets, write_json_atomic
from agent_team.tasks import (
    add_evidence,
    apply_acceptance_results,
    apply_verify_results,
    check_complete_live,
    confirm_contract_adoption,
    evaluate_completion,
    ingest_review_issues,
    init_task,
    load_task,
    locked_task,
    save_task,
    set_task_state,
    update_contract,
    update_issue_status,
    update_requirement,
)
from agent_team.workspace import (
    collect_scoped_diff,
    create_isolated_workspace,
    integrate_isolated_workspace,
)


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def _git(cwd: str, *args: str) -> None:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8")
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr}")


class Round2BypassHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = self.enterContext(fixture_directory())
        self.cfg_path = os.path.join(self.tmp, "cfg", "config.json")
        self.data_dir = os.path.join(self.tmp, "data")
        self.repo_dir = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo_dir, exist_ok=True)
        self._old_env = dict(os.environ)
        for k in list(os.environ):
            if k.startswith("GIT_") or k in ("AGENT_TEAM_ACTIVE", "AGENT_CAST_ACTIVE"):
                os.environ.pop(k, None)
        os.environ["AGENT_TEAM_CONFIG"] = self.cfg_path
        os.environ["AGENT_TEAM_DATA"] = self.data_dir

        _git(self.repo_dir, "init")
        _git(self.repo_dir, "config", "user.email", "test@example.com")
        _git(self.repo_dir, "config", "user.name", "Test")
        _write(os.path.join(self.repo_dir, "backend", "order.py"), "def process(x):\n    return x\n")
        _write(os.path.join(self.repo_dir, "frontend", "order.ts"), "export const v = 1;\n")
        _write(os.path.join(self.repo_dir, "legacy", "old.py"), "OLD = 1\n")
        _git(self.repo_dir, "add", ".")
        load_fixture_head(self.repo_dir)

        scan_and_setup()

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._old_env)

    def _init_ready_full_task(self, ac_list: list[dict] | None = None) -> str:
        res = init_task(
            self.repo_dir,
            title="R2 Bypass Test",
            requirement="Original requirement text",
            mode="full",
            acceptance_criteria=(
                [{"id": "AC-01", "scenario": "订单计算", "expected": "返回正确", "watch_scope": ["backend/**"]}]
                if ac_list is None
                else ac_list
            ),
            role_ownership={
                "FE": {"owned": ["frontend/**"], "shared": ["shared/**"], "excluded": ["legacy/**"]},
                "BE": {"owned": ["backend/**"], "shared": ["shared/**"], "excluded": ["legacy/**"]},
            },
        )
        tid = res["task_id"]
        update_contract(self.repo_dir, tid, content="# v1", summary="init")
        confirm_contract_adoption(self.repo_dir, tid, role="FE", version=1)
        confirm_contract_adoption(self.repo_dir, tid, role="BE", version=1)
        pr_p = prepare_run(scene_name="review", folder=self.repo_dir, task_text="pr", task_id=tid, role="PR", lens="product")
        ingest_run(
            pr_p,
            raw_answer=json.dumps({"verdict": "pass", "lens": "product", "summary": "ok", "checked_scope": ["L1"], "unchecked_items": [], "issues": []}),
            session_id="sess-pr-1",
        )
        tr_p = prepare_run(scene_name="review", folder=self.repo_dir, task_text="tr", task_id=tid, role="TR", lens="tech")
        ingest_run(
            tr_p,
            raw_answer=json.dumps({"verdict": "pass", "lens": "tech", "summary": "ok", "checked_scope": ["L1"], "unchecked_items": [], "issues": []}),
            session_id="sess-tr-1",
        )
        return tid

    def test_h01_newer_failed_evidence_invalidates_older_passed_and_m01_missing_sha_blocked(self) -> None:
        tid = self._init_ready_full_task()
        ev1 = add_evidence(self.repo_dir, tid, ac_ids=["AC-01"], kind="unit_test", summary="first pass", command="pytest tests/test_order.py", result="passed")
        ev2 = add_evidence(self.repo_dir, tid, ac_ids=["AC-01"], kind="unit_test", summary="regression fail", command="pytest tests/test_order.py", result="failed")

        # QA tries to re-cite older EV-001 after newer EV-002 failed under same epoch -> MUST BE BLOCKED!
        qa1 = prepare_run(scene_name="accept", folder=self.repo_dir, task_text="qa1", task_id=tid, role="QA")
        ingest_run(
            qa1,
            raw_answer=json.dumps(
                {
                    "verdict": "accepted",
                    "summary": "re-citing old ev1",
                    "ac_results": [
                        {"ac_id": "AC-01", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": [ev1["id"]], "notes": ""}
                    ],
                    "requested_evidence": [],
                    "issues": [],
                    "residual_risks": [],
                }
            ),
            session_id="sess-qa-1",
        )
        self.assertFalse(check_complete_live(self.repo_dir, tid)["can_complete"])

        # Recording a NEW passed EV-003 AFTER EV-002 restores eligibility
        ev3 = add_evidence(self.repo_dir, tid, ac_ids=["AC-01"], kind="unit_test", summary="re-verified pass", command="pytest tests/test_order.py", result="passed")
        qa2 = prepare_run(scene_name="accept", folder=self.repo_dir, task_text="qa2", task_id=tid, role="QA")
        ingest_run(
            qa2,
            raw_answer=json.dumps(
                {
                    "verdict": "accepted",
                    "summary": "ok with ev3",
                    "ac_results": [
                        {"ac_id": "AC-01", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": [ev3["id"]], "notes": ""}
                    ],
                    "requested_evidence": [],
                    "issues": [],
                    "residual_risks": [],
                }
            ),
            session_id="sess-qa-2",
        )
        self.assertTrue(check_complete_live(self.repo_dir, tid)["can_complete"])

        # M01: unreadable artifact SHA fails closed at registration AND if legacy record lacks artifact_sha256
        art = os.path.join(self.repo_dir, "backend", "proof.log")
        _write(art, "PASS\n")
        with mock.patch.object(tasks_mod, "file_sha256", return_value=None):
            with self.assertRaises(TeamError):
                add_evidence(self.repo_dir, tid, ac_ids=["AC-01"], kind="unit_test", summary="bad sha", artifact_path=art)

        # Simulate legacy evidence with artifact_path set but empty artifact_sha256 -> gate must reject!
        with locked_task(self.repo_dir, tid) as (tdir, st, ledger):
            st["evidence"][ev3["id"]]["artifact_path"] = art
            st["evidence"][ev3["id"]]["artifact_sha256"] = ""
            save_task(tdir, st, ledger)
        self.assertFalse(check_complete_live(self.repo_dir, tid)["can_complete"])

    def test_h02_rejected_verify_unrelated_run_and_status_bypasses_all_blocked(self) -> None:
        tid = self._init_ready_full_task()
        ev1 = add_evidence(self.repo_dir, tid, ac_ids=["AC-01"], kind="unit_test", summary="pass", command="pytest tests/test_order.py", result="passed")
        # Historical QA acceptance run BEFORE P0 issue exists
        qa0 = prepare_run(scene_name="accept", folder=self.repo_dir, task_text="qa0", task_id=tid, role="QA")
        ingest_run(
            qa0,
            raw_answer=json.dumps(
                {
                    "verdict": "accepted",
                    "summary": "ok",
                    "ac_results": [
                        {"ac_id": "AC-01", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": [ev1["id"]], "notes": ""}
                    ],
                    "requested_evidence": [],
                    "issues": [],
                    "residual_risks": [],
                }
            ),
            session_id="sess-qa-hist",
        )

        # TR opens a P0 and a P3
        ingest_review_issues(
            self.repo_dir,
            tid,
            source_role="TR",
            source_session="sess-tr-1",
            raw_issues=[
                {
                    "title": "Critical race",
                    "category": "new_bug",
                    "severity": "P0",
                    "scope": "L1",
                    "file": "backend/order.py",
                    "line": 1,
                    "ac_ref": "AC-01",
                    "trigger": "parallel",
                    "actual": "bad",
                    "expected": "good",
                    "evidence": "proof",
                    "root_cause": "no lock",
                    "owner": "BE",
                    "blocks_delivery": True,
                },
                {
                    "title": "Minor naming nit",
                    "category": "suggestion",
                    "severity": "P3",
                    "scope": "L1",
                    "file": "backend/order.py",
                    "line": 2,
                    "ac_ref": "AC-01",
                    "trigger": "read",
                    "actual": "x",
                    "expected": "qty",
                    "evidence": "style",
                    "root_cause": "naming",
                    "owner": "BE",
                    "blocks_delivery": False,
                },
            ],
        )

        # H02-1a: PR attempts to close TR's open P0 -> rejected AND must NOT poison verify_history for manual close!
        prep = prepare_run(scene_name="verify", folder=self.repo_dir, task_id=tid, task_text="verify", role="PR")
        ver_res = ingest_run(prep, session_id="sess-pr-1", raw_answer=json.dumps({
            "verdict": "all_verified", "unchecked_items": [],
            "summary": "pr tries to close",
            "checked_issues": [{"issue_id": "BUG-001", "result": "verified_fixed", "evidence": "none", "remaining_risk": ""}],
            "new_issues": [],
        }))
        self.assertTrue(ver_res["schema_valid"])
        self.assertTrue(ver_res["ingestion"]["rejected_closures"])
        with self.assertRaises(TeamError):
            update_issue_status(self.repo_dir, tid, "BUG-001", status="verified_closed", verifier_role="PR", verifier_session="sess-pr-1")
        # H02-1b: Unrelated historical QA run cannot manually close BUG-001 either!
        with self.assertRaises(TeamError):
            update_issue_status(self.repo_dir, tid, "BUG-001", status="verified_closed", verifier_role="QA", verifier_session="sess-qa-hist")

        # H02-2a: Synthetic run- session cannot close issue in apply_verify_results
        update_issue_status(self.repo_dir, tid, "BUG-001", status="fixed_pending_verify", fix_summary="fixed")
        prep = prepare_run(scene_name="verify", folder=self.repo_dir, task_id=tid, task_text="verify", role="TR")
        syn_res = ingest_run(prep, session_id="  run-synthetic-123 ", raw_answer=json.dumps({
            "verdict": "all_verified", "unchecked_items": [],
            "summary": "fake",
            "checked_issues": [{"issue_id": "BUG-001", "result": "verified_fixed", "evidence": "ok", "remaining_risk": ""}],
            "new_issues": [],
        }))
        self.assertTrue(syn_res["schema_valid"])
        self.assertIn("rejected_reason", syn_res["ingestion"])

        # H02-2b: P0 cannot bypass gate via unapproved false_positive, out_of_scope, or duplicate_of P3
        with self.assertRaises(TeamError):
            update_issue_status(self.repo_dir, tid, "BUG-001", status="false_positive", note="nope")
        with self.assertRaises(TeamError):
            update_issue_status(self.repo_dir, tid, "BUG-001", status="out_of_scope", note="nope")
        with self.assertRaises(TeamError):
            update_issue_status(self.repo_dir, tid, "BUG-001", status="deferred", duplicate_of="BUG-002", note="dup to P3")

        # Explicit user-approved exemption WITH note IS allowed
        res = update_issue_status(self.repo_dir, tid, "BUG-001", status="false_positive", user_approved=True, note="用户确认误报")
        self.assertEqual(res["status"], "false_positive")

    def test_h03_multi_lens_session_overlap_and_m14_custom_review_roles(self) -> None:
        tid = self._init_ready_full_task()
        ev1 = add_evidence(self.repo_dir, tid, ac_ids=["AC-01"], kind="unit_test", summary="ok", command="pytest tests/test_order.py", result="passed")
        qa = prepare_run(scene_name="accept", folder=self.repo_dir, task_text="qa", task_id=tid, role="QA")
        ingest_run(
            qa,
            raw_answer=json.dumps(
                {
                    "verdict": "accepted",
                    "summary": "ok",
                    "ac_results": [
                        {"ac_id": "AC-01", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": [ev1["id"]], "notes": ""}
                    ],
                    "requested_evidence": [],
                    "issues": [],
                    "residual_risks": [],
                }
            ),
            session_id="sess-qa-fresh",
        )

        # Add a second lens for PR sharing TR's session -> PR={sess-pr-1, sess-tr-1}, TR={sess-tr-1} (partial overlap!)
        pr2 = prepare_run(scene_name="review", folder=self.repo_dir, task_text="pr2", task_id=tid, role="PR", lens="business")
        ingest_run(
            pr2,
            raw_answer=json.dumps({"verdict": "pass", "lens": "business", "summary": "ok", "checked_scope": ["L1"], "unchecked_items": [], "issues": []}),
            session_id="sess-tr-1",
        )
        gate = check_complete_live(self.repo_dir, tid)
        self.assertFalse(gate["can_complete"])
        self.assertTrue(any("复用了相同会话" in b for b in gate["blockers"]))

        # Test the custom-role gate independently of the unresolved identity incident.
        _, st, ledger = load_task(self.repo_dir, tid)
        rc = st["review_control"]
        self.assertEqual(rc["invalid_runs"][-1]["violation_type"], "identity")
        rc["invalid_runs"][-1]["resolved"] = True
        rc["required_review_roles"] = ["PR", "QA"]
        rc["full_reviews_done"] = {"PR:product": "sess-pr-1"}
        self.assertFalse(evaluate_completion(st, ledger)["can_complete"])
        rc["full_reviews_done"]["QA:business"] = "sess-pr-1 "
        self.assertFalse(evaluate_completion(st, ledger)["can_complete"])
        rc["full_reviews_done"]["QA:business"] = "sess-qa-rev"
        self.assertTrue(evaluate_completion(st, ledger)["can_complete"])

    def test_h06_and_m07_concurrent_integration_guards_and_partial_rollback(self) -> None:
        tid = self._init_ready_full_task()
        ws_root = os.path.join(self.data_dir, "worktrees")
        ws = create_isolated_workspace(self.repo_dir, ws_root, tid, "BE")
        _write(os.path.join(ws["work_dir"], "backend", "order.py"), "def process(x):\n    return x * 10\n")
        _write(os.path.join(ws["work_dir"], "backend", "added.py"), "NEW = 1\n")

        # 1) Simulate concurrent edit to backend/order.py AFTER backup finishes, before Phase 2 write
        orig_copy = ws_mod.copy_file_atomic
        backup_calls = 0

        def race_on_second_backup(src: str, dst: str, **kwargs) -> None:
            nonlocal backup_calls
            orig_copy(src, dst, **kwargs)
            backup_calls += 1
            if backup_calls == 1:
                # User concurrently edits target backend/order.py right after backup!
                _write(os.path.join(self.repo_dir, "backend", "order.py"), "USER_CONCURRENT_EDIT = 999\n")

        with mock.patch.object(ws_mod, "copy_file_atomic", side_effect=race_on_second_backup):
            with self.assertRaises(TeamError):
                integrate_isolated_workspace(ws, owned_globs=["backend/**"])
        # User's concurrent edit must NOT be overwritten!
        with open(os.path.join(self.repo_dir, "backend", "order.py"), encoding="utf-8") as f:
            self.assertIn("USER_CONCURRENT_EDIT", f.read())

        # Reset backend/order.py and test: writing file 2 fails while user edited untouched file 3 -> rollback only touches mutated files!
        _write(os.path.join(self.repo_dir, "backend", "order.py"), "def process(x):\n    return x\n")
        _write(os.path.join(self.repo_dir, "backend", "later.py"), "LATER_ORIG = 1\n")
        _git(self.repo_dir, "add", "backend/later.py")
        load_fixture_head(self.repo_dir, "later")
        ws2 = create_isolated_workspace(self.repo_dir, ws_root, tid, "FE")
        _write(os.path.join(ws2["work_dir"], "backend", "a_first.py"), "FIRST = 1\n")
        _write(os.path.join(ws2["work_dir"], "backend", "b_second.py"), "SECOND = 2\n")
        _write(os.path.join(ws2["work_dir"], "backend", "later.py"), "LATER_AI = 2\n")

        def fail_on_b_second(src: str, dst: str, **kwargs) -> None:
            if dst.endswith("b_second.py"):
                # User concurrently edits untouched later.py, then b_second.py fails!
                _write(os.path.join(self.repo_dir, "backend", "later.py"), "USER_LATER_CONCURRENT = 777\n")
                raise OSError("disk full on b_second")
            orig_copy(src, dst, **kwargs)

        with mock.patch.object(ws_mod, "copy_file_atomic", side_effect=fail_on_b_second):
            with self.assertRaises(OSError):
                integrate_isolated_workspace(ws2, owned_globs=["backend/**"])

        # a_first.py (created by us) was rolled back; user's concurrent edit to untouched later.py was PRESERVED!
        self.assertFalse(os.path.exists(os.path.join(self.repo_dir, "backend", "a_first.py")))
        with open(os.path.join(self.repo_dir, "backend", "later.py"), encoding="utf-8") as f:
            self.assertIn("USER_LATER_CONCURRENT", f.read())

        # M07: copy_file_atomic missing src does not leave temp files behind
        with self.assertRaises(FileNotFoundError):
            copy_file_atomic(os.path.join(self.tmp, "nope.txt"), os.path.join(self.tmp, "out.txt"))

    def test_h07_writable_exception_exit_records_ownership_violation_and_m11_adapters_check_rc(self) -> None:
        tid = self._init_ready_full_task()
        ev1 = add_evidence(self.repo_dir, tid, ac_ids=["AC-01"], kind="unit_test", summary="pass", command="pytest tests/test_order.py", result="passed")
        qa = prepare_run(scene_name="accept", folder=self.repo_dir, task_text="qa", task_id=tid, role="QA")
        ingest_run(
            qa,
            raw_answer=json.dumps(
                {
                    "verdict": "accepted",
                    "summary": "ok",
                    "ac_results": [
                        {"ac_id": "AC-01", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": [ev1["id"]], "notes": ""}
                    ],
                    "requested_evidence": [],
                    "issues": [],
                    "residual_risks": [],
                }
            ),
            session_id="sess-qa-ok",
        )
        set_task_state(self.repo_dir, tid, "completed")
        self.assertTrue(check_complete_live(self.repo_dir, tid)["can_complete"])

        # Mock CLI member that edits EXCLUDED file legacy/old.py and then exits with code 1 (raises TeamError)
        bad_script = os.path.join(self.tmp, "bad_be.py")
        _write(
            bad_script,
            "import os, sys\n"
            "p = os.path.join(os.getcwd(), 'legacy', 'old.py')\n"
            "open(p, 'w', encoding='utf-8').write('CORRUPTED_BY_BE = 1\\n')\n"
            "sys.exit(1)\n",
        )
        add_member("bad-be", kind="codex", cmd=[sys.executable, bad_script])

        with self.assertRaises(TeamError):
            execute_cli_run(
                scene_name="implement",
                folder=self.repo_dir,
                task_text="touch excluded and crash",
                task_id=tid,
                role="BE",
                to_member="bad-be",
            )

        # H07 + M12: ownership violation recorded in invalid_runs, completion gate BLOCKED, AND state demoted from completed!
        _, st, ledger = load_task(self.repo_dir, tid)
        self.assertNotEqual(st["state"], "completed")
        self.assertTrue(any(r.get("violation_type") == "ownership" for r in st["review_control"]["invalid_runs"]))
        self.assertFalse(evaluate_completion(st, ledger)["can_complete"])

        # M11: Claude & agy adapters reject non-zero exit code even when stdout contains valid JSON
        with mock.patch.object(adapters, "_run_subprocess", return_value=(1, json.dumps({"result": "partial", "session_id": "s1"}))):
            with self.assertRaises(TeamError):
                adapters.call_claude(
                    {"cmd": ["claude"]},
                    model="",
                    effort="",
                    folder=self.repo_dir,
                    prompt="hi",
                    write=False,
                    exec_allowed=False,
                    resume=None,
                    schema_path=None,
                    images=None,
                    log=io.StringIO(),
                    deadline=9999999999.0,
                )
        with mock.patch.object(adapters, "_run_subprocess", return_value=(1, json.dumps({"response": "partial", "conversation_id": "c1"}))):
            with self.assertRaises(TeamError):
                adapters.call_agy(
                    {"cmd": ["agy"]},
                    model="",
                    effort="",
                    folder=self.repo_dir,
                    prompt="hi",
                    write=False,
                    exec_allowed=False,
                    resume=None,
                    schema_path=None,
                    images=None,
                    log=io.StringIO(),
                    deadline=9999999999.0,
                    run_id="r-test",
                )

    def test_h08_explicit_project_dir_and_m08_no_orphan_worktree(self) -> None:
        tid = self._init_ready_full_task()
        rogue_dir = os.path.join(self.tmp, "rogue_dir")
        os.makedirs(rogue_dir, exist_ok=True)

        # H08: Explicit --project-dir cannot let TR review an unregistered directory to gain qualification!
        with self.assertRaises(TeamError):
            prepare_run(
                scene_name="review",
                folder=rogue_dir,
                project_dir=self.repo_dir,
                task_text="fake review",
                task_id=tid,
                role="TR",
            )
        # H08: integrate_isolated_workspace rejects invalid role
        with self.assertRaises(TeamError):
            integrate_isolated_workspace({"role": "../../evil", "repo_dir": self.repo_dir, "work_dir": self.repo_dir})

        # M08: Invalid --sync-file must reject BEFORE creating worktree, leaving zero orphan directory!
        ws_root = os.path.join(self.data_dir, "worktrees")
        with self.assertRaises(TeamError):
            create_isolated_workspace(self.repo_dir, ws_root, tid, "BE", sync_dirty_files=["../escape.txt"])
        proj_ws_dir = os.path.join(ws_root, os.listdir(ws_root)[0]) if os.path.isdir(ws_root) and os.listdir(ws_root) else ""
        if proj_ws_dir:
            self.assertEqual(os.listdir(proj_ws_dir), [], msg="Invalid sync_dirty_files must not leave orphan worktree")

    def test_h09_duplicate_ac_fabricated_ac_and_m13_preserve_requested_evidence(self) -> None:
        # Path 1: Duplicate AC entries in same acceptance payload cannot overwrite contradiction with pass
        tid = self._init_ready_full_task()
        ev1 = add_evidence(self.repo_dir, tid, ac_ids=["AC-01"], kind="unit_test", summary="ok", command="pytest tests/test_order.py", result="passed")
        qa_dup = prepare_run(scene_name="accept", folder=self.repo_dir, task_text="dup", task_id=tid, role="QA")
        ingest_run(
            qa_dup,
            raw_answer=json.dumps(
                {
                    "verdict": "accepted",
                    "summary": "dup rows",
                    "ac_results": [
                        {"ac_id": "AC-01", "implemented": "no", "runtime_verified": "failed", "status": "passed", "evidence_refs": [ev1["id"]], "notes": "bad"},
                        {"ac_id": "AC-01", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": [ev1["id"]], "notes": "override"},
                    ],
                    "requested_evidence": [],
                    "issues": [],
                    "residual_risks": [],
                }
            ),
            session_id="sess-qa-dup",
        )
        self.assertFalse(check_complete_live(self.repo_dir, tid)["can_complete"])

        # M13: Prior requested_evidence is preserved even on subsequent blocked verdict with empty requested_evidence!
        apply_acceptance_results(
            self.repo_dir,
            tid,
            qa_role="QA",
            qa_session="sess-qa-req1",
            acceptance_payload={
                "verdict": "needs_more_evidence",
                "summary": "need concurrency test",
                "ac_results": [],
                "requested_evidence": ["补充并发压测证据"],
                "issues": [],
            },
        )
        apply_acceptance_results(
            self.repo_dir,
            tid,
            qa_role="QA",
            qa_session="sess-qa-req2",
            acceptance_payload={
                "verdict": "blocked",
                "summary": "env down",
                "ac_results": [],
                "requested_evidence": [],
                "issues": [],
            },
        )
        _, st, _ = load_task(self.repo_dir, tid)
        self.assertIn("补充并发压测证据", st["review_control"]["requested_evidence"])

        # Path 2: Zero-AC full task cannot be bypassed by QA fabricating AC-99
        tid_zero = self._init_ready_full_task(ac_list=[])
        ev_z = add_evidence(self.repo_dir, tid_zero, ac_ids=["AC-99"], kind="unit_test", summary="ok", command="pytest tests/test_zero.py", result="passed")
        qa_z = prepare_run(scene_name="accept", folder=self.repo_dir, task_text="fab", task_id=tid_zero, role="QA")
        ingest_run(
            qa_z,
            raw_answer=json.dumps(
                {
                    "verdict": "accepted",
                    "summary": "fabricated ac",
                    "ac_results": [
                        {"ac_id": "AC-99", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": [ev_z["id"]], "notes": ""}
                    ],
                    "requested_evidence": [],
                    "issues": [],
                    "residual_risks": [],
                }
            ),
            session_id="sess-qa-zero",
        )
        gate_z = check_complete_live(self.repo_dir, tid_zero)
        self.assertFalse(gate_z["can_complete"])
        self.assertEqual(gate_z["summary"]["ac_total"], 0)

    def test_m02_mirror_failure_m03_verify_idempotency_m04_lens_m05_req_reset(self) -> None:
        tid = self._init_ready_full_task()
        # M02: issues.json mirror write failure must NOT raise after state.json commits
        orig_wja = tasks_mod.write_json_atomic

        def fail_mirror(path: str, data: object) -> None:
            if os.path.basename(path) == "issues.json":
                raise OSError("mirror disk error")
            orig_wja(path, data)

        with mock.patch.object(tasks_mod, "write_json_atomic", side_effect=fail_mirror):
            with locked_task(self.repo_dir, tid) as (tdir, st, ledger):
                st["title"] = "Committed Title"
                save_task(tdir, st, ledger)
        _, st_after, _ = load_task(self.repo_dir, tid)
        self.assertEqual(st_after["title"], "Committed Title")

        # M03: Replaying apply_verify_results with same source_run_id must NOT double-increment verify_rounds
        v_payload = {"verdict": "all_verified", "unchecked_items": [], "summary": "ok", "checked_issues": [], "new_issues": []}
        r1 = apply_verify_results(self.repo_dir, tid, verifier_role="TR", verifier_session="sess-tr-1", verify_payload=v_payload, source_run_id="run-v-same")
        r2 = apply_verify_results(self.repo_dir, tid, verifier_role="TR", verifier_session="sess-tr-1", verify_payload=v_payload, source_run_id="run-v-same")
        self.assertEqual(r1["verify_rounds"], 1)
        self.assertEqual(r2["verify_rounds"], 1)
        self.assertTrue(r2.get("duplicate_run_ignored"))

        # M04: TR:business clean run must NOT supersede TR:tech drift invalid_run
        p_tech = prepare_run(scene_name="review", folder=self.repo_dir, task_text="tech", task_id=tid, role="TR", lens="tech")
        update_contract(self.repo_dir, tid, content="# v2", summary="bump")
        ingest_run(
            p_tech,
            raw_answer=json.dumps({"verdict": "pass", "lens": "tech", "summary": "drifted", "checked_scope": ["L1"], "unchecked_items": [], "issues": []}),
            session_id="sess-tr-drift",
        )
        p_biz = prepare_run(scene_name="review", folder=self.repo_dir, task_text="biz", task_id=tid, role="TR", lens="business")
        ingest_run(
            p_biz,
            raw_answer=json.dumps({"verdict": "pass", "lens": "business", "summary": "biz ok", "checked_scope": ["L1"], "unchecked_items": [], "issues": []}),
            session_id="sess-tr-biz",
        )
        _, st_m04, _ = load_task(self.repo_dir, tid)
        tech_inv = [r for r in st_m04["review_control"]["invalid_runs"] if r.get("lens") == "tech"]
        self.assertTrue(tech_inv and not tech_inv[0].get("superseded_by"), msg="Different lens must NOT supersede invalid run")

        # M05: update_requirement resets verify verdict, verify_rounds, and review_snapshots_by_role
        with locked_task(self.repo_dir, tid) as (tdir, st, ledger):
            st["review_control"]["latest_verify_verdict"] = "blocked"
            st["review_control"]["verify_rounds"] = 2
            save_task(tdir, st, ledger)
        update_requirement(self.repo_dir, tid, "New requirement v2", summary="v2")
        _, st_m05, _ = load_task(self.repo_dir, tid)
        self.assertEqual(st_m05["review_control"]["latest_verify_verdict"], "")
        self.assertEqual(st_m05["review_control"]["verify_rounds"], 0)
        self.assertEqual(st_m05["review_control"]["review_snapshots_by_role"], {})

    def test_m06_legacy_conflicts_m09_unbaselined_dirty_m10_cli_redaction(self) -> None:
        # M10: CLI flag & URL credential redaction
        cmd_redacted = redact_secrets("curl https://admin:SuperSecret123@api.local --password=MyPass99 --token 'tok_abc_999'")
        self.assertNotIn("SuperSecret123", cmd_redacted)
        self.assertNotIn("MyPass99", cmd_redacted)
        self.assertNotIn("tok_abc_999", cmd_redacted)

        # M09: Pre-existing dirty file with missing baseline copy must NOT dump user's pre-existing edits via git diff HEAD
        _write(os.path.join(self.repo_dir, "backend", "order.py"), "USER_SECRET_PREEXISTING = 1\ndef process(x):\n    return x\n")
        tid = self._init_ready_full_task()
        _, st, _ = load_task(self.repo_dir, tid)
        # Simulate missing baseline copy (e.g. exceeded 2MB cap)
        shutil.rmtree(st["baseline"]["baseline_files_dir"], ignore_errors=True)
        _write(os.path.join(self.repo_dir, "backend", "order.py"), "USER_SECRET_PREEXISTING = 1\ndef process(x):\n    return x + 1\n")
        diff_info = collect_scoped_diff(self.repo_dir, baseline=st["baseline"], exclude_preexisting=True)
        self.assertNotIn("USER_SECRET_PREEXISTING", diff_info["diff"])
        self.assertIn("backend/order.py", diff_info["baseline_omitted"])

        # M06: Legacy list unresolved_conflicts must be preserved under _legacy when FE integrates cleanly via CLI
        ws_root = os.path.join(self.data_dir, "worktrees")
        ws_fe = create_isolated_workspace(self.repo_dir, ws_root, tid, "FE")
        _write(os.path.join(ws_fe["work_dir"], "frontend", "order.ts"), "export const v = 2;\n")
        with locked_task(self.repo_dir, tid) as (tdir, st, ledger):
            st["workspaces"]["FE"] = ws_fe
            st["review_control"]["unresolved_conflicts"] = ["backend/order.py(legacy BE conflict)"]
            save_task(tdir, st, ledger)
        proc = subprocess.run(
            [sys.executable, TEAM_PY, "workspace", "integrate", self.repo_dir, tid, "FE"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=os.environ.copy(),
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        _, st_after, ledger_after = load_task(self.repo_dir, tid)
        self.assertIn("_legacy", st_after["review_control"]["unresolved_conflicts"])
        gate = evaluate_completion(st_after, ledger_after)
        self.assertFalse(gate["can_complete"])
        self.assertTrue(any("legacy BE conflict" in b for b in gate["blockers"]))
        with locked_task(self.repo_dir, tid) as (tdir, st, ledger):
            st["review_control"]["unresolved_conflicts"]["BE"] = ["current"]
            save_task(tdir, st, ledger)
        cmd = [sys.executable, TEAM_PY, "workspace", "clear-legacy-conflicts", self.repo_dir, tid, "--note"]
        self.assertNotEqual(subprocess.run(cmd + ["  "], capture_output=True).returncode, 0)
        subprocess.run(cmd + ["checked"], capture_output=True, check=True)
        rc = load_task(self.repo_dir, tid)[1]["review_control"]
        self.assertEqual(rc["unresolved_conflicts"], {"BE": ["current"]})
        self.assertEqual(rc["resolved_legacy_conflicts"][-1]["note"], "checked")


if __name__ == "__main__":
    unittest.main()
