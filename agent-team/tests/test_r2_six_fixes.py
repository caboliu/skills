#!/usr/bin/env python3
"""Targeted regression tests for the 6 confirmed Round-2 independent review findings."""

from __future__ import annotations

import contextlib
import json
import os
import stat
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from git_fixture import fixture_directory, load_fixture_head

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")
TEAM_PY = os.path.join(SCRIPTS, "team.py")
sys.path.insert(0, SCRIPTS)

from agent_team import bridge, fs_utils, tasks, workspace
from agent_team.config import scan_and_setup
from agent_team.errors import TeamError


def _write(path: str | Path, text: str) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8", newline="\n")


def _rev_json(lens: str = "tech") -> str:
    return json.dumps(
        {
            "verdict": "pass",
            "lens": lens,
            "summary": "looks good",
            "checked_scope": ["L1"],
            "unchecked_items": [],
            "issues": [],
        }
    )


def _ver_json(verdict: str = "all_verified") -> str:
    return json.dumps(
        {
            "verdict": verdict,
            "summary": "incremental verify done",
            "checked_issues": [],
            "new_issues": [],
            "unchecked_items": [],
        }
    )


def _acc_json(ac_ev_pairs: list[tuple[str, list[str]]], verdict: str = "accepted") -> str:
    return json.dumps(
        {
            "verdict": verdict,
            "summary": "acceptance verified",
            "ac_results": [
                {
                    "ac_id": ac_id,
                    "implemented": "yes",
                    "runtime_verified": "verified",
                    "status": "passed",
                    "evidence_refs": refs,
                    "notes": "verified",
                }
                for ac_id, refs in ac_ev_pairs
            ],
            "requested_evidence": [],
            "issues": [],
            "residual_risks": [],
        }
    )


