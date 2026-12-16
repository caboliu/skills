#!/usr/bin/env python3
"""TDD regression tests covering GPT review findings T01-T15 and hardening invariants."""

from __future__ import annotations

import concurrent.futures
import json
import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")
TEAM_PY = os.path.join(SCRIPTS, "team.py")
TEAM_CMD = os.path.join(SCRIPTS, "team.cmd")
sys.path.insert(0, SCRIPTS)

from git_fixture import fixture_directory, load_fixture_head
from agent_team.bridge import execute_cli_run, ingest_run, prepare_run
from agent_team.config import add_member, scan_and_setup
from agent_team.errors import TeamError
from agent_team.fs_utils import read_text_utf8
from agent_team.tasks import (
    add_evidence,
    apply_acceptance_results,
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
)
from agent_team.workspace import (
    capture_baseline,
    cleanup_isolated_workspace,
    collect_scoped_diff,
    create_isolated_workspace,
    integrate_isolated_workspace,
)


def _write(path: str, content: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)


def _init_git(folder: str) -> None:
    subprocess.run(["git", "-C", folder, "init", "-q"], check=True)
    subprocess.run(["git", "-C", folder, "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", folder, "config", "user.name", "Tester"], check=True)
    subprocess.run(["git", "-C", folder, "add", "-A"], check=True)
    load_fixture_head(folder)


