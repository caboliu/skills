"""MS-01..10: configuration, policy resolution and task initialization."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

from git_fixture import fixture_directory

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from agent_team import config, tasks
from agent_team.constants import MODE_RANK, VALID_MODES, VALID_MODE_POLICIES
from agent_team.errors import TeamError


class ModeFixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(fixture_directory()))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.folder = str(self.repo)
        self.cfg = self.root / "config.json"
        self.data = self.root / "data"
        self.enterContext(mock.patch.dict(os.environ, {
            "AGENT_TEAM_CONFIG": str(self.cfg), "AGENT_TEAM_DATA": str(self.data),
            "GIT_CEILING_DIRECTORIES": str(self.root), "TEMP": str(self.root), "TMP": str(self.root),
        }))
        for key in ("AGENT_TEAM_ACTIVE", "AGENT_CAST_ACTIVE"):
            os.environ.pop(key, None)

    def cli(self, *args, code=0):
        proc = subprocess.run([sys.executable, str(SCRIPTS / "team.py"), *args],
                              capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(proc.returncode, code, proc.stderr)
        return proc

    def init(self, mode=None, **kwargs):
        result = tasks.init_task(self.folder, title="test", requirement="implement", mode=mode, **kwargs)
        self.tdir = Path(result["task_dir"])
        self.args = self.folder, result["task_id"]
        return result["state"]

    def state(self):
        return tasks.load_task(*self.args)[1]


class ModeSelectionTests(ModeFixture):
    def cli_init(self, *args, **kwargs):
        return self.cli("task", "init", self.folder, "--title", "t", "--requirement", "r", *args, **kwargs)

    def test_ms01_fresh_config_and_missing_file(self):
        self.assertEqual(VALID_MODES, ("light", "standard", "full"))
        self.assertEqual(VALID_MODE_POLICIES, ("auto", *VALID_MODES))
        self.assertEqual(MODE_RANK, {"light": 1, "standard": 2, "full": 3})
        self.assertEqual(config.default_config()["settings"]["default_mode"], "auto")
        st = self.init()
        self.assertEqual(st["mode"], "standard")
        self.assertEqual(st["mode_selection"]["requested"], "auto")
        self.assertEqual(st["mode_selection"]["source"], "fallback")
        self.assertFalse(self.cfg.exists())
        config.scan_and_setup()
        self.assertEqual(config.load_config()["settings"]["default_mode"], "auto")

    def test_ms02_all_saved_policies_and_show(self):
        for policy in VALID_MODE_POLICIES:
            with self.subTest(policy=policy):
                self.cli("mode", policy)
                self.assertIn(policy, self.cli("show").stdout)
                view = json.loads(self.cli("show", "--json").stdout)
                self.assertEqual(view["config"]["settings"]["default_mode"], policy)
                self.assertEqual(view["cli_fallback_mode"], "standard" if policy == "auto" else None)
                st = self.init()
                self.assertEqual(st["mode"], "standard" if policy == "auto" else policy)
                self.assertEqual(st["mode_selection"]["source"], "fallback" if policy == "auto" else "config")

    def test_ms03_legacy_light_warning_and_explicit_confirmation(self):
        old = json.dumps({"settings": {"default_mode": "light", "other": 42}})
        self.cfg.write_text(old, encoding="utf-8")
        self.assertIn("standard", self.cli("show").stdout)
        proc = self.cli_init()
        self.assertIn("team.py mode light", proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(out["mode"], "standard")
        self.assertEqual(out["mode_selection"]["requested"], "light")
        self.assertEqual(out["mode_selection"]["source"], "fallback")
        self.assertEqual(self.cfg.read_text(encoding="utf-8"), old)
        self.cli("mode", "light")
        self.assertEqual(config.load_config()["settings"]["other"], 42)
        proc = self.cli_init()
        self.assertNotIn("警告", proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["mode"], "light")

    def test_ms04_explicit_mode_overrides_defaults(self):
        config.set_default_mode("full")
        for mode in VALID_MODES:
            st = self.init(mode)
            self.assertEqual(st["mode"], mode)
            self.assertEqual(st["mode_selection"]["source"], "explicit")
        self.assertEqual(json.loads(self.cli_init("--mode", "light").stdout)["mode"], "light")

    def test_ms05_explicit_auto_falls_back(self):
        config.set_default_mode("light")
        out = json.loads(self.cli_init("--mode", "auto").stdout)
        self.assertEqual(out["mode"], "standard")
        self.assertTrue(out["mode_selection"]["reason"])
        self.assertEqual(out["mode_selection"], self.init("auto")["mode_selection"])

    def test_ms06_pm_auto_audit_and_json_response(self):
        out = json.loads(self.cli_init("--mode", "full", "--mode-source", "pm_auto",
                                       "--mode-reason", "  cross module  ").stdout)
        self.assertEqual(set(out), {"task_id", "task_dir", "mode", "mode_version", "mode_selection", "state"})
        self.assertEqual(out["mode_selection"], dict(requested="full", source="pm_auto", reason="cross module"))
        st = tasks.load_task(self.folder, out["task_id"])[1]
        self.assertEqual(st["schema_version"], "1.2")
        self.assertEqual(st["mode_version"], 1)
        self.assertEqual(st["mode_selection"], out["mode_selection"])
        self.assertEqual(st["mode_history"], [{"version": 1, "from": None, "to": "full",
                                               "reason": "cross module", "at": st["created_at"]}])

    def test_ms07_invalid_pm_request_and_unknown_source(self):
        for mode, reason in [(None, "risk"), ("auto", "risk"), ("full", "  ")]:
            with self.assertRaises(TeamError):
                self.init(mode, mode_source="pm_auto", mode_reason=reason)
        self.cli_init("--mode-source", "pm_auto", "--mode", "full", code=1)
        with self.assertRaises(TeamError):
            self.init("light", mode_source="unknown")
        self.assertFalse(self.data.exists())

    def test_caller_cannot_forge_engine_mode_source(self):
        for source, mode in (("config", "light"), ("fallback", "standard"),
                             ("explicit", None), ("explicit", "auto"), ("pm_auto", None), ("pm_auto", "auto")):
            with self.subTest(source=source, mode=mode):
                with self.assertRaises(TeamError) as err:
                    self.init(mode, mode_source=source, mode_reason="risk")
                self.assertEqual(err.exception.code, 1)
                args = ("--mode", mode) if mode else ()
                self.cli_init(*args, "--mode-source", source, "--mode-reason", "risk", code=1)
        self.assertFalse(self.data.exists())

    def test_ms08_invalid_config_or_policy(self):
        for bad in ("", "other", None, 1, []):
            self.cfg.write_text(json.dumps({"settings": {"default_mode": bad}}), encoding="utf-8")
            with self.assertRaises(TeamError) as cm:
                self.init()
            self.assertEqual(cm.exception.code, 1)
        self.assertIn("default_mode", self.cli_init(code=1).stderr)
        self.assertEqual(self.init("standard")["mode"], "standard")
        with self.assertRaises(TeamError):
            config.set_default_mode("bad")
        with self.assertRaises(TeamError):
            self.init("bad")

    def test_ms09_invalid_actual_modes_fail_closed(self):
        st = self.init("light")
        self.assertTrue(tasks.evaluate_completion(st, {})["can_complete"])
        for mode in ("auto", "", None, "unexpected", []):
            self.assertFalse(tasks.evaluate_completion(dict(st, mode=mode), {})["can_complete"])
            with self.assertRaises(TeamError):
                tasks.save_task(str(self.tdir), dict(st, mode=mode))
        self.assertEqual(self.state()["mode"], "light")
        del st["mode"]
        self.assertFalse(tasks.evaluate_completion(st, {})["can_complete"])

    def test_ms10_python_cannot_weaken_requirements(self):
        for roles in ([], ["PR"], ["PR", "pr"]):
            st = self.init("full", required_contract_roles=[], required_review_roles=roles,
                           require_independent_acceptance=False)
            self.assertEqual(set(st["contract"]["required_roles"]), {"FE", "BE"})
            rc = st["review_control"]
            self.assertTrue(rc["require_independent_acceptance"])
            self.assertEqual(set(rc["required_review_roles"]), {"PR", "TR"})
        custom = self.init("full", required_review_roles=["pr", "qa"])
        self.assertEqual(custom["review_control"]["required_review_roles"], ["PR", "QA"])
        self.assertEqual(self.init("standard", required_contract_roles=["PM"])["contract"]["required_roles"],
                         ["PM", "FE", "BE"])
        with self.assertRaises(TeamError):
            self.init("full", required_review_roles=["PR", "BE"])
