#!/usr/bin/env python3
"""Agent Team CLI: Multi-model collaborative engineering orchestrator.

Commands:
  setup                                 Scan local AI CLIs & initialize ~/.config/agent-team/config.json
  show [--me <host>] [--json]           Display configured members, roles, scenes, and global rules
  reset                                 Clear config and runtime state (preserves tasks and custom scenes)
  member <name> <kind> <cmd...> [...]   Register or update a custom CLI/ACP member
  role <PM|FE|BE|PR|TR|QA> [...]        Configure a role's member, model, effort, or engine
  mode <auto|light|standard|full>       Set default collaboration policy
  models <member>                       List available models for supported members
  test <member>                         Run isolated probe against a specific CLI member

  run <scene> <folder> <task_or_file>   Execute a CLI/ACP scene with guardrails & structured ingestion
  prepare <scene> <folder> <task>       Prepare pre-snapshot & Context Pack (for native subagents)
  ingest <prep_json> <output_or_file>   Audit post-snapshot, validate schema & record native subagent run

  task init|upgrade-mode|list|status|resume|set-state|update-requirement|contract|adopt-contract|add-ac|add-evidence|signoff-ac|issue|resolve-invalid|release-write-lock|check-complete|report
  workspace create|integrate|cleanup|clear-legacy-conflicts
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
from typing import Any

_SCRIPTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from agent_team.adapters import dispatch_cli_member, normalize_launch_cmd
from agent_team.bridge import execute_cli_run, ingest_run, prepare_run
from agent_team.config import (
    add_member,
    config_lock_path,
    config_path,
    configure_role,
    high_overrides,
    migrate_config,
    data_dir,
    default_mode_policy,
    detect_host,
    load_config,
    newest_path,
    note_member_success,
    runtime_state_path,
    save_config,
    scan_and_setup,
    set_default_mode,
)
from agent_team.constants import CALLER_MODE_SOURCES, RECURSION_MARK, VALID_MODE_POLICIES, VALID_MODES, VERSION
from agent_team.errors import TeamError, say
from agent_team.fs_utils import build_child_env, file_lock, read_json, read_text_utf8, utc_now_iso
from agent_team.scenes import list_scenes
from agent_team.tasks import (
    add_acceptance_criteria,
    add_evidence,
    check_complete_live,
    clear_legacy_conflicts,
    confirm_contract_adoption,
    dir_leases_lock_path,
    evaluate_completion,
    has_active_dir_leases_unlocked,
    init_task,
    list_tasks,
    load_task,
    locked_task,
    release_write_lock,
    render_delivery_report,
    resolve_invalid_run,
    resume_check,
    save_task,
    set_task_state,
    signoff_ac,
    sync_workspace_staleness,
    update_contract,
    update_issue_status,
    update_requirement,
    upgrade_task_mode,
)
from agent_team.workspace import (
    cleanup_isolated_workspace,
    create_isolated_workspace,
    inspect_workspace_unintegrated,
    integrate_isolated_workspace,
    load_custom_snapshot_ignores,
)


def _read_arg_or_file(value: str) -> str:
    expanded = os.path.expanduser(value)
    if os.path.isfile(expanded):
        return read_text_utf8(expanded)
    return value


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def cmd_setup(args: argparse.Namespace) -> None:
    if args.migrate:
        backup = migrate_config(args.reset_effort)
        if backup:
            print(f"配置已升级至 1.2，备份位于 {backup}")
            if args.reset_effort:
                print("已清除 high 覆盖：" + ", ".join(args.reset_effort))
        else:
            print("配置已是 1.2，无需迁移。")
        return
    if args.reset_effort:
        raise TeamError("--reset-effort 须与 --migrate 一起使用。", 1)
    cfg, discovered, repaired = scan_and_setup()
    if cfg["version"] == "1.1":
        print("已保留旧版配置。可用 setup --migrate 备份并更新配置版本。")
        overrides = high_overrides(cfg)
        if overrides:
            print("以下 high 会覆盖场景默认值：" + ", ".join(overrides))
            print("仅在需要清除时追加 --reset-effort <项名>，可重复指定。")
    print(f"Agent Team {VERSION} 初始化完成（配置：{config_path()}，任务数据：{data_dir()}）")
    print("\n已发现/注册成员：")
    for name, m in cfg["members"].items():
        tags = []
        if name in discovered:
            tags.append("新增")
        if name in repaired:
            tags.append("已修复路径")
        tag_s = f" [{', '.join(tags)}]" if tags else ""
        print(f"- {name} ({m['kind']}): {m.get('label', name)}{tag_s}")
    print("\n默认角色分工：")
    for r, rc in cfg["roles"].items():
        print(f"- {r}: engine={rc['engine']}, member={rc['member']}, model={rc['model'] or 'default'}, effort={rc['effort'] or 'default'}")
    rules = cfg["settings"].get("global_rules_paths") or []
    print("\n检测到的全局规范：" + (", ".join(rules) if rules else "无"))


def cmd_show(args: argparse.Namespace) -> None:
    cfg = load_config(required=False)
    host = detect_host(cfg, args.me)
    scenes = list_scenes()
    policy, legacy_light = default_mode_policy(cfg["settings"])
    fallback = "standard" if policy == "auto" or legacy_light else None
    if args.json:
        _print_json({"host": host, "config": cfg, "scenes": scenes, "cli_fallback_mode": fallback})
        return
    print(f"Agent Team {VERSION} | 当前宿主：{host or '未识别'} | 默认模式策略：{policy}")
    if fallback:
        print(f"无 PM 判定上下文时 CLI 回退模式：{fallback}")
    if legacy_light:
        print("旧配置 light 未显式确认，如需保持 light，请重新执行 team.py mode light")
    print(f"配置路径：{config_path()}")
    print(f"数据目录：{data_dir()}")
    try:
        custom_dirs, custom_globs = load_custom_snapshot_ignores()
    except TeamError:
        custom_dirs, custom_globs = [], []
    if custom_dirs or custom_globs:
        print(
            "自定义快照忽略："
            + (f"dirs={', '.join(custom_dirs)}" if custom_dirs else "dirs=无")
            + " | "
            + (f"globs={', '.join(custom_globs)}" if custom_globs else "globs=无")
        )
    print("\n【成员列表】")
    for name, m in cfg["members"].items():
        t = cfg["tested"].get(name)
        st = "已验证可用" if (t and t.get("answers")) else "未探活（按需直接使用）"
        print(f"- {name} ({m['kind']}): {m.get('label', name)} | 模型={m.get('model') or '默认'} | 深度={m.get('effort') or '默认'} | {st}")
    print("\n【团队角色】")
    for r, rc in cfg["roles"].items():
        print(f"- {r} ({rc.get('name', r)}): engine={rc['engine']} -> {rc['member']} (model={rc.get('model') or 'default'}, effort={rc.get('effort') or 'default'})")
    print("\n【核心动作场景】")
    for sc in scenes:
        lenses = f" | 视角: {', '.join(sc['lenses'])}" if sc["lenses"] else ""
        schema = f" | schema: {sc['schema']}" if sc["schema"] else ""
        print(f"- {sc['id']}「{sc['name']}」: {'可写' if sc['write'] else '只读'}{lenses}{schema} — {sc['gist']}")


def cmd_reset(_args: argparse.Namespace) -> None:
    with file_lock(config_lock_path()):
        for p in (config_path(), runtime_state_path()):
            if os.path.exists(p):
                os.remove(p)
    print(f"已重置配置与运行状态（保留任务记录目录 {data_dir()} 与自定义场景）。")


def cmd_member(args: argparse.Namespace) -> None:
    entry = add_member(
        args.name,
        args.kind,
        args.cmd,
        model=args.model or "",
        effort=args.effort or "",
        env_file=args.env_file or "",
        short=args.short or "",
        label=args.label or "",
    )
    print(f"已登记成员 {args.name}：{json.dumps(entry, ensure_ascii=False)}")


def cmd_role(args: argparse.Namespace) -> None:
    updated = configure_role(
        args.role,
        auto=args.auto,
        member=args.member,
        model=args.model,
        effort=args.effort,
        engine=args.engine,
    )
    print(f"角色 {args.role.upper()} 已更新：{json.dumps(updated, ensure_ascii=False)}")


def cmd_mode(args: argparse.Namespace) -> None:
    set_default_mode(args.mode)
    print(f"默认协作模式已设为：{args.mode}")


def cmd_models(args: argparse.Namespace) -> None:
    cfg = load_config(required=True)
    if args.member not in cfg["members"]:
        raise TeamError(f"成员 {args.member!r} 不存在", 1)
    m = cfg["members"][args.member]
    if m["kind"] == "native":
        print("原生 Subagent 继承或由 Antigravity 宿主模型配置管理（默认 Gemini 4 Neon）。")
        return
    prog = newest_path(m["cmd"][0]) or m["cmd"][0]
    if m["kind"] == "agy":
        subprocess.run(normalize_launch_cmd([prog, "models"]), env=build_child_env(m.get("env_file", "")), timeout=60)
    else:
        print(f"成员 {args.member} ({m['kind']}) 当前配置模型：{m.get('model') or '工具默认'}，深度：{m.get('effort') or '默认'}。")


def cmd_test(args: argparse.Namespace) -> None:
    cfg = load_config(required=True)
    if args.member not in cfg["members"]:
        raise TeamError(f"成员 {args.member!r} 不存在", 1)
    m = dict(cfg["members"][args.member])
    if m["kind"] == "native":
        print("native 成员由宿主原生 Subagent 提供，无需外部 CLI 探活。")
        return
    m["cmd"] = [newest_path(m["cmd"][0]) or m["cmd"][0]] + m["cmd"][1:]
    folder = os.path.realpath(args.folder or os.getcwd())
    with tempfile.NamedTemporaryFile("w+", prefix=f"team-test-{args.member}.", suffix=".log", delete=False, encoding="utf-8") as log:
        say(f"探活只读测试 {args.member}（目录 {folder}），日志：{log.name}")
        got = dispatch_cli_member(
            m,
            name=args.member,
            model=args.model or m.get("model") or "",
            effort=args.effort or "low",
            folder=folder,
            prompt="仅回复两个字：正常。不要修改任何文件。",
            write=False,
            exec_allowed=False,
            resume=None,
            schema_path=None,
            images=None,
            log=log,
            timeout_override=3.0,
        )
    with file_lock(config_lock_path()):
        latest = load_config(required=False)
        latest["tested"][args.member] = {"at": utc_now_iso()[:10], "answers": bool(got["answer"].strip())}
        save_config(latest)
    if got["answer"].strip():
        note_member_success(args.member)
    _print_json(
        {
            "member": args.member,
            "answers": bool(got["answer"].strip()),
            "session": got.get("session", ""),
            "requested_model": got.get("requested_model", ""),
            "reported_model": got.get("reported_model", ""),
            "model_verified": bool(got.get("model_verified", False)),
            "reply": got["answer"][:200],
        }
    )


def cmd_prepare(args: argparse.Namespace) -> None:
    task_text = _read_arg_or_file(args.task)
    prep = prepare_run(
        scene_name=args.scene,
        folder=args.folder,
        task_text=task_text,
        task_id=args.task_id,
        project_dir=args.project_dir,
        role=args.role,
        lens=args.lens or "",
        to_member=args.to,
        host=args.me,
        model=args.model,
        effort=args.effort,
        resume_session=args.resume,
        diff_base=args.diff,
        images=args.image or [],
        allow_dirty=args.allow_dirty,
        force=args.force,
    )
    _print_json(prep)


def cmd_ingest(args: argparse.Namespace) -> None:
    try:
        prep = read_json(args.prep_json)
        if (not isinstance(prep, dict) or not isinstance(prep.get("prep_path"), str)
                or os.path.realpath(args.prep_json) != os.path.realpath(prep["prep_path"])):
            raise TeamError("准备文件路径与登记路径不一致", 1)
    except (OSError, ValueError) as err:
        raise TeamError("无法读取准备文件，请重新 prepare", 1) from err
    try:
        raw = _read_arg_or_file(args.output)
    except (OSError, UnicodeError) as err:
        ingest_run(prep, raw_answer="", adapter_problems=["原生输出读取失败"])
        raise TeamError("原生输出读取失败", 2) from err
    rep = args.reported_model or ""
    res = ingest_run(
        prep,
        raw_answer=raw,
        session_id=args.session_id or "",
        actual_model=rep,
        reported_model=rep,
        model_verified=bool(rep),
        sandbox=args.sandbox or prep.get("engine", "native"),
        elapsed_sec=float(args.elapsed or 0.0),
    )
    _print_json(res)
    if res["problems"]:
        sys.exit(3)


def cmd_run(args: argparse.Namespace) -> None:
    task_text = _read_arg_or_file(args.task)
    res = execute_cli_run(
        scene_name=args.scene,
        folder=args.folder,
        task_text=task_text,
        task_id=args.task_id,
        project_dir=args.project_dir,
        role=args.role,
        lens=args.lens or "",
        to_member=args.to,
        host=args.me,
        model=args.model,
        effort=args.effort,
        resume_session=args.resume,
        diff_base=args.diff,
        images=args.image or [],
        allow_dirty=args.allow_dirty,
        force=args.force,
        timeout_override=args.timeout,
    )
    if args.json or res.get("native_dispatch_required"):
        _print_json(res)
        if res.get("problems"):
            sys.exit(3)
        return
    print(res["answer"].rstrip())
    if res.get("session_id"):
        print(f"\n[会话 ID：{res['member']}:{res['session_id']}]")
    if res.get("problems"):
        for p in res["problems"]:
            say(f"护栏告警：{p}")
        sys.exit(3)


def cmd_task(args: argparse.Namespace) -> None:
    sub = args.task_cmd
    if sub == "init":
        req = _read_arg_or_file(args.requirement)
        ac_list: list[dict[str, Any]] = []
        if args.ac_json:
            ac_list = read_json(args.ac_json)
        elif args.ac:
            for item in args.ac:
                parts = item.split("|")
                ac_list.append(
                    {
                        "id": parts[0].strip() if len(parts) >= 3 else "",
                        "scenario": parts[1].strip() if len(parts) >= 3 else parts[0].strip(),
                        "expected": parts[2].strip() if len(parts) >= 3 else (parts[1].strip() if len(parts) == 2 else ""),
                        "watch_scope": [s.strip() for s in parts[3].split(",") if s.strip()] if len(parts) >= 4 else [],
                    }
                )
        ownership = read_json(args.ownership_json) if args.ownership_json else None
        out = init_task(
            args.folder,
            title=args.title,
            requirement=req,
            mode=args.mode,
            mode_source=args.mode_source,
            mode_reason=args.mode_reason,
            task_id=args.task_id,
            in_scope=args.in_scope or [],
            out_of_scope=args.out_of_scope or [],
            business_rules=args.rule or [],
            acceptance_criteria=ac_list,
            role_ownership=ownership,
            require_independent_acceptance=args.require_acceptance,
            review_verify_budget=args.verify_budget,
            contract_scope=args.contract_scope,
            contract_parties=args.contract_role,
            cross_review=args.cross_review,
        )
        st = out["state"]
        _print_json({"task_id": out["task_id"], "task_dir": out["task_dir"], "mode": st["mode"],
                     "mode_version": st["mode_version"], "mode_selection": st["mode_selection"], "state": st["state"]})
    elif sub == "upgrade-mode":
        _print_json(upgrade_task_mode(
            args.folder, args.task_id, to_mode=args.to, reason=args.reason, expected_mode=args.expected_mode,
            expected_mode_version=args.expected_mode_version, dry_run=args.dry_run,
        ))
    elif sub == "list":
        _print_json(list_tasks(args.folder))
    elif sub == "status":
        gate = check_complete_live(args.folder, args.task_id)
        tdir, st, ledger = load_task(args.folder, args.task_id)
        _print_json(
            {
                "task_id": st["task_id"],
                "title": st["title"],
                "task_dir": tdir,
                "mode": st["mode"],
                "mode_version": st.get("mode_version", 1),
                "mode_selection": st.get("mode_selection"),
                "state": st["state"],
                "requirement_version": st.get("requirement_version", 1),
                "contract": st["contract"],
                "sessions": st["sessions"],
                "review_control": st["review_control"],
                "metrics": st["metrics"],
                "issues_count": len(ledger.get("issues") or []),
                "completion_gate": gate,
            }
        )
    elif sub == "resume":
        _print_json(resume_check(args.folder, args.task_id))
    elif sub == "set-state":
        st = set_task_state(args.folder, args.task_id, args.state, note=args.note or "")
        _print_json({"task_id": st["task_id"], "state": st["state"]})
    elif sub == "update-requirement":
        res = update_requirement(args.folder, args.task_id, _read_arg_or_file(args.requirement), summary=args.summary or "requirement update")
        _print_json(res)
    elif sub == "add-ac":
        ac_list: list[dict[str, Any]] = []
        if args.ac_json:
            ac_list = read_json(args.ac_json)
        elif args.ac:
            for item in args.ac:
                parts = item.split("|")
                ac_list.append(
                    {
                        "id": parts[0].strip() if len(parts) >= 3 else "",
                        "scenario": parts[1].strip() if len(parts) >= 3 else parts[0].strip(),
                        "expected": parts[2].strip() if len(parts) >= 3 else (parts[1].strip() if len(parts) == 2 else ""),
                        "watch_scope": [s.strip() for s in parts[3].split(",") if s.strip()] if len(parts) >= 4 else [],
                    }
                )
        res = add_acceptance_criteria(args.folder, args.task_id, ac_list)
        _print_json(res)
    elif sub == "contract":
        content = _read_arg_or_file(args.content)
        res = update_contract(args.folder, args.task_id, content, summary=args.summary or "contract update", author_role=args.author or "PM", parties=args.contract_role)
        _print_json(res)
    elif sub == "adopt-contract":
        res = confirm_contract_adoption(args.folder, args.task_id, args.role, version=args.version)
        _print_json(res)
    elif sub == "add-evidence":
        res = add_evidence(
            args.folder,
            args.task_id,
            ac_ids=args.ac,
            kind=args.kind,
            summary=_read_arg_or_file(args.summary),
            command=args.ev_command or "",
            result=args.result,
            executor=args.executor or "PM",
            artifact_path=args.artifact or "",
        )
        _print_json(res)
    elif sub == "signoff-ac":
        res = signoff_ac(
            args.folder,
            args.task_id,
            ac_id=args.ac,
            reviewer_role=args.reviewer,
            evidence_ids=args.evidence,
            note=args.note or "",
        )
        _print_json(res)
    elif sub == "issue":
        res = update_issue_status(
            args.folder,
            args.task_id,
            args.issue_id,
            status=args.status,
            note=args.note or "",
            owner=args.owner,
            fix_summary=args.fix_summary,
            verifier_role=args.verifier,
            verifier_session=args.verifier_session,
            duplicate_of=args.duplicate_of,
            user_approved=args.user_approved,
        )
        _print_json(res)
    elif sub == "resolve-invalid":
        res = resolve_invalid_run(args.folder, args.task_id, args.run_id, note=args.note)
        _print_json(res)
    elif sub == "release-write-lock":
        res = release_write_lock(args.folder, args.task_id, args.run_id, note=args.note)
        _print_json(res)
    elif sub == "check-complete":
        gate = check_complete_live(args.folder, args.task_id)
        _print_json(gate)
        if not gate["can_complete"]:
            sys.exit(3)
    elif sub == "report":
        report = render_delivery_report(args.folder, args.task_id)
        print(report)


def cmd_workspace(args: argparse.Namespace) -> None:
    sub = args.ws_cmd
    if sub == "clear-legacy-conflicts":
        res = clear_legacy_conflicts(args.folder, args.task_id, note=args.note)
        _print_json(res)
        return
    role = args.role.upper()
    if sub == "create":
        ws_root = os.path.join(data_dir(), "worktrees")
        with locked_task(args.folder, args.task_id) as (tdir, st, _):
            if (st.get("workspaces") or {}).get(role):
                raise TeamError(f"角色 {role} 已存在登记的隔离工作区，请先整合或清理后再创建，禁止覆盖已有工作区。", 1)
            meta = create_isolated_workspace(
                args.folder,
                ws_root,
                args.task_id,
                role,
                sync_dirty_files=args.sync_file or [],
            )
            try:
                st.setdefault("workspaces", {})[role] = meta
                save_task(tdir, st)
            except BaseException:
                cleanup_isolated_workspace(meta)
                raise
        _print_json(meta)
    elif sub == "integrate":
        # Global lock order: dir_leases_lock -> task_lock! Blocks concurrent writers & readers on BOTH main repo & worktree (closes H-01 & M-R3!)
        with file_lock(dir_leases_lock_path()):
            with locked_task(args.folder, args.task_id) as (tdir, st, _):
                ws_meta = (st.get("workspaces") or {}).get(role)
                if not ws_meta:
                    raise TeamError(f"任务 {args.task_id} 未找到角色 {role} 的隔离工作区", 1)
                for chk_dir, label in (
                    (os.path.realpath(args.folder), "主项目目录"),
                    (os.path.realpath(str(ws_meta.get("work_dir") or "")), f"隔离工作区({role})"),
                ):
                    writer, readers = has_active_dir_leases_unlocked(args.folder, chk_dir, include_reads=True)
                    if writer:
                        raise TeamError(
                            f"拒绝整合：{label} 正由任务 {writer.get('task_id') or '(独立运行)'} 角色 {writer.get('role')}（{writer.get('run_id')}）持有活跃写租约。",
                            1,
                        )
                    if readers:
                        rdesc = ", ".join(f"{r.get('role', '?')}({r.get('run_id', '?')})" for r in readers[:5])
                        raise TeamError(
                            f"拒绝整合：{label} 正由只读运行 {rdesc} 持有活跃读租约，请等待其入库后再执行整合以免触发只读误报。",
                            1,
                        )
                own = (st.get("ownership") or {}).get(role) or {}
                res = integrate_isolated_workspace(
                    ws_meta,
                    owned_globs=own.get("owned"),
                    shared_globs=own.get("shared"),
                    excluded_globs=own.get("excluded"),
                    dry_run=args.dry_run,
                )
                if not args.dry_run:
                    uc = st["review_control"].get("unresolved_conflicts")
                    if isinstance(uc, list):
                        legacy_items = [str(x) for x in uc if x]
                        uc = {"_legacy": legacy_items} if legacy_items else {}
                        st["review_control"]["unresolved_conflicts"] = uc
                    elif not isinstance(uc, dict):
                        uc = {}
                        st["review_control"]["unresolved_conflicts"] = uc
                    if res["conflicts"]:
                        uc[role] = [f"{c['file']}({c['reason']})" for c in res["conflicts"]]
                    else:
                        uc.pop(role, None)
                        if res["status"] == "integrated":
                            ws_meta["last_integrated_snapshot"] = res["integrated_snapshot"]
                            ws_meta["last_integrated_digest"] = res["integrated_digest"]
                            ws_meta["last_integrated_at"] = utc_now_iso()
                            ws_meta["integration_status"] = "integrated"
                            if res.get("integrated_root_snapshot") is not None:
                                ws_meta["last_integrated_root_snapshot"] = res["integrated_root_snapshot"]
                    save_task(tdir, st)
        if res["status"] == "integrated":
            sync_workspace_staleness(args.folder, args.task_id)
        out_res = {k: v for k, v in res.items() if k not in ("integrated_snapshot", "integrated_root_snapshot")}
        _print_json(out_res)
        if res["conflicts"]:
            sys.exit(3)
    elif sub == "cleanup":
        with file_lock(dir_leases_lock_path()):
            with locked_task(args.folder, args.task_id) as (tdir, st, _):
                ws_meta = (st.get("workspaces") or {}).get(role)
                if ws_meta:
                    real_work = os.path.realpath(str(ws_meta.get("work_dir") or ""))
                    writer, readers = has_active_dir_leases_unlocked(args.folder, real_work, include_reads=True)
                    active_writes = st.get("active_write_runs") or {}
                    holder = writer or active_writes.get(real_work)
                    if isinstance(holder, dict) and holder.get("run_id"):
                        raise TeamError(
                            f"拒绝清理角色 {role} 的隔离工作区：运行 {holder.get('run_id')} 正在持有该工作区写租约。",
                            1,
                        )
                    if readers:
                        rdesc = ", ".join(f"{r.get('role', '?')}({r.get('run_id', '?')})" for r in readers[:5])
                        raise TeamError(
                            f"拒绝清理角色 {role} 的隔离工作区：只读运行 {rdesc} 正在持有该工作区读租约。",
                            1,
                        )
                    ws_check = inspect_workspace_unintegrated(ws_meta, mode="cleanup")
                    uc = st.get("review_control", {}).get("unresolved_conflicts")
                    has_role_conflict = isinstance(uc, dict) and bool(uc.get(role))
                    if ws_check.get("unintegrated") or has_role_conflict:
                        if not getattr(args, "discard_unintegrated", False):
                            if ws_check.get("unintegrated"):
                                detail = ws_check.get("error") or ", ".join((ws_check.get("changed_files") or [])[:10]) or "HEAD/分支变更"
                                msg_head = f"存在未整合的有效修改或状态异常（{detail}）"
                            else:
                                msg_head = f"存在未解决的合并冲突（{', '.join(str(x) for x in uc.get(role, [])[:5])}）"
                            raise TeamError(
                                f"拒绝清理角色 {role} 的隔离工作区：{msg_head}；"
                                "请先执行 `workspace integrate`，或明确传入 `--discard-unintegrated --note '...'` 放弃未整合改动/冲突。",
                                1,
                            )
                        if not str(getattr(args, "note", "") or "").strip():
                            raise TeamError("使用 `--discard-unintegrated` 放弃未整合工作区/冲突时必须提供 `--note` 说明原因。", 1)
                        cleared_role_conflicts = uc.pop(role, None) if isinstance(uc, dict) else None
                        st.setdefault("discarded_workspaces", []).append(
                            {
                                "at": utc_now_iso(),
                                "role": role,
                                "work_dir": ws_meta.get("work_dir", ""),
                                "changed_files": ws_check.get("changed_files") or [],
                                "error": ws_check.get("error") or "",
                                "cleared_conflicts": cleared_role_conflicts or [],
                                "note": args.note.strip(),
                            }
                        )
                    cleanup_isolated_workspace(ws_meta)
                    st.get("workspaces", {}).pop(role, None)
                    save_task(tdir, st)
        _print_json({"cleaned": role, "task_id": args.task_id})


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="team.py", description="Agent Team multi-model engineering orchestrator")
    sub = p.add_subparsers(dest="command", required=True)

    p_setup = sub.add_parser("setup", help="Scan local AI tools and initialize config")
    p_setup.add_argument("--migrate", action="store_true", help="Back up and migrate existing 1.1 config without scanning")
    p_setup.add_argument("--reset-effort", action="append", default=[], help="Clear one high override during migration, e.g. roles.BE or members.codex")

    p_show = sub.add_parser("show", help="Show members, roles, and scenes")
    p_show.add_argument("--me", help="Explicit host agent name")
    p_show.add_argument("--json", action="store_true")

    sub.add_parser("reset", help="Reset config and runtime state")

    p_mem = sub.add_parser("member", help="Register custom CLI/ACP member")
    p_mem.add_argument("name")
    p_mem.add_argument("kind")
    p_mem.add_argument("--model")
    p_mem.add_argument("--effort")
    p_mem.add_argument("--env-file")
    p_mem.add_argument("--short")
    p_mem.add_argument("--label")
    p_mem.add_argument("cmd", nargs=argparse.REMAINDER)

    p_role = sub.add_parser("role", help="Configure team role mapping")
    p_role.add_argument("role")
    p_role.add_argument("--auto", action="store_true", help="Reset member, engine and model to role defaults, retaining effort")
    p_role.add_argument("--member")
    p_role.add_argument("--model")
    p_role.add_argument("--effort")
    p_role.add_argument("--engine", choices=["native", "cli"])

    p_mode = sub.add_parser("mode", help="Set default collaboration mode policy")
    p_mode.add_argument("mode", choices=list(VALID_MODE_POLICIES))

    p_models = sub.add_parser("models", help="Inspect member model options")
    p_models.add_argument("member")

    p_test = sub.add_parser("test", help="Probe a single CLI member (read-only)")
    p_test.add_argument("member")
    p_test.add_argument("--folder")
    p_test.add_argument("--model")
    p_test.add_argument("--effort")

    for cname in ("run", "prepare"):
        pr = sub.add_parser(cname, help=f"{cname} a scene with guardrails and context pack")
        pr.add_argument("scene")
        pr.add_argument("folder")
        pr.add_argument("task")
        pr.add_argument("--task-id")
        pr.add_argument("--project-dir", help="Original project root when executing inside an isolated worktree")
        pr.add_argument("--role")
        pr.add_argument("--lens")
        pr.add_argument("--to")
        pr.add_argument("--me", help="Host override, e.g. codex, antigravity, claude or none")
        pr.add_argument("--model")
        pr.add_argument("--effort")
        pr.add_argument("--resume")
        pr.add_argument("--diff")
        pr.add_argument("--image", action="append")
        pr.add_argument("--allow-dirty", action="store_true")
        pr.add_argument("--force", action="store_true")
        if cname == "run":
            pr.add_argument("--timeout", type=float)
            pr.add_argument("--json", action="store_true")

    p_ing = sub.add_parser("ingest", help="Audit and ingest native subagent output")
    p_ing.add_argument("prep_json")
    p_ing.add_argument("output")
    p_ing.add_argument("--session-id")
    p_ing.add_argument("--model")
    p_ing.add_argument("--reported-model")
    p_ing.add_argument("--sandbox")
    p_ing.add_argument("--elapsed", type=float, default=0.0)

    p_task = sub.add_parser("task", help="Task lifecycle, contract, issue, and acceptance management")
    tsub = p_task.add_subparsers(dest="task_cmd", required=True)

    ti = tsub.add_parser("init")
    ti.add_argument("folder")
    ti.add_argument("--title", required=True)
    ti.add_argument("--requirement", required=True)
    ti.add_argument("--mode", default=None, choices=list(VALID_MODE_POLICIES))
    ti.add_argument("--mode-source", metavar="{" + ",".join(CALLER_MODE_SOURCES) + "}")
    ti.add_argument("--mode-reason")
    ti.add_argument("--task-id")
    ti.add_argument("--in-scope", action="append")
    ti.add_argument("--out-of-scope", action="append")
    ti.add_argument("--rule", action="append")
    ti.add_argument("--ac", action="append", help="Format: AC-01|scenario|expected|glob1,glob2")
    ti.add_argument("--ac-json")
    ti.add_argument("--ownership-json")
    ti.add_argument("--require-acceptance", action="store_true", default=None)
    ti.add_argument("--verify-budget", type=int, default=2)
    ti.add_argument("--contract-scope", choices=("auto", "none", "shared"), default="auto")
    ti.add_argument("--contract-role", action="append", help="Participant, repeat for each party in shared scope")
    ti.add_argument("--cross-review", action="store_true", help="Require independent PR and TR cross reviews")

    tu = tsub.add_parser("upgrade-mode", help="Upgrade a task's collaboration mode")
    tu.add_argument("folder")
    tu.add_argument("task_id")
    # Let task validation report downgrades (including --to light) with exit code 1.
    tu.add_argument("--to", required=True, metavar="{standard,full}")
    tu.add_argument("--reason", required=True)
    tu.add_argument("--expected-mode", choices=list(VALID_MODES))
    tu.add_argument("--expected-mode-version", type=int)
    tu.add_argument("--dry-run", action="store_true")

    tl = tsub.add_parser("list")
    tl.add_argument("folder")

    for tname in ("status", "resume", "check-complete", "report"):
        tp = tsub.add_parser(tname)
        tp.add_argument("folder")
        tp.add_argument("task_id")

    tss = tsub.add_parser("set-state")
    tss.add_argument("folder")
    tss.add_argument("task_id")
    tss.add_argument("state")
    tss.add_argument("--note")

    tur = tsub.add_parser("update-requirement")
    tur.add_argument("folder")
    tur.add_argument("task_id")
    tur.add_argument("requirement")
    tur.add_argument("--summary")

    taac = tsub.add_parser("add-ac")
    taac.add_argument("folder")
    taac.add_argument("task_id")
    taac.add_argument("--ac", action="append")
    taac.add_argument("--ac-json")

    tc = tsub.add_parser("contract")
    tc.add_argument("folder")
    tc.add_argument("task_id")
    tc.add_argument("content")
    tc.add_argument("--summary")
    tc.add_argument("--author", default="PM")
    tc.add_argument("--contract-role", action="append", help="Require additional participants, never removes existing ones")

    tac = tsub.add_parser("adopt-contract")
    tac.add_argument("folder")
    tac.add_argument("task_id")
    tac.add_argument("role")
    tac.add_argument("--version", type=int)

    tev = tsub.add_parser("add-evidence")
    tev.add_argument("folder")
    tev.add_argument("task_id")
    tev.add_argument("--ac", action="append", required=True)
    tev.add_argument("--kind", required=True, choices=["api", "unit_test", "e2e", "browser", "db_check", "manual"])
    tev.add_argument("--summary", required=True)
    tev.add_argument("--command", dest="ev_command")
    tev.add_argument("--result", default="passed", choices=["passed", "failed"])
    tev.add_argument("--executor", default="PM")
    tev.add_argument("--artifact")

    tso = tsub.add_parser("signoff-ac")
    tso.add_argument("folder")
    tso.add_argument("task_id")
    tso.add_argument("--ac", required=True)
    tso.add_argument("--reviewer", required=True)
    tso.add_argument("--evidence", action="append", required=True)
    tso.add_argument("--note")

    tis = tsub.add_parser("issue")
    tis.add_argument("folder")
    tis.add_argument("task_id")
    tis.add_argument("issue_id")
    tis.add_argument("--status", required=True)
    tis.add_argument("--note")
    tis.add_argument("--owner")
    tis.add_argument("--fix-summary")
    tis.add_argument("--verifier")
    tis.add_argument("--verifier-session")
    tis.add_argument("--duplicate-of")
    tis.add_argument("--user-approved", action="store_true")

    tri = tsub.add_parser("resolve-invalid")
    tri.add_argument("folder")
    tri.add_argument("task_id")
    tri.add_argument("run_id")
    tri.add_argument("--note", required=True)

    trwl = tsub.add_parser("release-write-lock", help="Release interrupted write/read lease (pass '-' as task_id for standalone runs)")
    trwl.add_argument("folder")
    trwl.add_argument("task_id", help="Task ID, or '-' for standalone runs without task_id")
    trwl.add_argument("run_id")
    trwl.add_argument("--note", required=True)

    p_ws = sub.add_parser("workspace", help="Isolated git worktree / copy lifecycle")
    wsub = p_ws.add_subparsers(dest="ws_cmd", required=True)

    wc = wsub.add_parser("create")
    wc.add_argument("folder")
    wc.add_argument("task_id")
    wc.add_argument("role")
    wc.add_argument("--sync-file", action="append")

    wi = wsub.add_parser("integrate")
    wi.add_argument("folder")
    wi.add_argument("task_id")
    wi.add_argument("role")
    wi.add_argument("--dry-run", action="store_true")

    wcl = wsub.add_parser("cleanup")
    wcl.add_argument("folder")
    wcl.add_argument("task_id")
    wcl.add_argument("role")
    wcl.add_argument("--discard-unintegrated", action="store_true")
    wcl.add_argument("--note")

    wclc = wsub.add_parser("clear-legacy-conflicts")
    wclc.add_argument("folder")
    wclc.add_argument("task_id")
    wclc.add_argument("--note", required=True)

    return p


def main() -> None:
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)  # type: ignore[union-attr]
            except (OSError, ValueError):
                pass

    if os.environ.get(RECURSION_MARK):
        say("你是被 Agent Team 派出的协作子助手，禁止再次向下派发；请直接完成当前任务并按要求返回。")
        sys.exit(5)

    parser = build_parser()
    args = parser.parse_args()
    if args.command == "member" and args.cmd and args.cmd[0] == "--":
        args.cmd = args.cmd[1:]

    handlers = {
        "setup": cmd_setup,
        "show": cmd_show,
        "reset": cmd_reset,
        "member": cmd_member,
        "role": cmd_role,
        "mode": cmd_mode,
        "models": cmd_models,
        "test": cmd_test,
        "prepare": cmd_prepare,
        "ingest": cmd_ingest,
        "run": cmd_run,
        "task": cmd_task,
        "workspace": cmd_workspace,
    }
    try:
        handlers[args.command](args)
    except TeamError as err:
        say(str(err))
        sys.exit(err.code)
    except PermissionError as err:
        say(f"权限受限：{err}（如当前运行在沙箱内，外部 CLI 调用需要申请出沙箱运行）")
        sys.exit(2)


if __name__ == "__main__":
    main()
