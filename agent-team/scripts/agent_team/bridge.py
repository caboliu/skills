"""Unified execution & two-phase native-subagent bridge with idempotent lock-first ingestion."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
import uuid
from typing import Any

from .adapters import dispatch_cli_member
from .config import (
    cli_unavailable,
    config_lock_path,
    data_dir,
    detect_host,
    select_member,
    load_config,
    load_runtime_state,
    newest_path,
    note_member_failure,
    note_member_success,
    resolve_role_target,
    save_config,
)
from .constants import AUTH_ERROR_RE, ROLE_DESCRIPTIONS
from .errors import TeamError, say
from .fs_utils import (
    file_lock,
    is_within_dir,
    read_json,
    read_text_utf8,
    redact_secrets,
    utc_now_iso,
    write_json_atomic,
    write_text_atomic,
)
from .scenes import (
    build_context_pack_manifest,
    cleanup_runtime_run,
    compose_full_prompt,
    scene_of,
)
from .schema_utils import load_schema, parse_and_validate_structured_output
from .tasks import (
    _is_blocking_issue_record,
    _matches_mode_version,
    _norm_session_id,
    _prior_mode_session,
    _review_identity_error,
    _sync_workspace_unlocked,
    acquire_dir_lease_unlocked,
    apply_acceptance_results_unlocked,
    apply_verify_results_unlocked,
    dir_leases_lock_path,
    ingest_review_issues_unlocked,
    load_task,
    locked_task,
    release_dir_lease_unlocked,
    review_sessions_by_lens,
    save_task,
    task_dir,
    validate_mode_invariants,
    verify_dir_lease_unlocked,
    verify_usage,
)
from .workspace import (
    _merge_ignored_indexes,
    check_file_ownership,
    code_snapshot_digest,
    collect_incremental_diff_since,
    collect_scoped_diff,
    diff_snapshots,
    externalize_ignored_entries,
    materialize_audit_snapshot,
    policy_digest,
    resolve_project_context,
    resolve_snapshot_policy,
    save_dirty_file_snapshots,
    snapshot,
    snapshot_digest,
    to_code_snapshot,
    validate_snapshot_policy,
)


def _audit_manifest_path(prep: dict[str, Any]) -> str:
    """Derive trusted externalized audit manifest path solely from run_id and task/temp runs_dir."""
    runs_dir = (
        os.path.join(prep["task_dir"], "runs")
        if prep.get("task_id") and prep.get("task_dir")
        else os.path.join(tempfile.gettempdir(), "agent-team-runs")
    )
    return os.path.join(runs_dir, f"{prep['run_id']}.audit.json.gz")


def _infer_role(scene: dict[str, Any], explicit_role: str | None, lens: str = "") -> str:
    if explicit_role:
        return explicit_role.upper()
    if scene["id"] == "accept":
        return "QA"
    if scene["id"] in ("review", "verify"):
        if lens in ("product", "prototype"):
            return "PR"
        return "TR"
    if scene["id"] in ("implement", "plan"):
        return "BE"
    return scene.get("role") or "BE"


def _verify_resume(rc: dict[str, Any], ledger: dict[str, Any], role: str, lens: str,
                   resume: str | None) -> tuple[str, str | None]:
    candidates = {k: v for k, v in review_sessions_by_lens(rc).items() if k.startswith(role + ":")}
    pending: dict[str, set[str]] = {}
    if resume == "auto":
        for issue in ledger.get("issues", []):
            sid = _norm_session_id(issue.get("source_session"))
            if issue.get("status") != "fixed_pending_verify" or issue.get("source_role") != role or not sid:
                continue
            origin = issue.get("source_lens")
            key = f"{role}:{origin or 'default'}"
            if not origin:
                known = [*(rc.get("historical_review_sessions") or {}).items(), *candidates.items()]
                key = next((k for k, v in known if k.startswith(role + ":") and _norm_session_id(v) == sid), key)
            pending.setdefault(key, set()).add(sid)
    keys = candidates.keys() | pending.keys()
    if not lens and len(keys) > 1:
        raise TeamError("该角色有多个评审视角，请用 --lens 指定本次复核视角", 1)
    if not lens and keys:
        inferred = next(iter(keys)).split(":", 1)[1]
        lens = "" if inferred == "default" else inferred
    if resume == "auto":
        key = f"{role}:{lens or 'default'}"
        sessions = pending.get(key, set())
        if len(sessions) > 1:
            raise TeamError(f"{key} 待复核问题来自多个会话，请显式指定 --resume <session_id>", 1)
        resume = next(iter(sessions), candidates.get(key)) or None
    return lens, resume


def prepare_run(
    *,
    scene_name: str,
    folder: str,
    task_text: str,
    task_id: str | None = None,
    project_dir: str | None = None,
    role: str | None = None,
    lens: str = "",
    to_member: str | None = None,
    host: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    resume_session: str | None = None,
    diff_base: str | None = None,
    images: list[str] | None = None,
    allow_dirty: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Phase 1: capture pre-snapshot, cross-verify worktree metadata, build Context Pack & run manifest."""
    cfg = load_config(required=True)
    scene = scene_of(scene_name)
    exec_folder = os.path.realpath(folder)
    if not os.path.isdir(exec_folder):
        raise TeamError(f"执行目录不存在：{exec_folder}", 1)

    resolved_project_dir, resolved_task_id, wt_meta_file = resolve_project_context(exec_folder, project_dir, task_id)
    eff_role = _infer_role(scene, role, lens)
    if not re.fullmatch(r"[A-Z0-9_-]+", eff_role):
        raise TeamError("角色名称含非法字符", 1)
    run_id = f"run-{int(time.time() * 1000)}-{uuid.uuid4().hex}-{eff_role.lower()}-{scene['id']}"
    tdir: str | None = None
    tstate: dict[str, Any] | None = None
    tissues: dict[str, Any] | None = None
    ownership: dict[str, list[str]] | None = None
    prepared_code_change_seq: int | None = None
    needs_full_diff = False
    real_proj = os.path.realpath(resolved_project_dir)

    def route(state: dict[str, Any] | None) -> dict[str, str]:
        member = to_member
        # Route only after auto-resume has resolved the original session and mode.
        if resume_session and state:
            saved = next((r for r in reversed(state.get("role_runs", []))
                          if r.get("role") == eff_role and _norm_session_id(r.get("session_id")) == _norm_session_id(resume_session)
                          and r.get("member")), None)
            if saved:
                if to_member and to_member != saved["member"]:
                    raise TeamError("指定成员与原会话不匹配，请使用原成员或启动独立新会话。", 1)
                member = saved["member"]
        failed = load_runtime_state()["failed"]
        solo_review = scene["id"] == "review" and not (resolved_task_id or lens or resume_session)
        current_host = detect_host(cfg, host)
        chosen = select_member(cfg, scene, eff_role, host=current_host, explicit=member,
                               resume=resume_session, model=model, explicit_role=bool(role),
                               solo_review=solo_review, failed=failed, force=force)
        # An automatic Gemini transport change preserves custom model/effort, not native-only defaults.
        role_cfg = cfg["roles"].get(eff_role, {})
        transport = (not member and chosen == "antigravity" and role_cfg.get("member") == "antigravity-native")
        effort_override = effort if effort is not None or not transport else role_cfg.get("effort") or None
        model_override = model
        if (transport and model is None and role_cfg.get("model")
                and role_cfg["model"] != ROLE_DESCRIPTIONS.get(eff_role, {}).get("default_model")):
            model_override = role_cfg["model"]
        scene_effort = ("medium" if scene_name == "implement" and state and state["mode"] == "light"
                        else scene["effort"])
        target = resolve_role_target(
            cfg,
            eff_role,
            explicit_member=chosen,
            explicit_model=model_override,
            explicit_effort=effort_override,
            scene_default_effort=scene_effort,
        )
        member_name = target["member"]

        if target["engine"] == "native" and current_host != "antigravity":
            raise TeamError("当前宿主不支持原生会话。请在 Antigravity 中继续，或另开 CLI 会话。", 1)
        if target["engine"] == "cli":
            reason = cli_unavailable(cfg, member_name, failed, force=force)
            if reason:
                raise TeamError(reason, 2)
        return target

    if not resolved_task_id:
        target = route(None)

    # Single nested critical section: dir_leases_lock -> task_lock! Covers ALL physical exec_folder runs regardless of --project-dir or --task-id (closes H-01, H4-R1, M-R3!)
    with file_lock(dir_leases_lock_path()):
        acquire_dir_lease_unlocked(
            real_proj,
            exec_folder,
            write=bool(scene["write"]),
            task_id=resolved_task_id or "",
            run_id=run_id,
            role=eff_role,
            scene=scene["id"],
        )
        if resolved_task_id:
            try:
                with locked_task(resolved_project_dir, resolved_task_id) as (lock_tdir, lock_state, lock_issues):
                    tdir = lock_tdir
                    if exec_folder != real_proj:
                        if scene["id"] in ("review", "verify", "accept"):
                            raise TeamError(
                                f"独立评审/复核/验收（{scene['id']}）必须在主项目目录 {real_proj} 执行，"
                                f"禁止在未整合目录 {exec_folder} 取得任务 {resolved_task_id} 的评审或验收资格。",
                                1,
                            )
                        ws_role_key = str((wt_meta_file or {}).get("role") or eff_role).upper()
                        reg_ws = (lock_state.get("workspaces") or {}).get(ws_role_key)
                        if not reg_ws or os.path.realpath(str(reg_ws.get("work_dir") or "")) != exec_folder:
                            raise TeamError(
                                f"隔离工作区元数据校验失败：{exec_folder} 与任务 {resolved_task_id} 登记的 {ws_role_key} 工作区不匹配。",
                                1,
                            )
                        if wt_meta_file is not None and ws_role_key != eff_role:
                            raise TeamError(
                                f"隔离工作区角色不匹配：目录登记为 {ws_role_key}，但当前派发角色为 {eff_role}。",
                                1,
                            )

                    ownership = (lock_state.get("ownership") or {}).get(eff_role)

                    rc = lock_state["review_control"]
                    version = lock_state.get("mode_version", 1)
                    if scene["id"] == "verify":
                        lens, resume_session = _verify_resume(rc, lock_issues, eff_role, lens, resume_session)
                        used = verify_usage(rc, eff_role, lens)
                        if not force and used >= int(rc.get("verify_budget", 2)):
                            raise TeamError(f"{eff_role}:{lens or 'default'} 已达复核预算上限（{used} 次），请核实未决问题。", 1)

                    if scene["id"] in ("review", "accept") and not _matches_mode_version(version, 1):
                        # A verify or unsuccessful run does not establish a full-scope baseline.
                        if scene["id"] == "review":
                            current = (rc.get("full_reviews_done") or {}).get(f"{eff_role}:{lens or 'default'}")
                        else:
                            current = rc.get("independent_acceptance_done") and rc.get("independent_acceptance_session")
                        needs_full_diff = not current or _prior_mode_session(rc, current)

                    if resume_session == "auto":
                        prev = (lock_state.get("sessions") or {}).get(eff_role) or {}
                        prev_sid = _norm_session_id(prev.get("session_id"))
                        prev_exec = str(prev.get("exec_folder") or "")
                        if scene["id"] in ("review", "accept") and (
                            needs_full_diff or not _matches_mode_version(prev.get("mode_version", 1), version)
                            or _prior_mode_session(rc, prev_sid)
                        ):
                            prev_sid = ""
                        if prev_sid and scene["write"] and prev_exec and os.path.realpath(prev_exec) != exec_folder:
                            say(
                                f"角色 {eff_role} 上次会话（{prev_sid}）绑定在旧目录 {prev_exec}，与当前可写目录 {exec_folder} 不同；"
                                "为避免沙箱写权限仍锁定在旧工作树，自动新建会话并通过任务记录传递上下文。"
                            )
                            resume_session = None
                        else:
                            resume_session = prev_sid or None

                    target = route(lock_state)
                    need_save = False
                    if scene["write"]:
                        active_writes = lock_state.setdefault("active_write_runs", {})
                        existing_lease = active_writes.get(exec_folder)
                        if isinstance(existing_lease, dict) and existing_lease.get("run_id"):
                            raise TeamError(
                                f"目录 {exec_folder} 正由角色 {existing_lease.get('role')}（{existing_lease.get('run_id')}）持有活跃写入租约。",
                                1,
                            )
                        active_writes[exec_folder] = {
                            "run_id": run_id,
                            "role": eff_role,
                            "scene": scene["id"],
                            "folder": exec_folder,
                            "acquired_at": utc_now_iso(),
                        }
                        need_save = True

                    if exec_folder == real_proj:
                        sync_pre = _sync_workspace_unlocked(real_proj, lock_state)
                        if sync_pre["changed"]:
                            need_save = True

                    prepared_code_change_seq = int(lock_state.get("code_change_seq", 0))
                    if need_save:
                        save_task(lock_tdir, lock_state, lock_issues)
                    tstate = lock_state
                    tissues = lock_issues
            except BaseException:
                release_dir_lease_unlocked(real_proj, exec_folder, run_id, write=bool(scene["write"]))
                raise

    member_name = target["member"]
    member_cfg = cfg["members"][member_name]
    audit_context = {"folder": exec_folder, "project_dir": real_proj, "task_id": resolved_task_id,
                     "run_id": run_id, "scene": scene["id"], "role": eff_role, "lens": lens,
                     "scene_write": scene["write"], "ownership": ownership}
    try:
        snap_policy = resolve_snapshot_policy(exec_folder, mode="run")
        audit_context["snapshot_policy"] = snap_policy
        snapshot_start = time.perf_counter()
        pre_snap = snapshot(exec_folder, policy=snap_policy)
        pre_snapshot_sec = time.perf_counter() - snapshot_start
        audit_context["pre_snapshot"] = pre_snap
        dirty_count = sum(e["status"] != "!!" for e in pre_snap["entries"].values())
        if scene["write"] and pre_snap["is_git"] and dirty_count and not allow_dirty and not resolved_task_id:
            raise TeamError(
                f"目录 {exec_folder} 存在未提交改动（{dirty_count} 项），"
                "请使用 `workspace create` 隔离工作区或加 `--allow-dirty` 明确授权在共享目录修改。",
                1,
            )
    except BaseException as err:
        _audit_failure(audit_context, err)
        raise

    try:
        # A new review can supersede the role baseline while old findings still belong to their author.
        diff_info: dict[str, Any] | None = None
        if diff_base is not None and not needs_full_diff and (scene["id"] != "verify" or not tstate):
            diff_info = collect_scoped_diff(
                exec_folder,
                diff_base=diff_base,
                baseline=(tstate.get("baseline") if tstate else None),
                exclude_preexisting=bool(tstate),
            )
        elif scene["id"] == "verify":
            rc = (tstate.get("review_control") or {}) if tstate else {}
            rev_map = rc.get("review_snapshots_by_role") or {}
            role_lens_key = f"{eff_role}:{lens or 'default'}"
            resume_norm = _norm_session_id(resume_session)
            session_snaps = rc.get("review_snapshots_by_session") or {}
            role_rev = (session_snaps.get(f"{role_lens_key}@{resume_norm}") if resume_norm else None)
            if not role_rev:
                cur_role_sid = _norm_session_id((rc.get("full_reviews_done") or {}).get(role_lens_key))
                owner_sid = cur_role_sid or _norm_session_id((rc.get("historical_review_sessions") or {}).get(role_lens_key))
                if not resume_norm or (owner_sid and owner_sid == resume_norm):
                    role_rev = rev_map.get(role_lens_key) or {}
                else:
                    role_rev = {}
            prev_rev_snap = role_rev.get("snapshot")
            prev_rev_files = role_rev.get("files_dir") or None
            if prev_rev_snap:
                diff_info = collect_incremental_diff_since(
                    exec_folder,
                    prev_rev_snap,
                    prev_rev_files,
                    prev_ignored_index=role_rev.get("ignored_index"),
                    baseline=(tstate.get("baseline") if tstate else None),
                )
            else:
                diff_info = collect_scoped_diff(
                    exec_folder,
                    baseline=(tstate.get("baseline") if tstate else None),
                    exclude_preexisting=bool(tstate),
                )
        elif scene["diff"] and (not resume_session or needs_full_diff):
            diff_info = collect_scoped_diff(
                exec_folder,
                baseline=(tstate.get("baseline") if tstate else None),
                exclude_preexisting=bool(tstate),
            )

        context_manifest, ctx_attachments = build_context_pack_manifest(
            exec_folder,
            run_id=run_id,
            scene=scene,
            task_state=tstate,
            task_dir=tdir,
            issues_ledger=tissues,
            review_session=resume_session if scene_name == "verify" else None,
            role=eff_role,
            lens=lens,
            resume=bool(resume_session),
        )

        prompt, diff_attachments = compose_full_prompt(
            run_id=run_id,
            scene=scene,
            folder=exec_folder,
            task_text=task_text,
            context_manifest=context_manifest,
            diff_info=diff_info,
            lens=lens,
            resume=bool(resume_session),
            ownership=ownership,
        )

        schema_path: str | None = None
        if scene["schema"]:
            schema_path, _ = load_schema(scene["schema"])

        runs_dir = os.path.join(tdir, "runs") if tdir else os.path.join(tempfile.gettempdir(), "agent-team-runs")
        os.makedirs(runs_dir, exist_ok=True)

        prompt_path = os.path.join(runs_dir, f"{run_id}.prompt.md")
        expected_out_path = os.path.join(runs_dir, f"{run_id}.output.txt")
        prep_path = os.path.join(runs_dir, f"{run_id}.prep.json")
        audit_manifest_path = os.path.join(runs_dir, f"{run_id}.audit.json.gz")

        stored_pre_snap, ext_warns = externalize_ignored_entries(pre_snap, audit_manifest_path)
        for ew in ext_warns:
            say(f"审计快照提示：{ew}")

        write_text_atomic(prompt_path, prompt)
        prep = {
            "run_id": run_id,
            "created_at": utc_now_iso(),
            "scene": scene["id"],
            "scene_write": scene["write"],
            "scene_exec": scene["exec"],
            "schema": scene["schema"],
            "schema_path": schema_path,
            "isolate_from_dev": scene["isolate_from_dev"],
            "folder": exec_folder,
            "project_dir": resolved_project_dir,
            "task_id": resolved_task_id,
            "task_dir": tdir,
            "role": eff_role,
            "lens": lens,
            "engine": target["engine"],
            "member": member_name,
            "member_kind": member_cfg["kind"],
            "model": target["model"],
            "effort": target["effort"],
            "resume_session": resume_session or "",
            "images": list(images or []),
            "ownership": ownership or {},
            "snapshot_policy": snap_policy,
            "snapshot_policy_digest": policy_digest(snap_policy),
            "pre_snapshot": stored_pre_snap,
            "pre_snapshot_sec": round(pre_snapshot_sec, 6),
            "pre_snapshot_digest": code_snapshot_digest(pre_snap),
            "mode": tstate["mode"] if tstate else None,
            "mode_version": tstate.get("mode_version", 1) if tstate else None,
            "requirement_version": int(tstate.get("requirement_version", 1)) if tstate else None,
            "contract_version": int((tstate.get("contract") or {}).get("version", 0)) if tstate else None,
            "prepared_code_change_seq": prepared_code_change_seq,
            "prompt_path": prompt_path,
            "expected_output_path": expected_out_path,
            "prep_path": prep_path,
            "runtime_attachments": ctx_attachments + diff_attachments,
            "force": bool(force),
            "fix_cycles": {i["id"]: int(i.get("fix_cycle", 0)) for i in (tissues or {}).get("issues", [])}
                          if scene["id"] == "verify" else {},
        }
        write_json_atomic(prep_path, prep)
        if resolved_task_id:
            with locked_task(resolved_project_dir, resolved_task_id) as (lock_tdir, lock_state, lock_ledger):
                lock_state.setdefault("prepared_runs", {})[run_id] = _prep_digest(prep)
                save_task(lock_tdir, lock_state, lock_ledger)
        else:
            write_json_atomic(_standalone_record(run_id), _prep_digest(prep))
        return prep
    except BaseException as err:
        _audit_failure(audit_context, err)
        raise


