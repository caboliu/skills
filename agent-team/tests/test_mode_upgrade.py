"""MU-01..21: upgrade transactions, evidence, session continuity and drift."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import threading
from unittest import mock

from test_mode_selection import ModeFixture
from agent_team import bridge, config, tasks
from agent_team.errors import TeamError
from agent_team.fs_utils import file_lock

AC = {"id": "AC-01", "scenario": "calculate", "expected": "correct"}


class ModeUpgradeTests(ModeFixture):
    def upgrade(self, target="full", **kwargs):
        return tasks.upgrade_task_mode(*self.args, target, "higher risk", **kwargs)

    def cli_upgrade(self, target, *args, reason="risk", code=0):
        return self.cli("task", "upgrade-mode", *self.args, "--to", target, "--reason", reason, *args, code=code)

    def prepare(self, scene="review", role="TR", lens="tech", **kwargs):
        if not self.cfg.exists():
            config.scan_and_setup()
        return bridge.prepare_run(folder=self.folder, task_id=self.args[1], task_text="check", scene_name=scene,
                                  role=role, lens=lens, to_member="antigravity-native", host="antigravity", **kwargs)

    def ingest(self, prep, sid="tr", payload=None):
        if payload is None:
            payload = dict(verdict="pass", lens=prep["lens"], summary="ok",
                           checked_scope=["L1"], unchecked_items=[], issues=[])
        result = bridge.ingest_run(prep, raw_answer=json.dumps(payload), session_id=sid)
        self.assertTrue(result["schema_valid"], result["schema_errors"])
        return result

    def contract(self):
        tasks.update_contract(*self.args, content="spec", summary="v1")
        for role in ("FE", "BE"):
            tasks.confirm_contract_adoption(*self.args, role)

    def evidence(self):
        return tasks.add_evidence(*self.args, ac_ids=["AC-01"], kind="unit_test", summary="OK",
                                  command="python -m unittest", result="passed")["id"]

    def sign(self):
        ev = self.evidence()
        tasks.signoff_ac(*self.args, ac_id="AC-01", reviewer_role="PM", evidence_ids=[ev])
        return ev

    def legacy(self, mode, **overrides):
        self.init(mode, acceptance_criteria=[AC])
        with tasks.locked_task(*self.args) as (tdir, st, ledger):
            st["schema_version"] = "1.1"
            for key in ("mode_version", "mode_selection", "mode_history"):
                del st[key]
            del st["review_control"]["require_independent_review"]
            st["review_control"].update(overrides)
            tasks.save_task(tdir, st, ledger)

    def accepted(self, ev=None):
        rows = [dict(ac_id="AC-01", implemented="yes", runtime_verified="verified",
                     status="passed", evidence_refs=[ev], notes="ok")] if ev else []
        return dict(verdict="accepted", summary="ok", issues=[], requested_evidence=[],
                    residual_risks=[], ac_results=rows)

    def test_mu01_standard_then_full_history_and_independent_versions(self):
        st = self.init("light")
        self.contract()
        for version, target in enumerate(("standard", "full"), 2):
            out = self.upgrade(target)
            self.assertTrue(out["changed"])
            self.assertEqual(out["mode_version"], version)
            self.assertFalse(out["can_complete"])
            self.assertTrue(out["required_actions"])
            cur = self.state()
            self.assertEqual(cur["mode_history"][:-1], st["mode_history"])
            event = cur["mode_history"][-1]
            self.assertEqual((event["from"], event["to"], event["version"]), (st["mode"], target, version))
            self.assertEqual(event["previous_state"], st["state"])
            self.assertEqual((cur["contract"]["version"], cur["requirement_version"]), (1, 1))
            self.assertEqual(cur["mode_selection"], st["mode_selection"])
            st = cur

    def test_mu02_direct_full_cli(self):
        self.init("light")
        result = json.loads(self.cli_upgrade("full", "--expected-mode", "light", "--expected-mode-version", "1").stdout)
        self.assertTrue({"task_id", "previous_mode", "mode", "mode_version", "changed", "dry_run", "state",
                         "required_actions", "invalidated_acs", "invalidated_reviews", "can_complete"} <= result.keys())
        self.assertEqual((result["previous_mode"], result["mode"], result["mode_version"]), ("light", "full", 2))
        rc = self.state()["review_control"]
        self.assertEqual(rc["required_review_roles"], ["PR", "TR"])
        self.assertTrue(rc["require_independent_acceptance"])

    def test_mu03_idempotent_including_after_new_review(self):
        self.init("light")
        self.upgrade()
        self.ingest(self.prepare())
        path = self.tdir / "state.json"
        before = path.read_bytes()
        out = json.loads(self.cli_upgrade("full").stdout)
        self.assertFalse(out["changed"])
        self.assertEqual(out["invalidated_reviews"], [])
        self.assertEqual(path.read_bytes(), before)

    def test_mu04_downgrade_and_invalid_reason(self):
        self.init("full")
        for target in ("standard", "light", "auto"):
            self.cli_upgrade(target, code=1)
        self.cli_upgrade("full", reason="   ", code=1)
        with self.assertRaises(TeamError):
            tasks.upgrade_task_mode(*self.args, "full", "")
        self.assertEqual(len(self.state()["mode_history"]), 1)

    def test_mu05_expected_mode_and_version_conflicts(self):
        self.init("standard")
        self.cli_upgrade("full", "--expected-mode", "light", code=2)
        self.cli_upgrade("full", "--expected-mode-version", "2", code=2)
        self.assertEqual(self.state()["mode"], "standard")

    def test_mu06_preview_no_files_changed_even_with_workspace_edits(self):
        self.init("light", acceptance_criteria=[AC])
        self.sign()
        (self.repo / "code.py").write_text("change", encoding="utf-8")

        def snapshot():
            return {f: (f.read_bytes(), f.stat().st_mtime_ns) for f in self.data.rglob("*") if f.is_file()}

        before = snapshot()
        preview = json.loads(self.cli_upgrade("standard", "--dry-run").stdout)
        self.assertTrue(preview["dry_run"])
        self.assertEqual(snapshot(), before)
        self.assertEqual(preview["invalidated_acs"], ["AC-01"])
        self.assertEqual(self.upgrade("standard"), dict(preview, dry_run=False))
        self.assertEqual(self.state()["code_change_seq"], 1)

    def test_mu07_active_main_leases(self):
        self.init("light")
        for write in (False, True):
            with file_lock(tasks.dir_leases_lock_path()):
                tasks.acquire_dir_lease_unlocked(self.folder, self.folder, write=write, task_id="TASK-999",
                                                 role="BE", scene="implement", run_id="run-main")
            self.cli_upgrade("full", code=2)
            with file_lock(tasks.dir_leases_lock_path()):
                tasks.release_dir_lease_unlocked(self.folder, self.folder, "run-main", write=write)
        with tasks.locked_task(*self.args) as (tdir, st, ledger):
            st["active_write_runs"] = {self.folder: {"run_id": "run-orphan"}}
            tasks.save_task(tdir, st, ledger)
        self.cli_upgrade("full", code=2)
        self.assertEqual(self.state()["mode_version"], 1)

    def test_mu08_isolated_workspace_leases(self):
        self.init("light")
        ws = self.root / "work"
        ws.mkdir()
        with tasks.locked_task(*self.args) as (tdir, st, ledger):
            st["workspaces"]["BE"] = {"work_dir": str(ws)}
            tasks.save_task(tdir, st, ledger)
        for write in (True, False):
            with file_lock(tasks.dir_leases_lock_path()):
                tasks.acquire_dir_lease_unlocked(self.folder, str(ws), write=write, task_id=self.args[1],
                                                 run_id="run-work", role="BE", scene="implement")
            with self.assertRaises(TeamError) as err:
                self.upgrade(dry_run=write)
            self.assertEqual(err.exception.code, 2)
            with file_lock(tasks.dir_leases_lock_path()):
                tasks.release_dir_lease_unlocked(self.folder, str(ws), "run-work", write=write)

    def test_mu09_concurrent_compare_and_upgrade(self):
        self.init("light")
        barrier = threading.Barrier(2)

        def request(target):
            barrier.wait(timeout=10)
            try:
                return self.upgrade(target, expected_mode_version=1)["changed"]
            except TeamError as err:
                return err.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(request, ("standard", "full")), [True, 2])
        self.assertEqual(len(self.state()["mode_history"]), 2)

    def test_mu10_completed_demoted_and_derived_files(self):
        self.init("light")
        tasks.set_task_state(*self.args, "developing")
        tasks.set_task_state(*self.args, "completed")
        tasks.render_delivery_report(*self.args)
        out = self.upgrade()
        self.assertEqual(out["state"], "planning")
        self.assertFalse(out["can_complete"])
        self.assertEqual(self.state()["mode_history"][-1]["previous_state"], "completed")
        self.assertIn("full", (self.tdir / "brief.md").read_text(encoding="utf-8"))
        report = (self.tdir / "result.md").read_text(encoding="utf-8")
        self.assertIn("已过期", report)
        self.assertNotIn("已完成", report)

    def test_mu11_exception_states_and_fixing(self):
        for phase in ("awaiting_auth", "awaiting_decision", "paused", "blocked_env"):
            self.init("light")
            tasks.set_task_state(*self.args, phase)
            self.assertEqual(self.upgrade()["state"], phase)
        self.init("light")
        tasks.ingest_review_issues(*self.args, source_role="TR", source_session="tr",
                                   raw_issues=[dict(title="bug", severity="P0", suggested_owner="BE")])
        tasks.set_task_state(*self.args, "fixing")
        self.assertEqual(self.upgrade()["state"], "fixing")

    def test_mu12_monotonic_requirements_and_custom_roles(self):
        self.init("light", require_independent_acceptance=True,
                  required_review_roles=["QA"], required_contract_roles=["PM"])
        self.upgrade("standard")
        st = self.state()
        self.assertTrue(st["review_control"]["require_independent_acceptance"])
        self.assertEqual(st["review_control"]["required_review_roles"], ["QA"])
        self.assertEqual(set(st["contract"]["required_roles"]), {"PM", "FE", "BE"})
        self.upgrade()
        self.assertEqual(set(self.state()["review_control"]["required_review_roles"]), {"PR", "TR", "QA"})
        self.init("standard", required_review_roles=["PR", "QA"])
        self.upgrade()
        upgraded = self.state()["review_control"]["required_review_roles"]
        direct = self.init("full", required_review_roles=["PR", "QA"])
        self.assertEqual(upgraded, direct["review_control"]["required_review_roles"])
        self.assertEqual(upgraded, ["PR", "QA"])

    def test_mu13_stale_signoff_retains_evidence_for_new_qa_and_completion(self):
        self.init("standard", acceptance_criteria=[AC])
        self.contract()
        ev = self.sign()
        self.ingest(self.prepare())
        self.assertTrue(tasks.check_complete_live(*self.args)["can_complete"])
        old = self.state()
        result = self.upgrade()
        self.assertEqual(result["invalidated_acs"], ["AC-01"])
        self.assertEqual(result["invalidated_reviews"], ["TR:tech"])
        st = self.state()
        ac = st["acceptance"]["AC-01"]
        self.assertEqual((ac["status"], ac["signed_off_by"], ac["active_evidence_ids"]), ("stale", "", []))
        self.assertEqual(ac["signoff_history"][0]["signed_off_by"], "PM")
        self.assertEqual(st["evidence"], old["evidence"])
        with self.assertRaises(TeamError):
            tasks.signoff_ac(*self.args, ac_id="AC-01", reviewer_role="PM", evidence_ids=[ev])
        for role, lens in (("TR", "tech"), ("PR", "product")):
            self.ingest(self.prepare("review", role, lens), "new-" + role.lower())
        qa = self.accepted(ev)
        self.assertFalse(self.ingest(self.prepare("accept", "QA", ""), "qa", qa)["problems"])
        gate = tasks.check_complete_live(*self.args)
        self.assertTrue(gate["can_complete"], gate["blockers"])
        st = self.state()
        for field in ("acceptance_mode_version", "review_records", "verified_mode_version"):
            forged = json.loads(json.dumps(st))
            if field == "verified_mode_version":
                forged["acceptance"]["AC-01"][field] = 1
            else:
                forged["review_control"].pop(field)
            self.assertFalse(tasks.evaluate_completion(forged, {})["can_complete"])

    def test_mu14_negative_ac_results_and_evidence_preserved(self):
        self.init("light", acceptance_criteria=[dict(AC, id=f"AC-0{i}") for i in range(1, 4)])
        tasks.add_evidence(*self.args, ac_ids=["AC-01"], kind="unit_test", summary="regression",
                           command="python -m unittest", result="failed")
        with tasks.locked_task(*self.args) as (tdir, st, ledger):
            for ac, status in zip(st["acceptance"].values(), ("failed", "blocked", "unverified")):
                ac["status"] = status
            tasks.save_task(tdir, st, ledger)
        self.assertFalse(self.upgrade()["invalidated_acs"])
        self.assertEqual(self.state()["acceptance"], st["acceptance"])
        self.assertEqual(self.state()["evidence"], st["evidence"])

    def test_mu15_preserve_budget_blockers_and_requests(self):
        self.init("standard")
        fields = dict(verify_rounds=2, verify_budget=2, invalid_runs=[dict(run_id="run-bad")],
                      unresolved_conflicts={"BE": ["file.py"]}, review_verdicts={"PR:product": "blocked"},
                      verify_verdicts_by_role={"TR:tech": "rework_needed", "PR:product": "blocked"},
                      requested_evidence=["rerun"], requested_evidence_seq=4, requested_evidence_acs=["AC-01"])
        with tasks.locked_task(*self.args) as (tdir, st, ledger):
            st["review_control"].update(fields)
            tasks.save_task(tdir, st, ledger)
        self.upgrade()
        rc = self.state()["review_control"]
        for k, v in fields.items():
            self.assertEqual(rc[k], v)
        with self.assertRaisesRegex(TeamError, "预算"):
            self.prepare("verify")

    def test_mu16_reset_positive_qa_only(self):
        for verdict in ("accepted", "rejected", "blocked", "needs_more_evidence"):
            self.init("standard")
            with tasks.locked_task(*self.args) as (tdir, st, ledger):
                st["review_control"].update(independent_acceptance_done=True,
                                            independent_acceptance_session="qa", acceptance_verdict=verdict)
                tasks.save_task(tdir, st, ledger)
            self.upgrade()
            rc = self.state()["review_control"]
            self.assertFalse(rc["independent_acceptance_done"])
            self.assertEqual(rc["acceptance_verdict"], "" if verdict == "accepted" else verdict)

    def pending_issue(self):
        issue = dict(title="bug", category="new_defect", severity="P0", scope_level="L1", file="order.py",
                     line=1, symbol="", ac_id="", trigger="", actual="", expected="", evidence="test",
                     evidence_type="verified_code", root_cause="", suggested_owner="BE", blocks_delivery=True)
        self.ingest(self.prepare(), "original", dict(verdict="issues_found", lens="tech", summary="bug",
                                                    checked_scope=["L1"], unchecked_items=[], issues=[issue]))
        tasks.update_issue_status(*self.args, "BUG-001", status="fixed_pending_verify")

    def test_mu17_original_reviewer_verifies_without_new_full_review(self):
        self.init("standard")
        self.pending_issue()
        self.upgrade()
        rc = self.state()["review_control"]
        self.assertIn("TR:tech", rc["review_snapshots_by_role"])
        prep = self.prepare("verify", lens="", resume_session="auto")
        self.assertEqual((prep["resume_session"], prep["lens"]), ("original", "tech"))
        payload = dict(verdict="all_verified", summary="fixed", unchecked_items=[], new_issues=[],
                       checked_issues=[dict(issue_id="BUG-001", result="verified_fixed", evidence="unit",
                                            remaining_risk="")])
        self.assertFalse(self.ingest(prep, "original", payload)["problems"])
        st = self.state()
        self.assertEqual(st["issues_ledger"]["issues"][0]["status"], "verified_closed")
        self.assertFalse(st["review_control"]["full_reviews_done"])
        self.assertFalse(st["review_control"]["review_records"])
        self.assertFalse(tasks.check_complete_live(*self.args)["can_complete"])

    def test_mu18_mode_history_and_flags_cannot_be_bypassed(self):
        self.init("light", acceptance_criteria=[AC])
        ev = self.sign()
        self.upgrade()
        original = self.state()
        for group, key, value in [
            ("contract", "required", False), ("contract", "required_roles", []),
            ("review_control", "required_review_roles", ["PR"]),
            ("review_control", "require_independent_review", False),
            ("review_control", "require_independent_acceptance", False),
            (None, "mode_version", 1), (None, "mode", "light"), (None, "mode_history", []),
        ]:
            st = json.loads(json.dumps(original))
            (st[group] if group else st)[key] = value
            with self.assertRaises(TeamError):
                tasks.validate_mode_invariants(st)
            self.assertFalse(tasks.evaluate_completion(st, {})["can_complete"])
        with tasks.locked_task(*self.args) as (tdir, st, ledger):
            st["review_control"]["require_independent_acceptance"] = False
            tasks.save_task(tdir, st, ledger)
        with self.assertRaises(TeamError):
            tasks.signoff_ac(*self.args, ac_id="AC-01", reviewer_role="PM", evidence_ids=[ev])
        prep = self.prepare()
        with self.assertRaises(TeamError):
            self.ingest(prep)
        self.assertFalse(self.state()["review_control"]["full_reviews_done"])

    def test_mu19_legacy_task_and_manifest_then_replay_after_upgrade(self):
        self.init("light")
        with tasks.locked_task(*self.args) as (tdir, st, ledger):
            st["schema_version"] = "1.1"
            for key in ("mode_version", "mode_selection", "mode_history"):
                del st[key]
            tasks.save_task(tdir, st, ledger)
        self.assertTrue(tasks.check_complete_live(*self.args)["can_complete"])
        prep = self.prepare()
        self.assertEqual((prep.pop("mode"), prep.pop("mode_version")), ("light", 1))
        with tasks.locked_task(*self.args) as (tdir, st, ledger):
            st["prepared_runs"][prep["run_id"]] = bridge._prep_digest(prep)
            tasks.save_task(tdir, st, ledger)
        result = self.ingest(prep)
        self.assertFalse(result["problems"])
        self.upgrade()
        self.assertEqual(self.ingest(prep), result)
        st = self.state()
        self.assertEqual((st["schema_version"], st["mode_version"], len(st["mode_history"])), ("1.2", 2, 2))
        self.assertFalse(st["review_control"]["full_reviews_done"])
        self.assertEqual(len(st["role_runs"]), 1)

    def test_mu20_authenticated_drift_and_old_manifest_after_upgrade(self):
        self.init("standard")
        self.upgrade()
        for legacy in (False, True):
            prep = self.prepare()
            self.assertEqual((prep["mode"], prep["mode_version"]), ("full", 2))
            if legacy:
                del prep["mode_version"], prep["mode"]
            else:
                prep.update(mode="standard", mode_version=1)
            # Model a genuine old registration, distinct from digest tampering.
            with tasks.locked_task(*self.args) as (tdir, st, ledger):
                st["prepared_runs"][prep["run_id"]] = bridge._prep_digest(prep)
                tasks.save_task(tdir, st, ledger)
            self.assertIn("模式版本", str(self.ingest(prep)["problems"]))
            rc = self.state()["review_control"]
            self.assertEqual(rc["invalid_runs"][-1]["violation_type"], "drift")
            self.assertFalse(rc["full_reviews_done"])
            self.assertFalse(rc["review_records"])
        qa = self.prepare("accept", "QA", "")
        qa.update(mode="standard", mode_version=1)
        with tasks.locked_task(*self.args) as (tdir, st, ledger):
            st["prepared_runs"][qa["run_id"]] = bridge._prep_digest(qa)
            tasks.save_task(tdir, st, ledger)
        payload = dict(verdict="accepted", summary="ok", issues=[], requested_evidence=[],
                       residual_risks=[], ac_results=[])
        self.assertIn("模式版本", str(self.ingest(qa, "qa", payload)["problems"]))
        self.assertFalse(self.state()["review_control"]["independent_acceptance_done"])
        self.assertFalse(self.state()["sessions"])

    def test_legacy_review_default_and_full_qa_gate(self):
        for mode in ("standard", "full"):
            with self.subTest(mode=mode):
                self.legacy(mode)
                st = self.state()
                self.assertTrue(tasks.validate_mode_invariants(st)["require_independent_review"])
                st["review_control"]["require_independent_review"] = False
                with self.assertRaises(TeamError):
                    tasks.validate_mode_invariants(st)
                self.contract()
                if mode == "standard":
                    self.sign()
                else:
                    ev = self.evidence()
                    with self.assertRaisesRegex(TeamError, "独立业务验收"):
                        tasks.signoff_ac(*self.args, ac_id="AC-01", reviewer_role="PM", evidence_ids=[ev])
                    self.assertFalse(self.ingest(self.prepare("review", "PR", "product"), "pr")["problems"])
                    self.assertFalse(self.ingest(self.prepare("accept", "QA", ""), "qa", self.accepted(ev))["problems"])
                self.assertFalse(tasks.check_complete_live(*self.args)["can_complete"])
                self.assertFalse(self.ingest(self.prepare())["problems"])
                self.assertTrue(tasks.check_complete_live(*self.args)["can_complete"])
                self.assertEqual(self.upgrade()["changed"], mode == "standard")

    def test_public_acceptance_replay_and_mode_drift(self):
        self.init("standard", acceptance_criteria=[AC])
        ev = self.evidence()

        def submit(run, sid, version=None):
            return tasks.apply_acceptance_results(*self.args, qa_role="QA", qa_session=sid,
                                                  acceptance_payload=self.accepted(ev), source_run_id=run,
                                                  source_mode_version=version)

        self.assertEqual(submit("run-old", "qa-old", 1)["verdict"], "accepted")
        self.upgrade()
        before = (self.tdir / "state.json").read_bytes()
        self.assertTrue(submit("run-old", "qa-new")["duplicate_run_ignored"])
        self.assertEqual((self.tdir / "state.json").read_bytes(), before)
        with self.assertRaisesRegex(TeamError, "模式版本"):
            submit("run-drift", "qa-new", 1)
        self.assertEqual(submit("run-reuse", "qa-old", 2)["verdict"], "blocked")
        st = self.state()
        ac, rc = st["acceptance"]["AC-01"], st["review_control"]
        self.assertEqual((ac["status"], ac["verified_mode_version"]), ("stale", 0))
        self.assertEqual(rc["acceptance_mode_version"], 1)
        self.assertFalse(rc["independent_acceptance_done"])

    def test_explicit_resume_cannot_skip_first_diff_or_disguise_old_session(self):
        self.init("standard")
        self.ingest(self.prepare(), "original")
        self.upgrade()
        with mock.patch.object(bridge, "collect_scoped_diff", wraps=bridge.collect_scoped_diff) as diff:
            prep = self.prepare(resume_session="original")
            diff.assert_called_once()
        self.assertTrue(self.ingest(prep, "renamed")["problems"])
        self.assertFalse(self.state()["review_control"]["full_reviews_done"])

    def test_upgrade_session_isolation_and_full_diff(self):
        self.init("standard", acceptance_criteria=[AC])
        self.contract()
        ev = self.sign()
        self.ingest(self.prepare(), "tr-old")
        qa = self.prepare("accept", "QA", "")
        self.ingest(qa, "qa-old", self.accepted(ev))
        self.upgrade()
        self.assertTrue(tasks.apply_acceptance_results(
            *self.args, qa_role="QA", qa_session="qa-new", source_run_id=qa["run_id"],
            acceptance_payload=self.accepted(ev))["duplicate_run_ignored"])
        for scene, role, lens, sid in (("review", "TR", "tech", "tr-new"), ("accept", "QA", "", "qa-new")):
            with mock.patch.object(bridge, "collect_scoped_diff", wraps=bridge.collect_scoped_diff) as diff:
                prep = self.prepare(scene, role, lens, resume_session="auto")
                self.assertEqual(prep["resume_session"], "")
                diff.assert_called_once()
            self.assertFalse(self.ingest(prep, sid, self.accepted(ev) if role == "QA" else None)["problems"])
        self.ingest(self.prepare("review", "PR", "product"), "pr-new")
        st = self.state()
        self.assertTrue(tasks.evaluate_completion(st, {})["can_complete"])
        for kind in ("review", "accept"):
            forged = json.loads(json.dumps(st))
            rc = forged["review_control"]
            if kind == "review":
                rc["full_reviews_done"]["TR:tech"] = rc["review_records"]["TR:tech"]["session_id"] = "tr-old"
            else:
                rc["independent_acceptance_session"] = "qa-old"
            self.assertFalse(tasks.evaluate_completion(forged, {})["can_complete"])
        self.assertTrue(self.ingest(self.prepare(), "tr-old")["problems"])
        self.assertTrue(self.ingest(self.prepare("accept", "QA", ""), "qa-old", self.accepted(ev))["problems"])
        rc = self.state()["review_control"]
        self.assertEqual(rc["full_reviews_done"]["TR:tech"], "tr-new")
        self.assertEqual(rc["independent_acceptance_session"], "qa-new")

    def test_verify_keeps_original_diff_and_infers_missing_lens(self):
        self.init("standard")
        path = self.repo / "order.py"
        path.write_text("total = wrong\n", encoding="utf-8")
        self.pending_issue()
        path.write_text("total = corrected\n", encoding="utf-8")
        self.upgrade()
        self.ingest(self.prepare(), "new")
        current = self.state()["review_control"]["review_snapshots_by_role"]["TR:tech"]
        for missing in (False, True):
            if missing:
                with tasks.locked_task(*self.args) as (tdir, st, ledger):
                    ledger["issues"][0]["source_lens"] = ""
                    tasks.save_task(tdir, st, ledger)
            prep = self.prepare("verify", lens="" if missing else "tech", resume_session="auto")
            self.assertEqual((prep["resume_session"], prep["lens"]), ("original", "tech"))
            prompt = Path(prep["prompt_path"]).read_text(encoding="utf-8")
            self.assertIn("-total = wrong", prompt)
            self.assertIn("+total = corrected", prompt)
        payload = dict(verdict="all_verified", summary="fixed", unchecked_items=[], new_issues=[],
                       checked_issues=[dict(issue_id="BUG-001", result="verified_fixed", evidence="unit",
                                            remaining_risk="")])
        self.assertFalse(self.ingest(prep, "original", payload)["problems"])
        rc = self.state()["review_control"]
        self.assertEqual(rc["review_snapshots_by_role"]["TR:tech"], current)
        self.assertEqual(rc["review_snapshots_by_session"]["TR:tech@new"], current)
        self.assertEqual(rc["full_reviews_done"]["TR:tech"], "new")

    def test_verify_ambiguous_sessions_require_explicit_resume(self):
        self.init("standard")
        self.pending_issue()
        self.upgrade()
        with tasks.locked_task(*self.args) as (tdir, st, ledger):
            ledger["issues"].append(dict(ledger["issues"][0], id="BUG-002", source_session="other"))
            tasks.save_task(tdir, st, ledger)
        with self.assertRaisesRegex(TeamError, "--resume"):
            self.prepare("verify", resume_session="auto")
        self.assertEqual(self.prepare("verify", resume_session="original")["resume_session"], "original")

    def test_light_to_standard_invalidates_qa(self):
        self.init("light")
        self.ingest(self.prepare("accept", "QA", ""), "qa-light", self.accepted())
        self.upgrade("standard")
        rc = self.state()["review_control"]
        self.assertFalse(rc["independent_acceptance_done"])
        self.assertEqual(rc["acceptance_verdict"], "")
        self.assertEqual(rc["independent_acceptance_session"], "qa-light")
        self.assertEqual(tasks.resume_check(*self.args)["mode_version"], 2)

    def test_legacy_same_mode_repairs_only_once(self):
        self.legacy("full", required_review_roles=[], require_independent_acceptance=False)
        path = self.tdir / "state.json"
        before = path.read_bytes()
        self.upgrade(dry_run=True)
        self.assertEqual(before, path.read_bytes())
        out = json.loads(self.cli_upgrade("full").stdout)
        self.assertFalse(out["changed"])
        self.assertTrue(out["repaired"])
        st = self.state()
        self.assertEqual(st["mode_version"], 1)
        self.assertNotIn("mode_history", st)
        self.assertEqual(st["review_control"]["required_review_roles"], ["PR", "TR"])
        self.assertTrue(st["review_control"]["require_independent_review"])
        self.assertTrue(st["review_control"]["require_independent_acceptance"])
        before = path.read_bytes()
        self.assertFalse(self.upgrade().get("repaired"))
        self.assertEqual(before, path.read_bytes())

    def test_boolean_versions_are_not_v1(self):
        self.init("full", acceptance_criteria=[AC])
        self.contract()
        ev = self.evidence()
        self.ingest(self.prepare())
        self.ingest(self.prepare("review", "PR", "product"), "pr")
        self.ingest(self.prepare("accept", "QA", ""), "qa", self.accepted(ev))
        st = self.state()
        self.assertTrue(tasks.evaluate_completion(st, {})["can_complete"])
        rc = st["review_control"]
        for record, key in ((rc, "acceptance_mode_version"), (st["acceptance"]["AC-01"], "verified_mode_version"),
                            (rc["review_records"]["TR:tech"], "mode_version")):
            record[key] = True
            self.assertFalse(tasks.evaluate_completion(st, {})["can_complete"], key)
            record[key] = 1
        with self.assertRaises(TeamError):
            tasks.apply_acceptance_results(*self.args, qa_role="QA", qa_session="qa",
                                           acceptance_payload=self.accepted(ev), source_mode_version=True)

    def test_mu21_atomic_state_precedes_mirrors(self):
        self.init("light")
        before = {f: f.read_bytes() for f in self.tdir.glob("*") if f.is_file()}
        with mock.patch.object(tasks, "write_json_atomic", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.upgrade()
        self.assertEqual({f: f.read_bytes() for f in before}, before)
        with mock.patch.object(tasks, "write_text_atomic", side_effect=OSError("busy")), mock.patch.object(tasks, "say") as say:
            self.assertTrue(self.upgrade()["changed"])
            self.assertIn("brief.md", str(say.call_args))
        self.assertEqual(self.state()["mode_version"], 2)

    def test_unupgraded_missing_source_lens_verify_resume(self):
        self.init("standard")
        self.pending_issue()
        with tasks.locked_task(*self.args) as (tdir, st, ledger):
            ledger["issues"][0]["source_lens"] = ""
            tasks.save_task(tdir, st, ledger)
        prep = self.prepare("verify", lens="", resume_session="auto")
        self.assertEqual((prep["lens"], prep["resume_session"]), ("tech", "original"))

    def test_same_session_multi_lens_snapshots_stay_isolated(self):
        self.init("standard")
        path = self.repo / "order.py"
        path.write_text("total = wrong\n", encoding="utf-8")
        self.pending_issue()
        path.write_text("total = fixed\n", encoding="utf-8")
        self.ingest(self.prepare("review", "TR", "cross"), "original")
        prep = self.prepare("verify", "TR", "tech", resume_session="auto")
        prompt = Path(prep["prompt_path"]).read_text(encoding="utf-8")
        self.assertIn("-total = wrong", prompt)
        self.assertIn("+total = fixed", prompt)

    def test_upgraded_acceptance_rejects_omitted_source_mode_version(self):
        self.init("standard", acceptance_criteria=[AC])
        self.contract()
        ev = self.evidence()
        self.upgrade()
        with self.assertRaisesRegex(TeamError, "source_mode_version"):
            tasks.apply_acceptance_results(*self.args, qa_role="QA", qa_session="qa-fresh",
                                           acceptance_payload=self.accepted(ev), source_run_id="run-unversioned")

    def test_upgraded_first_review_ignores_narrowing_diff_base(self):
        self.init("standard")
        self.ingest(self.prepare(), "tr-old")
        self.upgrade()
        with mock.patch.object(bridge, "collect_scoped_diff", wraps=bridge.collect_scoped_diff) as diff:
            bridge.prepare_run(scene_name="review", folder=str(self.repo), task_text="review",
                               task_id=self.args[1], role="TR", lens="tech", diff_base="main")
            diff.assert_called_once()
            self.assertIsNone(diff.call_args.kwargs.get("diff_base"))