class RegressionsV11TestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_root = self.enterContext(fixture_directory())
        self.cfg_path = os.path.join(self.tmp_root, "cfg", "config.json")
        self.data_root = os.path.join(self.tmp_root, "data")
        self.repo_dir = os.path.join(self.tmp_root, "repo")
        os.makedirs(self.repo_dir, exist_ok=True)

        self._orig_env = dict(os.environ)
        for k in list(os.environ):
            if k.startswith("GIT_") or k in ("AGENT_TEAM_ACTIVE", "AGENT_CAST_ACTIVE"):
                os.environ.pop(k, None)
        os.environ["AGENT_TEAM_CONFIG"] = self.cfg_path
        os.environ["AGENT_TEAM_DATA"] = self.data_root
        os.environ["AGENT_TEAM_RETRY_COOLDOWN"] = "60"

        _write(os.path.join(self.repo_dir, "backend", "order.py"), "def process(x):\n    return x\n")
        _write(os.path.join(self.repo_dir, "frontend", "order.ts"), "export const fmt = (x: number) => String(x);\n")
        _init_git(self.repo_dir)
        scan_and_setup()

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._orig_env)

    def _init_full_task(self, requirement: str = "UNIQUE_REQ_TOKEN_98765: 支持分批入库") -> str:
        tid = init_task(
            self.repo_dir,
            title="回归测试任务",
            requirement=requirement,
            mode="full",
            in_scope=["backend/order.py", "frontend/order.ts"],
            acceptance_criteria=[
                {"id": "AC-01", "scenario": "分批入库", "expected": "准确扣减", "watch_scope": ["backend/**"]},
            ],
        )["task_id"]
        update_contract(self.repo_dir, tid, "POST /api/order", "v1", author_role="PM")
        confirm_contract_adoption(self.repo_dir, tid, "FE", 1)
        confirm_contract_adoption(self.repo_dir, tid, "BE", 1)
        return tid

    def _pass_pr_and_tr(self, tid: str) -> None:
        for role, lens, sid in (("PR", "product", "sess-pr-1"), ("TR", "tech", "sess-tr-1")):
            prep = prepare_run(scene_name="review", folder=self.repo_dir, task_text="review", task_id=tid, role=role, lens=lens)
            payload = json.dumps({
                "verdict": "pass",
                "lens": lens,
                "summary": "ok",
                "checked_scope": ["backend/order.py"],
                "unchecked_items": [],
                "issues": [],
            })
            ingest_run(prep, raw_answer=payload, session_id=sid)

    def test_t01_review_blocked_must_block_completion(self) -> None:
        tid = self._init_full_task()
        # PR passes, TR explicitly returns blocked
        pr_prep = prepare_run(scene_name="review", folder=self.repo_dir, task_text="pr", task_id=tid, role="PR", lens="product")
        ingest_run(pr_prep, raw_answer=json.dumps({
            "verdict": "pass", "lens": "product", "summary": "ok",
            "checked_scope": ["frontend/order.ts"], "unchecked_items": [], "issues": []
        }), session_id="sess-pr-1")

        tr_prep = prepare_run(scene_name="review", folder=self.repo_dir, task_text="tr", task_id=tid, role="TR", lens="tech")
        ingest_run(tr_prep, raw_answer=json.dumps({
            "verdict": "blocked", "lens": "tech", "summary": "cannot verify",
            "checked_scope": [], "unchecked_items": ["backend/order.py"], "issues": []
        }), session_id="sess-tr-1")

        add_evidence(self.repo_dir, tid, ac_ids=["AC-01"], kind="e2e", summary="ok", command="pytest tests/e2e_order.py", result="passed")
        qa_prep = prepare_run(scene_name="accept", folder=self.repo_dir, task_text="qa", task_id=tid, role="QA")
        ingest_run(qa_prep, raw_answer=json.dumps({
            "verdict": "accepted", "summary": "ok",
            "ac_results": [{"ac_id": "AC-01", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": ["EV-001"], "notes": "ok"}],
            "requested_evidence": [], "issues": [], "residual_risks": []
        }), session_id="sess-qa-1")

        _, st, ledger = load_task(self.repo_dir, tid)
        gate = evaluate_completion(st, ledger)
        self.assertFalse(gate["can_complete"], msg="Review verdict=blocked must block completion")

    def test_t02_fake_evidence_ev404_must_block_completion(self) -> None:
        tid = self._init_full_task()
        self._pass_pr_and_tr(tid)
        # Do NOT register EV-404; QA cites fake EV-404
        qa_prep = prepare_run(scene_name="accept", folder=self.repo_dir, task_text="qa", task_id=tid, role="QA")
        ingest_run(qa_prep, raw_answer=json.dumps({
            "verdict": "accepted", "summary": "ok",
            "ac_results": [{"ac_id": "AC-01", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": ["EV-404"], "notes": "fake"}],
            "requested_evidence": [], "issues": [], "residual_risks": []
        }), session_id="sess-qa-1")

        _, st, ledger = load_task(self.repo_dir, tid)
        gate = evaluate_completion(st, ledger)
        self.assertFalse(gate["can_complete"], msg="Non-existent EV-404 must NEVER pass gate")

    def test_t03_qa_needs_more_evidence_must_block_completion(self) -> None:
        tid = self._init_full_task()
        self._pass_pr_and_tr(tid)
        add_evidence(self.repo_dir, tid, ac_ids=["AC-01"], kind="e2e", summary="ok", command="pytest tests/e2e_order.py", result="passed")
        qa_prep = prepare_run(scene_name="accept", folder=self.repo_dir, task_text="qa", task_id=tid, role="QA")
        ingest_run(qa_prep, raw_answer=json.dumps({
            "verdict": "needs_more_evidence", "summary": "need concurrency test",
            "ac_results": [{"ac_id": "AC-01", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": ["EV-001"], "notes": "partial"}],
            "requested_evidence": ["补充并发重复提交验证"], "issues": [], "residual_risks": []
        }), session_id="sess-qa-1")

        _, st, ledger = load_task(self.repo_dir, tid)
        gate = evaluate_completion(st, ledger)
        self.assertFalse(gate["can_complete"], msg="QA needs_more_evidence must block completion")

    def test_t04_post_acceptance_code_edit_invalidates_check_complete_without_resume(self) -> None:
        tid = self._init_full_task()
        self._pass_pr_and_tr(tid)
        add_evidence(self.repo_dir, tid, ac_ids=["AC-01"], kind="e2e", summary="ok", command="pytest tests/e2e_order.py", result="passed")
        qa_prep = prepare_run(scene_name="accept", folder=self.repo_dir, task_text="qa", task_id=tid, role="QA")
        ingest_run(qa_prep, raw_answer=json.dumps({
            "verdict": "accepted", "summary": "ok",
            "ac_results": [{"ac_id": "AC-01", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": ["EV-001"], "notes": "ok"}],
            "requested_evidence": [], "issues": [], "residual_risks": []
        }), session_id="sess-qa-1")

        # Edit watched backend file AFTER acceptance, WITHOUT running task resume
        _write(os.path.join(self.repo_dir, "backend", "order.py"), "def process(x):\n    return x + 999\n")

        proc = subprocess.run(
            [sys.executable, TEAM_PY, "task", "check-complete", self.repo_dir, tid],
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 3, msg=f"check-complete must fail after post-acceptance edit: {proc.stdout}")

    def test_t05_duplicate_ingest_must_be_idempotent(self) -> None:
        tid = self._init_full_task()
        prep = prepare_run(scene_name="review", folder=self.repo_dir, task_text="tr", task_id=tid, role="TR", lens="tech")
        payload = json.dumps({
            "verdict": "issues_found", "lens": "tech", "summary": "1 bug",
            "checked_scope": ["backend/order.py"], "unchecked_items": [],
            "issues": [{
                "title": "Bug A", "category": "new_defect", "severity": "P1", "scope_level": "L1",
                "file": "backend/order.py", "line": 1, "symbol": "process", "ac_id": "AC-01",
                "trigger": "t", "actual": "a", "expected": "e", "evidence": "ev",
                "evidence_type": "verified_code", "root_cause": "rc", "suggested_owner": "BE", "blocks_delivery": True
            }]
        })
        ingest_run(prep, raw_answer=payload, session_id="sess-tr-1")
        ingest_run(prep, raw_answer=payload, session_id="sess-tr-1")
        _, st, ledger = load_task(self.repo_dir, tid)
        self.assertEqual(len(ledger["issues"]), 1, msg="Duplicate ingest of same run_id must be idempotent")
        self.assertEqual(len(st["role_runs"]), 1)

    def test_t06_concurrent_issue_ingestion_must_not_lose_issues(self) -> None:
        tid = self._init_full_task()

        def worker(idx: int) -> list[str]:
            res = ingest_review_issues(
                self.repo_dir,
                tid,
                source_role="PR" if idx % 2 == 0 else "TR",
                source_session=f"sess-{idx}",
                raw_issues=[{
                    "title": f"Concurrent Bug {idx}", "category": "new_defect", "severity": "P1", "scope_level": "L1",
                    "file": f"backend/file_{idx}.py", "line": idx + 1, "symbol": f"fn_{idx}", "ac_id": "AC-01",
                    "trigger": "t", "actual": "a", "expected": "e", "evidence": "ev",
                    "evidence_type": "verified_code", "root_cause": f"rc_{idx}", "suggested_owner": "BE", "blocks_delivery": True
                }],
            )
            return [x["id"] for x in res["added_active"]]

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            ids_lists = list(pool.map(worker, range(6)))

        all_ids = [i for sub in ids_lists for i in sub]
        _, _, ledger = load_task(self.repo_dir, tid)
        self.assertEqual(len(ledger["issues"]), 6, msg="Concurrent review ingestion lost issues!")
        self.assertEqual(len(set(all_ids)), 6, msg=f"Duplicate BUG IDs assigned under concurrency: {all_ids}")

    def test_t07_developer_cannot_self_close_issue(self) -> None:
        tid = self._init_full_task()
        ingest_review_issues(
            self.repo_dir, tid, source_role="TR", source_session="sess-tr-1",
            raw_issues=[{
                "title": "P0 bug", "category": "new_defect", "severity": "P0", "scope_level": "L1",
                "file": "backend/order.py", "line": 1, "symbol": "process", "ac_id": "AC-01",
                "trigger": "t", "actual": "a", "expected": "e", "evidence": "ev",
                "evidence_type": "verified_code", "root_cause": "rc", "suggested_owner": "BE", "blocks_delivery": True
            }],
        )
        with self.assertRaises(TeamError):
            update_issue_status(self.repo_dir, tid, "BUG-001", status="verified_closed", verifier_role="BE")

    def test_t08_readonly_violation_must_invalidate_review(self) -> None:
        tid = self._init_full_task()
        pr_prep = prepare_run(scene_name="review", folder=self.repo_dir, task_text="pr", task_id=tid, role="PR", lens="product")
        ingest_run(pr_prep, raw_answer=json.dumps({
            "verdict": "pass", "lens": "product", "summary": "ok",
            "checked_scope": ["frontend/order.ts"], "unchecked_items": [], "issues": []
        }), session_id="sess-pr-1")

        # TR mutates a file during read-only review!
        tr_prep = prepare_run(scene_name="review", folder=self.repo_dir, task_text="tr", task_id=tid, role="TR", lens="tech")
        _write(os.path.join(self.repo_dir, "backend", "rogue_edit.py"), "mutated=True\n")
        res = ingest_run(tr_prep, raw_answer=json.dumps({
            "verdict": "pass", "lens": "tech", "summary": "ok",
            "checked_scope": ["backend/order.py"], "unchecked_items": [], "issues": []
        }), session_id="sess-tr-1")
        self.assertTrue(len(res["problems"]) > 0)

        add_evidence(self.repo_dir, tid, ac_ids=["AC-01"], kind="e2e", summary="ok", command="pytest tests/e2e_order.py", result="passed")
        qa_prep = prepare_run(scene_name="accept", folder=self.repo_dir, task_text="qa", task_id=tid, role="QA")
        ingest_run(qa_prep, raw_answer=json.dumps({
            "verdict": "accepted", "summary": "ok",
            "ac_results": [{"ac_id": "AC-01", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": ["EV-001"], "notes": "ok"}],
            "requested_evidence": [], "issues": [], "residual_risks": []
        }), session_id="sess-qa-1")

        _, st, ledger = load_task(self.repo_dir, tid)
        gate = evaluate_completion(st, ledger)
        self.assertFalse(gate["can_complete"], msg="Read-only violation must invalidate review and block completion")

    def test_t09_unadopted_contract_must_block_completion(self) -> None:
        tid = init_task(
            self.repo_dir,
            title="未确认契约测试",
            requirement="前后端协同",
            mode="full",
            acceptance_criteria=[{"id": "AC-01", "scenario": "s", "expected": "e"}],
        )["task_id"]
        update_contract(self.repo_dir, tid, "POST /api/x", "v1", author_role="PM")
        # FE and BE NEVER confirmed adoption!
        self._pass_pr_and_tr(tid)
        add_evidence(self.repo_dir, tid, ac_ids=["AC-01"], kind="e2e", summary="ok", command="pytest tests/e2e_order.py", result="passed")
        qa_prep = prepare_run(scene_name="accept", folder=self.repo_dir, task_text="qa", task_id=tid, role="QA")
        ingest_run(qa_prep, raw_answer=json.dumps({
            "verdict": "accepted", "summary": "ok",
            "ac_results": [{"ac_id": "AC-01", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": ["EV-001"], "notes": "ok"}],
            "requested_evidence": [], "issues": [], "residual_risks": []
        }), session_id="sess-qa-1")

        _, st, ledger = load_task(self.repo_dir, tid)
        gate = evaluate_completion(st, ledger)
        self.assertFalse(gate["can_complete"], msg="FE/BE unadopted contract must block completion")

    def test_t10_independent_acceptance_prompt_includes_original_requirement(self) -> None:
        tid = self._init_full_task(requirement="ORIG_REQ_XYZ_7788: 必须保留原始需求用于独立验收")
        qa_prep = prepare_run(scene_name="accept", folder=self.repo_dir, task_text="执行验收", task_id=tid, role="QA")
        prompt_text = read_text_utf8(qa_prep["prompt_path"])
        self.assertIn("ORIG_REQ_XYZ_7788", prompt_text, msg="QA prompt must automatically include original user requirement")

    def test_t11_isolated_worktree_links_back_to_original_task(self) -> None:
        tid = self._init_full_task()
        ws_root = os.path.join(self.data_root, "worktrees")
        ws = create_isolated_workspace(self.repo_dir, ws_root, tid, "BE")
        with locked_task(self.repo_dir, tid) as (tdir, st, _):
            st.setdefault("workspaces", {})["BE"] = ws
            save_task(tdir, st)
        try:
            prep = prepare_run(scene_name="implement", folder=ws["work_dir"], task_text="开发后端", task_id=tid, role="BE")
            self.assertEqual(prep["task_id"], tid)
            self.assertEqual(os.path.realpath(prep["folder"]), os.path.realpath(ws["work_dir"]))
        finally:
            cleanup_isolated_workspace(ws)

    def test_t12_same_file_preexisting_user_edits_excluded_from_task_diff(self) -> None:
        # User already edited backend/order.py before task started
        _write(os.path.join(self.repo_dir, "backend", "order.py"), "USER_PREEXISTING_LINE = 1\ndef process(x):\n    return x\n")
        tid = self._init_full_task()
        _, st, _ = load_task(self.repo_dir, tid)
        # AI adds a new change to the SAME file
        _write(
            os.path.join(self.repo_dir, "backend", "order.py"),
            "USER_PREEXISTING_LINE = 1\ndef process(x):\n    return x * 2  # AI_NEW_CHANGE\n",
        )
        diff_info = collect_scoped_diff(self.repo_dir, baseline=st["baseline"], exclude_preexisting=True)
        self.assertIn("AI_NEW_CHANGE", diff_info["diff"])
        self.assertNotIn("+USER_PREEXISTING_LINE", diff_info["diff"], msg="Pre-existing user edit leaked into task diff!")

    def test_t13_verify_resume_includes_latest_fix_diff_and_verify_rules(self) -> None:
        tid = self._init_full_task()
        tr_prep = prepare_run(scene_name="review", folder=self.repo_dir, task_text="tr", task_id=tid, role="TR", lens="tech")
        ingest_run(tr_prep, raw_answer=json.dumps({
            "verdict": "issues_found", "lens": "tech", "summary": "1 bug",
            "checked_scope": ["backend/order.py"], "unchecked_items": [],
            "issues": [{
                "title": "Bug", "category": "new_defect", "severity": "P1", "scope_level": "L1",
                "file": "backend/order.py", "line": 2, "symbol": "process", "ac_id": "AC-01",
                "trigger": "t", "actual": "a", "expected": "e", "evidence": "ev",
                "evidence_type": "verified_code", "root_cause": "rc", "suggested_owner": "BE", "blocks_delivery": True
            }]
        }), session_id="sess-tr-orig")

        # Apply fix after initial review
        _write(os.path.join(self.repo_dir, "backend", "order.py"), "def process(x):\n    return max(0, x)  # FIX_DELTA_MARKER\n")

        ver_prep = prepare_run(
            scene_name="verify", folder=self.repo_dir, task_text="复核 BUG-001", task_id=tid, role="TR", resume_session="auto"
        )
        self.assertEqual(ver_prep["resume_session"], "sess-tr-orig")
        ver_prompt = read_text_utf8(ver_prep["prompt_path"])
        self.assertIn("FIX_DELTA_MARKER", ver_prompt, msg="verify --resume must include latest fix diff!")
        self.assertIn("schemas/verify.json", ver_prompt, msg="verify --resume must retain verify rules!")

    @unittest.skipUnless(os.name == "nt", "Windows team.cmd exit code test")
    def test_t14_windows_team_cmd_preserves_nonzero_exit_code(self) -> None:
        tid = self._init_full_task()
        proc = subprocess.run(
            ["cmd", "/c", TEAM_CMD, "task", "check-complete", self.repo_dir, tid],
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 3, msg=f"team.cmd swallowed exit code 3 (got {proc.returncode})")

    def test_t15_standard_mode_signoff_ac_completion_path(self) -> None:
        tid = init_task(
            self.repo_dir,
            title="标准模式任务",
            requirement="标准模式开发与验收",
            mode="standard",
            acceptance_criteria=[{"id": "AC-01", "scenario": "s", "expected": "e", "watch_scope": ["backend/**"]}],
        )["task_id"]
        update_contract(self.repo_dir, tid, "POST /api/std", "v1", author_role="PM")
        confirm_contract_adoption(self.repo_dir, tid, "FE", 1)
        confirm_contract_adoption(self.repo_dir, tid, "BE", 1)
        # Independent technical review passes
        tr_prep = prepare_run(scene_name="review", folder=self.repo_dir, task_text="tr", task_id=tid, role="TR", lens="tech")
        ingest_run(tr_prep, raw_answer=json.dumps({
            "verdict": "pass", "lens": "tech", "summary": "ok",
            "checked_scope": ["backend/order.py"], "unchecked_items": [], "issues": []
        }), session_id="sess-tr-std")
        add_evidence(self.repo_dir, tid, ac_ids=["AC-01"], kind="e2e", summary="real test passed", command="pytest tests/e2e_std.py", result="passed")

        # Sign off AC-01 via CLI `task signoff-ac`
        proc = subprocess.run(
            [sys.executable, TEAM_PY, "task", "signoff-ac", self.repo_dir, tid, "--ac", "AC-01", "--reviewer", "TR", "--evidence", "EV-001"],
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        _, st, ledger = load_task(self.repo_dir, tid)
        gate = evaluate_completion(st, ledger)
        self.assertTrue(gate["can_complete"], msg=f"Standard mode signoff should pass gate: {gate['blockers']}")

    def test_t16_verify_blocked_blocks_completion(self) -> None:
        tid = self._init_full_task()
        self._pass_pr_and_tr(tid)
        ver_prep = prepare_run(scene_name="verify", folder=self.repo_dir, task_text="verify", task_id=tid, role="TR")
        ingest_run(ver_prep, raw_answer=json.dumps({
            "verdict": "blocked", "summary": "blocked verify",
            "checked_issues": [], "new_issues": [], "unchecked_items": ["AC-01"]
        }), session_id="sess-tr-1")
        add_evidence(self.repo_dir, tid, ac_ids=["AC-01"], kind="e2e", summary="ok", command="pytest tests/e2e_order.py", result="passed")
        qa_prep = prepare_run(scene_name="accept", folder=self.repo_dir, task_text="qa", task_id=tid, role="QA")
        ingest_run(qa_prep, raw_answer=json.dumps({
            "verdict": "accepted", "summary": "ok",
            "ac_results": [{"ac_id": "AC-01", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": ["EV-001"], "notes": "ok"}],
            "requested_evidence": [], "issues": [], "residual_risks": []
        }), session_id="sess-qa-1")
        _, st, ledger = load_task(self.repo_dir, tid)
        self.assertFalse(evaluate_completion(st, ledger)["can_complete"])

    def test_t17_full_mode_requires_both_pr_and_tr_and_real_session_id(self) -> None:
        tid = self._init_full_task()
        # Only TR reviewed (PR missing)
        tr_prep = prepare_run(scene_name="review", folder=self.repo_dir, task_text="tr", task_id=tid, role="TR", lens="tech")
        ingest_run(tr_prep, raw_answer=json.dumps({
            "verdict": "pass", "lens": "tech", "summary": "ok",
            "checked_scope": ["backend/order.py"], "unchecked_items": [], "issues": []
        }), session_id="sess-tr-1")
        add_evidence(self.repo_dir, tid, ac_ids=["AC-01"], kind="e2e", summary="ok", command="pytest tests/e2e_order.py", result="passed")
        qa_prep = prepare_run(scene_name="accept", folder=self.repo_dir, task_text="qa", task_id=tid, role="QA")
        ingest_run(qa_prep, raw_answer=json.dumps({
            "verdict": "accepted", "summary": "ok",
            "ac_results": [{"ac_id": "AC-01", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": ["EV-001"], "notes": "ok"}],
            "requested_evidence": [], "issues": [], "residual_risks": []
        }), session_id="sess-qa-1")
        _, st, ledger = load_task(self.repo_dir, tid)
        gate = evaluate_completion(st, ledger)
        self.assertFalse(gate["can_complete"])
        self.assertTrue(any("PR" in b for b in gate["blockers"]))

        # PR review without real session_id must STILL fail isolation check
        pr_prep = prepare_run(scene_name="review", folder=self.repo_dir, task_text="pr", task_id=tid, role="PR", lens="product")
        ingest_run(pr_prep, raw_answer=json.dumps({
            "verdict": "pass", "lens": "product", "summary": "ok",
            "checked_scope": ["frontend/order.ts"], "unchecked_items": [], "issues": []
        }), session_id="")
        _, st, ledger = load_task(self.repo_dir, tid)
        gate2 = evaluate_completion(st, ledger)
        self.assertFalse(gate2["can_complete"])
        self.assertTrue(any("会话 ID" in b for b in gate2["blockers"]))

    def test_t18_worktree_head_divergence_and_target_deletion_conflict(self) -> None:
        tid = self._init_full_task()
        _write(os.path.join(self.repo_dir, "synced.txt"), "v1")
        ws_root = os.path.join(self.data_root, "worktrees")
        ws = create_isolated_workspace(self.repo_dir, ws_root, tid, "BE", sync_dirty_files=["synced.txt"])
        try:
            _write(os.path.join(ws["work_dir"], "synced.txt"), "v2_from_worktree")
            # Delete synced.txt in main repo -> must be caught as deletion conflict!
            os.remove(os.path.join(self.repo_dir, "synced.txt"))
            res = integrate_isolated_workspace(ws)
            self.assertEqual(res["status"], "conflicts")
            self.assertTrue(any("删除" in c["reason"] for c in res["conflicts"]))
            self.assertFalse(os.path.exists(os.path.join(self.repo_dir, "synced.txt")))
        finally:
            cleanup_isolated_workspace(ws)

    def test_t19_requirement_update_invalidates_ac_and_rejects_external_artifact(self) -> None:
        from agent_team.tasks import update_requirement
        tid = self._init_full_task()
        self._pass_pr_and_tr(tid)
        # External artifact outside project/evidence must be rejected!
        ext_file = os.path.join(self.tmp_root, "outside_secret.txt")
        _write(ext_file, "secret")
        with self.assertRaises(TeamError):
            add_evidence(self.repo_dir, tid, ac_ids=["AC-01"], kind="e2e", summary="ok", artifact_path=ext_file)

        add_evidence(self.repo_dir, tid, ac_ids=["AC-01"], kind="e2e", summary="ok", command="pytest tests/e2e_order.py", result="passed")
        qa_prep = prepare_run(scene_name="accept", folder=self.repo_dir, task_text="qa", task_id=tid, role="QA")
        ingest_run(qa_prep, raw_answer=json.dumps({
            "verdict": "accepted", "summary": "ok",
            "ac_results": [{"ac_id": "AC-01", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": ["EV-001"], "notes": "ok"}],
            "requested_evidence": [], "issues": [], "residual_risks": []
        }), session_id="sess-qa-1")

        # Update requirement -> AC-01 must become stale and block completion!
        upd = update_requirement(self.repo_dir, tid, "新增约束：必须支持撤销入库", summary="req v2")
        self.assertEqual(upd["requirement_version"], 2)
        self.assertIn("AC-01", upd["invalidated_acs"])
        _, st, ledger = load_task(self.repo_dir, tid)
        self.assertFalse(evaluate_completion(st, ledger)["can_complete"])

    def test_t20_historical_dev_session_cannot_impersonate_reviewer(self) -> None:
        tid = self._init_full_task()
        # BE develops with session "old-dev-sess", then later BE switches to "new-dev-sess"
        be1 = prepare_run(scene_name="implement", folder=self.repo_dir, task_text="dev1", task_id=tid, role="BE")
        ingest_run(be1, raw_answer="done1", session_id="old-dev-sess")
        be2 = prepare_run(scene_name="implement", folder=self.repo_dir, task_text="dev2", task_id=tid, role="BE")
        ingest_run(be2, raw_answer="done2", session_id="new-dev-sess")

        # Try reusing "old-dev-sess" as TR reviewer -> must be caught via full role_runs history!
        pr_prep = prepare_run(scene_name="review", folder=self.repo_dir, task_text="pr", task_id=tid, role="PR", lens="product")
        ingest_run(pr_prep, raw_answer=json.dumps({
            "verdict": "pass", "lens": "product", "summary": "ok",
            "checked_scope": ["frontend/order.ts"], "unchecked_items": [], "issues": []
        }), session_id="sess-pr-1")
        tr_prep = prepare_run(scene_name="review", folder=self.repo_dir, task_text="tr", task_id=tid, role="TR", lens="tech")
        ingest_run(tr_prep, raw_answer=json.dumps({
            "verdict": "pass", "lens": "tech", "summary": "ok",
            "checked_scope": ["backend/order.py"], "unchecked_items": [], "issues": []
        }), session_id="old-dev-sess")

        add_evidence(self.repo_dir, tid, ac_ids=["AC-01"], kind="e2e", summary="ok", command="pytest tests/e2e_order.py", result="passed")
        qa_prep = prepare_run(scene_name="accept", folder=self.repo_dir, task_text="qa", task_id=tid, role="QA")
        ingest_run(qa_prep, raw_answer=json.dumps({
            "verdict": "accepted", "summary": "ok",
            "ac_results": [{"ac_id": "AC-01", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": ["EV-001"], "notes": "ok"}],
            "requested_evidence": [], "issues": [], "residual_risks": []
        }), session_id="sess-qa-1")

        _, st, ledger = load_task(self.repo_dir, tid)
        gate = evaluate_completion(st, ledger)
        self.assertFalse(gate["can_complete"])
        self.assertTrue(any("历史开发会话" in b for b in gate["blockers"]))

    def test_t21_write_resume_auto_starts_fresh_session_when_exec_folder_changes(self) -> None:
        tid = self._init_full_task()
        ws_root = os.path.join(self.data_root, "worktrees")
        ws = create_isolated_workspace(self.repo_dir, ws_root, tid, "BE")
        with locked_task(self.repo_dir, tid) as (tdir, st, _):
            st.setdefault("workspaces", {})["BE"] = ws
            save_task(tdir, st)
        try:
            p1 = prepare_run(scene_name="implement", folder=ws["work_dir"], task_text="dev in worktree", task_id=tid, role="BE")
            ingest_run(p1, raw_answer="done in worktree", session_id="sess-be-wt")
        finally:
            cleanup_isolated_workspace(ws)

        # Resuming BE in main repo (different exec_folder) must NOT bind to deleted worktree's sandbox session!
        p2 = prepare_run(
            scene_name="implement",
            folder=self.repo_dir,
            task_text="fix in main repo",
            task_id=tid,
            role="BE",
            resume_session="auto",
        )
        self.assertEqual(p2["resume_session"], "", msg="Write resume across different exec_folder must start fresh session")


if __name__ == "__main__":
    unittest.main()