def _audit_post_run_workspace(prep: dict[str, Any], delta: dict[str, Any]) -> tuple[list[str], bool, bool]:
    """Unified post-run workspace audit shared by normal ingest and exception paths (closes H-07 & M-11)."""
    audit_problems: list[str] = []
    readonly_violated = False
    ownership_violated = False
    if delta["head_changed"] or delta.get("branch_changed"):
        audit_problems.append(
            f"检测到未经授权的 Git 提交或分支切换（HEAD {delta['head_before'][:8]} -> {delta['head_after'][:8]}，branch_changed={delta.get('branch_changed')}）"
        )
        readonly_violated = True
    if not prep["scene_write"] and delta["changed_files"]:
        audit_problems.append("只读场景触发写保护告警，以下文件发生变更：" + ", ".join(delta["changed_files"][:20]))
        readonly_violated = True
    if prep["scene_write"] and delta["changed_files"] and prep.get("ownership"):
        own_check = check_file_ownership(
            delta["changed_files"],
            owned_globs=prep["ownership"].get("owned"),
            shared_globs=prep["ownership"].get("shared"),
            excluded_globs=prep["ownership"].get("excluded"),
        )
        if own_check["excluded_violations"]:
            audit_problems.append("修改了明确排除的文件：" + ", ".join(own_check["excluded_violations"]))
            ownership_violated = True
        if own_check["outside_owned"]:
            audit_problems.append("修改了角色归属白名单之外的文件：" + ", ".join(own_check["outside_owned"]))
            ownership_violated = True
    return audit_problems, readonly_violated, ownership_violated


