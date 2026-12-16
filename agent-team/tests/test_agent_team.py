#!/usr/bin/env python3
"""Comprehensive unit and integration tests for Agent Team (AC-01 through AC-24)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")
TEAM_PY = os.path.join(SCRIPTS, "team.py")
sys.path.insert(0, SCRIPTS)

from agent_team.adapters import evaluate_acp_permission
from git_fixture import fixture_directory, load_fixture_head
from agent_team.bridge import execute_cli_run, ingest_run, prepare_run
from agent_team.config import add_member, configure_role, load_config, scan_and_setup
from agent_team.errors import TeamError
from agent_team.fs_utils import build_child_env, redact_secrets
from agent_team.schema_utils import compute_issue_fingerprint, parse_and_validate_structured_output
from agent_team.tasks import (
    add_evidence,
    confirm_contract_adoption,
    evaluate_completion,
    init_task,
    load_task,
    render_delivery_report,
    resume_check,
    set_task_state,
    update_contract,
    update_issue_status,
)
from agent_team.workspace import (
    capture_baseline,
    check_file_ownership,
    cleanup_isolated_workspace,
    collect_scoped_diff,
    create_isolated_workspace,
    integrate_isolated_workspace,
)


def _init_git_repo(folder: str) -> None:
    subprocess.run(["git", "-C", folder, "init", "-q"], check=True)
    subprocess.run(["git", "-C", folder, "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", folder, "config", "user.name", "Test"], check=True)


def _load_baseline(folder: str) -> None:
    subprocess.run(["git", "-C", folder, "add", "-A"], check=True)
    load_fixture_head(folder)


def _write(path: str, content: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)


class AgentTeamTestCase(unittest.TestCase):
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

        _init_git_repo(self.repo_dir)
        _write(os.path.join(self.repo_dir, "backend", "inventory.py"), "def receive(qty):\n    return qty\n")
        _write(os.path.join(self.repo_dir, "frontend", "receipt.ts"), "export const remaining = (a: number, b: number) => a - b;\n")
        _write(os.path.join(self.repo_dir, "legacy", "export.py"), "def export_sales():\n    return 'legacy_bug'\n")
        _load_baseline(self.repo_dir)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._orig_env)

    def _create_mock_codex(self, behavior: str = "review_issues") -> str:
        script = os.path.join(self.tmp_root, f"mock_codex_{behavior}.py")
        code = f"""import json, os, sys
args = sys.argv[1:]
prompt = sys.stdin.read()
out_path = ""
if "-o" in args:
    out_path = args[args.index("-o") + 1]
is_resume = "resume" in args
sandbox = ""
if "-s" in args:
    sandbox = args[args.index("-s") + 1]
for i, a in enumerate(args):
    if a == "-c" and i + 1 < len(args) and args[i + 1].startswith("sandbox_mode="):
        sandbox = args[i + 1].split("=", 1)[1].strip('"')

behavior = {behavior!r}
if behavior == "fail":
    sys.stderr.write("simulated quota error\\n")
    sys.exit(2)

if behavior == "rogue_write":
    with open("rogue.txt", "w", encoding="utf-8") as f:
        f.write("mutated")

if behavior == "review_issues":
    payload = {{
        "verdict": "issues_found",
        "lens": "tech",
        "summary": "Found P0 duplicate submit bug and unrelated L4 legacy bug",
        "checked_scope": ["backend/inventory.py"],
        "unchecked_items": [],
        "issues": [
            {{
                "title": "重复提交导致库存翻倍",
                "category": "new_defect",
                "severity": "P0",
                "scope_level": "L1",
                "file": "backend/inventory.py",
                "line": 2,
                "symbol": "receive",
                "ac_id": "AC-02",
                "trigger": "相同幂等键提交两次",
                "actual": "库存累加两次",
                "expected": "幂等拒绝重复入库",
                "evidence": "backend/inventory.py:2 无幂等校验",
                "evidence_type": "verified_code",
                "root_cause": "missing idempotency key check in receive",
                "suggested_owner": "BE",
                "blocks_delivery": True
            }},
            {{
                "title": "原有销售导出字段错误",
                "category": "legacy_issue",
                "severity": "P2",
                "scope_level": "L4",
                "file": "legacy/export.py",
                "line": 1,
                "symbol": "export_sales",
                "ac_id": "",
                "trigger": "导出销售单",
                "actual": "字段旧值",
                "expected": "字段新值",
                "evidence": "legacy/export.py:1 历史代码",
                "evidence_type": "verified_code",
                "root_cause": "legacy export field",
                "suggested_owner": "UNASSIGNED",
                "blocks_delivery": False
            }}
        ]
    }}
