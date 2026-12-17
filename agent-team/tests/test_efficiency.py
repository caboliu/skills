"""V1.2 routing, task contracts, scoped review lifecycle, metrics and installation."""
import contextlib
import io
import json
from pathlib import Path
import sys
from unittest import mock

from test_mode_selection import ModeFixture
from test_final_hardening import review, verify
from agent_team import adapters, bridge, config, tasks
from agent_team.errors import TeamError
import sync_skill


class EfficiencyTests(ModeFixture):
    def setUp(self):
        super().setUp()
        cfg = config.default_config()
        for name, kind in (("antigravity-native", "native"), ("codex", "codex"),
                           ("antigravity", "agy"), ("claude", "claude")):
            cfg["members"][name] = {"cmd": [sys.executable], "kind": kind}
        config.save_config(cfg)

    def prep(self, scene, **kwargs):
        return bridge.prepare_run(scene_name=scene, folder=self.folder, task_text="test",
                                  task_id=self.args[1] if hasattr(self, "args") else None, **kwargs)

    def ingest(self, p, payload, sid):
        r = bridge.ingest_run(p, raw_answer=json.dumps(payload), session_id=sid)
        self.assertFalse(r["problems"], r["problems"])
        self.assertGreaterEqual(r["snapshot_sec"], 0)
        return r

    def test_role_model_does_not_bind_transport(self):
        self.cli("role", "PR", "--model", "default")
        self.assertEqual(self.prep("review", role="PR", host="codex")["member"], "antigravity")
        config.configure_role("PR", model="custom-gemini")
        p = self.prep("review", role="PR", host="codex")
        self.assertEqual((p["engine"], p["model"]), ("cli", "custom-gemini"))
        self.assertEqual(self.prep("review", role="PR", host="antigravity")["engine"], "native")
        config.configure_role("BE", model="custom-gpt")
        self.assertEqual(self.prep("ask", host="codex")["model"], "custom-gpt")
        config.configure_role("BE", model="default")
        for scene in ("ask", "plan"):
            self.assertEqual(self.prep(scene, host="codex")["member"], "antigravity")

    def test_reject_native_outside_host_without_leases(self):
        self.init("light")
        first = self.prep("implement", role="FE", host="antigravity")
        self.ingest(first, "ok", "fe")
        for kw in (dict(resume_session="auto"), dict(to_member="antigravity-native")):
            with self.assertRaisesRegex(TeamError, "原生"):
                self.prep("implement", role="FE", host="codex", **kw)
            self.assertFalse(self.state().get("active_write_runs"))
            self.assertFalse(tasks.check_dir_write_lease(self.folder, self.folder))
        resumed = self.prep("implement", role="FE", host="antigravity", resume_session="auto")
        self.assertEqual(resumed["resume_session"], "fe")
        self.ingest(resumed, "ok", "fe")

    def test_successful_cli_probe_clears_only_own_failure(self):
        import argparse
        import team
        args = argparse.Namespace(member="codex", folder=self.folder, model=None, effort=None)
        for key in ("codex", "antigravity"):
            config.note_member_failure(key, "test")
        with mock.patch.object(team, "dispatch_cli_member", return_value={"answer": "正常"}), \
                contextlib.redirect_stdout(io.StringIO()):
            team.cmd_test(args)
        self.assertEqual(set(config.load_runtime_state()["failed"]), {"antigravity"})
        self.assertEqual(self.prep("ask", host="antigravity")["member"], "codex")

    def test_explicit_binding_and_reset(self):
        config.configure_role("BE", member="codex", effort="high")
        config.configure_role("BE", model="default")
        self.assertEqual(self.prep("ask", host="codex")["member"], "codex")
        self.cli("role", "BE", "--auto")
        self.assertEqual(self.prep("ask", host="codex")["member"], "antigravity")
        self.assertEqual(config.load_config()["roles"]["BE"]["effort"], "high")
        with self.assertRaises(TeamError):
            config.configure_role("BE", engine="native")

    def test_engine_mapping_and_conflicts(self):
        self.cli("role", "PR", "--engine", "cli")
        for host in ("antigravity", "codex"):
            p = self.prep("review", host=host, role="PR")
            self.assertEqual((p["member"], p["engine"]), ("antigravity", "cli"))
        config.configure_role("PR", engine="native")
        self.assertEqual(self.prep("review", host="antigravity", role="PR")["engine"], "native")
        with self.assertRaises(TeamError):
            self.prep("review", host="codex", role="PR")
        with self.assertRaises(TeamError):
            config.configure_role("PR", member="antigravity-native", engine="cli")

    def test_codex_npm_child_has_own_identity_and_readonly_sandbox(self):
        marker = "CODEX_WINDOWS_REGISTERED_CORE"
        for cmd in ("codex.CMD", "codex.exe"):
            with mock.patch.dict("os.environ", {marker: "host"}), mock.patch.object(
                adapters, "_run_subprocess", return_value=(0, '{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}')
            ) as run:
                adapters.call_codex({"cmd": [cmd]}, model="", effort="", folder=self.folder, prompt="test",
                                    write=False, exec_allowed=False, resume=None, schema_path=None,
                                    images=[], log=io.StringIO(), deadline=1)
                argv = run.call_args.args[0]
                self.assertEqual(argv[argv.index("-s") + 1], "read-only")
                self.assertEqual(marker in run.call_args.kwargs["env"], cmd == "codex.exe")

    def test_legacy_engine_flag_and_missing_explicit_cli(self):
        cfg = config.load_config()
        cfg["roles"]["PR"].update(engine="cli", pinned=True, model="custom")
        config.save_config(cfg)
        p = self.prep("review", host="codex", role="PR")
        self.assertEqual((p["member"], p["model"]), ("antigravity", "custom"))
        del cfg["members"]["antigravity"]
        config.save_config(cfg)
        with self.assertRaises(TeamError):
            self.prep("review", host="codex", role="FE", to_member="antigravity")

    def test_unassigned_review_only(self):
        self.assertEqual(self.prep("review", host="codex")["member"], "antigravity")
        self.assertEqual(self.prep("review", host="antigravity")["member"], "codex")
        for kw in (dict(role="TR"), dict(lens="tech"), dict(model="gpt"), dict(to_member="codex")):
            self.assertEqual(self.prep("review", host="codex", **kw)["member"], "codex")
        self.init("light")
        self.assertEqual(self.prep("review", host="codex")["member"], "codex")

    def test_unavailable_agy_and_cooldown(self):
        cfg = config.load_config()
        for reason in ("missing", "failed", "cooldown"):
            cfg["members"]["antigravity"]["cmd"] = ["missing-123.exe" if reason == "missing" else sys.executable]
            cfg["tested"]["antigravity"] = {"answers": reason != "failed"}
            config.save_config(cfg)
            if reason == "cooldown":
                config.note_member_failure("antigravity", "recent failure")
            with self.assertRaises(TeamError):
                self.prep("review", host="codex", role="PR")
            self.assertEqual(self.prep("ask", host="codex")["member"], "claude")

    def test_replay_before_lens_check(self):
        self.init("light")
        for lens in ("tech", "cross"):
            self.ingest(self.prep("review", role="TR", lens=lens), review(lens), "tr")
        p = self.prep("verify", role="TR", lens="cross", resume_session="auto")
        self.ingest(p, verify(), "tr")
        args = dict(verifier_role="TR", verifier_session="tr", verify_payload=verify())
        for lens in ("", "unknown", "cross"):
            replay = tasks.apply_verify_results(*self.args, **args, lens=lens, source_run_id=p["run_id"])
            self.assertTrue(replay["duplicate_run_ignored"])
        with self.assertRaises(TeamError):
            tasks.apply_verify_results(*self.args, **args, lens="", source_run_id="fresh")
        self.assertEqual(self.state()["review_control"]["verify_rounds"], 1)

    def test_cross_review_stale_message(self):
        self.init("light", cross_review=True)
        self.ingest(self.prep("review", role="PR", lens="cross"), review("cross"), "pr")
        (self.repo / "order.py").write_text("changed", encoding="utf-8")
        gate = tasks.check_complete_live(*self.args)
        self.assertFalse(gate["can_complete"])
        messages = " ".join(gate["blockers"])
        self.assertNotIn("尚未完成 PR", messages)
        self.assertIn("尚未完成 TR", messages)
        self.assertIn("PR:cross 需针对性增量复核", messages)

    def test_safe_migration(self):
        legacy = config.load_config()
        legacy["version"] = "1.1"
        legacy["roles"]["BE"]["effort"] = "high"
        legacy["members"]["codex"]["effort"] = "high"
        legacy["custom"] = {"preserve": True}
        config.save_config(legacy)
        before = self.cfg.read_bytes()
        self.assertIn("roles.BE", self.cli("setup", "--migrate", "--reset-effort", "roles.BE").stdout)
        saved = json.loads(self.cfg.read_text(encoding="utf-8"))
        self.assertEqual(saved["version"], "1.2")
        self.assertEqual(saved["roles"]["BE"]["effort"], "")
        self.assertEqual(saved["members"]["codex"]["effort"], "high")
        self.assertEqual(saved["custom"], legacy["custom"])
        self.assertEqual([p.read_bytes() for p in self.root.glob("config.json.*.bak")], [before])
        self.cli("setup", "--migrate")
        self.assertEqual(len(list(self.root.glob("config.json.*.bak"))), 1)
        self.assertEqual(json.loads(self.cfg.read_text(encoding="utf-8")), saved)

    def test_legacy_setup_preserves_explicit_preferences(self):
        cfg = config.load_config()
        cfg["version"] = "1.1"
        cfg["roles"]["BE"]["effort"] = "high"
        cfg["members"]["codex"]["effort"] = "medium"
        config.save_config(cfg)
        self.assertIn("roles.BE", self.cli("setup").stdout)
        self.assertEqual(config.load_config()["roles"]["BE"]["effort"], "high")
        old = self.cfg.read_bytes()
        self.cli("setup", "--migrate", "--reset-effort", "members.codex", code=1)
        self.assertEqual(self.cfg.read_bytes(), old)
        self.cli("setup", "--migrate")
        self.assertEqual(config.load_config()["roles"]["BE"]["effort"], "high")

    def test_host_and_member_precedence(self):
        for host, scene, target in (("codex", "ask", "antigravity"), ("antigravity", "plan", "codex"),
                                    ("claude", "ask", "codex")):
            p = self.prep(scene, host=host)
            self.assertEqual(p["member"], target)
            self.ingest(p, "ok", "a")
        self.assertEqual(self.prep("plan", host="codex", to_member="codex")["member"], "codex")
        self.assertEqual(self.prep("plan", host="codex", model="pinned")["member"], "codex")
        self.assertEqual(self.prep("review", role="PR", host="codex")["member"], "antigravity")
        self.assertEqual(self.prep("review", role="PR", host="antigravity")["engine"], "native")
        config.configure_role("BE", member="codex", effort="high")
        p = self.prep("ask", host="codex")
        self.assertEqual((p["member"], p["effort"]), ("codex", "high"))
        self.assertEqual(self.prep("ask", effort="low")["effort"], "low")
        self.assertFalse(self.data.joinpath("projects").exists() and list(self.data.glob("projects/*/tasks/*/state.json")))

    def test_scene_defaults_and_light_development(self):
        for name in ("ask", "plan", "implement", "verify", "review", "accept"):
            s = bridge.scene_of(name)
            route = config.resolve_role_target(config.load_config(), s["role"], scene_default_effort=s["effort"])
            self.assertEqual(route["effort"], "medium" if name in ("ask", "verify") else "high")
        self.init("light")
        p = self.prep("implement")
        self.assertEqual(p["effort"], "medium")
        self.ingest(p, "ok", "dev")
        self.assertEqual(self.prep("implement", effort="high")["effort"], "high")

    def test_members_persist_across_hosts(self):
        self.init("light")
        self.ingest(self.prep("ask", host="codex"), "ok", "session")
        with self.assertRaisesRegex(TeamError, "不匹配"):
            self.prep("ask", resume_session="auto", to_member="claude")
        p = self.prep("ask", host="antigravity", resume_session="auto")
        self.assertEqual((p["member"], p["resume_session"]), ("antigravity", "session"))
        self.assertFalse(self.state()["review_control"]["invalid_runs"])

    def test_contract_none_shared_and_upgrade(self):
        self.init("standard", contract_scope="none")
        self.assertFalse(self.state()["contract"]["required"])
        tasks.upgrade_task_mode(*self.args, "full", "risk")
        req = tasks.validate_mode_invariants(self.state())
        self.assertFalse(req["require_contract"])
        self.assertTrue(req["require_independent_acceptance"])
        tasks.update_contract(*self.args, "v1", "now shared", parties=["BE", "PM"])
        tasks.update_contract(*self.args, "v2", "extend", parties=["FE"])
        st = self.state()
        self.assertEqual(set(st["contract"]["required_roles"]), {"FE", "BE", "PM"})
        st["contract_scope"] = "none"
        with self.assertRaises(TeamError):
            tasks.validate_mode_invariants(st)
        for parties in ([], ["BE"], ["FE", "fe"], ["bad", "FE"]):
            with self.assertRaises(TeamError):
                self.init("light", contract_scope="shared", contract_parties=parties)

    def test_light_auto_contract_requires_signoff(self):
        self.init("light")
        self.cli("task", "contract", *self.args, "v1")
        gate = lambda: tasks.check_complete_live(*self.args)["can_complete"]
        self.assertFalse(gate())
        self.assertEqual(self.state()["contract_scope"], "shared")
        self.assertEqual(self.state()["contract"]["required_roles"], ["FE", "BE"])
        legacy = self.state()
        legacy.pop("contract_scope")
        legacy.pop("contract_parties")
        legacy["contract"]["required_roles"] = []
        self.assertFalse(tasks.evaluate_completion(legacy, legacy["issues_ledger"])["can_complete"])
        tasks.confirm_contract_adoption(*self.args, "FE")
        self.assertFalse(gate())
        tasks.confirm_contract_adoption(*self.args, "BE")
        self.assertTrue(gate())
        tasks.update_contract(*self.args, "v2", "bump")
        self.assertFalse(gate())
        self.init("light")
        tasks.update_contract(*self.args, "v1", "custom", parties=["PM", "BE"])
        tasks.update_contract(*self.args, "v2", "keep custom")
        self.assertEqual(self.state()["contract"]["required_roles"], ["PM", "BE"])

    def test_cross_review_cli_and_report(self):
        row = json.loads(self.cli("task", "init", self.folder, "--mode", "light", "--title", "small",
                                  "--requirement", "change", "--contract-scope", "none", "--cross-review").stdout)
        self.args = self.folder, row["task_id"]
        gate = lambda: tasks.check_complete_live(*self.args)["can_complete"]
        self.assertFalse(gate())
        self.ingest(self.prep("review", role="PR", lens="cross"), review("cross"), "pr")
        self.ingest(self.prep("review", role="TR", lens="tech"), review("tech"), "tr")
        self.assertFalse(gate())
        self.ingest(self.prep("review", role="TR", lens="cross"), review("cross"), "tr")
        self.assertTrue(gate())
        tasks.set_task_state(*self.args, "completed")
        self.assertIn("completed_at", self.state())
        self.assertIn("审计快照", tasks.render_delivery_report(*self.args))
        (self.repo / "order.py").write_text("changed", encoding="utf-8")
        self.assertFalse(gate())
        self.assertNotIn("completed_at", self.state())

    def test_scoped_verify_budget_concurrency_resume_and_replay(self):
        self.init("light", review_verify_budget=1)
        for role, lens, sid in (("TR", "tech", "t"), ("PR", "cross", "p"), ("TR", "cross", "t")):
            self.ingest(self.prep("review", role=role, lens=lens), review(lens), sid)
        for role, lens, sid in (("TR", "tech", "t"), ("PR", "cross", "p"), ("TR", "cross", "t")):
            p = self.prep("verify", role=role, lens=lens, resume_session="auto")
            first = self.ingest(p, verify(), sid)
            self.assertEqual(first, self.ingest(p, verify(), sid))
            with self.assertRaisesRegex(TeamError, "预算"):
                self.prep("verify", role=role, lens=lens, resume_session="other")
        with self.assertRaisesRegex(TeamError, "视角"):
            self.prep("verify", role="TR", lens="business")
        self.assertEqual(self.state()["review_control"]["verify_rounds"], 3)
        tasks.upgrade_task_mode(*self.args, "standard", "risk")
        with self.assertRaisesRegex(TeamError, "预算"):
            self.prep("verify", role="TR", lens="tech", resume_session="auto")

    def test_old_unallocated_budget(self):
        rc = {"verify_rounds": 2}
        self.assertEqual(tasks.verify_usage(rc, "PR", "cross"), 2)
        rc.update(verify_rounds=3, verify_counts={"TR:tech": 1})
        self.assertEqual(tasks.verify_usage(rc, "PR", "cross"), 2)
        self.assertEqual(tasks.verify_usage(rc, "TR", "tech"), 3)

    def test_sync_preview_changed_files_only_rollback_and_idempotence(self):
        install = self.root / "install/agent-team"
        backup = self.root / "backup"
        original = sync_skill.install
        def fail(src, dst, expected):
            if dst.name == "SKILL.md" and dst.parent == install:
                raise OSError("test rollback")
            original(src, dst, expected)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertGreater(sync_skill.sync([install], backup, False), 0)
            self.assertFalse(install.exists())
            with mock.patch.object(sync_skill, "install", fail), self.assertRaises(OSError):
                sync_skill.sync([install], backup, True)
            self.assertFalse((install / "LICENSE").exists())
            sync_skill.sync([install], self.root / "two", True)
            self.assertEqual(sync_skill.sync([install], self.root / "three", False), 0)
            p = install / "README.md"
            p.write_text("custom", encoding="utf-8")
            (install / "SKILL.md").write_text("---\nname: agent-team\n---", encoding="utf-8")
            with mock.patch.object(sync_skill, "install", fail), self.assertRaises(OSError):
                sync_skill.sync([install], self.root / "four", True)
            self.assertEqual(p.read_text(encoding="utf-8"), "custom")
            self.assertFalse((install / "tests").exists())