def _prep_digest(prep: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(prep, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _standalone_record(run_id: str) -> str:
    return os.path.join(data_dir(), "prepared_runs", run_id + ".json")


def _validate_prep(prep: dict[str, Any], state: dict[str, Any] | None) -> None:
    run_id = prep["run_id"]
    expected = ((state.get("prepared_runs") or {}).get(run_id) if state is not None
                else read_json(_standalone_record(run_id)))
    if not expected or expected != _prep_digest(prep):
        raise TeamError("准备记录未登记或与登记摘要不一致，请重新 prepare", 1)
    folder = prep["folder"]
    project = prep["project_dir"]
    if (not os.path.isdir(folder) or not os.path.isdir(project)
            or os.path.realpath(folder) != folder or os.path.realpath(project) != project):
        raise TeamError("准备记录中的目录已重定向", 1)
    if state is not None:
        if (state["folder"] != project or state["task_id"] != prep["task_id"]
                or prep["task_dir"] != task_dir(project, prep["task_id"])):
            raise TeamError("入库任务与主项目目录不匹配", 1)
        if folder != project:
            ws = state.get("workspaces", {}).get(prep["role"]) or {}
            if prep["scene"] in ("review", "verify", "accept") or ws.get("work_dir") != folder:
                raise TeamError("执行目录与任务工作区不匹配", 1)
    runs = (os.path.join(prep["task_dir"], "runs") if state is not None
            else os.path.join(tempfile.gettempdir(), "agent-team-runs"))
    prefix = os.path.join(runs, run_id)
    if (os.path.realpath(runs) != os.path.abspath(runs)
            or prep["expected_output_path"] != prefix + ".output.txt"
            or prep["prep_path"] != prefix + ".prep.json"):
        raise TeamError("入库路径与准备记录不匹配", 1)


def _audit_failure(prep: dict[str, Any], err: BaseException) -> None:
    """Keep the original exception. Atomically revoke task run (write OR read) then release global dir lease under dir_leases_lock -> task_lock (closes H-02 & M-R2!)."""
    try:
        rid = prep["run_id"]
        proj_dir = os.path.realpath(str(prep.get("project_dir") or prep["folder"]))
        exec_dir = os.path.realpath(str(prep["folder"]))
        is_write = bool(prep.get("scene_write"))
        with file_lock(dir_leases_lock_path()):
            if not prep.get("task_id"):
                release_dir_lease_unlocked(proj_dir, exec_dir, rid, write=is_write)
                return
            with locked_task(proj_dir, prep["task_id"]) as (tdir, state, ledger):
                invalid = state["review_control"].setdefault("invalid_runs", [])
                # Revoke BOTH write AND read failed runs BEFORE freeing global lease (closes H-02!)
                revoked_all = state.setdefault("revoked_runs", [])
                revoked_changed = False
                if rid not in revoked_all:
                    revoked_all.append(rid)
                    revoked_changed = True
                active_writes = state.get("active_write_runs")
                lease_released = False
                if isinstance(active_writes, dict):
                    holder = active_writes.get(exec_dir)
                    if isinstance(holder, dict) and holder.get("run_id") == rid:
                        active_writes.pop(exec_dir, None)
                        revoked_w = state.setdefault("revoked_write_runs", [])
                        if rid not in revoked_w:
                            revoked_w.append(rid)
                        lease_released = True
                if rid in state.get("ingested_runs", {}) or any(r.get("run_id") == rid for r in invalid):
                    if lease_released or revoked_changed:
                        save_task(tdir, state, ledger)
                else:
                    kind = "schema_or_adapter"
                    reason = "运行异常：" + redact_secrets(str(err))[:300]
                    try:
                        if "pre_snapshot" not in prep:
                            raise TeamError("缺少运行前快照", 2)
                        raw_pol = prep.get("snapshot_policy")
                        audit_policy = (
                            validate_snapshot_policy(raw_pol)
                            if raw_pol is not None
                            else resolve_snapshot_policy(exec_dir, mode="run")
                        )
                        if (
                            raw_pol is not None
                            and prep.get("snapshot_policy_digest")
                            and prep["snapshot_policy_digest"] != policy_digest(audit_policy)
                        ):
                            raise TeamError("异常审计快照策略摘要不一致", 2)
                        pre_snap_mat = materialize_audit_snapshot(prep["pre_snapshot"], _audit_manifest_path(prep))
                        delta = diff_snapshots(pre_snap_mat, snapshot(exec_dir, policy=audit_policy))
                        problems, readonly, ownership = _audit_post_run_workspace(prep, delta)
                        if readonly or ownership:
                            kind = "readonly" if readonly else "ownership"
                            reason = "；".join(problems)
                        if exec_dir == proj_dir:
                            _sync_workspace_unlocked(proj_dir, state)
                    except Exception as audit_err:
                        kind = "audit"
                        reason += f"；快照核查失败：{type(audit_err).__name__}"
                    invalid.append({"run_id": rid, "at": utc_now_iso(), "role": prep["role"], "scene": prep["scene"],
                                    "lens": prep.get("lens", ""), "violation_type": kind, "reason": reason,
                                    "resolved": False, "superseded_by": ""})
                    save_task(tdir, state, ledger)
            # ALWAYS release dir lease OUTSIDE task_lock (strict lock order: dir_leases_lock -> project_lock -> task_lock!)
            release_dir_lease_unlocked(proj_dir, exec_dir, rid, write=is_write)
    except Exception as audit_err:
        say(f"警告：未能持久化运行异常记录：{audit_err}")
    finally:
        cleanup_runtime_run(prep["folder"], prep["run_id"])


def ingest_run(prep: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """Authenticate the entire manifest before snapshots, output writes or cleanup."""
    if (not isinstance(prep, dict) or not isinstance(prep.get("run_id"), str)
            or not re.fullmatch(r"run-[a-z0-9_-]+", prep["run_id"])):
        raise TeamError("非法准备记录或运行编号", 1)
    tid = prep.get("task_id")
    is_write = bool(prep.get("scene_write"))
    if tid:
        project = prep.get("project_dir")
        if not isinstance(project, str) or not isinstance(tid, str) or not os.path.isfile(
            os.path.join(task_dir(project, tid), "state.json")
        ):
            raise TeamError("准备记录没有对应任务", 1)
        state = load_task(project, tid)[1]
        # Verify manifest digest FIRST, then return already-ingested result immediately (healing any orphan lease!)
        expected_digest = (state.get("prepared_runs") or {}).get(prep["run_id"])
        if not expected_digest or expected_digest != _prep_digest(prep):
            raise TeamError("准备记录未登记或与登记摘要不一致，请重新 prepare", 1)
        existing = state.get("ingested_runs", {}).get(prep["run_id"])
        if existing:
            with file_lock(dir_leases_lock_path()):
                release_dir_lease_unlocked(project, prep["folder"], prep["run_id"], write=is_write)
            return existing
        _validate_prep(prep, state)
        revoked_set = set(state.get("revoked_runs") or []) | set(state.get("revoked_write_runs") or [])
        invalid_ids = {r.get("run_id") for r in (state.get("review_control", {}).get("invalid_runs") or []) if isinstance(r, dict)}
        if prep["run_id"] in revoked_set or prep["run_id"] in invalid_ids:
            raise TeamError(
                f"运行 {prep['run_id']} 的租约已被释放/撤销或曾发生异常，禁止迟到入库。",
                1,
            )
        with file_lock(dir_leases_lock_path()):
            lease_ok = verify_dir_lease_unlocked(project, prep["folder"], prep["run_id"], write=is_write)
        if is_write:
            active_holder = (state.get("active_write_runs") or {}).get(os.path.realpath(prep["folder"]))
            if not isinstance(active_holder, dict) or active_holder.get("run_id") != prep["run_id"] or not lease_ok:
                raise TeamError(
                    f"写入运行 {prep['run_id']} 已不再持有目录 {prep['folder']} 的有效写租约（任务级/全局校验未通过），禁止迟到入库。",
                    1,
                )
        elif not lease_ok:
            raise TeamError(
                f"只读运行 {prep['run_id']} 已不再持有目录 {prep['folder']} 的有效读租约，禁止迟到入库。",
                1,
            )
    else:
        _validate_prep(prep, None)
        proj_standalone = os.path.realpath(str(prep.get("project_dir") or prep["folder"]))
        with file_lock(dir_leases_lock_path()):
            if not verify_dir_lease_unlocked(proj_standalone, prep["folder"], prep["run_id"], write=is_write):
                kind_label = "写" if is_write else "读"
                raise TeamError(
                    f"独立运行 {prep['run_id']} 已不再持有目录 {prep['folder']} 的有效全局{kind_label}租约，禁止迟到入库。",
                    1,
                )
    try:
        result = _ingest_validated(prep, **kwargs)
    except BaseException as err:
        _audit_failure(prep, err)
        raise
    cleanup_runtime_run(prep["folder"], prep["run_id"])
    return result


def _ingest_validated(
    prep: dict[str, Any],
    *,
    raw_answer: str,
    session_id: str = "",
    actual_model: str = "",
    reported_model: str = "",
    model_verified: bool = False,
    sandbox: str = "",
    elapsed_sec: float = 0.0,
    adapter_problems: list[str] | None = None,
) -> dict[str, Any]:
    """Phase 2: lock-first idempotent audit (before overwriting output!), schema & ownership checks, atomic commit."""
    exec_folder = os.path.realpath(prep["folder"])
    project_dir = os.path.realpath(prep.get("project_dir") or exec_folder)
    scene_id = prep["scene"]
    role = prep["role"]
    run_id = prep["run_id"]
    task_id = prep.get("task_id")
    session_id = str(session_id or "").strip()

    raw_pol = prep.get("snapshot_policy")
    snap_policy = validate_snapshot_policy(raw_pol) if raw_pol is not None else resolve_snapshot_policy(exec_folder, mode="run")
    if (
        raw_pol is not None
        and prep.get("snapshot_policy_digest")
        and prep["snapshot_policy_digest"] != policy_digest(snap_policy)
    ):
        raise TeamError("准备记录中的快照审计策略摘要不一致，拒绝入库", 1)
    pre_snap = materialize_audit_snapshot(prep["pre_snapshot"], _audit_manifest_path(prep))
    post_ignored_index: dict[str, list[str]] = {}
    snapshot_start = time.perf_counter()
    post_snap = snapshot(exec_folder, policy=snap_policy, out_ignored_index=post_ignored_index)
    snapshot_sec = round(time.perf_counter() - snapshot_start + prep.get("pre_snapshot_sec", 0), 6)
    delta = diff_snapshots(pre_snap, post_snap)
    problems: list[str] = list(adapter_problems or [])
    has_adapter_problems = bool(adapter_problems)
    audit_problems, readonly_violated, ownership_violated = _audit_post_run_workspace(prep, delta)
    problems.extend(audit_problems)

    structured: dict[str, Any] = {}
    schema_errors: list[str] = []
    if prep.get("schema"):
        structured, schema_errors = parse_and_validate_structured_output(raw_answer, prep["schema"])
        if schema_errors:
            problems.append("结构化输出校验失败：" + "；".join(schema_errors[:5]))

    req_model = prep.get("model") or "default"
    rep_model = reported_model or (actual_model if model_verified else "")
    display_model = rep_model if rep_model else f"{req_model} (unverified)"

    ingestion_summary: dict[str, Any] = {}
    stale_acs: list[str] = []

    is_write = bool(prep.get("scene_write"))
    if task_id:
        # Strict global lock order: dir_leases_lock -> project_lock (if legacy cleanup) -> task_lock (NEVER task_lock -> project_lock!)
        with file_lock(dir_leases_lock_path()):
            replayed_result: dict[str, Any] | None = None
            with locked_task(project_dir, task_id) as (tdir, tstate, tledger):
                _validate_prep(prep, tstate)
                # Check idempotency BEFORE touching expected_output_path so original audit artifact is NEVER clobbered!
                existing_ingested = (tstate.get("ingested_runs") or {}).get(run_id)
                if existing_ingested:
                    replayed_result = existing_ingested
            if replayed_result is not None:
                release_dir_lease_unlocked(project_dir, exec_folder, run_id, write=is_write)
                return replayed_result
            with locked_task(project_dir, task_id) as (tdir, tstate, tledger):
                _validate_prep(prep, tstate)
                revoked_set = set(tstate.get("revoked_runs") or []) | set(tstate.get("revoked_write_runs") or [])
                invalid_ids = {r.get("run_id") for r in (tstate.get("review_control", {}).get("invalid_runs") or []) if isinstance(r, dict)}
                if run_id in revoked_set or run_id in invalid_ids:
                    raise TeamError(
                        f"运行 {run_id} 的租约已被释放/撤销或曾发生异常，禁止迟到入库。",
                        1,
                    )
                lease_ok = verify_dir_lease_unlocked(project_dir, exec_folder, run_id, write=is_write)
                if is_write:
                    active_writes = tstate.get("active_write_runs")
                    holder = active_writes.get(exec_folder) if isinstance(active_writes, dict) else None
                    if (
                        not isinstance(holder, dict)
                        or holder.get("run_id") != run_id
                        or not lease_ok
                    ):
                        raise TeamError(
                            f"写入运行 {run_id} 已不再持有目录 {exec_folder} 的有效写租约（任务级/全局校验未通过），禁止迟到入库。",
                            1,
                        )
                    active_writes.pop(exec_folder, None)
                elif not lease_ok:
                    raise TeamError(
                        f"只读运行 {run_id} 已不再持有目录 {exec_folder} 的有效读租约，禁止迟到入库。",
                        1,
                    )

                validate_mode_invariants(tstate)
                write_text_atomic(prep["expected_output_path"], raw_answer)

                # Sync real workspace state against latest_snapshot BEFORE overwriting latest_snapshot (prevents H04 swallowing edits!)
                if os.path.realpath(exec_folder) == os.path.realpath(project_dir):
                    sync_info = _sync_workspace_unlocked(project_dir, tstate)
                    stale_acs = sync_info["newly_stale_acs"]
                code_changed_during_run = (
                    prep.get("prepared_code_change_seq") is not None
                    and int(tstate.get("code_change_seq", 0)) != int(prep["prepared_code_change_seq"])
                )

                # Detect requirement/contract drift (handles v0 -> v1 accurately via `is not None`)
                mode_version = tstate.get("mode_version", 1)
                prepared_version = prep.get("mode_version", 1)
                mode_drifted = (not _matches_mode_version(prepared_version, mode_version)
                                or prep.get("mode", tstate["mode"]) != tstate["mode"])
                version_drifted = mode_drifted
                if mode_drifted:
                    problems.append(f"协作模式版本漂移（v{prepared_version} -> v{mode_version}），结果已过期")
                if prep.get("requirement_version") is not None and int(tstate.get("requirement_version", 1)) != int(prep["requirement_version"]):
                    problems.append(
                        f"执行期间需求版本已变更（v{prep['requirement_version']} -> v{tstate['requirement_version']}），结果已过期"
                    )
                    version_drifted = True
                if prep.get("contract_version") is not None and int((tstate.get("contract") or {}).get("version", 0)) != int(prep["contract_version"]):
                    problems.append(
                        f"执行期间契约版本已变更（v{prep['contract_version']} -> v{tstate['contract']['version']}），结果已过期"
                    )
                    version_drifted = True

                rc = tstate["review_control"]
                reused_session = scene_id in ("review", "accept") and (
                    _prior_mode_session(rc, session_id) or _prior_mode_session(rc, _norm_session_id(prep.get("resume_session")))
                )
                if session_id and not mode_drifted and not reused_session:
                    tstate.setdefault("sessions", {})[role] = {
                        "mode_version": mode_version,
                        "engine": prep["engine"],
                        "member": prep["member"],
                        "model": display_model,
                        "requested_model": req_model,
                        "reported_model": rep_model,
                        "model_verified": bool(rep_model),
                        "session_id": session_id,
                        "exec_folder": exec_folder,
                        "updated_at": utc_now_iso(),
                    }
                tstate.setdefault("role_runs", []).append(
                    {
                        "run_id": run_id,
                        "at": utc_now_iso(),
                        "scene": scene_id,
                        "role": role,
                        "mode_version": prepared_version,
                        "lens": prep.get("lens", ""),
                        "engine": prep["engine"],
                        "member": prep["member"],
                        "requested_model": req_model,
                        "reported_model": rep_model,
                        "model_verified": bool(rep_model),
                        "model": display_model,
                        "session_id": session_id,
                        "sandbox": sandbox or prep["engine"],
                        "elapsed_sec": round(elapsed_sec, 2),
                        "snapshot_sec": snapshot_sec,
                        "changed_files": delta["changed_files"],
                        "schema_valid": not schema_errors,
                        "verdict": str(structured.get("verdict") or ""),
                        "problems": problems,
                        "output_path": prep["expected_output_path"],
                    }
                )
                tstate["metrics"]["total_runs"] = int(tstate["metrics"].get("total_runs", 0)) + 1
                tstate["metrics"]["total_elapsed_sec"] = round(
                    float(tstate["metrics"].get("total_elapsed_sec", 0.0)) + elapsed_sec, 2
                )

                scene_phase_map = {
                    "plan": "planning",
                    "implement": "developing",
                    "review": "reviewing",
                    "verify": "fixing",
                    "accept": "accepting",
                }
                if not mode_drifted and scene_id in scene_phase_map and tstate.get("state") != "completed":
                    tstate["state"] = scene_phase_map[scene_id]

                cur_lens = str(prep.get("lens") or "")
                lens_mismatch = False
                if scene_id == "review" and structured and not schema_errors:
                    payload_lens = str(structured.get("lens") or "").strip().lower()
                    cur_lens = cur_lens or payload_lens
                    tstate["role_runs"][-1]["lens"] = cur_lens
                    if payload_lens != cur_lens:
                        problems.append(f"评审返回视角（{payload_lens}）与请求视角（{cur_lens}）不一致")
                        lens_mismatch = True

                identity_violated = reused_session
                if reused_session:
                    problems.append(f"{scene_id} 复用了升档前会话，请新建会话")
                elif scene_id == "review":
                    identity_error = _review_identity_error(tstate, role, session_id, scene_id)
                    if identity_error:
                        problems.append(identity_error)
                        identity_violated = True

                disqualified = (
                    readonly_violated
                    or ownership_violated
                    or identity_violated
                    or lens_mismatch
                    or bool(schema_errors)
                    or version_drifted
                    or has_adapter_problems
                )
                if disqualified:
                    vtype = (
                        "readonly"
                        if readonly_violated
                        else "ownership"
                        if ownership_violated
                        else "identity"
                        if identity_violated
                        else "drift"
                        if version_drifted
                        else "schema_or_adapter"
                    )
                    rc.setdefault("invalid_runs", []).append(
                        {
                            "run_id": run_id,
                            "at": utc_now_iso(),
                            "role": role,
                            "scene": scene_id,
                            "lens": cur_lens,
                            "violation_type": vtype,
                            "reason": "；".join(problems[:3]),
                            "resolved": False,
                            "superseded_by": "",
                        }
                    )
                else:
                    if structured:
                        if scene_id == "review":
                            review_key = f"{role}:{cur_lens or 'default'}"
                            verdict = str(structured.get("verdict") or "")
                            rc.setdefault("review_verdicts", {})[review_key] = verdict
                            if verdict != "blocked":
                                prev_review_sid = _norm_session_id((rc.get("full_reviews_done") or {}).get(review_key))
                                prev_role_snap = (rc.get("review_snapshots_by_role") or {}).get(review_key)
                                if prev_role_snap and prev_review_sid and prev_review_sid != session_id:
                                    rc.setdefault("review_snapshots_by_session", {}).setdefault(
                                        f"{review_key}@{prev_review_sid}", prev_role_snap
                                    )
                                rc.setdefault("full_reviews_done", {})[review_key] = session_id
                                rev_snap_dir = os.path.join(tdir, "review_snapshots", run_id)
                                post_code_snap = to_code_snapshot(post_snap)
                                _, snap_warns = save_dirty_file_snapshots(exec_folder, post_code_snap, rev_snap_dir)
                                for sw in snap_warns:
                                    say(f"评审快照提示：{sw}")
                                base_obj = tstate.get("baseline") or {}
                                prev_role_idx = (prev_role_snap or {}).get("ignored_index")
                                merged_ign_idx = _merge_ignored_indexes(
                                    {
                                        "files": base_obj.get("preexisting_ignored") or [],
                                        "dirs": base_obj.get("preexisting_ignored_dirs") or [],
                                    },
                                    prev_role_idx,
                                    post_ignored_index,
                                )
                                snap_rec = {
                                    "snapshot": post_code_snap,
                                    "files_dir": rev_snap_dir,
                                    "ignored_index": merged_ign_idx,
                                }
                                rc.setdefault("review_snapshots_by_role", {})[review_key] = snap_rec
                                rc.setdefault("review_snapshots_by_session", {})[f"{review_key}@{session_id}"] = snap_rec
                                rc.setdefault("review_records", {})[review_key] = {
                                    "role": role,
                                    "mode_version": mode_version,
                                    "lens": cur_lens or "default",
                                    "session_id": session_id,
                                    "code_change_seq": int(prep.get("prepared_code_change_seq") or 0)
                                    if code_changed_during_run
                                    else int(tstate.get("code_change_seq", 0)),
                                    "snapshot_digest": code_snapshot_digest(post_code_snap),
                                    "status": "needs_verify" if code_changed_during_run else "valid",
                                    "stale_files": ["代码在评审执行期间发生变化"] if code_changed_during_run else [],
                                    "updated_at": utc_now_iso(),
                                }
                                if tstate["metrics"].get("first_pass_review") is None:
                                    tstate["metrics"]["first_pass_review"] = verdict == "pass"
                            ingestion_summary = ingest_review_issues_unlocked(
                                tstate,
                                tledger,
                                source_role=role,
                                source_session=session_id,
                                source_lens=cur_lens,
                                raw_issues=structured.get("issues") or [],
                                is_verify_round=False,
                                source_run_id=run_id,
                            )
                        elif scene_id == "verify":
                            ingestion_summary = apply_verify_results_unlocked(
                                tstate,
                                tledger,
                                verifier_role=role,
                                verifier_session=session_id,
                                verify_payload=structured,
                                source_run_id=run_id,
                                force=bool(prep.get("force", False)),
                                lens=cur_lens,
                                prepared_cycles=prep["fix_cycles"],
                            )
                            if ingestion_summary.get("rejected_reason"):
                                problems.append(str(ingestion_summary["rejected_reason"]))
                            elif ingestion_summary.get("rejected_closures"):
                                problems.extend(ingestion_summary["rejected_closures"])
                            elif ingestion_summary.get("verdict") != "blocked":
                                verify_key = f"{role}:{cur_lens or 'default'}"
                                unchecked_items = [
                                    str(u).strip() for u in (structured.get("unchecked_items") or []) if str(u).strip()
                                ]
                                added_items = (ingestion_summary.get("new_issues") or {}).get("added_active") or []
                                added_ids = {item["id"] if isinstance(item, dict) else str(item) for item in added_items}
                                new_blocking = [
                                    i for i in (tledger.get("issues") or [])
                                    if i.get("id") in added_ids and _is_blocking_issue_record(i)
                                ]
                                rec = (rc.get("review_records") or {}).get(verify_key)
                                needs_rec_restore = isinstance(rec, dict) and rec.get("status") == "needs_verify"
                                restore_block_reasons: list[str] = []
                                if needs_rec_restore:
                                    orig_sess = _norm_session_id(rec.get("session_id"))
                                    if orig_sess and session_id != orig_sess:
                                        restore_block_reasons.append(
                                            f"专业评审 {verify_key} 增量复核必须由原评审会话（{orig_sess}）执行，当前为 {session_id!r}"
                                        )
                                    if unchecked_items:
                                        restore_block_reasons.append(
                                            f"复核明确声明存在未检查项（{', '.join(unchecked_items[:5])}），不能恢复 {verify_key} 为 valid"
                                        )
                                    if code_changed_during_run:
                                        restore_block_reasons.append(
                                            f"复核执行期间代码再次发生变化，不能恢复 {verify_key} 为 valid"
                                        )

                                if restore_block_reasons:
                                    problems.extend(restore_block_reasons)
                                elif (
                                    not code_changed_during_run
                                    and ingestion_summary.get("verdict") == "all_verified"
                                    and not new_blocking
                                ):
                                    # Advance review snapshot ONLY when verify cleanly passes with zero blocking new issues (closes M-R4 / M7!)
                                    rev_snap_dir = os.path.join(tdir, "review_snapshots", run_id)
                                    post_code_snap = to_code_snapshot(post_snap)
                                    _, snap_warns = save_dirty_file_snapshots(exec_folder, post_code_snap, rev_snap_dir)
                                    for sw in snap_warns:
                                        say(f"复核快照提示：{sw}")
                                    base_obj = tstate.get("baseline") or {}
                                    session_snaps = rc.setdefault("review_snapshots_by_session", {})
                                    sess_snap_key = f"{verify_key}@{session_id}"
                                    prev_role_idx = ((rc.get("review_snapshots_by_role") or {}).get(verify_key) or {}).get("ignored_index")
                                    merged_ign_idx = _merge_ignored_indexes(
                                        {
                                            "files": base_obj.get("preexisting_ignored") or [],
                                            "dirs": base_obj.get("preexisting_ignored_dirs") or [],
                                        },
                                        prev_role_idx,
                                        (session_snaps.get(sess_snap_key) or {}).get("ignored_index"),
                                        post_ignored_index,
                                    )
                                    snap_rec = {
                                        "snapshot": post_code_snap,
                                        "files_dir": rev_snap_dir,
                                        "ignored_index": merged_ign_idx,
                                    }
                                    session_snaps[sess_snap_key] = snap_rec
                                    current = (rc.get("full_reviews_done") or {}).get(verify_key)
                                    if not current or current == session_id:
                                        rc.setdefault("review_snapshots_by_role", {})[verify_key] = snap_rec
                                    if needs_rec_restore:
                                        rec["status"] = "valid"
                                        rec["stale_files"] = []
                                        rec["code_change_seq"] = int(tstate.get("code_change_seq", 0))
                                        rec["snapshot_digest"] = code_snapshot_digest(post_code_snap)
                                        rec["verified_by_run_id"] = run_id
                                        rec["updated_at"] = utc_now_iso()
                        elif scene_id == "accept":
                            ingestion_summary = apply_acceptance_results_unlocked(
                                project_dir,
                                tstate,
                                tledger,
                                qa_role=role,
                                qa_session=session_id,
                                lens=cur_lens,
                                acceptance_payload=structured,
                                source_run_id=run_id,
                                source_mode_version=prepared_version,
                            )
                            if ingestion_summary.get("evidence_errors"):
                                problems.extend(str(e) for e in ingestion_summary["evidence_errors"][:3])

                    if not problems and structured.get("verdict") != "blocked":
                        # Clean compliant run supersedes earlier non-security invalid runs (schema/drift) ONLY for same (role, scene, lens)!
                        for prev_inv in rc.get("invalid_runs") or []:
                            if (
                                not prev_inv.get("resolved")
                                and not prev_inv.get("superseded_by")
                                and prev_inv.get("run_id") != run_id
                                and prev_inv.get("role") == role
                                and prev_inv.get("scene") == scene_id
                                and str(prev_inv.get("lens") or "") == cur_lens
                                and prev_inv.get("violation_type") in ("schema_or_adapter", "drift")
                            ):
                                prev_inv["superseded_by"] = run_id

                result = {
                    "run_id": run_id,
                    "scene": scene_id,
                    "role": role,
                    "engine": prep["engine"],
                    "member": prep["member"],
                    "requested_model": req_model,
                    "reported_model": rep_model,
                    "model_verified": bool(rep_model),
                    "model": display_model,
                    "session_id": session_id,
                    "sandbox": sandbox,
                    "elapsed_sec": round(elapsed_sec, 2),
                    "snapshot_sec": snapshot_sec,
                    "changed_files": delta["changed_files"],
                    "stale_acs": stale_acs,
                    "schema_valid": not schema_errors,
                    "schema_errors": schema_errors,
                    "structured": structured,
                    "ingestion": ingestion_summary,
                    "problems": problems,
                    "answer": raw_answer,
                }
                tstate.setdefault("ingested_runs", {})[run_id] = result
                save_task(tdir, tstate, tledger)
            # Release project-wide write/read lease inside the SAME project_lock critical section! (closes M-R1 & M-R3!)
            release_dir_lease_unlocked(project_dir, exec_folder, run_id, write=bool(prep.get("scene_write")))
    else:
        with file_lock(dir_leases_lock_path()):
            if not verify_dir_lease_unlocked(project_dir, exec_folder, run_id, write=is_write):
                kind_label = "写" if is_write else "读"
                raise TeamError(
                    f"独立运行 {run_id} 已不再持有目录 {exec_folder} 的有效全局{kind_label}租约，禁止迟到入库。",
                    1,
                )
            write_text_atomic(prep["expected_output_path"], raw_answer)
            result = {
                "run_id": run_id,
                "scene": scene_id,
                "role": role,
                "engine": prep["engine"],
                "member": prep["member"],
                "requested_model": req_model,
                "reported_model": rep_model,
                "model_verified": bool(rep_model),
                "model": display_model,
                "session_id": session_id,
                "sandbox": sandbox,
                "elapsed_sec": round(elapsed_sec, 2),
                "snapshot_sec": snapshot_sec,
                "changed_files": delta["changed_files"],
                "stale_acs": stale_acs,
                "schema_valid": not schema_errors,
                "schema_errors": schema_errors,
                "structured": structured,
                "ingestion": ingestion_summary,
                "problems": problems,
                "answer": raw_answer,
            }
            release_dir_lease_unlocked(project_dir, exec_folder, run_id, write=is_write)
    res_path = prep["prep_path"].removesuffix(".prep.json") + ".result.json"
    try:
        write_json_atomic(res_path, result)
    except OSError as err:
        if not task_id:
            raise
        say(f"任务已入库，结果镜像写入失败：{err}")
    return result


def execute_cli_run(
    *,
    scene_name: str,
    folder: str,
    task_text: str,
    task_id: str | None = None,
    project_dir: str | None = None,
    role: str | None = None,
    lens: str = "",
    to_member: str | None = None,
    host: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    resume_session: str | None = None,
    diff_base: str | None = None,
    images: list[str] | None = None,
    allow_dirty: bool = False,
    force: bool = False,
    timeout_override: float | None = None,
) -> dict[str, Any]:
    """Execute full CLI/ACP dispatch with guaranteed cleanup & read-only violation logging on any exception."""
    prep = prepare_run(
        scene_name=scene_name,
        folder=folder,
        task_text=task_text,
        task_id=task_id,
        project_dir=project_dir,
        role=role,
        lens=lens,
        to_member=to_member,
        host=host,
        model=model,
        effort=effort,
        resume_session=resume_session,
        diff_base=diff_base,
        images=images,
        allow_dirty=allow_dirty,
        force=force,
    )
    if prep["engine"] == "native":
        return {
            "native_dispatch_required": True,
            "prep": prep,
            "message": (
                f"角色 {prep['role']} 配置为原生 Subagent（{prep['member']}）。"
                f"请用宿主原生 Subagent 读取 `{prep['prompt_path']}` 执行，然后将结果传给 "
                f"`team.py ingest {prep['prep_path']} <output_file> --session-id <conversation_id>`。"
            ),
        }

    member_name = prep["member"]
    member_cfg: dict[str, Any] = {}
    dispatched = False
    try:
        cfg = load_config(required=True)
        member_cfg = dict(cfg["members"][member_name])
        member_cfg["cmd"] = [newest_path(member_cfg["cmd"][0]) or member_cfg["cmd"][0]] + member_cfg["cmd"][1:]
        prompt_text = read_text_utf8(prep["prompt_path"])

        log_path = prep["prep_path"].removesuffix(".prep.json") + ".log"
        started = time.time()
        say(
            f"派发 {prep['role']} -> {member_name}（场景 {prep['scene']}，"
            f"{'可写' if prep['scene_write'] else '只读'}，模型 {prep['model'] or '默认'}，深度 {prep['effort'] or '默认'}），日志：{log_path}"
        )

        dispatched = True
        with open(log_path, "w+", encoding="utf-8") as log:
            got = dispatch_cli_member(
                member_cfg,
                name=member_name,
                model=prep["model"],
                effort=prep["effort"],
                folder=prep["folder"],
                prompt=prompt_text,
                write=prep["scene_write"],
                exec_allowed=prep["scene_exec"],
                resume=prep["resume_session"] or None,
                schema_path=prep["schema_path"],
                images=prep["images"],
                log=log,
                timeout_override=timeout_override,
                run_id=prep["run_id"],
            )

        elapsed = time.time() - started
        note_member_success(member_name, f"{member_name}:{got['session']}" if got.get("session") else "", 1)

        with file_lock(config_lock_path()):
            latest = load_config(required=False)
            if member_name in latest["members"]:
                prev_t = latest["tested"].get(member_name) or {}
                prev_t["at"] = utc_now_iso()[:10]
                prev_t["answers"] = True
                latest["tested"][member_name] = prev_t
                save_config(latest)

        say(f"{member_name} 完成，耗时 {int(elapsed) // 60} 分 {int(elapsed) % 60} 秒")
        return ingest_run(
            prep,
            raw_answer=got["answer"],
            session_id=got.get("session", ""),
            actual_model=got.get("actual_model", ""),
            reported_model=got.get("reported_model", ""),
            model_verified=bool(got.get("model_verified", False)),
            sandbox=got.get("sandbox", ""),
            elapsed_sec=elapsed,
            adapter_problems=got.get("problems") or [],
        )
    except BaseException as err:
        _audit_failure(prep, err)
        if dispatched and isinstance(err, TeamError) and err.code == 2:
            try:
                note_member_failure(member_name, str(err))
            except Exception as cooldown_err:
                say(f"警告：写入成员冷却记录失败：{cooldown_err}")
        if isinstance(err, TeamError) and AUTH_ERROR_RE.search(str(err)) and member_cfg.get("login"):
            say(f"请先在终端登录 {member_name}：{' '.join([member_cfg['cmd'][0]] + member_cfg['login'])}")
        raise