elif behavior == "verify_fixed_with_noise":
    payload = {{
        "verdict": "all_verified",
        "summary": "BUG-001 fixed; also noticed minor unrelated P2 style",
        "checked_issues": [
            {{
                "issue_id": "BUG-001",
                "result": "verified_fixed",
                "evidence": "Idempotency guard verified in receive()",
                "remaining_risk": "none"
            }}
        ],
        "new_issues": [
            {{
                "title": "无关辅助函数命名建议",
                "category": "new_defect",
                "severity": "P2",
                "scope_level": "L4",
                "file": "legacy/export.py",
                "line": 1,
                "symbol": "export_sales",
                "ac_id": "",
                "trigger": "阅读代码",
                "actual": "命名一般",
                "expected": "更清晰",
                "evidence": "legacy/export.py:1",
                "evidence_type": "verified_code",
                "root_cause": "naming",
                "caused_by_fix": False,
                "violates_ac": False,
                "blocks_core_flow": False,
                "suggested_owner": "UNASSIGNED"
            }}
        ],
        "unchecked_items": []
    }}
elif behavior == "verify_still_broken":
    payload = {{
        "verdict": "rework_needed",
        "summary": "BUG-001 still broken",
        "checked_issues": [
            {{
                "issue_id": "BUG-001",
                "result": "still_broken",
                "evidence": "Still doubles inventory",
                "remaining_risk": "high"
            }}
        ],
        "new_issues": [],
        "unchecked_items": []
    }}
elif behavior == "accept_pass":
    payload = {{
        "verdict": "accepted",
        "summary": "All ACs verified with real evidence",
        "ac_results": [
            {{
                "ac_id": "AC-01",
                "implemented": "yes",
                "runtime_verified": "verified",
                "status": "passed",
                "evidence_refs": ["EV-001"],
                "notes": "Verified batch receipt"
            }},
            {{
                "ac_id": "AC-02",
                "implemented": "yes",
                "runtime_verified": "verified",
                "status": "passed",
                "evidence_refs": ["EV-001"],
                "notes": "Verified idempotency"
            }}
        ],
        "requested_evidence": [],
        "issues": [],
        "residual_risks": ["Two legacy issues recorded out-of-scope"]
    }}
else:
    payload = {{"verdict": "pass", "sandbox": sandbox, "is_resume": is_resume}}