class Round2SixFixesTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(fixture_directory()))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.folder = str(self.repo)
        self.enterContext(
            mock.patch.dict(
                os.environ,
                {
                    "AGENT_TEAM_CONFIG": str(self.root / "cfg" / "config.json"),
                    "AGENT_TEAM_DATA": str(self.root / "data"),
                    "TEMP": str(self.root),
                    "TMP": str(self.root),
                },
            )
        )
        for key in list(os.environ):
            if key.startswith("GIT_") or key in ("AGENT_TEAM_ACTIVE", "AGENT_CAST_ACTIVE"):
                os.environ.pop(key)
        os.environ["GIT_CEILING_DIRECTORIES"] = str(self.root)

        subprocess.run(["git", "-C", self.folder, "init", "-q"], check=True)
        _write(self.repo / "backend" / "order.py", "def calc(qty):\n    return qty\n")
        _write(self.repo / "frontend" / "order.ts", "export const render = (n: number) => String(n);\n")
        _write(self.repo / "shared" / "types.ts", "export interface Order { qty: number }\n")
        subprocess.run(["git", "-C", self.folder, "add", "-A"], check=True)
        load_fixture_head(self.folder)
        scan_and_setup()

    def _cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, TEAM_PY, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=os.environ.copy(),
        )

    def _init_full_two_acs(self) -> str:
        tid = tasks.init_task(
            self.folder,
            title="Six Fixes Verification",
            requirement="Backend order calc and frontend display",
            mode="full",
            acceptance_criteria=[
                {"id": "AC-01", "scenario": "后端计算", "expected": "正确计算", "watch_scope": ["backend/**"]},
                {"id": "AC-02", "scenario": "前端展示", "expected": "正确展示", "watch_scope": ["frontend/**"]},
            ],
            role_ownership={
                "FE": {"owned": ["frontend/**"], "shared": ["shared/**"], "excluded": ["legacy/**"]},
                "BE": {"owned": ["backend/**"], "shared": ["shared/**"], "excluded": ["legacy/**"]},
            },
        )["task_id"]
        tasks.update_contract(self.folder, tid, "POST /api/order", "v1", author_role="PM")
        tasks.confirm_contract_adoption(self.folder, tid, "FE", 1)
        tasks.confirm_contract_adoption(self.folder, tid, "BE", 1)
        return tid

    def _complete_reviews_and_qa(self, tid: str) -> tuple[str, str]:
        pr_p = bridge.prepare_run(scene_name="review", folder=self.folder, task_text="pr", task_id=tid, role="PR", lens="product")
        bridge.ingest_run(pr_p, raw_answer=_rev_json("product"), session_id="sess-pr-1")
        tr_p = bridge.prepare_run(scene_name="review", folder=self.folder, task_text="tr", task_id=tid, role="TR", lens="tech")
        bridge.ingest_run(tr_p, raw_answer=_rev_json("tech"), session_id="sess-tr-1")
        ev1 = tasks.add_evidence(self.folder, tid, ac_ids=["AC-01"], kind="unit_test", summary="be test pass", command="pytest tests/be.py")["id"]
        ev2 = tasks.add_evidence(self.folder, tid, ac_ids=["AC-02"], kind="e2e", summary="fe test pass", command="npm test -- fe")["id"]
        qa_p = bridge.prepare_run(scene_name="accept", folder=self.folder, task_text="qa", task_id=tid, role="QA")
        bridge.ingest_run(qa_p, raw_answer=_acc_json([("AC-01", [ev1]), ("AC-02", [ev2])]), session_id="sess-qa-1")
        return ev1, ev2

    def test_01_p0_unintegrated_workspace_blocks_completion_cleanup_and_handles_second_integration(self) -> None:
        tid = self._init_full_two_acs()
        self._complete_reviews_and_qa(tid)
        self.assertTrue(tasks.check_complete_live(self.folder, tid)["can_complete"])

        # Create BE isolated workspace via CLI and reject duplicate create for same role
        p_create = self._cli("workspace", "create", self.folder, tid, "BE")
        self.assertEqual(p_create.returncode, 0, p_create.stderr)
        ws = json.loads(p_create.stdout)
        p_dup = self._cli("workspace", "create", self.folder, tid, "BE")
        self.assertNotEqual(p_dup.returncode, 0)

        # Edit inside isolated workspace WITHOUT integrating -> MUST block completion AND refuse naive cleanup!
        _write(Path(ws["work_dir"]) / "backend" / "order.py", "def calc(qty):\n    return qty * 2\n")
        gate_unint = tasks.check_complete_live(self.folder, tid)
        self.assertFalse(gate_unint["can_complete"])
        self.assertTrue(any("未整合修改" in b for b in gate_unint["blockers"]))

        # Refuses cleanup while unintegrated edits exist
        p_cl_fail = self._cli("workspace", "cleanup", self.folder, tid, "BE")
        self.assertNotEqual(p_cl_fail.returncode, 0)
        self.assertTrue(Path(ws["work_dir"]).is_dir())

        # First integration succeeds and updates last_integrated_snapshot
        p_int1 = self._cli("workspace", "integrate", self.folder, tid, "BE")
        self.assertEqual(p_int1.returncode, 0, p_int1.stderr)
        self.assertIn("qty * 2", (self.repo / "backend" / "order.py").read_text(encoding="utf-8"))

        # Second edit in same worktree (even reverting back to initial content!) -> detected as unintegrated & cleanly integrates on 2nd pass!
        _write(Path(ws["work_dir"]) / "backend" / "order.py", "def calc(qty):\n    return qty\n")
        gate_unint2 = tasks.check_complete_live(self.folder, tid)
        self.assertFalse(gate_unint2["can_complete"])
        self.assertTrue(any("未整合修改" in b for b in gate_unint2["blockers"]))

        p_int2 = self._cli("workspace", "integrate", self.folder, tid, "BE")
        self.assertEqual(p_int2.returncode, 0, p_int2.stderr)
        self.assertEqual((self.repo / "backend" / "order.py").read_text(encoding="utf-8"), "def calc(qty):\n    return qty\n")

        # Cleanup succeeds cleanly after everything is integrated
        p_cl_ok = self._cli("workspace", "cleanup", self.folder, tid, "BE")
        self.assertEqual(p_cl_ok.returncode, 0, p_cl_ok.stderr)
        self.assertFalse(Path(ws["work_dir"]).exists())

        # Explicit --discard-unintegrated requires --note and records audit trail
        p_c2 = self._cli("workspace", "create", self.folder, tid, "BE")
        self.assertEqual(p_c2.returncode, 0)
        ws2 = json.loads(p_c2.stdout)
        _write(Path(ws2["work_dir"]) / "backend" / "order.py", "def calc(qty):\n    return -1\n")
        self.assertNotEqual(self._cli("workspace", "cleanup", self.folder, tid, "BE", "--discard-unintegrated").returncode, 0)
        p_disc = self._cli("workspace", "cleanup", self.folder, tid, "BE", "--discard-unintegrated", "--note", "abandoned spike")
        self.assertEqual(p_disc.returncode, 0, p_disc.stderr)
        _, st, _ = tasks.load_task(self.folder, tid)
        self.assertEqual(len(st.get("discarded_workspaces") or []), 1)

    def test_02_p1_standard_zero_ac_blocked_while_light_unaffected(self) -> None:
        # Standard mode with 0 AC MUST be blocked even after contract + review
        tid_std = tasks.init_task(self.folder, title="Std Zero AC", requirement="dev feature", mode="standard")["task_id"]
        tasks.update_contract(self.folder, tid_std, "GET /api/x", "v1", author_role="PM")
        tasks.confirm_contract_adoption(self.folder, tid_std, "FE", 1)
        tasks.confirm_contract_adoption(self.folder, tid_std, "BE", 1)
        tr_p = bridge.prepare_run(scene_name="review", folder=self.folder, task_text="tr", task_id=tid_std, role="TR", lens="tech")
        bridge.ingest_run(tr_p, raw_answer=_rev_json("tech"), session_id="sess-tr-std")
        gate_std = tasks.check_complete_live(self.folder, tid_std)
        self.assertFalse(gate_std["can_complete"])
        self.assertTrue(any("standard" in b and "AC" in b for b in gate_std["blockers"]))

        # Light mode (consultation / small check) with 0 AC stays unaffected
        tid_light = tasks.init_task(self.folder, title="Light Consult", requirement="quick question", mode="light")["task_id"]
        self.assertTrue(tasks.check_complete_live(self.folder, tid_light)["can_complete"])

    def test_03_p1_blank_and_unbacked_evidence_rejected_at_add_and_gate(self) -> None:
        tid = self._init_full_two_acs()
        self._complete_reviews_and_qa(tid)

        # Reject whitespace summary, empty command+artifact for e2e & api
        for bad_kwargs in (
            dict(kind="e2e", summary="   ", command="", artifact_path=""),
            dict(kind="e2e", summary="claimed pass", command="  ", artifact_path=""),
            dict(kind="api", summary="POST /api/order 200", command="", artifact_path=""),
            dict(kind="manual", summary="   ", command="", artifact_path=""),
        ):
            with self.assertRaises(TeamError):
                tasks.add_evidence(self.folder, tid, ac_ids=["AC-01"], **bad_kwargs)

        # Manual evidence with substantive summary IS allowed
        ev_man = tasks.add_evidence(self.folder, tid, ac_ids=["AC-01"], kind="manual", summary="人工核对页面状态流转与数据库记录一致")
        self.assertEqual(ev_man["kind"], "manual")

        # Gate-side defense: bypassed/corrupted blank evidence stored directly in state.json MUST also fail gate!
        with tasks.locked_task(self.folder, tid) as (tdir, st, ledger):
            st["evidence"]["EV-999"] = {
                "id": "EV-999",
                "seq": 999,
                "kind": "e2e",
                "result": "passed",
                "summary": "   ",
                "command": "",
                "artifact_path": "",
                "ac_ids": ["AC-01"],
                "requirement_version": st["requirement_version"],
                "contract_version": st["contract"]["version"],
                "code_change_seq": st.get("code_change_seq", 0),
            }
            st["acceptance"]["AC-01"]["active_evidence_ids"] = ["EV-999"]
            tasks.save_task(tdir, st, ledger)
        gate = tasks.check_complete_live(self.folder, tid)
        self.assertFalse(gate["can_complete"])
        self.assertTrue(any("内容不合法" in b for b in gate["blockers"]))

    def test_04_p1_shared_workspace_serial_write_lease_and_isolated_readonly_parallel(self) -> None:
        tid = self._init_full_two_acs()
        self._complete_reviews_and_qa(tid)
        # Task IS complete BEFORE acquiring write lease (proves write lease itself blocks completion!)
        self.assertTrue(tasks.check_complete_live(self.folder, tid)["can_complete"])

        # 1) FE acquires shared-workspace write lease -> BE attempting concurrent write OR reader on SAME mutating folder is rejected (closes M6)!
        fe_prep = bridge.prepare_run(scene_name="implement", folder=self.folder, task_text="fe work", task_id=tid, role="FE")
        with self.assertRaises(TeamError):
            bridge.prepare_run(scene_name="implement", folder=self.folder, task_text="be work", task_id=tid, role="BE")
        with self.assertRaises(TeamError):
            bridge.prepare_run(scene_name="ask", folder=self.folder, task_text="consult while writing", task_id=tid, role="TR")

        # 2) Cross-task AND standalone (no task_id) concurrent write on SAME main folder are BOTH blocked (closes H4 & H4-R1)!
        tid2 = tasks.init_task(self.folder, title="Second Task", requirement="other", mode="light")["task_id"]
        with self.assertRaises(TeamError):
            bridge.prepare_run(scene_name="implement", folder=self.folder, task_text="cross-task be", task_id=tid2, role="BE")
        with self.assertRaises(TeamError):
            bridge.prepare_run(scene_name="implement", folder=self.folder, task_text="standalone write", role="BE", allow_dirty=True)

        # 3) Active write lease blocks completion on an otherwise complete task!
        gate_lease = tasks.check_complete_live(self.folder, tid)
        self.assertFalse(gate_lease["can_complete"])
        self.assertTrue(any("活跃写入运行" in b for b in gate_lease["blockers"]))

        # 4) FE modifies ONLY frontend/order.ts and ingests -> lease released, BE now runs cleanly with ZERO false attribution!
        _write(self.repo / "frontend" / "order.ts", "export const render = (n: number) => `#${n}`;\n")
        fe_res = bridge.ingest_run(fe_prep, raw_answer="fe done", session_id="sess-fe-1")
        self.assertEqual(fe_res["problems"], [])

        # Reverse direction of H4-R1: standalone write run ALSO acquires project-wide lease and blocks task-bound writes until ingested!
        sa_prep = bridge.prepare_run(scene_name="implement", folder=self.folder, task_text="standalone edit", role="BE", allow_dirty=True)
        with self.assertRaises(TeamError):
            bridge.prepare_run(scene_name="implement", folder=self.folder, task_text="task blocked by standalone", task_id=tid, role="BE")
        sa_res = bridge.ingest_run(sa_prep, raw_answer="standalone done", session_id="sess-sa-1")
        self.assertEqual(sa_res["problems"], [])

        # M-R3 (BOTH directions of RWLock): multiple read-only tasks CAN run in parallel, AND active readers BLOCK concurrent write on same dir!
        ro1 = bridge.prepare_run(scene_name="ask", folder=self.folder, task_text="ro1", task_id=tid, role="PR")
        ro2 = bridge.prepare_run(scene_name="ask", folder=self.folder, task_text="ro2", task_id=tid, role="TR")
        self.assertEqual(ro1["scene"], "ask")
        self.assertEqual(ro2["scene"], "ask")
        with self.assertRaises(TeamError):
            bridge.prepare_run(scene_name="implement", folder=self.folder, task_text="write while reading", task_id=tid, role="BE")
        self.assertEqual(bridge.ingest_run(ro1, raw_answer="ro1 ok", session_id="sess-ro-1")["problems"], [])
        self.assertEqual(bridge.ingest_run(ro2, raw_answer="ro2 ok", session_id="sess-ro-2")["problems"], [])

        be_prep = bridge.prepare_run(scene_name="implement", folder=self.folder, task_text="be work", task_id=tid, role="BE")
        _write(self.repo / "backend" / "order.py", "def calc(qty):\n    return qty + 1\n")
        be_res = bridge.ingest_run(be_prep, raw_answer="be done", session_id="sess-be-1")
        self.assertEqual(be_res["problems"], [], msg="BE must NOT inherit FE's prior frontend edit!")

        # M-R1: Simulated crash leaving orphan global write lease blocks completion AND heals via release-write-lock or idempotent ingest!
        with tasks.file_lock(tasks.dir_leases_lock_path()):
            tasks.acquire_dir_lease_unlocked(self.folder, self.folder, write=True, task_id=tid, run_id=be_prep["run_id"], role="BE", scene="implement")
        gate_orphan = tasks.check_complete_live(self.folder, tid)
        self.assertFalse(gate_orphan["can_complete"])
        self.assertTrue(any("残留的项目级活跃写租约" in b for b in gate_orphan["blockers"]))
        # Idempotent replay heals dangling project lease for already-ingested run:
        self.assertEqual(bridge.ingest_run(be_prep, raw_answer="be done", session_id="sess-be-1"), be_res)
        self.assertIsNone(tasks.check_dir_write_lease(self.folder, self.folder))
        # And manual release-write-lock ALSO recovers an orphan project lease even when task-local active_write_runs is empty:
        with tasks.file_lock(tasks.dir_leases_lock_path()):
            tasks.acquire_dir_lease_unlocked(self.folder, self.folder, write=True, task_id=tid, run_id="run-orphan-999", role="BE", scene="implement")
        p_orphan_rel = self._cli("task", "release-write-lock", self.folder, tid, "run-orphan-999", "--note", "clean orphan after crash")
        self.assertEqual(p_orphan_rel.returncode, 0, p_orphan_rel.stderr)
        self.assertIsNone(tasks.check_dir_write_lease(self.folder, self.folder))

        # M-R2: Split-brain protection — if global write lease is owned by another task, old task's stale run MUST NOT ingest!
        stale_be = bridge.prepare_run(scene_name="implement", folder=self.folder, task_text="stale be", task_id=tid, role="BE")
        with tasks.file_lock(tasks.dir_leases_lock_path()):
            tasks.release_dir_lease_unlocked(self.folder, self.folder, stale_be["run_id"], write=True)
            tasks.acquire_dir_lease_unlocked(self.folder, self.folder, write=True, task_id=tid2, run_id="run-other-task-holder", role="BE", scene="implement")
        with self.assertRaises(TeamError):
            bridge.ingest_run(stale_be, raw_answer="late split-brain", session_id="sess-stale-be")
        # Clean up both leases for next assertions
        self.assertEqual(self._cli("task", "release-write-lock", self.folder, tid2, "run-other-task-holder", "--note", "cleanup split test").returncode, 0)
        self.assertEqual(self._cli("task", "release-write-lock", self.folder, tid, stale_be["run_id"], "--note", "cleanup stale").returncode, 0)

        # 5) Isolated workspaces for FE and BE allow true parallel write leases AND parallel read-only on main repo!
        p_ws_fe = self._cli("workspace", "create", self.folder, tid, "FE")
        p_ws_be = self._cli("workspace", "create", self.folder, tid, "BE")
        ws_fe = json.loads(p_ws_fe.stdout)
        ws_be = json.loads(p_ws_be.stdout)
        p_iso_fe = bridge.prepare_run(scene_name="implement", folder=ws_fe["work_dir"], task_text="iso fe", task_id=tid, role="FE")
        p_iso_be = bridge.prepare_run(scene_name="implement", folder=ws_be["work_dir"], task_text="iso be", task_id=tid, role="BE")
        ro_main = bridge.prepare_run(scene_name="ask", folder=self.folder, task_text="ro main", task_id=tid, role="PR")
        self.assertNotEqual(p_iso_fe["folder"], p_iso_be["folder"])
        self.assertEqual(ro_main["scene"], "ask")
        # Active read lease on main repo also blocks integrating into main repo until reader completes:
        self.assertNotEqual(self._cli("workspace", "integrate", self.folder, tid, "FE").returncode, 0)
        self.assertEqual(bridge.ingest_run(ro_main, raw_answer="ro main ok", session_id="sess-ro-main")["problems"], [])

        # Active write lease blocks BOTH cleanup AND workspace integrate (closes H4)!
        self.assertNotEqual(self._cli("workspace", "cleanup", self.folder, tid, "FE").returncode, 0)
        self.assertNotEqual(self._cli("workspace", "integrate", self.folder, tid, "FE").returncode, 0)

        # 6) Manual release-write-lock frees lease AND revokes old run so late ingest is rejected!
        p_rel = self._cli("task", "release-write-lock", self.folder, tid, p_iso_fe["run_id"], "--note", "native agent crashed")
        self.assertEqual(p_rel.returncode, 0, p_rel.stderr)
        with self.assertRaises(TeamError):
            bridge.ingest_run(p_iso_fe, raw_answer="late fe", session_id="sess-fe-late")

        # 7) Abnormal failure auto-releases lease AND revokes failed run so it CANNOT late-ingest over a newer run (closes H2)!
        with mock.patch.object(bridge, "write_text_atomic", side_effect=OSError("disk error")):
            with self.assertRaises(OSError):
                bridge.ingest_run(p_iso_be, raw_answer="failed be", session_id="sess-be-old")
        p_iso_be2 = bridge.prepare_run(scene_name="implement", folder=ws_be["work_dir"], task_text="iso be 2", task_id=tid, role="BE")
        res_be2 = bridge.ingest_run(p_iso_be2, raw_answer="new be", session_id="sess-be-new")
        self.assertEqual(res_be2["problems"], [])
        with self.assertRaises(TeamError):
            bridge.ingest_run(p_iso_be, raw_answer="late old be", session_id="sess-be-old")
        # Idempotent replay of already-ingested run works EVEN AFTER worktree is cleaned up!
        self.assertEqual(self._cli("workspace", "cleanup", self.folder, tid, "BE").returncode, 0)
        self.assertEqual(bridge.ingest_run(p_iso_be2, raw_answer="new be", session_id="sess-be-new"), res_be2)

    def test_05_p1_scoped_review_invalidation_incremental_verify_and_unrelated_ac_preserved(self) -> None:
        tid = self._init_full_two_acs()
        ev1, ev2 = self._complete_reviews_and_qa(tid)
        self.assertTrue(tasks.check_complete_live(self.folder, tid)["can_complete"])
        tasks.set_task_state(self.folder, tid, "completed")

        # BE later adds new core backend logic ONLY in backend/order.py
        be_p = bridge.prepare_run(scene_name="implement", folder=self.folder, task_text="add discount logic", task_id=tid, role="BE")
        _write(self.repo / "backend" / "order.py", "def calc(qty):\n    return max(0, qty - 1)\n")
        bridge.ingest_run(be_p, raw_answer="added discount", session_id="sess-be-2")

        # Check precise scoped invalidation:
        # - AC-01 (backend/**) becomes stale; AC-02 (frontend/**) stays PASSED!
        # - TR:tech becomes needs_verify; PR:product (frontend/product) stays VALID!
        gate_after_be = tasks.check_complete_live(self.folder, tid)
        self.assertFalse(gate_after_be["can_complete"])
        _, st, _ = tasks.load_task(self.folder, tid)
        self.assertEqual(st["acceptance"]["AC-01"]["status"], "stale")
        self.assertEqual(st["acceptance"]["AC-02"]["status"], "passed")
        self.assertEqual(st["review_control"]["review_records"]["TR:tech"]["status"], "needs_verify")
        self.assertEqual(st["review_control"]["review_records"]["PR:product"]["status"], "valid")

        # Even after re-running AC-01 evidence & QA acceptance, gate STILL blocks until TR runs targeted incremental verify!
        ev1_new = tasks.add_evidence(self.folder, tid, ac_ids=["AC-01"], kind="unit_test", summary="discount test pass", command="pytest tests/be_discount.py")["id"]
        qa2 = bridge.prepare_run(scene_name="accept", folder=self.folder, task_text="qa2", task_id=tid, role="QA")
        bridge.ingest_run(qa2, raw_answer=_acc_json([("AC-01", [ev1_new]), ("AC-02", [ev2])]), session_id="sess-qa-2")
        gate_missing_tr_ver = tasks.check_complete_live(self.folder, tid)
        self.assertFalse(gate_missing_tr_ver["can_complete"])
        self.assertTrue(any("TR:tech" in b and "增量复核" in b for b in gate_missing_tr_ver["blockers"]))

        # H3: verify with non-empty unchecked_items OR different session MUST NOT restore TR:tech!
        tr_ver_un = bridge.prepare_run(scene_name="verify", folder=self.folder, task_text="inc", task_id=tid, role="TR", lens="tech")
        res_un = bridge.ingest_run(
            tr_ver_un,
            raw_answer=json.dumps({
                "verdict": "all_verified",
                "summary": "partial",
                "checked_issues": [],
                "new_issues": [],
                "unchecked_items": ["backend/order.py"],
            }),
            session_id="sess-tr-1",
        )
        self.assertTrue(res_un["problems"])
        self.assertEqual(tasks.load_task(self.folder, tid)[1]["review_control"]["review_records"]["TR:tech"]["status"], "needs_verify")

        tr_ver_diff = bridge.prepare_run(scene_name="verify", folder=self.folder, task_text="inc", task_id=tid, role="TR", lens="tech")
        res_diff = bridge.ingest_run(tr_ver_diff, raw_answer=_ver_json("all_verified"), session_id="sess-tr-other")
        self.assertTrue(res_diff["problems"])
        self.assertEqual(tasks.load_task(self.folder, tid)[1]["review_control"]["review_records"]["TR:tech"]["status"], "needs_verify")

        # M-R4 (M7): verify returning rework_needed MUST NOT advance review_snapshots_by_role (so next verify still sees full diff!)
        snap_before_rework = tasks.load_task(self.folder, tid)[1]["review_control"]["review_snapshots_by_role"]["TR:tech"]
        tr_ver_rw = bridge.prepare_run(scene_name="verify", folder=self.folder, task_text="rw", task_id=tid, role="TR", lens="tech", force=True)
        bridge.ingest_run(tr_ver_rw, raw_answer=_ver_json("rework_needed"), session_id="sess-tr-1")
        st_after_rw = tasks.load_task(self.folder, tid)[1]
        self.assertEqual(st_after_rw["review_control"]["review_records"]["TR:tech"]["status"], "needs_verify")
        self.assertEqual(st_after_rw["review_control"]["review_snapshots_by_role"]["TR:tech"], snap_before_rework)

        # TR performs targeted incremental verify with ORIGINAL session & empty unchecked_items (+ non-blocking P2 M9!) -> TR:tech returns to valid!
        tr_ver = bridge.prepare_run(scene_name="verify", folder=self.folder, task_text="incremental verify", task_id=tid, role="TR", lens="tech", resume_session="auto", force=True)
        ver_prompt_text = Path(tr_ver["prompt_path"]).read_text(encoding="utf-8")
        self.assertIn("backend/order.py", ver_prompt_text, msg="Next verify after rework_needed MUST still see unverified diff!")
        self.assertIn("max(0, qty - 1)", ver_prompt_text, msg="Next verify after rework_needed MUST still see unverified code hunk!")
        ver_with_nonblocking_p2 = json.dumps({
            "verdict": "all_verified",
            "summary": "verified with minor style note",
            "checked_issues": [],
            "new_issues": [{
                "title": "Minor naming suggestion",
                "category": "optimization",
                "severity": "P2",
                "scope_level": "L1",
                "file": "backend/order.py",
                "line": 1,
                "symbol": "calc",
                "ac_id": "AC-01",
                "trigger": "read",
                "actual": "qty",
                "expected": "quantity",
                "evidence": "code",
                "evidence_type": "verified_code",
                "root_cause": "naming",
                "caused_by_fix": True,
                "violates_ac": False,
                "blocks_core_flow": False,
                "suggested_owner": "BE",
            }],
            "unchecked_items": [],
        })
        bridge.ingest_run(tr_ver, raw_answer=ver_with_nonblocking_p2, session_id="sess-tr-1")
        gate_final = tasks.check_complete_live(self.folder, tid)
        self.assertTrue(gate_final["can_complete"], msg=f"Unexpected blockers: {gate_final['blockers']}")

        # Shared file change conservatively invalidates BOTH PR:product and TR:tech (cross-cutting impact!)
        fe_p = bridge.prepare_run(scene_name="implement", folder=self.folder, task_text="edit shared types", task_id=tid, role="FE")
        _write(self.repo / "shared" / "types.ts", "export interface Order { qty: number; discount: number }\n")
        bridge.ingest_run(fe_p, raw_answer="updated shared types", session_id="sess-fe-shared")
        tasks.check_complete_live(self.folder, tid)
        _, st_shared, _ = tasks.load_task(self.folder, tid)
        self.assertEqual(st_shared["review_control"]["review_records"]["TR:tech"]["status"], "needs_verify")
        self.assertEqual(st_shared["review_control"]["review_records"]["PR:product"]["status"], "needs_verify")

    def test_06_p2_python_311_compat_helpers_for_isjunction_and_rmtree(self) -> None:
        # Simulate Python 3.11 environment where os.path.isjunction does not exist and rmtree uses onerror
        target_dir = self.root / "compat_dir"
        target_dir.mkdir()
        ro_file = target_dir / "readonly.txt"
        ro_file.write_text("locked", encoding="utf-8")
        os.chmod(ro_file, stat.S_IREAD)

        # Test fallback path of is_junction when os.path.isjunction is absent
        orig_hasattr = fs_utils.hasattr if hasattr(fs_utils, "hasattr") else hasattr
        with mock.patch("agent_team.fs_utils.os.path", spec=["islink"]):
            self.assertFalse(fs_utils.is_junction(str(target_dir)))

        # Test Python 3.11 legacy onerror branch of rmtree_safe removes Windows read-only files cleanly
        with mock.patch.object(fs_utils.sys, "version_info", (3, 11, 15, "final", 0)):
            fs_utils.rmtree_safe(str(target_dir))
        self.assertFalse(target_dir.exists())

    def test_07_cross_review_edge_cases_h1_m1_m2_m3_m4_m5_m10_m11(self) -> None:
        # M1: Delete tracked file on 1st integrate, then recreate/restore it on 2nd integrate -> must succeed without false conflict!
        tid = self._init_full_two_acs()
        p_c = self._cli("workspace", "create", self.folder, tid, "BE")
        ws = json.loads(p_c.stdout)
        (Path(ws["work_dir"]) / "backend" / "order.py").unlink()
        self.assertEqual(self._cli("workspace", "integrate", self.folder, tid, "BE").returncode, 0)
        self.assertFalse((self.repo / "backend" / "order.py").exists())
        _write(Path(ws["work_dir"]) / "backend" / "order.py", "def calc(qty):\n    return qty * 3\n")
        p_i2 = self._cli("workspace", "integrate", self.folder, tid, "BE")
        self.assertEqual(p_i2.returncode, 0, p_i2.stderr)
        self.assertIn("qty * 3", (self.repo / "backend" / "order.py").read_text(encoding="utf-8"))

        # M2 & M-R5: Conflict -> manually revert worktree file (unintegrated=False) -> normal cleanup blocked, --discard-unintegrated clears conflict & logs audit!
        _write(self.repo / "backend" / "order.py", "def calc(qty):\n    return 999\n")
        orig_wt_content = (Path(ws["work_dir"]) / "backend" / "order.py").read_text(encoding="utf-8")
        _write(Path(ws["work_dir"]) / "backend" / "order.py", "def calc(qty):\n    return 888\n")
        self.assertEqual(self._cli("workspace", "integrate", self.folder, tid, "BE").returncode, 3)
        # Revert worktree file back to last integrated state (so unintegrated becomes False while unresolved_conflicts["BE"] remains!)
        _write(Path(ws["work_dir"]) / "backend" / "order.py", orig_wt_content)
        self.assertNotEqual(self._cli("workspace", "cleanup", self.folder, tid, "BE").returncode, 0)
        self.assertEqual(self._cli("workspace", "cleanup", self.folder, tid, "BE", "--discard-unintegrated", "--note", "drop conflict after revert").returncode, 0)
        _, st_m2, _ = tasks.load_task(self.folder, tid)
        self.assertNotIn("BE", st_m2["review_control"].get("unresolved_conflicts") or {})
        self.assertTrue(any(d.get("cleared_conflicts") for d in st_m2.get("discarded_workspaces") or []))

        # M4 & M5: Non-string evidence JSON types (command=True) and unknown AC status ("pending") MUST fail gate!
        tasks.check_complete_live(self.folder, tid)  # sync M2 repo edit first so AC-01 stays in passed state for M4 check
        with tasks.locked_task(self.folder, tid) as (tdir, st, ledger):
            st["evidence"]["EV-BOOL"] = {
                "id": "EV-BOOL",
                "seq": 500,
                "kind": "e2e",
                "result": "passed",
                "summary": "bool cmd",
                "command": True,
                "artifact_path": "",
                "ac_ids": ["AC-01"],
                "requirement_version": st["requirement_version"],
                "contract_version": st["contract"]["version"],
                "code_change_seq": st.get("code_change_seq", 0),
            }
            st["acceptance"]["AC-01"]["status"] = "passed"
            st["acceptance"]["AC-01"]["implemented"] = "yes"
            st["acceptance"]["AC-01"]["runtime_verified"] = "verified"
            st["acceptance"]["AC-01"]["active_evidence_ids"] = ["EV-BOOL"]
            st["acceptance"]["AC-02"]["status"] = "pending"
            tasks.save_task(tdir, st, ledger)
        gate_m45 = tasks.check_complete_live(self.folder, tid)
        self.assertFalse(gate_m45["can_complete"])
        self.assertTrue(any("必须为字符串" in b for b in gate_m45["blockers"]))
        self.assertTrue(any("非法状态:pending" in b for b in gate_m45["blockers"]))

        # M10 & M-R8: CLI `task add-ac` recovers a 0-AC standard task AND rejects bare string watch_scope in BOTH add-ac & init_task!
        tid_std = tasks.init_task(self.folder, title="Std Recover", requirement="r", mode="standard")["task_id"]
        with self.assertRaises(TeamError):
            tasks.init_task(self.folder, title="Bad Scope Init", requirement="r", mode="standard", acceptance_criteria=[
                {"id": "AC-01", "scenario": "s", "expected": "e", "watch_scope": "frontend/**"}
            ])
        bad_ac_json = self.root / "bad_ac.json"
        _write(bad_ac_json, json.dumps([{"id": "AC-01", "scenario": "s", "expected": "e", "watch_scope": "frontend/**"}]))
        self.assertNotEqual(self._cli("task", "add-ac", self.folder, tid_std, "--ac-json", str(bad_ac_json)).returncode, 0)
        p_add = self._cli("task", "add-ac", self.folder, tid_std, "--ac", "AC-01|核心功能|行为正确|backend/**")
        self.assertEqual(p_add.returncode, 0, p_add.stderr)
        self.assertEqual(json.loads(p_add.stdout)["ac_total"], 1)

        # M11: Legacy config with engine="native", member="antigravity" resolves to antigravity-native even when agy exists!
        from agent_team.config import load_config, resolve_role_target
        cfg = load_config(required=True)
        cfg["members"]["antigravity"] = {"kind": "agy", "cmd": ["agy"]}
        cfg["roles"]["FE"] = {"engine": "native", "member": "antigravity", "model": "gemini-4-neon", "effort": "high"}
        resolved = resolve_role_target(cfg, "FE")
        self.assertEqual(resolved["engine"], "native")
        self.assertEqual(resolved["member"], "antigravity-native")

        # M3 & M-R6: Legacy task with full_reviews_done + old review snapshot + ALREADY-synced latest_snapshot STILL invalidates stale review with NO new edits!
        tid_leg = self._init_full_two_acs()
        old_rev_snap = workspace.snapshot(self.folder)
        _write(self.repo / "backend" / "order.py", "def calc(qty):\n    return qty + 42\n")
        new_synced_snap = workspace.snapshot(self.folder)
        with tasks.locked_task(self.folder, tid_leg) as (tdir, st, ledger):
            st["review_control"]["full_reviews_done"] = {"TR:tech": "sess-tr-leg", "PR:product": "sess-pr-leg"}
            st["review_control"]["review_snapshots_by_role"] = {
                "TR:tech": {"snapshot": old_rev_snap, "files_dir": ""},
                "PR:product": {"snapshot": old_rev_snap, "files_dir": ""},
            }
            st["review_control"].pop("review_records", None)
            st["latest_snapshot"] = new_synced_snap
            st["latest_snapshot_digest"] = workspace.snapshot_digest(new_synced_snap)
            tasks.save_task(tdir, st, ledger)
        tasks.check_complete_live(self.folder, tid_leg)  # ZERO new disk edits!
        _, st_leg, _ = tasks.load_task(self.folder, tid_leg)
        self.assertEqual(st_leg["review_control"]["review_records"]["TR:tech"]["status"], "needs_verify")
        self.assertEqual(st_leg["review_control"]["review_records"]["PR:product"]["status"], "valid")

        # M-R7: Pure clean HEAD commit (clean-to-clean, zero dirty entries!) populates changed_files AND git diff error raises TeamError!
        subprocess.run(["git", "-C", self.folder, "config", "user.email", "t@e.com"], check=True)
        subprocess.run(["git", "-C", self.folder, "config", "user.name", "T"], check=True)
        subprocess.run(["git", "-C", self.folder, "add", "-A"], check=True)
        subprocess.run(["git", "-C", self.folder, "commit", "-q", "-m", "baseline clean"], check=True)
        prev_head_snap = workspace.snapshot(self.folder)  # clean snapshot (entries == {})
        self.assertEqual(prev_head_snap["entries"], {})
        _write(self.repo / "backend" / "order.py", "def calc(qty):\n    return qty + 77\n")
        subprocess.run(["git", "-C", self.folder, "add", "backend/order.py"], check=True)
        subprocess.run(["git", "-C", self.folder, "commit", "-q", "-m", "pure head commit"], check=True)
        inc_head = workspace.collect_incremental_diff_since(self.folder, prev_head_snap)
        self.assertIn("backend/order.py", inc_head["changed_files"])
        self.assertIn("qty + 77", inc_head["diff"])
        fake_fail = subprocess.CompletedProcess(["git"], 128, stdout="", stderr="fatal: bad revision")
        real_git = workspace._git
        # Fail git diff --name-only -> must raise TeamError (never claim empty diff!)
        with mock.patch.object(workspace, "_git", side_effect=lambda f, *a: fake_fail if a and a[0] == "diff" else real_git(f, *a)):
            with self.assertRaises(TeamError):
                workspace.collect_incremental_diff_since(self.folder, prev_head_snap)
        # Fail git diff -- <files> (after --name-only succeeds) -> must ALSO raise TeamError!
        with mock.patch.object(
            workspace,
            "_git",
            side_effect=lambda f, *a: fake_fail if (a and a[0] == "diff" and "--name-only" not in a) else real_git(f, *a),
        ):
            with self.assertRaises(TeamError):
                workspace.collect_incremental_diff_since(self.folder, prev_head_snap)

        # H1: Monorepo subdirectory worktree — integrating subproj MUST NOT absorb unintegrated sibling-dir edits into root baseline!
        mono_root = self.root / "mono"
        mono_sub = mono_root / "subproj"
        mono_sub.mkdir(parents=True)
        subprocess.run(["git", "-C", str(mono_root), "init", "-q"], check=True)
        _write(mono_root / "sibling" / "other.txt", "orig\n")
        _write(mono_sub / "app.py", "X = 1\n")
        subprocess.run(["git", "-C", str(mono_root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(mono_root), "config", "user.email", "t@e.com"], check=True)
        subprocess.run(["git", "-C", str(mono_root), "config", "user.name", "T"], check=True)
        subprocess.run(["git", "-C", str(mono_root), "commit", "-q", "-m", "init"], check=True)
        tid_mono = tasks.init_task(str(mono_sub), title="Mono H1", requirement="r", mode="light")["task_id"]
        p_mono_ws = self._cli("workspace", "create", str(mono_sub), tid_mono, "BE")
        self.assertEqual(p_mono_ws.returncode, 0, p_mono_ws.stderr)
        ws_mono = json.loads(p_mono_ws.stdout)
        _write(Path(ws_mono["worktree_root"]) / "sibling" / "other.txt", "unsaved sibling edit\n")
        # Integrate subproj (0 edits inside subproj) -> sibling/other.txt MUST STILL be flagged as unintegrated & block normal cleanup!
        p_mono_int = self._cli("workspace", "integrate", str(mono_sub), tid_mono, "BE")
        self.assertEqual(p_mono_int.returncode, 0, p_mono_int.stderr)
        gate_mono = tasks.check_complete_live(str(mono_sub), tid_mono)
        self.assertFalse(gate_mono["can_complete"])
        self.assertTrue(any("sibling/other.txt" in b for b in gate_mono["blockers"]))
        self.assertNotEqual(self._cli("workspace", "cleanup", str(mono_sub), tid_mono, "BE").returncode, 0)
        self.assertTrue((Path(ws_mono["worktree_root"]) / "sibling" / "other.txt").exists())
        # Explicit --discard-unintegrated --note succeeds
        self.assertEqual(
            self._cli("workspace", "cleanup", str(mono_sub), tid_mono, "BE", "--discard-unintegrated", "--note", "confirm drop sibling").returncode,
            0,
        )

    def test_08_final_review_hardening_h01_to_m08(self) -> None:
        tid = self._init_full_two_acs()
        self._complete_reviews_and_qa(tid)
        self.assertTrue(tasks.check_complete_live(self.folder, tid)["can_complete"])

        # H-01: Same physical dir with DIFFERENT --project-dir Y MUST STILL be blocked by global dir_leases.json!
        other_proj = self.root / "other_project_y"
        other_proj.mkdir()
        fe_w = bridge.prepare_run(scene_name="implement", folder=self.folder, task_text="task A write", task_id=tid, role="FE")
        with self.assertRaises(TeamError):
            bridge.prepare_run(
                scene_name="implement",
                folder=self.folder,
                project_dir=str(other_proj),
                task_text="spoofed project_dir Y write",
                role="BE",
                allow_dirty=True,
            )
        bridge.ingest_run(fe_w, raw_answer="fe ok", session_id="sess-fe-h01")

        # M-02: Active standalone write on main repo blocks task A completion gate!
        sa_w = bridge.prepare_run(scene_name="implement", folder=self.folder, task_text="standalone mutating main", role="BE", allow_dirty=True)
        gate_m02 = tasks.check_complete_live(self.folder, tid)
        self.assertFalse(gate_m02["can_complete"])
        self.assertTrue(any("写入中" in b for b in gate_m02["blockers"]))
        # M-08: Unrelated task_id CANNOT release standalone lease; '-' releases it AND persists audit log!
        self.assertNotEqual(
            self._cli("task", "release-write-lock", self.folder, tid, sa_w["run_id"], "--note", "wrong task").returncode,
            0,
        )
        p_sa_rel = self._cli("task", "release-write-lock", self.folder, "-", sa_w["run_id"], "--note", "standalone crashed")
        self.assertEqual(p_sa_rel.returncode, 0, p_sa_rel.stderr)
        sa_audit = json.loads(Path(tasks.standalone_lease_releases_path()).read_text(encoding="utf-8"))
        self.assertTrue(any(e.get("run_id") == sa_w["run_id"] for e in sa_audit))

        # H-02: Released or failed read-only review MUST NOT late-ingest or pass completion gate!
        tid_std = tasks.init_task(
            self.folder,
            title="H02 Std",
            requirement="r",
            mode="standard",
            acceptance_criteria=[{"id": "AC-01", "scenario": "s", "expected": "e", "watch_scope": ["backend/**"]}],
        )["task_id"]
        tasks.update_contract(self.folder, tid_std, "v1", "init")
        tasks.confirm_contract_adoption(self.folder, tid_std, "FE", 1)
        tasks.confirm_contract_adoption(self.folder, tid_std, "BE", 1)
        ev_std = tasks.add_evidence(self.folder, tid_std, ac_ids=["AC-01"], kind="unit_test", summary="ok", command="pytest")["id"]
        tasks.signoff_ac(self.folder, tid_std, ac_id="AC-01", reviewer_role="TR", evidence_ids=[ev_std])
        rev_p = bridge.prepare_run(scene_name="review", folder=self.folder, task_text="tr rev", task_id=tid_std, role="TR", lens="tech")
        # Release the read lease -> now start a write run -> late ingest of old review MUST fail!
        self.assertEqual(
            self._cli("task", "release-write-lock", self.folder, tid_std, rev_p["run_id"], "--note", "review timed out").returncode,
            0,
        )
        sa_w2 = bridge.prepare_run(scene_name="implement", folder=self.folder, task_text="new write", role="BE", allow_dirty=True)
        with self.assertRaises(TeamError):
            bridge.ingest_run(rev_p, raw_answer=_rev_json("tech"), session_id="sess-tr-late")
        bridge.ingest_run(sa_w2, raw_answer="ok", session_id="sess-sa-2")
        self.assertFalse(tasks.check_complete_live(self.folder, tid_std)["can_complete"])

        # Isolated M-R3 read-only lease on main repo ALONE blocks workspace integrate (no write lease on worktree!)
        p_ws_be = self._cli("workspace", "create", self.folder, tid, "BE")
        self.assertEqual(p_ws_be.returncode, 0, p_ws_be.stderr)
        ws_be = json.loads(p_ws_be.stdout)
        ro_only = bridge.prepare_run(scene_name="ask", folder=self.folder, task_text="reader on main", task_id=tid, role="PR")
        self.assertNotEqual(self._cli("workspace", "integrate", self.folder, tid, "BE").returncode, 0)
        bridge.ingest_run(ro_only, raw_answer="done", session_id="sess-ro-only")

        # H-03: Git staged-then-deleted (AD) in isolated worktree MUST conflict on integrate AND block normal cleanup!
        subprocess.run(["git", "-C", ws_be["work_dir"], "config", "user.email", "t@e.com"], check=True)
        subprocess.run(["git", "-C", ws_be["work_dir"], "config", "user.name", "T"], check=True)
        staged_file = Path(ws_be["work_dir"]) / "backend" / "staged_only.py"
        _write(staged_file, "SECRET_LOGIC = 123\n")
        subprocess.run(["git", "-C", ws_be["work_dir"], "add", "backend/staged_only.py"], check=True)
        staged_file.unlink()  # Git status is now 'AD' (index has staged_only.py, worktree deleted it!)
        p_ad_int = self._cli("workspace", "integrate", self.folder, tid, "BE")
        self.assertEqual(p_ad_int.returncode, 3, msg=f"AD staged-only content MUST trigger conflict! got: {p_ad_int.stdout}")
        self.assertNotEqual(self._cli("workspace", "cleanup", self.folder, tid, "BE").returncode, 0)
        self.assertEqual(
            self._cli("workspace", "cleanup", self.folder, tid, "BE", "--discard-unintegrated", "--note", "drop AD").returncode,
            0,
        )

        # M-01: release_write_lock saves task state FIRST; if task save fails, global lease is NOT prematurely dropped!
        fe_m01 = bridge.prepare_run(scene_name="implement", folder=self.folder, task_text="m01", task_id=tid, role="FE")
        with mock.patch.object(tasks, "save_task", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                tasks.release_write_lock(self.folder, tid, fe_m01["run_id"], "try release")
        self.assertIsNotNone(tasks.check_dir_write_lease(self.folder, self.folder), msg="Global lease MUST remain if task save failed!")
        tasks.release_write_lock(self.folder, tid, fe_m01["run_id"], "real release")
        self.assertIsNone(tasks.check_dir_write_lease(self.folder, self.folder))

        # M-03: TR rework_needed CANNOT be overwritten by PR all_verified!
        tr_rw = bridge.prepare_run(scene_name="verify", folder=self.folder, task_text="tr rw", task_id=tid, role="TR", lens="tech", force=True)
        bridge.ingest_run(tr_rw, raw_answer=_ver_json("rework_needed"), session_id="sess-tr-1")
        self.assertFalse(tasks.check_complete_live(self.folder, tid)["can_complete"])
        pr_ok = bridge.prepare_run(scene_name="verify", folder=self.folder, task_text="pr ok", task_id=tid, role="PR", lens="product", force=True)
        bridge.ingest_run(pr_ok, raw_answer=_ver_json("all_verified"), session_id="sess-pr-1")
        gate_m03 = tasks.check_complete_live(self.folder, tid)
        self.assertFalse(gate_m03["can_complete"], msg="PR all_verified MUST NOT clear TR rework_needed!")
        self.assertTrue(any("TR:tech" in b and "rework_needed" in b for b in gate_m03["blockers"]))

        # M-04: Legacy task missing role-specific snapshot MUST NOT borrow global latest_review_snapshot from another role!
        tid_m04 = self._init_full_two_acs()
        cur_s = workspace.snapshot(self.folder)
        with tasks.locked_task(self.folder, tid_m04) as (tdir, st, ledger):
            st["review_control"]["full_reviews_done"] = {"TR:tech": "sess-tr-old", "PR:product": "sess-pr-new"}
            st["review_control"]["review_snapshots_by_role"] = {"PR:product": {"snapshot": cur_s, "files_dir": ""}}
            st["review_control"]["latest_review_snapshot"] = cur_s
            st["review_control"].pop("review_records", None)
            tasks.save_task(tdir, st, ledger)
        tasks.check_complete_live(self.folder, tid_m04)
        _, st_m04, _ = tasks.load_task(self.folder, tid_m04)
        self.assertEqual(st_m04["review_control"]["review_records"]["TR:tech"]["status"], "needs_verify")
        self.assertEqual(st_m04["review_control"]["review_records"]["PR:product"]["status"], "valid")

        # M-05 & M-05-A: collect_scoped_diff MUST fail closed on Git diff errors AND work cleanly on unborn-HEAD repos (`No commits yet`)!
        fake_128 = subprocess.CompletedProcess(["git"], 128, stdout="", stderr="fatal: error")
        real_git = workspace._git
        with mock.patch.object(workspace, "_git", side_effect=lambda f, *a, **kw: fake_128 if a and a[0] == "diff" else real_git(f, *a, **kw)):
            with self.assertRaises(TeamError):
                workspace.collect_scoped_diff(self.folder)
        unborn_repo = self.root / "unborn_git"
        unborn_repo.mkdir()
        subprocess.run(["git", "-C", str(unborn_repo), "init", "-q"], check=True)
        _write(unborn_repo / "draft.py", "V = 1\n")
        unborn_diff = workspace.collect_scoped_diff(str(unborn_repo))
        self.assertIn("V = 1", unborn_diff["diff"])

        # M-06: Explicit JSON nulls & invalid types MUST be rejected by BOTH init_task and add_acceptance_criteria!
        for bad_ac in (
            {"id": None, "scenario": "s", "expected": "e"},
            {"id": "AC-99", "scenario": None, "expected": "e"},
            {"id": "AC-99", "scenario": "s", "expected": None},
            {"id": "AC-99", "scenario": "s", "expected": "e", "watch_scope": None},
            {"id": "AC-99", "scenario": "s", "expected": "e", "requires_runtime": None},
        ):
            with self.assertRaises(TeamError):
                tasks.add_acceptance_criteria(self.folder, tid_std, [bad_ac])
            with self.assertRaises(TeamError):
                tasks.init_task(self.folder, title="Bad Null", requirement="r", mode="standard", acceptance_criteria=[bad_ac])

        # M-07: Legacy monorepo worktree missing BOTH root snapshots MUST flag ignored ('!!') sibling files too!
        m07_root = self.root / "m07_mono"
        m07_sub = m07_root / "sub"
        m07_sub.mkdir(parents=True)
        subprocess.run(["git", "-C", str(m07_root), "init", "-q"], check=True)
        _write(m07_root / ".gitignore", "sibling/local.secret\n")
        _write(m07_sub / "a.py", "A = 1\n")
        subprocess.run(["git", "-C", str(m07_root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(m07_root), "config", "user.email", "t@e.com"], check=True)
        subprocess.run(["git", "-C", str(m07_root), "config", "user.name", "T"], check=True)
        subprocess.run(["git", "-C", str(m07_root), "commit", "-q", "-m", "init"], check=True)
        ws_m07 = workspace.create_isolated_workspace(str(m07_sub), str(self.root / "m07-ws"), "TASK-001", "BE")
        ws_m07.pop("root_initial_snapshot", None)
        ws_m07.pop("last_integrated_root_snapshot", None)
        _write(Path(ws_m07["worktree_root"]) / "sibling" / "local.secret", "do not delete\n")
        chk_m07 = workspace.inspect_workspace_unintegrated(ws_m07)
        self.assertTrue(chk_m07["unintegrated"])
        self.assertIn("sibling/local.secret", chk_m07["changed_files"])
        workspace.cleanup_isolated_workspace(ws_m07)

        # H-01-A & M-02-A: Sibling Project B's TASK-001 MUST NOT be blocked by Project A's TASK-001 lease AND CANNOT release Project A's lease!
        proj_a = self.root / "proj_a"
        proj_b = self.root / "proj_b"
        proj_a.mkdir()
        proj_b.mkdir()
        _write(proj_a / "a.py", "A = 1\n")
        _write(proj_b / "b.py", "B = 1\n")
        tid_a = tasks.init_task(str(proj_a), title="Proj A", requirement="r", mode="light")["task_id"]
        tid_b = tasks.init_task(str(proj_b), title="Proj B", requirement="r", mode="light")["task_id"]
        self.assertEqual(tid_a, "TASK-001")
        self.assertEqual(tid_b, "TASK-001")
        w_a = bridge.prepare_run(scene_name="implement", folder=str(proj_a), task_text="write A", task_id=tid_a, role="BE")
        self.assertTrue(tasks.check_complete_live(str(proj_b), tid_b)["can_complete"], msg="Project A's TASK-001 MUST NOT block Project B's TASK-001!")
        with self.assertRaises(TeamError):
            tasks.release_write_lock(str(proj_b), tid_b, w_a["run_id"], "cross-project steal")
        bridge.ingest_run(w_a, raw_answer="done A", session_id="sess-a-1")

        # H-01-B: Legacy per-project active_write_leases.json is honored on upgrade (blocks concurrent writes) & cleaned up upon release!
        leg_pid = tasks.project_id_for(str(proj_b))
        leg_file = Path(tasks.data_dir()) / "projects" / leg_pid / "active_write_leases.json"
        _write(
            leg_file,
            json.dumps({
                "writes": {
                    os.path.realpath(str(proj_b)): {
                        "run_id": "run-legacy-inflight-1",
                        "task_id": tid_b,
                        "role": "BE",
                        "scene": "implement",
                        "folder": os.path.realpath(str(proj_b)),
                    }
                },
                "reads": {},
            }),
        )
        with self.assertRaises(TeamError):
            bridge.prepare_run(scene_name="implement", folder=str(proj_b), task_text="collide legacy", role="BE", allow_dirty=True)
        tasks.release_write_lock(str(proj_b), tid_b, "run-legacy-inflight-1", "release upgraded legacy lease")
        self.assertFalse(leg_file.exists())

        # M-03-A: Legacy scalar latest_verify_verdict="rework_needed" is preserved when PR runs first new-format verify!
        tid_m03a = self._init_full_two_acs()
        self._complete_reviews_and_qa(tid_m03a)
        with tasks.locked_task(self.folder, tid_m03a) as (tdir, st, ledger):
            st["review_control"].pop("verify_verdicts_by_role", None)
            st["review_control"]["latest_verify_verdict"] = "rework_needed"
            st.setdefault("role_runs", []).append({
                "run_id": "run-legacy-tr-ver",
                "scene": "verify",
                "role": "TR",
                "lens": "tech",
                "verdict": "rework_needed",
            })
            tasks.save_task(tdir, st, ledger)
        pr_m03a = bridge.prepare_run(scene_name="verify", folder=self.folder, task_text="pr ver", task_id=tid_m03a, role="PR", lens="product", force=True)
        bridge.ingest_run(pr_m03a, raw_answer=_ver_json("all_verified"), session_id="sess-pr-1")
        gate_m03a = tasks.check_complete_live(self.folder, tid_m03a)
        self.assertFalse(gate_m03a["can_complete"], msg="PR verify MUST NOT erase legacy TR rework_needed!")
        self.assertTrue(any("TR:tech" in b and "rework_needed" in b for b in gate_m03a["blockers"]))

    def test_09_upgrade_migration_legacy_verdict_and_unborn_subdir_diff(self) -> None:
        # H-01 & M-01: Two legacy project lease files for SAME physical dir MUST preserve BOTH holders, and os.remove OSError MUST fail closed!
        shared_dir = self.root / "shared_target"
        shared_dir.mkdir()
        _write(shared_dir / "x.py", "X = 1\n")
        norm_shared = os.path.realpath(str(shared_dir))
        leg1 = Path(tasks.data_dir()) / "projects" / "legacy-proj-1" / "active_write_leases.json"
        leg2 = Path(tasks.data_dir()) / "projects" / "legacy-proj-2" / "active_write_leases.json"
        _write(leg1, json.dumps({norm_shared: {"run_id": "run-leg-w1", "task_id": "", "role": "FE", "scene": "implement", "folder": norm_shared}}))
        _write(leg2, json.dumps({norm_shared: {"run_id": "run-leg-w2", "task_id": "", "role": "BE", "scene": "implement", "folder": norm_shared}}))
        # M-01: If removing legacy file fails with OSError, release MUST fail closed (not silently succeed!)
        with mock.patch.object(tasks.os, "remove", side_effect=OSError("locked by antivirus")):
            with self.assertRaises(TeamError):
                tasks.release_write_lock(str(shared_dir), "-", "run-leg-w1", "try release")
        # Real release of w1 promotes w2 -> new write on shared_dir is STILL blocked until w2 is released (closes H-01!)
        tasks.release_write_lock(str(shared_dir), "-", "run-leg-w1", "release first legacy holder")
        with self.assertRaises(TeamError):
            bridge.prepare_run(scene_name="implement", folder=str(shared_dir), task_text="must block for w2", role="BE", allow_dirty=True)
        tasks.release_write_lock(str(shared_dir), "-", "run-leg-w2", "release second legacy holder")
        self.assertIsNone(tasks.check_dir_write_lease(str(shared_dir), str(shared_dir)))

        # M-01 & H-01 (no phantom lease on migration cleanup OSError + never delete newly-appeared unread legacy file):
        other_dir = self.root / "other_target"
        other_dir.mkdir()
        _write(other_dir / "y.py", "Y = 1\n")
        leg3 = Path(tasks.data_dir()) / "projects" / "legacy-proj-3" / "active_write_leases.json"
        _write(leg3, json.dumps({norm_shared: {"run_id": "run-leg-w3", "task_id": "", "role": "FE", "scene": "implement", "folder": norm_shared}}))
        with mock.patch.object(tasks.os, "remove", side_effect=OSError("busy")):
            with self.assertRaises(TeamError):
                bridge.prepare_run(scene_name="implement", folder=str(other_dir), task_text="must not leak phantom lease", role="BE", allow_dirty=True)
        # After lock clears, retrying on other_dir MUST succeed (no phantom lease was persisted!)
        p_other = bridge.prepare_run(scene_name="implement", folder=str(other_dir), task_text="retry clean", role="BE", allow_dirty=True)
        bridge.ingest_run(p_other, raw_answer="ok", session_id="sess-other-1")
        tasks.release_write_lock(str(shared_dir), "-", "run-leg-w3", "clean w3")

        # H-01 exact-file SHA guard: (a) file missing at read time is NOT queued for deletion; (b) file replaced with new content before cleanup is NOT deleted!
        leg4 = Path(tasks.data_dir()) / "projects" / "legacy-proj-4" / "active_write_leases.json"
        _write(leg4, json.dumps({norm_shared: {"run_id": "run-leg-w4", "task_id": "", "role": "FE", "scene": "implement", "folder": norm_shared}}))
        st_read = tasks._read_dir_lease_state_unlocked(str(shared_dir))
        # Simulate another process replacing leg4 with a newer lease right before cleanup!
        _write(leg4, json.dumps({norm_shared: {"run_id": "run-leg-w4-replaced", "task_id": "", "role": "BE", "scene": "implement", "folder": norm_shared}}))
        with self.assertRaises(TeamError):
            tasks._write_dir_lease_state_unlocked(str(shared_dir), st_read)
        self.assertTrue(leg4.exists(), msg="Replaced legacy lease file MUST NOT be deleted!")
        # And if a scanned path disappears before open(), it MUST NOT enter _legacy_files!
        vanished = Path(tasks.data_dir()) / "projects" / "legacy-proj-vanished" / "active_write_leases.json"
        with mock.patch.object(tasks, "_legacy_project_lease_files", return_value=[("legacy-proj-vanished", str(vanished))]):
            st_van = tasks._read_dir_lease_state_unlocked(str(shared_dir))
        self.assertEqual(st_van.get("_legacy_files"), [])
        # Clean up leg4 + w4 so subsequent tests start clean
        tasks.release_write_lock(str(shared_dir), "-", "run-leg-w4", "clean w4")
        tasks.release_write_lock(str(shared_dir), "-", "run-leg-w4-replaced", "clean w4 replaced")
        # H-01-2 + BOM + blank JSON checks:
        leg_bom = Path(tasks.data_dir()) / "projects" / "legacy-proj-bom" / "active_write_leases.json"
        leg_bom.parent.mkdir(parents=True, exist_ok=True)
        leg_bom.write_bytes(b"\xef\xbb\xbf" + json.dumps({norm_shared: {"run_id": "run-leg-bom", "task_id": "", "role": "FE", "scene": "implement", "folder": norm_shared}}).encode("utf-8"))
        st_bom = tasks._read_dir_lease_state_unlocked(str(shared_dir))
        self.assertEqual(st_bom["writes"][norm_shared]["run_id"], "run-leg-bom")
        real_open = open
        def _deny_leg_open(path, *a, **kw):
            if os.path.realpath(str(path)) == os.path.realpath(str(leg_bom)):
                raise PermissionError("denied")
            return real_open(path, *a, **kw)
        with mock.patch("builtins.open", side_effect=_deny_leg_open):
            with self.assertRaises(TeamError):
                tasks._write_dir_lease_state_unlocked(str(shared_dir), dict(st_bom))
        tasks.release_write_lock(str(shared_dir), "-", "run-leg-bom", "clean bom")
        leg_blank = Path(tasks.data_dir()) / "projects" / "legacy-proj-blank" / "active_write_leases.json"
        _write(leg_blank, "   \n")
        with self.assertRaises(TeamError):
            tasks._read_dir_lease_state_unlocked(str(shared_dir))
        leg_blank.unlink()
        # Malformed JSON structures ({"writes": []}, mixed flat+writes, non-string run_id=123) MUST be rejected and NOT deleted!
        for bad_name, bad_payload in (
            ("legacy-proj-bad", {"writes": []}),
            ("legacy-proj-mixed", {"writes": {}, norm_shared: {"run_id": "run-mixed", "task_id": ""}}),
            ("legacy-proj-numid", {norm_shared: {"run_id": 123, "task_id": ""}}),
        ):
            leg_bad = Path(tasks.data_dir()) / "projects" / bad_name / "active_write_leases.json"
            _write(leg_bad, json.dumps(bad_payload))
            with self.assertRaises(TeamError):
                tasks._read_dir_lease_state_unlocked(str(shared_dir))
            self.assertTrue(leg_bad.exists())
            leg_bad.unlink()
        # Scan permission error on projects/ MUST fail closed!
        with mock.patch.object(tasks.os, "listdir", side_effect=PermissionError("no list")):
            with self.assertRaises(TeamError):
                tasks._legacy_project_lease_files()
        # Verify legacy cleanup actively HOLDS .project.lock AT THE EXACT MOMENT os.remove runs!
        leg_lk = Path(tasks.data_dir()) / "projects" / "legacy-proj-lk" / "active_write_leases.json"
        _write(leg_lk, json.dumps({norm_shared: {"run_id": "run-leg-lk", "task_id": "", "role": "FE", "scene": "implement", "folder": norm_shared}}))
        st_lk = tasks._read_dir_lease_state_unlocked(str(shared_dir))
        held_locks: set[str] = set()
        held_during_remove: list[set[str]] = []
        real_flock = tasks.file_lock
        real_remove = tasks.os.remove
        @contextlib.contextmanager
        def _spy_lock(p, *a, **kw):
            held_locks.add(os.path.realpath(str(p)))
            try:
                with real_flock(p, *a, **kw):
                    yield
            finally:
                held_locks.discard(os.path.realpath(str(p)))
        def _spy_remove(p, *a, **kw):
            if os.path.realpath(str(p)) == os.path.realpath(str(leg_lk)):
                held_during_remove.append(set(held_locks))
            return real_remove(p, *a, **kw)
        with mock.patch.object(tasks, "file_lock", side_effect=_spy_lock), mock.patch.object(tasks.os, "remove", side_effect=_spy_remove):
            tasks._write_dir_lease_state_unlocked(str(shared_dir), st_lk)
        expected_proj_lock = os.path.realpath(str(leg_lk.parent / ".project.lock"))
        self.assertTrue(held_during_remove and expected_proj_lock in held_during_remove[0])
        tasks.release_write_lock(str(shared_dir), "-", "run-leg-lk", "clean lk")

        # H-02: Legacy TR rework_needed CANNOT be bypassed by PR schema-invalid/blocked run -> PR all_verified!
        tid = self._init_full_two_acs()
        self._complete_reviews_and_qa(tid)
        with tasks.locked_task(self.folder, tid) as (tdir, st, ledger):
            st["review_control"].pop("verify_verdicts_by_role", None)
            st["review_control"]["latest_verify_verdict"] = "rework_needed"
            st.setdefault("role_runs", []).append({
                "run_id": "run-old-tr-rw",
                "scene": "verify",
                "role": "TR",
                "lens": "tech",
                "schema_valid": True,
                "verdict": "rework_needed",
            })
            tasks.save_task(tdir, st, ledger)
        # First: PR returns schema-invalid payload containing verdict="blocked" (creates invalid run in role_runs)
        pr_bad = bridge.prepare_run(scene_name="verify", folder=self.folder, task_text="pr bad schema", task_id=tid, role="PR", lens="product", force=True)
        bridge.ingest_run(pr_bad, raw_answer='{"verdict": "blocked"}', session_id="sess-pr-1")
        pr_pass = bridge.prepare_run(scene_name="verify", folder=self.folder, task_text="pr pass", task_id=tid, role="PR", lens="product", force=True)
        bridge.ingest_run(pr_pass, raw_answer=_ver_json("all_verified"), session_id="sess-pr-1")
        gate_h02 = tasks.check_complete_live(self.folder, tid)
        self.assertFalse(gate_h02["can_complete"], msg="Invalid PR verify -> PR all_verified MUST NOT erase legacy TR rework_needed!")
        self.assertTrue(any("TR:tech" in b and "rework_needed" in b for b in gate_h02["blockers"]))

        # M-02: Unattributed `_legacy` blocking verdict (no role_runs) stays blocked after PR alone, and clears once BOTH PR & TR pass!
        tid_m02 = self._init_full_two_acs()
        self._complete_reviews_and_qa(tid_m02)
        with tasks.locked_task(self.folder, tid_m02) as (tdir, st, ledger):
            st["review_control"].pop("verify_verdicts_by_role", None)
            st["review_control"]["latest_verify_verdict"] = "rework_needed"
            st["role_runs"] = []  # simulate minimal legacy state with no role_runs
            tasks.save_task(tdir, st, ledger)
        pr_m02 = bridge.prepare_run(scene_name="verify", folder=self.folder, task_text="pr", task_id=tid_m02, role="PR", lens="product", force=True)
        bridge.ingest_run(pr_m02, raw_answer=_ver_json("all_verified"), session_id="sess-pr-1")
        self.assertFalse(tasks.check_complete_live(self.folder, tid_m02)["can_complete"])
        tr_m02 = bridge.prepare_run(scene_name="verify", folder=self.folder, task_text="tr", task_id=tid_m02, role="TR", lens="tech", force=True)
        bridge.ingest_run(tr_m02, raw_answer=_ver_json("all_verified"), session_id="sess-tr-1")
        self.assertTrue(tasks.check_complete_live(self.folder, tid_m02)["can_complete"], msg="_legacy MUST clear once all reviewers verify all_verified!")

        # M-03: Unborn-HEAD repo SUBDIRECTORY returns real untracked diff on Windows (uses /dev/null instead of os.devnull='nul')!
        unborn_root = self.root / "unborn_mono"
        unborn_sub = unborn_root / "subpkg"
        unborn_sub.mkdir(parents=True)
        subprocess.run(["git", "-C", str(unborn_root), "init", "-q"], check=True)
        _write(unborn_sub / "hello.py", "GREETING = 'subdir_unborn_ok'\n")
        sub_diff = workspace.collect_scoped_diff(str(unborn_sub))
        self.assertIn("subdir_unborn_ok", sub_diff["diff"])

        # M-04: Corrupted HEAD (symbolic-ref fails OR show-ref returns 128) MUST raise TeamError, NOT fall back to empty tree!
        real_git = workspace._git
        fake_bad_head = subprocess.CompletedProcess(["git"], 128, stdout="", stderr="fatal: corrupted HEAD")
        with mock.patch.object(
            workspace,
            "_git",
            side_effect=lambda f, *a, **kw: fake_bad_head if (a and a[0] in ("rev-parse", "symbolic-ref") and "HEAD" in a) else real_git(f, *a, **kw),
        ):
            with self.assertRaises(TeamError):
                workspace.collect_scoped_diff(self.folder)
        with mock.patch.object(
            workspace,
            "_git",
            side_effect=lambda f, *a, **kw: fake_bad_head if (a and a[0] == "show-ref") else real_git(f, *a, **kw),
        ):
            with self.assertRaises(TeamError):
                workspace.collect_scoped_diff(str(unborn_sub))


if __name__ == "__main__":
    unittest.main()
