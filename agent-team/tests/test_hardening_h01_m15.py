#!/usr/bin/env python3
"""Targeted regression tests for every High (H01-H09) and Medium (M01-M15) finding from GPT's re-review."""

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
from agent_team.bridge import ingest_run, prepare_run
from agent_team.config import scan_and_setup
from agent_team.errors import TeamError
from agent_team.fs_utils import is_within_dir, read_text_utf8
from agent_team.tasks import (
    add_evidence,
    check_complete_live,
    confirm_contract_adoption,
    evaluate_completion,
    ingest_review_issues,
    init_task,
    list_tasks,
    load_task,
    resolve_invalid_run,
    set_task_state,
    signoff_ac,
    update_contract,
    update_issue_status,
)
from agent_team.workspace import (
    WORKTREE_META_FILE,
    cleanup_isolated_workspace,
    create_isolated_workspace,
    integrate_isolated_workspace,
    snapshot,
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


class HardeningH01M15TestCase(unittest.TestCase):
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

        _write(os.path.join(self.repo_dir, "backend", "order.py"), "def calc(x):\n    return x\n")
        _write(os.path.join(self.repo_dir, "frontend", "order.ts"), "export const fmt = (x: number) => x;\n")
        _write(os.path.join(self.repo_dir, "legacy", "old.py"), "OLD = 1\n")
        _init_git(self.repo_dir)
        scan_and_setup()

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._orig_env)

    def _init_full(self) -> str:
        tid = init_task(
            self.repo_dir,
            title="加固测试",
            requirement="REQ_HARDEN: 严格门禁测试",
            mode="full",
            acceptance_criteria=[
                {"id": "AC-01", "scenario": "后端计算", "expected": "正确", "watch_scope": ["backend/**"]},
                {"id": "AC-02", "scenario": "前端展示", "expected": "正确", "watch_scope": ["frontend/**"]},
            ],
            role_ownership={
                "BE": {"owned": ["backend/**"], "shared": ["shared/**"], "excluded": ["legacy/**"]},
                "FE": {"owned": ["frontend/**"], "shared": ["shared/**"], "excluded": ["legacy/**"]},
            },
        )["task_id"]
        update_contract(self.repo_dir, tid, "POST /api/calc", "v1", author_role="PM")
        confirm_contract_adoption(self.repo_dir, tid, "FE", 1)
        confirm_contract_adoption(self.repo_dir, tid, "BE", 1)
        return tid

    def _pass_pr_tr(self, tid: str) -> None:
        for role, lens, sid in (("PR", "product", "sess-pr-unique"), ("TR", "tech", "sess-tr-unique")):
            p = prepare_run(scene_name="review", folder=self.repo_dir, task_text="rev", task_id=tid, role=role, lens=lens)
            ingest_run(p, raw_answer=json.dumps({
                "verdict": "pass", "lens": lens, "summary": "ok",
                "checked_scope": ["backend/order.py"], "unchecked_items": [], "issues": []
            }), session_id=sid)

    def test_h01_stale_evidence_cannot_repass_ac_via_accept_or_signoff(self) -> None:
        tid = self._init_full()
        self._pass_pr_tr(tid)
        add_evidence(self.repo_dir, tid, ac_ids=["AC-01"], kind="e2e", summary="be ok", command="pytest tests/e2e_be.py", result="passed")
        add_evidence(self.repo_dir, tid, ac_ids=["AC-02"], kind="e2e", summary="fe ok", command="pytest tests/e2e_fe.py", result="passed")

        qa1 = prepare_run(scene_name="accept", folder=self.repo_dir, task_text="qa1", task_id=tid, role="QA")
        ingest_run(qa1, raw_answer=json.dumps({
            "verdict": "accepted", "summary": "ok",
            "ac_results": [
                {"ac_id": "AC-01", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": ["EV-001"], "notes": "ok"},
                {"ac_id": "AC-02", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": ["EV-002"], "notes": "ok"},
            ],
            "requested_evidence": [], "issues": [], "residual_risks": []
        }), session_id="sess-qa-1")
        self.assertTrue(check_complete_live(self.repo_dir, tid)["can_complete"])

        # Modify watched backend code AFTER EV-001
        _write(os.path.join(self.repo_dir, "backend", "order.py"), "def calc(x):\n    return x + 123\n")
        self.assertFalse(check_complete_live(self.repo_dir, tid)["can_complete"])

        # QA tries to re-pass AC-01 citing STALE EV-001 WITHOUT re-running tests!
        qa2 = prepare_run(scene_name="accept", folder=self.repo_dir, task_text="qa2", task_id=tid, role="QA")
        ingest_run(qa2, raw_answer=json.dumps({
            "verdict": "accepted", "summary": "re-accepted with stale ev",
            "ac_results": [
                {"ac_id": "AC-01", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": ["EV-001"], "notes": "stale"},
                {"ac_id": "AC-02", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": ["EV-002"], "notes": "still valid"},
            ],
            "requested_evidence": [], "issues": [], "residual_risks": []
        }), session_id="sess-qa-2")
        gate = check_complete_live(self.repo_dir, tid)
        self.assertFalse(gate["can_complete"], msg="Stale EV-001 must NOT re-pass AC-01!")
        self.assertTrue(any("AC-01" in b for b in gate["blockers"]))

        # Standard mode signoff-ac must ALSO reject stale evidence recorded before code edit
        tid_std = init_task(
            self.repo_dir, title="std", requirement="r", mode="standard",
            acceptance_criteria=[{"id": "AC-01", "scenario": "s", "expected": "e", "watch_scope": ["backend/**"]}],
        )["task_id"]
        add_evidence(self.repo_dir, tid_std, ac_ids=["AC-01"], kind="e2e", summary="old ev", command="pytest tests/e2e_std.py", result="passed")
        _write(os.path.join(self.repo_dir, "backend", "order.py"), "def calc(x):\n    return x + 456\n")
        with self.assertRaises(TeamError) as ctx:
            signoff_ac(self.repo_dir, tid_std, ac_id="AC-01", reviewer_role="TR", evidence_ids=["EV-001"])
        self.assertIn("已过期", str(ctx.exception))

    def test_h02_dev_cannot_auto_verify_own_p0_or_silently_defer_p0(self) -> None:
        tid = self._init_full()
        be_dev = prepare_run(scene_name="implement", folder=self.repo_dir, task_text="dev", task_id=tid, role="BE")
        ingest_run(be_dev, raw_answer="done", session_id="sess-be-dev")

        ingest_review_issues(
            self.repo_dir, tid, source_role="TR", source_session="sess-tr-1",
            raw_issues=[{
                "title": "P0 bug", "category": "new_defect", "severity": "P0", "scope_level": "L1",
                "file": "backend/order.py", "line": 1, "symbol": "calc", "ac_id": "AC-01",
                "trigger": "t", "actual": "a", "expected": "e", "evidence": "ev",
                "evidence_type": "verified_code", "root_cause": "rc", "suggested_owner": "BE", "blocks_delivery": True
            }],
        )

        # 1) BE tries auto-verify with BE role & dev session -> MUST NOT close BUG-001!
        bad_ver = prepare_run(scene_name="verify", folder=self.repo_dir, task_text="self verify", task_id=tid, role="BE")
        ingest_run(bad_ver, raw_answer=json.dumps({
            "verdict": "all_verified", "summary": "self fixed",
            "checked_issues": [{"issue_id": "BUG-001", "result": "verified_fixed", "evidence": "trust me", "remaining_risk": ""}],
            "new_issues": [], "unchecked_items": []
        }), session_id="sess-be-dev")
        _, st, ledger = load_task(self.repo_dir, tid)
        self.assertEqual(ledger["issues"][0]["status"], "open")

        # 2) Manual close with unrecorded forged session string -> MUST RAISE!
        with self.assertRaises(TeamError):
            update_issue_status(self.repo_dir, tid, "BUG-001", status="verified_closed", verifier_role="TR", verifier_session="forged-sess-999")

        # 3) Silently deferring open P0 without duplicate_of / user_approved -> MUST RAISE!
        with self.assertRaises(TeamError):
            update_issue_status(self.repo_dir, tid, "BUG-001", status="deferred", note="skip")

    def test_h03_pr_tr_same_session_pm_accept_and_empty_ac_results_blocked(self) -> None:
        tid = self._init_full()
        # PR and TR reuse SAME session -> must block!
        for role, lens in (("PR", "product"), ("TR", "tech")):
            p = prepare_run(scene_name="review", folder=self.repo_dir, task_text="rev", task_id=tid, role=role, lens=lens)
            ingest_run(p, raw_answer=json.dumps({
                "verdict": "pass", "lens": lens, "summary": "ok",
                "checked_scope": ["backend/order.py"], "unchecked_items": [], "issues": []
            }), session_id="shared-pr-tr-sess")
        add_evidence(self.repo_dir, tid, ac_ids=["AC-01"], kind="e2e", summary="ok", command="pytest tests/e2e_ac01.py", result="passed")
        add_evidence(self.repo_dir, tid, ac_ids=["AC-02"], kind="e2e", summary="ok", command="pytest tests/e2e_ac02.py", result="passed")

        # PM trying to run accept -> must be rejected!
        pm_acc = prepare_run(scene_name="accept", folder=self.repo_dir, task_text="pm accept", task_id=tid, role="PM")
        ingest_run(pm_acc, raw_answer=json.dumps({
            "verdict": "accepted", "summary": "pm says ok",
            "ac_results": [
                {"ac_id": "AC-01", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": ["EV-001"], "notes": "ok"},
                {"ac_id": "AC-02", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": ["EV-002"], "notes": "ok"},
            ],
            "requested_evidence": [], "issues": [], "residual_risks": []
        }), session_id="sess-pm-1")
        gate = check_complete_live(self.repo_dir, tid)
        self.assertFalse(gate["can_complete"])
        self.assertTrue(any("PR 与 TR" in b for b in gate["blockers"]))
        self.assertTrue(any("QA" in b for b in gate["blockers"]))

        # QA returning empty ac_results must NOT wipe prior requested_evidence!
        qa1 = prepare_run(scene_name="accept", folder=self.repo_dir, task_text="qa1", task_id=tid, role="QA")
        ingest_run(qa1, raw_answer=json.dumps({
            "verdict": "needs_more_evidence", "summary": "need more",
            "ac_results": [], "requested_evidence": ["补并发测试"], "issues": [], "residual_risks": []
        }), session_id="sess-qa-a")
        qa2 = prepare_run(scene_name="accept", folder=self.repo_dir, task_text="qa2", task_id=tid, role="QA")
        ingest_run(qa2, raw_answer=json.dumps({
            "verdict": "accepted", "summary": "empty ac",
            "ac_results": [], "requested_evidence": [], "issues": [], "residual_risks": []
        }), session_id="sess-qa-b")
        _, st, _ = load_task(self.repo_dir, tid)
        self.assertEqual(st["review_control"]["acceptance_verdict"], "needs_more_evidence")
        self.assertIn("补并发测试", st["review_control"]["requested_evidence"])

    def test_h04_pre_dispatch_edit_and_clean_head_change_demote_completed(self) -> None:
        tid = self._init_full()
        self._pass_pr_tr(tid)
        add_evidence(self.repo_dir, tid, ac_ids=["AC-01"], kind="e2e", summary="ok", command="pytest tests/e2e_ac01.py", result="passed")
        add_evidence(self.repo_dir, tid, ac_ids=["AC-02"], kind="e2e", summary="ok", command="pytest tests/e2e_ac02.py", result="passed")
        qa = prepare_run(scene_name="accept", folder=self.repo_dir, task_text="qa", task_id=tid, role="QA")
        ingest_run(qa, raw_answer=json.dumps({
            "verdict": "accepted", "summary": "ok",
            "ac_results": [
                {"ac_id": "AC-01", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": ["EV-001"], "notes": "ok"},
                {"ac_id": "AC-02", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": ["EV-002"], "notes": "ok"},
            ],
            "requested_evidence": [], "issues": [], "residual_risks": []
        }), session_id="sess-qa-1")
        set_task_state(self.repo_dir, tid, "completed")

        # User edits frontend BEFORE BE runs implement on backend
        _write(os.path.join(self.repo_dir, "frontend", "order.ts"), "export const fmt = (x: number) => x + 1;\n")
        be_p = prepare_run(scene_name="implement", folder=self.repo_dir, task_text="be tweak", task_id=tid, role="BE")
        _write(os.path.join(self.repo_dir, "backend", "order.py"), "def calc(x):\n    return x * 3\n")
        ingest_run(be_p, raw_answer="be done", session_id="sess-be-2")

        # BOTH AC-01 and AC-02 must be stale, AND task state must be demoted from completed (M14)!
        gate = check_complete_live(self.repo_dir, tid)
        self.assertFalse(gate["can_complete"])
        self.assertEqual(gate["summary"]["ac_stale"], 2)
        tasks_list = list_tasks(self.repo_dir)
        self.assertNotEqual(tasks_list[0]["state"], "completed")

        # Clean-to-clean HEAD change (empty commit) must also invalidate passed ACs!
        tid2 = self._init_full()
        self._pass_pr_tr(tid2)
        add_evidence(self.repo_dir, tid2, ac_ids=["AC-01"], kind="e2e", summary="ok", command="pytest tests/e2e_ac01.py", result="passed")
        add_evidence(self.repo_dir, tid2, ac_ids=["AC-02"], kind="e2e", summary="ok", command="pytest tests/e2e_ac02.py", result="passed")
        qa_b = prepare_run(scene_name="accept", folder=self.repo_dir, task_text="qa", task_id=tid2, role="QA")
        ingest_run(qa_b, raw_answer=json.dumps({
            "verdict": "accepted", "summary": "ok",
            "ac_results": [
                {"ac_id": "AC-01", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": ["EV-001"], "notes": "ok"},
                {"ac_id": "AC-02", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": ["EV-002"], "notes": "ok"},
            ],
            "requested_evidence": [], "issues": [], "residual_risks": []
        }), session_id="sess-qa-2")
        self.assertTrue(check_complete_live(self.repo_dir, tid2)["can_complete"])
        load_fixture_head(self.repo_dir, "head shift")
        gate2 = check_complete_live(self.repo_dir, tid2)
        self.assertFalse(gate2["can_complete"])
        self.assertEqual(gate2["summary"]["ac_stale"], 2)

    def test_h05_git_subdirectory_monorepo_snapshot_resolves_real_stats(self) -> None:
        sub_proj = os.path.join(self.repo_dir, "subpkg")
        _write(os.path.join(sub_proj, "a.py"), "A = 1\n")
        _write(os.path.join(sub_proj, "b.py"), "B = 2\n")
        snap = snapshot(sub_proj)
        self.assertIn("a.py", snap["entries"])
        self.assertIn("b.py", snap["entries"])
        self.assertIsNotNone(snap["entries"]["a.py"]["stat"], msg="Subdirectory snapshot failed to stat a.py!")
        self.assertIsNotNone(snap["entries"]["b.py"]["stat"], msg="Subdirectory snapshot failed to stat b.py!")

    def test_h07_ownership_violation_blocks_completion_and_m04_resolve_invalid(self) -> None:
        tid = self._init_full()
        be_p = prepare_run(scene_name="implement", folder=self.repo_dir, task_text="dev", task_id=tid, role="BE")
        _write(os.path.join(self.repo_dir, "legacy", "old.py"), "MUTATED = 99\n")
        res = ingest_run(be_p, raw_answer="done", session_id="sess-be-1")
        self.assertTrue(any("排除" in p for p in res["problems"]))
        self._pass_pr_tr(tid)
        add_evidence(self.repo_dir, tid, ac_ids=["AC-01"], kind="e2e", summary="ok", command="pytest tests/e2e_ac01.py", result="passed")
        add_evidence(self.repo_dir, tid, ac_ids=["AC-02"], kind="e2e", summary="ok", command="pytest tests/e2e_ac02.py", result="passed")
        qa = prepare_run(scene_name="accept", folder=self.repo_dir, task_text="qa", task_id=tid, role="QA")
        ingest_run(qa, raw_answer=json.dumps({
            "verdict": "accepted", "summary": "ok",
            "ac_results": [
                {"ac_id": "AC-01", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": ["EV-001"], "notes": "ok"},
                {"ac_id": "AC-02", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": ["EV-002"], "notes": "ok"},
            ],
            "requested_evidence": [], "issues": [], "residual_risks": []
        }), session_id="sess-qa-1")

        gate_blocked = check_complete_live(self.repo_dir, tid)
        self.assertFalse(gate_blocked["can_complete"])
        self.assertTrue(any("权限违规" in b for b in gate_blocked["blockers"]))

        # Resolve invalid run explicitly -> gate unblocks!
        resolve_invalid_run(self.repo_dir, tid, res["run_id"], note="已回退并核查 legacy/old.py")
        self.assertTrue(check_complete_live(self.repo_dir, tid)["can_complete"])

    def test_h08_worktree_path_traversal_and_forged_metadata_rejected(self) -> None:
        tid = self._init_full()
        ws_root = os.path.join(self.data_root, "worktrees")
        with self.assertRaises(TeamError):
            create_isolated_workspace(self.repo_dir, ws_root, tid, "../escape")
        with self.assertRaises(TeamError):
            create_isolated_workspace(self.repo_dir, ws_root, tid, "BE", sync_dirty_files=["../outside.txt"])

        # Forged .agent-team-worktree.json in an unregistered directory must be rejected!
        fake_dir = os.path.join(self.tmp_root, "fake_wt")
        os.makedirs(fake_dir, exist_ok=True)
        _write(os.path.join(fake_dir, WORKTREE_META_FILE), json.dumps({"project_dir": self.repo_dir, "task_id": tid, "role": "BE"}))
        with self.assertRaises(TeamError) as ctx:
            prepare_run(scene_name="implement", folder=fake_dir, task_text="spoof")
        self.assertIn("元数据校验失败", str(ctx.exception))

    def test_h09_contradictory_qa_and_zero_ac_full_mode_blocked(self) -> None:
        tid = self._init_full()
        self._pass_pr_tr(tid)
        add_evidence(self.repo_dir, tid, ac_ids=["AC-01"], kind="e2e", summary="ok", command="pytest tests/e2e_ac01.py", result="passed")
        add_evidence(self.repo_dir, tid, ac_ids=["AC-02"], kind="e2e", summary="ok", command="pytest tests/e2e_ac02.py", result="passed")
        qa = prepare_run(scene_name="accept", folder=self.repo_dir, task_text="qa", task_id=tid, role="QA")
        ingest_run(qa, raw_answer=json.dumps({
            "verdict": "accepted", "summary": "contradictory",
            "ac_results": [
                {"ac_id": "AC-01", "implemented": "no", "runtime_verified": "failed", "status": "passed", "evidence_refs": ["EV-001"], "notes": "bad"},
                {"ac_id": "AC-02", "implemented": "yes", "runtime_verified": "verified", "status": "passed", "evidence_refs": ["EV-002"], "notes": "ok"},
            ],
            "requested_evidence": [], "issues": [], "residual_risks": []
        }), session_id="sess-qa-1")
        gate = check_complete_live(self.repo_dir, tid)
        self.assertFalse(gate["can_complete"])
        self.assertTrue(any("AC-01" in b for b in gate["blockers"]))

        # Full mode with 0 ACs must block!
        tid_zero = init_task(self.repo_dir, title="零AC", requirement="r", mode="full")["task_id"]
        _, st0, l0 = load_task(self.repo_dir, tid_zero)
        gate0 = evaluate_completion(st0, l0)
        self.assertFalse(gate0["can_complete"])
        self.assertTrue(any("至少一条" in b for b in gate0["blockers"]))

    def test_m01_concurrent_init_task_assigns_distinct_ids(self) -> None:
        def create_one(i: int) -> str:
            return init_task(self.repo_dir, title=f"并发任务{i}", requirement=f"req {i}", mode="light")["task_id"]

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            tids = list(pool.map(create_one, range(4)))
        self.assertEqual(len(set(tids)), 4, msg=f"Concurrent init_task collided: {tids}")

    def test_m03_duplicate_ingest_does_not_overwrite_original_output_file(self) -> None:
        tid = self._init_full()
        p = prepare_run(scene_name="review", folder=self.repo_dir, task_text="rev", task_id=tid, role="TR", lens="tech")
        ans1 = json.dumps({"verdict": "pass", "lens": "tech", "summary": "FIRST_ORIG", "checked_scope": [], "unchecked_items": [], "issues": []})
        ans2 = json.dumps({"verdict": "blocked", "lens": "tech", "summary": "SECOND_OVERWRITE", "checked_scope": [], "unchecked_items": [], "issues": []})
        ingest_run(p, raw_answer=ans1, session_id="sess-tr-1")
        ingest_run(p, raw_answer=ans2, session_id="sess-tr-1")
        saved_out = read_text_utf8(p["expected_output_path"])
        self.assertIn("FIRST_ORIG", saved_out)
        self.assertNotIn("SECOND_OVERWRITE", saved_out)

    def test_m06_signoff_rejects_invalid_role_and_clears_prior_invalid_evidence(self) -> None:
        tid = init_task(
            self.repo_dir, title="std", requirement="r", mode="standard",
            acceptance_criteria=[{"id": "AC-01", "scenario": "s", "expected": "e", "watch_scope": ["backend/**"]}],
        )["task_id"]
        update_contract(self.repo_dir, tid, "v1", "init", author_role="PM")
        confirm_contract_adoption(self.repo_dir, tid, "FE", 1)
        confirm_contract_adoption(self.repo_dir, tid, "BE", 1)
        tr_p = prepare_run(scene_name="review", folder=self.repo_dir, task_text="tr", task_id=tid, role="TR", lens="tech")
        ingest_run(tr_p, raw_answer=json.dumps({
            "verdict": "pass", "lens": "tech", "summary": "ok", "checked_scope": [], "unchecked_items": [], "issues": []
        }), session_id="sess-tr-1")
        add_evidence(self.repo_dir, tid, ac_ids=["AC-01"], kind="e2e", summary="ok", command="pytest tests/e2e_ac01.py", result="passed")

        # Invalid role "ZZ" must be rejected
        with self.assertRaises(TeamError):
            signoff_ac(self.repo_dir, tid, ac_id="AC-01", reviewer_role="ZZ", evidence_ids=["EV-001"])

        # Valid signoff by TR clears cited_invalid_evidence and passes gate
        signoff_ac(self.repo_dir, tid, ac_id="AC-01", reviewer_role="TR", evidence_ids=["EV-001"])
        self.assertTrue(check_complete_live(self.repo_dir, tid)["can_complete"])

    def test_m09_m10_worktree_head_and_per_role_conflicts_and_shared_globs(self) -> None:
        tid = self._init_full()
        ws_root = os.path.join(self.data_root, "worktrees")
        ws_be = create_isolated_workspace(self.repo_dir, ws_root, tid, "BE")
        try:
            # Shared file edit must be allowed when shared_globs is passed!
            _write(os.path.join(ws_be["work_dir"], "shared", "types.ts"), "export type X = number;\n")
            res_dry = integrate_isolated_workspace(ws_be, owned_globs=["backend/**"], shared_globs=["shared/**"], dry_run=True)
            self.assertEqual(res_dry["status"], "dry_run_ok")

            # Unauthorized commit inside isolated worktree must trigger <WORKTREE_HEAD> conflict!
            subprocess.run(["git", "-C", ws_be["work_dir"], "add", "-A"], check=True)
            load_fixture_head(ws_be["work_dir"], "rogue")
            res_head = integrate_isolated_workspace(ws_be, owned_globs=["backend/**"], shared_globs=["shared/**"])
            self.assertEqual(res_head["status"], "conflicts")
            self.assertTrue(any(c["file"] == "<WORKTREE_HEAD>" for c in res_head["conflicts"]))
        finally:
            cleanup_isolated_workspace(ws_be)

    def test_m11_m13_m15_cross_drive_helper_adapter_problems_and_unverified_model(self) -> None:
        if os.name == "nt":
            # Different drive letters must return False instead of raising ValueError!
            self.assertFalse(is_within_dir(r"C:\Windows\System32", r"D:\Workstation"))

        tid = self._init_full()
        tr_p = prepare_run(scene_name="review", folder=self.repo_dir, task_text="tr", task_id=tid, role="TR", lens="tech")
        # Adapter problem must disqualify review!
        res = ingest_run(
            tr_p,
            raw_answer=json.dumps({"verdict": "pass", "lens": "tech", "summary": "ok", "checked_scope": [], "unchecked_items": [], "issues": []}),
            session_id="sess-tr-1",
            adapter_problems=["模型不一致"],
        )
        self.assertIn("(unverified)", res["model"])
        self.assertFalse(res["model_verified"])
        _, st, _ = load_task(self.repo_dir, tid)
        self.assertNotIn("TR:tech", st["review_control"]["full_reviews_done"])
        self.assertTrue(len(st["review_control"]["invalid_runs"]) >= 1)

    @unittest.skipUnless(os.name == "nt", "Windows cmd /v:on bang preservation test")
    def test_low1_windows_team_cmd_preserves_bang_under_v_on(self) -> None:
        tid = self._init_full()
        proc = subprocess.run(
            ["cmd", "/v:on", "/c", TEAM_CMD, "task", "set-state", self.repo_dir, tid, "developing", "--note", "ARG^!END"],
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        _, st, _ = load_task(self.repo_dir, tid)
        self.assertEqual(st["notes"][-1]["note"], "ARG!END")


if __name__ == "__main__":
    unittest.main()