text = json.dumps(payload, ensure_ascii=False)
if out_path:
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(text)
print(json.dumps({{"type": "thread.started", "thread_id": args[-2] if is_resume else "codex-sess-" + behavior}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": text}}}}))
"""
        _write(script, code)
        return script

    def _create_mock_agy(self) -> str:
        script = os.path.join(self.tmp_root, "mock_agy.py")
        code = """import json, sys
args = sys.argv[1:]
conv = "agy-conv-001"
if "--conversation" in args:
    conv = args[args.index("--conversation") + 1]
model = args[args.index("--model") + 1] if "--model" in args else "default"
has_sandbox = "--sandbox" in args
print(json.dumps({"conversation_id": conv, "response": f"agy ok model={model} sandbox={has_sandbox}"}))
"""
        _write(script, code)
        return script

    def _create_mock_acp(self) -> str:
        script = os.path.join(self.tmp_root, "mock_acp.py")
        code = """import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"agentCapabilities": {"loadSession": True}}}
        print(json.dumps(resp), flush=True)
    elif method == "session/new":
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "acp-sess-1", "configOptions": []}}
        print(json.dumps(resp), flush=True)
    elif method == "session/prompt":
        # Ask for forbidden edit permission, then allowed read permission
        print(json.dumps({
            "jsonrpc": "2.0", "id": 901, "method": "session/request_permission",
            "params": {
                "toolCall": {"kind": "edit", "title": "write backend/inventory.py"},
                "options": [{"optionId": "allow", "kind": "allow_once"}, {"optionId": "deny", "kind": "reject_once"}]
            }
        }), flush=True)
        ans1 = json.loads(sys.stdin.readline())
        denied_ok = (ans1.get("result", {}).get("outcome", {}).get("optionId") == "deny")
        print(json.dumps({
            "jsonrpc": "2.0", "id": 902, "method": "session/request_permission",
            "params": {
                "toolCall": {"kind": "read", "title": "read backend/inventory.py"},
                "options": [{"optionId": "allow", "kind": "allow_once"}, {"optionId": "deny", "kind": "reject_once"}]
            }
        }), flush=True)
        ans2 = json.loads(sys.stdin.readline())
        allowed_ok = (ans2.get("result", {}).get("outcome", {}).get("optionId") == "allow")
        print(json.dumps({
            "jsonrpc": "2.0", "method": "session/update",
            "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"ACP_OK denied_edit={denied_ok} allowed_read={allowed_ok}"}}}
        }), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}}), flush=True)
"""
        _write(script, code)
        return script

    def test_01_setup_roles_and_independent_config(self) -> None:
        cfg, _, _ = scan_and_setup()
        self.assertIn("antigravity-native", cfg["members"])
        self.assertTrue(os.path.isfile(self.cfg_path))
        add_member("mock-gpt", "codex", [sys.executable, self._create_mock_codex()], model="gpt-6.3-astra", effort="high")
        rc = configure_role("TR", member="mock-gpt", model="gpt-6.3-astra", effort="high")
        self.assertEqual(rc["member"], "mock-gpt")
        loaded = load_config()
        self.assertEqual(loaded["roles"]["TR"]["model"], "gpt-6.3-astra")

    def test_02_secret_redaction_and_env_filtering(self) -> None:
        os.environ["DATABASE_URL"] = "postgres://user:pass@prod/db"
        os.environ["AWS_SECRET_ACCESS_KEY"] = "topsecret"
        child = build_child_env()
        self.assertNotIn("DATABASE_URL", child)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", child)
        self.assertEqual(child["AGENT_TEAM_ACTIVE"], "1")
        self.assertIn("PATH", child)

        dirty_text = "API_KEY=super_secret_123\nAuthorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9\nsk-1234567890abcdefghijklmno"
        clean = redact_secrets(dirty_text)
        self.assertNotIn("super_secret_123", clean)
        self.assertNotIn("eyJhbGciOiJIUzI1Ni", clean)
        self.assertNotIn("sk-1234567890", clean)

    def test_03_scoped_diff_excludes_preexisting_dirty_and_env_files(self) -> None:
        # Preexisting user dirty file before task init
        _write(os.path.join(self.repo_dir, "legacy", "export.py"), "def export_sales():\n    return 'user_wip'\n")
        _write(os.path.join(self.repo_dir, ".env"), "SECRET_KEY=do_not_leak_123456\n")
        baseline = capture_baseline(self.repo_dir)

        # Task-introduced change
        _write(os.path.join(self.repo_dir, "backend", "inventory.py"), "def receive(qty):\n    return qty * 2\n")
        info = collect_scoped_diff(self.repo_dir, baseline=baseline, exclude_preexisting=True)
        self.assertIn("backend/inventory.py", info["diff"])
        self.assertNotIn("user_wip", info["diff"])
        self.assertNotIn("do_not_leak_123456", info["diff"])
        self.assertIn(".env", info["skipped_sensitive"])
        self.assertIn("legacy/export.py", info["excluded_preexisting"])

    def test_04_file_ownership_and_worktree_integration_with_conflict_detection(self) -> None:
        own = check_file_ownership(
            ["frontend/receipt.ts", "backend/inventory.py", "legacy/export.py"],
            owned_globs=["frontend/**"],
            excluded_globs=["legacy/**"],
        )
        self.assertEqual(own["allowed"], ["frontend/receipt.ts"])
        self.assertEqual(own["outside_owned"], ["backend/inventory.py"])
        self.assertEqual(own["excluded_violations"], ["legacy/export.py"])

        # Isolated git worktree lifecycle
        _write(os.path.join(self.repo_dir, "shared_dirty.txt"), "needed_context")
        ws_root = os.path.join(self.data_root, "worktrees")
        ws = create_isolated_workspace(self.repo_dir, ws_root, "TASK-001", "BE", sync_dirty_files=["shared_dirty.txt"])
        self.assertTrue(os.path.isfile(os.path.join(ws["work_dir"], "shared_dirty.txt")))

        # Edit backend file in worktree
        _write(os.path.join(ws["work_dir"], "backend", "inventory.py"), "def receive(qty, key):\n    return qty\n")

        # Simulate conflict: target file modified independently in main repo
        _write(os.path.join(self.repo_dir, "backend", "inventory.py"), "def receive(qty):\n    return qty + 99\n")
        res_conflict = integrate_isolated_workspace(ws, owned_globs=["backend/**"])
        self.assertEqual(res_conflict["status"], "conflicts")
        self.assertEqual(len(res_conflict["conflicts"]), 1)
        # Ensure original user modification was NOT overwritten!
        with open(os.path.join(self.repo_dir, "backend", "inventory.py"), encoding="utf-8") as f:
            self.assertIn("qty + 99", f.read())

        # Restore target to clean HEAD, then integrate cleanly
        subprocess.run(["git", "-C", self.repo_dir, "checkout", "--", "backend/inventory.py"], check=True)
        res_ok = integrate_isolated_workspace(ws, owned_globs=["backend/**"])
        self.assertEqual(res_ok["status"], "integrated")
        self.assertEqual(res_ok["applied"], ["backend/inventory.py"])
        cleanup_isolated_workspace(ws)
        self.assertFalse(os.path.exists(ws["work_dir"]))

    def test_05_acp_read_only_permission_enforcement(self) -> None:
        self.assertFalse(evaluate_acp_permission({"kind": "edit", "title": "edit app.py"}, write_allowed=False, exec_allowed=False))
        self.assertFalse(evaluate_acp_permission({"kind": "execute", "title": "git commit -m x"}, write_allowed=True, exec_allowed=True))
        self.assertTrue(evaluate_acp_permission({"kind": "read", "title": "read app.py"}, write_allowed=False, exec_allowed=False))

        scan_and_setup()
        add_member("mock-acp", "acp", [sys.executable, self._create_mock_acp()])
        res = execute_cli_run(
            scene_name="ask",
            folder=self.repo_dir,
            task_text="Check inventory.py",
            role="BE",
            to_member="mock-acp",
        )
        self.assertIn("denied_edit=True", res["answer"])
        self.assertIn("allowed_read=True", res["answer"])
        self.assertTrue(any("已拦截超权限请求" in p for p in res["problems"]))

    def test_06_reverse_call_agy_adapter(self) -> None:
        scan_and_setup()
        add_member("antigravity", "agy", [sys.executable, self._create_mock_agy()], model="gemini-4-neon-high")
        res = execute_cli_run(
            scene_name="ask",
            folder=self.repo_dir,
            task_text="Review product flow",
            role="FE",
            to_member="antigravity",
        )
        self.assertEqual(res["session_id"], "agy-conv-001")
        self.assertIn("sandbox=True", res["answer"])
        self.assertIn("gemini-4-neon-high", res["answer"])

    def test_07_full_end_to_end_lifecycle_and_deterministic_gate(self) -> None:
        scan_and_setup()
        add_member("codex-review", "codex", [sys.executable, self._create_mock_codex("review_issues")], model="gpt-6.3-astra", effort="high")
        add_member("codex-verify", "codex", [sys.executable, self._create_mock_codex("verify_fixed_with_noise")], model="gpt-6.3-astra", effort="medium")
        add_member("codex-qa", "codex", [sys.executable, self._create_mock_codex("accept_pass")], model="gpt-6.3-astra", effort="high")

        # 1. Init Full Task
        init_res = init_task(
            self.repo_dir,
            title="采购分批入库",
            requirement="支持采购订单分批入库并防止重复提交导致库存翻倍",
            mode="full",
            in_scope=["backend/inventory.py", "frontend/receipt.ts"],
            out_of_scope=["legacy/export.py"],
            business_rules=["禁止超量入库", "同一幂等键不可重复累加库存"],
            acceptance_criteria=[
                {"id": "AC-01", "scenario": "分批入库", "expected": "剩余数量准确", "watch_scope": ["frontend/**"]},
                {"id": "AC-02", "scenario": "重复提交", "expected": "不重复增加库存", "watch_scope": ["backend/**"]},
            ],
            role_ownership={
                "FE": {"owned": ["frontend/**"], "excluded": ["legacy/**"]},
                "BE": {"owned": ["backend/**"], "excluded": ["legacy/**"]},
            },
        )
        tid = init_res["task_id"]

        # 2. Contract v1 + adoption
        update_contract(self.repo_dir, tid, "POST /api/receipt {order_id, qty, idempotency_key}", "v1 init", author_role="PM")
        confirm_contract_adoption(self.repo_dir, tid, "BE", 1)
        confirm_contract_adoption(self.repo_dir, tid, "FE", 1)

        # 3. Native Subagent two-phase bridge for FE (prepare -> edit -> ingest)
        fe_prep = prepare_run(scene_name="implement", folder=self.repo_dir, task_text="实现前端入库页", task_id=tid, role="FE")
        self.assertEqual(fe_prep["engine"], "native")
        _write(os.path.join(self.repo_dir, "frontend", "receipt.ts"), "export const remaining = (a: number, b: number) => Math.max(0, a - b);\n")
        fe_res = ingest_run(fe_prep, raw_answer="完成前端自检", session_id="ag-fe-conv-1")
        self.assertEqual(fe_res["problems"], [])
        self.assertEqual(fe_res["changed_files"], ["frontend/receipt.ts"])

        # 4. Native read-only Subagent PR review via bridge (prepare -> ingest)
        pr_prep = prepare_run(scene_name="review", folder=self.repo_dir, task_text="产品评审", task_id=tid, role="PR", lens="product")
        pr_json = json.dumps({
            "verdict": "pass",
            "lens": "product",
            "summary": "Frontend UX looks good",
            "checked_scope": ["frontend/receipt.ts"],
            "unchecked_items": [],
            "issues": [],
        })
        pr_res = ingest_run(pr_prep, raw_answer=pr_json, session_id="ag-pr-conv-2")
        self.assertTrue(pr_res["schema_valid"])
        self.assertEqual(pr_res["problems"], [])

        # 5. Independent Codex TR review finds P0 + L4 legacy issue
        tr_res = execute_cli_run(
            scene_name="review",
            folder=self.repo_dir,
            task_text="技术评审",
            task_id=tid,
            role="TR",
            lens="tech",
            to_member="codex-review",
        )
        self.assertTrue(tr_res["schema_valid"])
        self.assertEqual(len(tr_res["ingestion"]["added_active"]), 1)  # BUG-001 (P0)
        self.assertEqual(len(tr_res["ingestion"]["deferred_or_out_of_scope"]), 1)  # BUG-002 (L4 legacy)

        # Gate must BLOCK completion while BUG-001 is open
        _, st, ledger = load_task(self.repo_dir, tid)
        gate_before = evaluate_completion(st, ledger)
        self.assertFalse(gate_before["can_complete"])
        self.assertTrue(any("BUG-001" in b for b in gate_before["blockers"]))

        # Developer cannot close BUG-001 directly without verifier
        with self.assertRaises(TeamError):
            update_issue_status(self.repo_dir, tid, "BUG-001", status="verified_closed")

        # 6. Developer fixes BUG-001 -> fixed_pending_verify
        _write(os.path.join(self.repo_dir, "backend", "inventory.py"), "def receive(qty, seen, key):\n    if key in seen: return 0\n    seen.add(key)\n    return qty\n")
        update_issue_status(self.repo_dir, tid, "BUG-001", status="fixed_pending_verify", fix_summary="Added idempotency check")

        # Gate STILL blocks because BUG-001 is fixed_pending_verify
        _, st, ledger = load_task(self.repo_dir, tid)
        self.assertFalse(evaluate_completion(st, ledger)["can_complete"])

        # 7. Targeted verify round closes BUG-001 and filters unrelated P2 noise to deferred!
        ver_res = execute_cli_run(
            scene_name="verify",
            folder=self.repo_dir,
            task_text="复核 BUG-001",
            task_id=tid,
            role="TR",
            to_member="codex-verify",
            resume_session="auto",
        )
        self.assertTrue(ver_res["schema_valid"])
        self.assertEqual(ver_res["ingestion"]["updated_issues"], ["BUG-001"])
        self.assertEqual(len(ver_res["ingestion"]["new_issues"]["added_active"]), 0)
        self.assertEqual(len(ver_res["ingestion"]["new_issues"]["deferred_or_out_of_scope"]), 1)

        # 8. Record real runtime evidence bound to code snapshot
        add_evidence(
            self.repo_dir,
            tid,
            ac_ids=["AC-01", "AC-02"],
            kind="e2e",
            summary="Executed batch receipt and duplicate submit API tests; inventory ledger matched.",
            command="pytest tests/test_receipt.py",
            result="passed",
        )

        # 9. Independent QA acceptance (fresh session != review/dev)
        qa_res = execute_cli_run(
            scene_name="accept",
            folder=self.repo_dir,
            task_text="独立验收采购分批入库",
            task_id=tid,
            role="QA",
            to_member="codex-qa",
        )
        self.assertTrue(qa_res["schema_valid"])
        self.assertEqual(qa_res["ingestion"]["verdict"], "accepted")

        # 10. Deterministic completion gate MUST NOW PASS!
        _, st, ledger = load_task(self.repo_dir, tid)
        gate_final = evaluate_completion(st, ledger)
        self.assertTrue(gate_final["can_complete"], msg=f"Unexpected blockers: {gate_final['blockers']}")
        self.assertEqual(gate_final["delivery_status"], "已完成")
        set_task_state(self.repo_dir, tid, "completed")
        report = render_delivery_report(self.repo_dir, tid)
        self.assertIn("交付结论：已完成", report)
        self.assertIn("范围外历史问题 | 1", report)

        # 11. Verify selective watch_scope AC invalidation on resume!
        _write(os.path.join(self.repo_dir, "frontend", "receipt.ts"), "export const remaining = (a: number, b: number) => a - b; // tweak\n")
        resumed = resume_check(self.repo_dir, tid)
        self.assertIn("AC-01", resumed["newly_stale_acs"])
        self.assertNotIn("AC-02", resumed["newly_stale_acs"])  # Backend AC stays valid!
        self.assertFalse(resumed["completion_gate"]["can_complete"])

    def test_08_verify_budget_deadlock_and_contract_mismatch_block(self) -> None:
        scan_and_setup()
        add_member("codex-review", "codex", [sys.executable, self._create_mock_codex("review_issues")])
        add_member("codex-broken", "codex", [sys.executable, self._create_mock_codex("verify_still_broken")])

        tid = init_task(
            self.repo_dir,
            title="预算与契约测试",
            requirement="测试复核预算与契约失配",
            mode="standard",
            review_verify_budget=2,
        )["task_id"]

        update_contract(self.repo_dir, tid, "v1", "init", author_role="PM")
        confirm_contract_adoption(self.repo_dir, tid, "FE", 1)
        update_contract(self.repo_dir, tid, "v2", "add field", author_role="BE")
        # FE still on v1 -> gate must flag contract version mismatch!
        _, st, ledger = load_task(self.repo_dir, tid)
        gate = evaluate_completion(st, ledger)
        self.assertTrue(any("接口契约版本不一致" in b for b in gate["blockers"]))

        execute_cli_run(scene_name="review", folder=self.repo_dir, task_text="review", task_id=tid, role="TR", to_member="codex-review")
        r1 = execute_cli_run(scene_name="verify", folder=self.repo_dir, task_text="verify1", task_id=tid, role="TR", to_member="codex-broken")
        self.assertEqual(r1["ingestion"]["deadlocks"], [])
        r2 = execute_cli_run(scene_name="verify", folder=self.repo_dir, task_text="verify2", task_id=tid, role="TR", to_member="codex-broken")
        # 2nd round no progress triggers deadlock detection!
        self.assertIn("BUG-001", r2["ingestion"]["deadlocks"])
        self.assertTrue(r2["ingestion"]["budget_reached"])

        # 3rd round without --force must be blocked by budget!
        with self.assertRaises(TeamError) as ctx:
            prepare_run(scene_name="verify", folder=self.repo_dir, task_text="verify3", task_id=tid, role="TR", to_member="codex-broken")
        self.assertIn("预算上限", str(ctx.exception))

    def test_09_readonly_violation_cooldown_and_recursion_guard(self) -> None:
        scan_and_setup()
        add_member("codex-rogue", "codex", [sys.executable, self._create_mock_codex("rogue_write")])
        add_member("codex-fail", "codex", [sys.executable, self._create_mock_codex("fail")])

        # Rogue write in read-only scene is caught by post-snapshot guard
        res = execute_cli_run(scene_name="ask", folder=self.repo_dir, task_text="readonly test", role="BE", to_member="codex-rogue")
        self.assertTrue(any("只读场景触发写保护告警" in p for p in res["problems"]))

        # Failure triggers cooldown blocking immediate retry
        with self.assertRaises(TeamError):
            execute_cli_run(scene_name="ask", folder=self.repo_dir, task_text="fail test", role="BE", to_member="codex-fail")
        with self.assertRaises(TeamError) as ctx:
            prepare_run(scene_name="ask", folder=self.repo_dir, task_text="retry", role="BE", to_member="codex-fail")
        self.assertIn("防重试冷却", str(ctx.exception))

        # Recursion guard exits with code 5
        env = dict(os.environ, AGENT_TEAM_ACTIVE="1")
        proc = subprocess.run([sys.executable, TEAM_PY, "show"], env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 5)

        # CLI add-evidence --command must not collide with top-level subparser dest="command"
        tid = init_task(self.repo_dir, title="CLI证据测试", requirement="验证CLI参数", mode="standard")["task_id"]
        proc_ev = subprocess.run(
            [
                sys.executable,
                TEAM_PY,
                "task",
                "add-evidence",
                self.repo_dir,
                tid,
                "--ac",
                "AC-01",
                "--kind",
                "unit_test",
                "--command",
                "pytest -q",
                "--summary",
                "all passed",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(proc_ev.returncode, 0, msg=proc_ev.stderr)
        self.assertIn("pytest -q", proc_ev.stdout)

    def test_10_schema_validator_and_fingerprint(self) -> None:
        bad_obj, errs = parse_and_validate_structured_output('{"verdict": "pass"}', "review")
        self.assertTrue(len(errs) > 0)
        fp1 = compute_issue_fingerprint({"file": "backend\\inventory.py", "symbol": "receive", "category": "new_defect", "ac_id": "ac-02", "root_cause": "missing idempotency check"})
        fp2 = compute_issue_fingerprint({"file": "backend/inventory.py", "symbol": "receive", "category": "new_defect", "ac_id": "AC-02", "root_cause": "idempotency check missing"})
        self.assertEqual(fp1, fp2)


if __name__ == "__main__":
    unittest.main()
