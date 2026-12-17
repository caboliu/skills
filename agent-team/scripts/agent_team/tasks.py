"""Deterministic task state machine, single-atomic-commit persistence, strict evidence & session verification."""

from __future__ import annotations

import contextlib
from datetime import datetime
import hashlib
import json
import os
import re
import stat
from typing import Any, Iterator

from .config import data_dir, default_mode_policy, discover_global_rules, discover_project_rules, load_config
from .constants import (
    ALL_TASK_STATES,
    CALLER_MODE_SOURCES,
    DEFAULT_REVIEW_VERIFY_BUDGET,
    ISSUE_CATEGORIES,
    ISSUE_SCOPES,
    ISSUE_SEVERITIES,
    ISSUE_STATUSES,
    MODE_RANK,
    SNAPSHOT_SCHEMA_VERSION,
    TASK_EXCEPTION_STATES,
    TASK_ID_RE,
    TASK_PHASES,
    VALID_LENSES,
    VALID_MODE_POLICIES,
    VALID_MODES,
    VALID_ROLES,
)
from .errors import TeamError, say
from .fs_utils import (
    file_lock,
    is_sensitive_path,
    is_within_dir,
    project_id_for,
    read_json,
    redact_secrets,
    utc_now_iso,
    write_json_atomic,
    write_text_atomic,
)
from .schema_utils import compute_issue_fingerprint
from .workspace import (
    _match_any_glob,
    _merge_ignored_indexes,
    capture_baseline,
    code_snapshot,
    code_snapshot_digest,
    diff_code_snapshots,
    diff_snapshots,
    file_sha256,
    inspect_workspace_unintegrated,
    snapshot,
    snapshot_digest,
    to_code_snapshot,
)

ALLOWED_SIGNOFF_ROLES = frozenset({"PM", "PR", "TR", "QA"})
ALLOWED_VERIFIER_ROLES = frozenset({"PR", "TR", "QA"})
SEVERITY_RANK: dict[str, int] = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}


def _evidence_order_num(ev_id: str, ev: dict[str, Any]) -> int:
    if isinstance(ev.get("seq"), int):
        return int(ev["seq"])
    m = re.search(r"(\d+)$", str(ev_id))
    return int(m.group(1)) if m else 0


def _is_blocking_issue_record(issue: dict[str, Any]) -> bool:
    """Unified blocking predicate across ingest, status update, dedup, and completion gate (closes H-03)."""
    return (
        issue.get("severity") in ("P0", "P1")
        or issue.get("category") == "missing_requirement"
        or bool(issue.get("blocks_delivery"))
    )


def _norm_session_id(raw: Any) -> str:
    return str(raw or "").strip()


def _is_real_session_id(raw: Any) -> bool:
    sid = _norm_session_id(raw)
    return bool(sid) and not sid.lower().startswith("run-")


def project_tasks_root(folder: str) -> str:
    return os.path.join(data_dir(), "projects", project_id_for(folder), "tasks")


def project_lock_path(folder: str) -> str:
    return os.path.join(data_dir(), "projects", project_id_for(folder), ".project.lock")


def dir_leases_lock_path() -> str:
    """Global lock for physical-directory RWLock registry (prevents cross-project-dir bypass, closes H-01!)."""
    return os.path.join(data_dir(), ".dir_leases.lock")


def dir_leases_path() -> str:
    """Global physical-directory RWLock registry keyed by os.path.realpath(exec_folder)."""
    return os.path.join(data_dir(), "dir_leases.json")


def standalone_lease_releases_path() -> str:
    return os.path.join(data_dir(), "standalone_lease_releases.json")


def project_write_leases_path(folder: str = "") -> str:
    return dir_leases_path()


def _lease_matches_project(rec: dict[str, Any], project_dir: str) -> bool:
    """Verify lease record belongs to project_dir (supports both new `project_dir` and migrated legacy `project_id`, closes H-01-A & M-02-A!)."""
    norm_proj = os.path.realpath(project_dir)
    rec_proj = str(rec.get("project_dir") or "").strip()
    if rec_proj:
        return os.path.realpath(rec_proj) == norm_proj
    rec_pid = str(rec.get("project_id") or "").strip()
    if rec_pid:
        return rec_pid == project_id_for(norm_proj)
    rec_folder = str(rec.get("folder") or "").strip()
    return bool(rec_folder) and os.path.realpath(rec_folder) == norm_proj


def _legacy_project_lease_files() -> list[tuple[str, str]]:
    """Discover legacy per-project `active_write_leases.json` files (fail-closed on I/O/permission errors!)."""
    projects_root = os.path.join(data_dir(), "projects")
    try:
        entries = sorted(os.listdir(projects_root))
    except FileNotFoundError:
        return []
    except OSError as err:
        raise TeamError(f"扫描旧版项目租约目录失败（{projects_root}）：{err}", 2) from err
    found: list[tuple[str, str]] = []
    for pid in entries:
        lp = os.path.join(projects_root, pid, "active_write_leases.json")
        try:
            st = os.stat(lp)
        except FileNotFoundError:
            continue
        except OSError as err:
            raise TeamError(f"检查旧版项目租约文件失败（{lp}）：{err}", 2) from err
        if stat.S_ISREG(st.st_mode):
            found.append((pid, lp))
    return found


def _is_valid_run_id_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip())


def _parse_lease_file_dict(
    raw: Any,
    *,
    legacy_pid: str = "",
    strict: bool = False,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, dict[str, Any]]]]:
    if not isinstance(raw, dict):
        if strict:
            raise TeamError(f"旧版租约文件顶层必须为对象（dict），当前为 {type(raw).__name__}", 2)
        return {}, {}
    if "writes" in raw or "reads" in raw:
        if strict:
            extra_keys = set(raw.keys()) - {"writes", "reads", "legacy_conflicts"}
            if extra_keys:
                raise TeamError(
                    f"旧版租约文件混用了扁平格式与 writes/reads 结构（未知顶层键：{', '.join(sorted(extra_keys))}），已拒绝迁移。",
                    2,
                )
        raw_writes = raw.get("writes", {})
        raw_reads = raw.get("reads", {})
        if strict and (not isinstance(raw_writes, dict) or not isinstance(raw_reads, dict)):
            raise TeamError("旧版租约文件结构损坏：writes/reads 必须为对象（dict）", 2)
        writes_in = raw_writes if isinstance(raw_writes, dict) else {}
        reads_in = raw_reads if isinstance(raw_reads, dict) else {}
    else:
        if strict:
            for k, v in raw.items():
                if not isinstance(v, dict) or not _is_valid_run_id_str(v.get("run_id")):
                    raise TeamError(f"旧版扁平租约文件条目结构损坏或 run_id 非非空字符串：{k!r}", 2)
        writes_in = {k: v for k, v in raw.items() if isinstance(v, dict) and _is_valid_run_id_str(v.get("run_id"))}
        reads_in = {}
    writes: dict[str, dict[str, Any]] = {}
    for k, v in writes_in.items():
        if isinstance(v, dict) and _is_valid_run_id_str(v.get("run_id")):
            rec = dict(v)
            if legacy_pid and not rec.get("project_id") and not rec.get("project_dir"):
                rec["project_id"] = legacy_pid
            writes[os.path.realpath(k) if os.path.isabs(k) else k] = rec
        elif strict:
            raise TeamError(f"旧版写租约条目结构损坏或 run_id 非非空字符串：{k!r}", 2)
    reads: dict[str, dict[str, dict[str, Any]]] = {}
    for k, rmap in reads_in.items():
        if isinstance(rmap, dict):
            norm_k = os.path.realpath(k) if os.path.isabs(k) else k
            cleaned: dict[str, dict[str, Any]] = {}
            for rid, rv in rmap.items():
                if isinstance(rv, dict) and _is_valid_run_id_str(rv.get("run_id")):
                    rec = dict(rv)
                    if legacy_pid and not rec.get("project_id") and not rec.get("project_dir"):
                        rec["project_id"] = legacy_pid
                    cleaned[rid] = rec
                elif strict:
                    raise TeamError(f"旧版读租约条目结构损坏或 run_id 非非空字符串：{k!r}/{rid!r}", 2)
            if cleaned:
                reads[norm_k] = cleaned
        elif strict:
            raise TeamError(f"旧版读租约映射结构损坏：{k!r}", 2)
    return writes, reads


def _read_dir_lease_state_unlocked(project_dir: str = "") -> dict[str, Any]:
    """Read global physical-directory RWLock lease state, transparently merging ALL legacy per-project leases without dropping duplicates (closes H-01 & M-01!)."""
    raw = read_json(dir_leases_path(), default={})
    writes, reads = _parse_lease_file_dict(raw)
    legacy_conflicts: dict[str, list[dict[str, Any]]] = {}
    if isinstance(raw, dict) and isinstance(raw.get("legacy_conflicts"), dict):
        for k, vlist in raw["legacy_conflicts"].items():
            if isinstance(vlist, list):
                cleaned = [dict(x) for x in vlist if isinstance(x, dict) and x.get("run_id")]
                if cleaned:
                    legacy_conflicts[os.path.realpath(k) if os.path.isabs(k) else k] = cleaned
    migrated_legacy_files: list[tuple[str, str]] = []
    for pid, lp in _legacy_project_lease_files():
        try:
            with open(lp, "rb") as fh:
                raw_bytes = fh.read()
        except FileNotFoundError:
            continue
        except OSError as err:
            raise TeamError(f"读取旧版租约文件失败（{lp}）：{err}", 2) from err
        raw_sha = hashlib.sha256(raw_bytes).hexdigest()
        try:
            l_raw = json.loads(raw_bytes.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as err:
            raise TeamError(f"旧版租约文件损坏或为空（{lp}）：{err}", 2) from err
        lw, lr = _parse_lease_file_dict(l_raw, legacy_pid=pid, strict=True)
        for d, rec in lw.items():
            existing = writes.get(d)
            if existing is None:
                writes[d] = rec
            elif existing.get("run_id") != rec.get("run_id"):
                bucket = legacy_conflicts.setdefault(d, [])
                if not any(x.get("run_id") == rec.get("run_id") for x in bucket):
                    bucket.append(rec)
        for d, rmap in lr.items():
            target = reads.setdefault(d, {})
            for rid, rec in rmap.items():
                target.setdefault(rid, rec)
        migrated_legacy_files.append((lp, raw_sha))
    return {
        "writes": writes,
        "reads": reads,
        "legacy_conflicts": legacy_conflicts,
        "_legacy_files": migrated_legacy_files,
    }


def _write_dir_lease_state_unlocked(project_dir: str, lease_state: dict[str, Any]) -> None:
    legacy_files = list(lease_state.pop("_legacy_files", []) or [])
    payload = {
        "writes": lease_state.get("writes") or {},
        "reads": lease_state.get("reads") or {},
        "legacy_conflicts": lease_state.get("legacy_conflicts") or {},
    }
    write_json_atomic(dir_leases_path(), payload)
    # Remove ONLY exact legacy files under legacy `.project.lock` (global lock order: dir_leases_lock -> project_lock)
    # verifying exact SHA-256 with fail-closed I/O error handling (closes H-01-1 & H-01-2!)
    for lp, expected_sha in legacy_files:
        legacy_lock = os.path.join(os.path.dirname(lp), ".project.lock")
        with file_lock(legacy_lock):
            try:
                with open(lp, "rb") as fh:
                    cur_bytes = fh.read()
            except FileNotFoundError:
                continue
            except OSError as err:
                raise TeamError(
                    f"核验旧版租约文件摘要失败（{lp}）：{err}；已中止迁移以防并发写入，请重试。",
                    2,
                ) from err
            if hashlib.sha256(cur_bytes).hexdigest() != expected_sha:
                raise TeamError(
                    f"旧版租约文件在迁移期间被重建或修改（{lp}），已拒绝删除以防丢失新租约，请重试。",
                    2,
                )
            try:
                os.remove(lp)
            except FileNotFoundError:
                pass
            except OSError as err:
                raise TeamError(
                    f"旧版租约文件清理失败（{lp}）：{err}；请先解除文件占用后重试以免旧租约复活。",
                    2,
                ) from err


def _read_dir_leases_unlocked(project_dir: str = "") -> dict[str, dict[str, Any]]:
    return _read_dir_lease_state_unlocked(project_dir)["writes"]


def _write_dir_leases_unlocked(project_dir: str, leases: dict[str, dict[str, Any]]) -> None:
    st = _read_dir_lease_state_unlocked(project_dir)
    st["writes"] = leases
    _write_dir_lease_state_unlocked(project_dir, st)


def has_active_dir_leases_unlocked(
    project_dir: str,
    exec_folder: str,
    *,
    include_reads: bool = False,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Inspect global write (and optionally read) leases on physical exec_folder. Caller holds dir_leases_lock."""
    norm_dir = os.path.realpath(exec_folder)
    st = _read_dir_lease_state_unlocked(project_dir)
    w = st["writes"].get(norm_dir)
    if not (isinstance(w, dict) and w.get("run_id")):
        c_list = (st.get("legacy_conflicts") or {}).get(norm_dir) or []
        w = c_list[0] if c_list else None
    writer = dict(w) if isinstance(w, dict) and w.get("run_id") else None
    readers: list[dict[str, Any]] = []
    if include_reads:
        rmap = st["reads"].get(norm_dir)
        if isinstance(rmap, dict):
            readers = [dict(v) for v in rmap.values() if isinstance(v, dict) and v.get("run_id")]
    return writer, readers


def acquire_dir_lease_unlocked(
    project_dir: str,
    exec_folder: str,
    *,
    write: bool,
    task_id: str,
    run_id: str,
    role: str,
    scene: str,
) -> dict[str, Any]:
    """Acquire global physical-directory RWLock lease on exec_folder (caller holds dir_leases_lock; closes H-01 & M-R3!)."""
    norm_dir = os.path.realpath(exec_folder)
    st = _read_dir_lease_state_unlocked(project_dir)
    existing_w = st["writes"].get(norm_dir)
    if not (isinstance(existing_w, dict) and existing_w.get("run_id")):
        c_list = (st.get("legacy_conflicts") or {}).get(norm_dir) or []
        existing_w = c_list[0] if c_list else None
    if isinstance(existing_w, dict) and existing_w.get("run_id"):
        if write:
            raise TeamError(
                f"目录 {norm_dir} 正由任务 {existing_w.get('task_id') or '(独立运行)'} 角色 {existing_w.get('role')}（{existing_w.get('run_id')}）持有活跃写入租约，"
                "禁止同目录并发写入；请等待其完成、执行 `task release-write-lock` 释放中断租约，或使用 `workspace create` 隔离并行开发。",
                1,
            )
        raise TeamError(
            f"目录 {norm_dir} 正由任务 {existing_w.get('task_id') or '(独立运行)'} 角色 {existing_w.get('role')}（{existing_w.get('run_id')}）持有活跃写租约，"
            "请等待写入入库后再在该目录执行只读任务，以免并发修改触发只读误报；"
            "多个只读任务之间以及隔离工作区与主目录之间均可并行。",
            1,
        )
    # Flush any pending legacy file migration BEFORE inserting new lease so legacy cleanup OSError NEVER leaks a phantom new lease (closes M-01!)
    if st.get("_legacy_files"):
        _write_dir_lease_state_unlocked(project_dir, st)
    rec = {
        "run_id": run_id,
        "task_id": task_id,
        "project_dir": os.path.realpath(project_dir) if project_dir else norm_dir,
        "role": role,
        "scene": scene,
        "folder": norm_dir,
        "acquired_at": utc_now_iso(),
    }
    if write:
        rmap = st["reads"].get(norm_dir)
        active_readers = [v for v in (rmap or {}).values() if isinstance(v, dict) and v.get("run_id")] if isinstance(rmap, dict) else []
        if active_readers:
            rdesc = ", ".join(f"{r.get('role', '?')}({r.get('run_id', '?')})" for r in active_readers[:5])
            raise TeamError(
                f"目录 {norm_dir} 正由只读运行 {rdesc} 持有活跃读租约，禁止并发写入以免触发只读写保护误报；"
                "请等待只读运行入库，或使用 `workspace create` 隔离工作区并行开发。",
                1,
            )
        st["writes"][norm_dir] = rec
    else:
        st["reads"].setdefault(norm_dir, {})[run_id] = rec
    _write_dir_lease_state_unlocked(project_dir, st)
    return rec


def release_dir_lease_unlocked(
    project_dir: str,
    exec_folder: str,
    run_id: str,
    *,
    write: bool | None = None,
) -> bool:
    """Release global write and/or read lease held by run_id (caller holds dir_leases_lock)."""
    norm_dir = os.path.realpath(exec_folder)
    st = _read_dir_lease_state_unlocked(project_dir)
    changed = False
    if write in (True, None):
        holder = st["writes"].get(norm_dir)
        conflicts_map = st.setdefault("legacy_conflicts", {})
        c_list = conflicts_map.get(norm_dir) or []
        if isinstance(holder, dict) and holder.get("run_id") == run_id:
            if c_list:
                # Promote next queued legacy write holder so concurrent migrated writer is NEVER lost (closes H-01!)
                st["writes"][norm_dir] = c_list.pop(0)
                if not c_list:
                    conflicts_map.pop(norm_dir, None)
            else:
                st["writes"].pop(norm_dir, None)
            changed = True
        elif any(isinstance(x, dict) and x.get("run_id") == run_id for x in c_list):
            new_list = [x for x in c_list if not (isinstance(x, dict) and x.get("run_id") == run_id)]
            if new_list:
                conflicts_map[norm_dir] = new_list
            else:
                conflicts_map.pop(norm_dir, None)
            changed = True
    if write in (False, None):
        rmap = st["reads"].get(norm_dir)
        if isinstance(rmap, dict) and run_id in rmap:
            rmap.pop(run_id, None)
            if not rmap:
                st["reads"].pop(norm_dir, None)
            changed = True
    if changed:
        _write_dir_lease_state_unlocked(project_dir, st)
    return changed


def verify_dir_lease_unlocked(project_dir: str, exec_folder: str, run_id: str, *, write: bool) -> bool:
    """Verify run_id currently holds the global write OR read lease on physical exec_folder (closes H-02!)."""
    norm_dir = os.path.realpath(exec_folder)
    st = _read_dir_lease_state_unlocked(project_dir)
    if write:
        holder = st["writes"].get(norm_dir)
        if isinstance(holder, dict) and holder.get("run_id") == run_id:
            return True
        c_list = (st.get("legacy_conflicts") or {}).get(norm_dir) or []
        return any(isinstance(x, dict) and x.get("run_id") == run_id for x in c_list)
    rmap = st["reads"].get(norm_dir)
    return isinstance(rmap, dict) and isinstance(rmap.get(run_id), dict) and rmap[run_id].get("run_id") == run_id


def verify_dir_write_lease_unlocked(project_dir: str, exec_folder: str, run_id: str) -> bool:
    return verify_dir_lease_unlocked(project_dir, exec_folder, run_id, write=True)


def check_dir_write_lease(project_dir: str, exec_folder: str) -> dict[str, Any] | None:
    """Return active global write lease on physical exec_folder (across ALL tasks & project dirs, closes H-01)."""
    with file_lock(dir_leases_lock_path()):
        writer, _ = has_active_dir_leases_unlocked(project_dir, exec_folder, include_reads=False)
        return writer


def acquire_dir_write_lease(
    project_dir: str,
    exec_folder: str,
    *,
    task_id: str,
    run_id: str,
    role: str,
    scene: str,
) -> dict[str, Any]:
    """Atomically acquire global exclusive write lease on physical exec_folder."""
    with file_lock(dir_leases_lock_path()):
        return acquire_dir_lease_unlocked(
            project_dir,
            exec_folder,
            write=True,
            task_id=task_id,
            run_id=run_id,
            role=role,
            scene=scene,
        )


def release_dir_write_lease(project_dir: str, exec_folder: str, run_id: str) -> bool:
    """Release global write lease ONLY if held by run_id (must be called OUTSIDE task_lock!)."""
    with file_lock(dir_leases_lock_path()):
        return release_dir_lease_unlocked(project_dir, exec_folder, run_id, write=True)


def task_dir(folder: str, task_id: str) -> str:
    if not TASK_ID_RE.fullmatch(task_id):
        raise TeamError(f"任务编号非法：{task_id!r}", 1)
    return os.path.join(project_tasks_root(folder), task_id)


def task_lock_path(tdir: str) -> str:
    return os.path.join(tdir, ".task.lock")


def _next_task_id_unlocked(folder: str) -> str:
    tasks_root = project_tasks_root(folder)
    if not os.path.isdir(tasks_root):
        return "TASK-001"
    nums: list[int] = []
    for name in os.listdir(tasks_root):
        m = re.fullmatch(r"TASK-(\d+)", name)
        if m:
            nums.append(int(m.group(1)))
    return f"TASK-{(max(nums) + 1) if nums else 1:03d}"


def next_task_id(folder: str) -> str:
    with file_lock(project_lock_path(folder)):
        return _next_task_id_unlocked(folder)


def list_tasks(folder: str) -> list[dict[str, Any]]:
    with file_lock(project_lock_path(folder)):
        tasks_root = project_tasks_root(folder)
        if not os.path.isdir(tasks_root):
            return []
        items: list[dict[str, Any]] = []
        for name in sorted(os.listdir(tasks_root)):
            tdir = os.path.join(tasks_root, name)
            st_path = os.path.join(tdir, "state.json")
            if os.path.isfile(st_path):
                with file_lock(task_lock_path(tdir)):
                    st = read_json(st_path)
                items.append(
                    {
                        "task_id": st.get("task_id", name),
                        "title": st.get("title", ""),
                        "mode": st.get("mode", "standard"),
                        "state": st.get("state", "created"),
                        "updated_at": st.get("updated_at", ""),
                    }
                )
        return items


def _read_task_unlocked(tdir: str, task_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    st_path = os.path.join(tdir, "state.json")
    if not os.path.isfile(st_path):
        raise TeamError(f"找不到任务 {task_id}（{st_path} 不存在）", 1)
    state = read_json(st_path)
    if state.get("schema_version") == "1.1":
        state.setdefault("mode_version", 1)
    # Single authoritative atomic source of truth: embedded issues_ledger inside state.json
    if isinstance(state.get("issues_ledger"), dict):
        issues = state["issues_ledger"]
    else:
        issues = read_json(os.path.join(tdir, "issues.json"), default={"next_seq": 1, "issues": []})
        state["issues_ledger"] = issues
    return state, issues


def load_task(folder: str, task_id: str) -> tuple[str, dict[str, Any], dict[str, Any]]:
    tdir = task_dir(folder, task_id)
    with file_lock(task_lock_path(tdir)):
        state, issues = _read_task_unlocked(tdir, task_id)
    return tdir, state, issues


def save_task(
    tdir: str,
    state: dict[str, Any],
    issues: dict[str, Any] | None = None,
    *,
    prechecked_gate: dict[str, Any] | None = None,
) -> None:
    """Single-atomic-commit persistence: embed issues_ledger in state.json so crash never splits state & issues."""
    if state.get("mode") not in VALID_MODES:
        raise TeamError("任务只能保存 light、standard 或 full 实际协作模式", 1)
    state["updated_at"] = utc_now_iso()
    if issues is not None:
        state["issues_ledger"] = issues
    if state.get("state") in ("completed", "blocked"):
        gate = prechecked_gate if prechecked_gate is not None else evaluate_completion(state, state.get("issues_ledger") or {})
        _demote_completed_if_gate_fails(state, gate)
    if state["state"] == "completed":
        state.setdefault("completed_at", state["updated_at"])
    else:
        state.pop("completed_at", None)
    write_json_atomic(os.path.join(tdir, "state.json"), state)
    # Keep standalone issues.json synchronized as a non-authoritative human-readable mirror.
    # Never raise after authoritative state.json has already committed (prevents misleading caller retries).
    mirror = state.get("issues_ledger")
    if isinstance(mirror, dict):
        try:
            write_json_atomic(os.path.join(tdir, "issues.json"), mirror)
        except OSError as err:
            say(f"警告：权威 state.json 已提交，但镜像写入 issues.json 失败（可忽略，后续保存将自动同步）：{err}")


@contextlib.contextmanager
def locked_task(folder: str, task_id: str) -> Iterator[tuple[str, dict[str, Any], dict[str, Any]]]:
    """Acquire exclusive task lock BEFORE reading state.json & issues ledger."""
    tdir = task_dir(folder, task_id)
    with file_lock(task_lock_path(tdir)):
        state, issues = _read_task_unlocked(tdir, task_id)
        yield tdir, state, issues


def _normalize_ac_item(
    item: Any,
    fallback_id: str,
    *,
    initial_seq: int = 0,
    require_descriptions: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Strict shared AC parser & validator rejecting explicit nulls & invalid types (closes M-R8 & M-06)."""
    if not isinstance(item, dict):
        raise TeamError(f"验收条件必须为对象（dict），当前为 {type(item).__name__}", 1)
    if "id" in item:
        raw_id = item["id"]
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise TeamError("验收条件 id 必须为非空字符串（禁止 null 或空白）", 1)
        ac_id = raw_id.strip().upper()
    else:
        ac_id = fallback_id.strip().upper()
    if not ac_id:
        raise TeamError("验收条件编号不能为空白", 1)

    if "scenario" in item:
        raw_scenario = item["scenario"]
        if not isinstance(raw_scenario, str) or not raw_scenario.strip():
            raise TeamError(f"验收条件 {ac_id} 的 scenario 必须为非空字符串（禁止 null 或空白）", 1)
        scenario = raw_scenario.strip()
    elif require_descriptions:
        raise TeamError(f"验收条件 {ac_id} 缺少必填的非空字符串字段 scenario", 1)
    else:
        scenario = ""

    if "expected" in item:
        raw_expected = item["expected"]
        if not isinstance(raw_expected, str) or not raw_expected.strip():
            raise TeamError(f"验收条件 {ac_id} 的 expected 必须为非空字符串（禁止 null 或空白）", 1)
        expected = raw_expected.strip()
    elif require_descriptions:
        raise TeamError(f"验收条件 {ac_id} 缺少必填的非空字符串字段 expected", 1)
    else:
        expected = ""

    if "watch_scope" in item:
        raw_scope = item["watch_scope"]
        if not isinstance(raw_scope, list):
            raise TeamError(
                f"验收条件 {ac_id} 的 watch_scope 必须为字符串数组（list[str]，禁止 null 或裸字符串），当前为 {type(raw_scope).__name__}",
                1,
            )
        watch_scope: list[str] = []
        for entry in raw_scope:
            if not isinstance(entry, str) or not entry.strip():
                raise TeamError(f"验收条件 {ac_id} 的 watch_scope 元素必须为非空字符串：{entry!r}", 1)
            watch_scope.append(entry.strip())
    else:
        watch_scope = []

    if "requires_runtime" in item:
        raw_req_rt = item["requires_runtime"]
        if not isinstance(raw_req_rt, bool):
            raise TeamError(f"验收条件 {ac_id} 的 requires_runtime 必须为布尔值（禁止 null 或非布尔类型）", 1)
        requires_runtime = raw_req_rt
    else:
        requires_runtime = True

    return ac_id, {
        "id": ac_id,
        "scenario": scenario,
        "expected": expected,
        "watch_scope": watch_scope,
        "requires_runtime": requires_runtime,
        "implemented": "unknown",
        "runtime_verified": "not_executed",
        "status": "unverified",
        "evidence_ids": [],
        "active_evidence_ids": [],
        "cited_invalid_evidence": [],
        "last_impacted_seq": initial_seq,
        "verified_snapshot": "",
        "verified_contract_version": 0,
        "verified_requirement_version": 0,
        "signed_off_by": "",
        "notes": "",
    }


def resolve_task_mode(
    mode: str | None = None, *, mode_source: str | None = None, mode_reason: str | None = None,
) -> tuple[str, dict[str, str]]:
    if mode_source is not None:
        if mode_source not in CALLER_MODE_SOURCES:
            raise TeamError(f"协作模式来源非法：{mode_source!r}", 1)
        if mode not in VALID_MODES:
            raise TeamError("--mode-source 必须配合实际协作模式 --mode 使用", 1)
    if mode_reason is not None and not isinstance(mode_reason, str):
        raise TeamError("协作模式选择原因必须为字符串", 1)
    reason = (mode_reason or "").strip()
    if mode_source == "pm_auto" and not reason:
        raise TeamError("pm_auto 必须指定实际协作模式及非空 --mode-reason", 1)
    legacy_light = False
    if mode is None:
        requested, legacy_light = default_mode_policy(load_config(required=False)["settings"])
        source = "config"
    else:
        if mode not in VALID_MODE_POLICIES:
            raise TeamError(f"协作模式非法：{mode!r}", 1)
        requested = mode
        source = mode_source or "explicit"
    if requested == "auto" or legacy_light:
        if legacy_light:
            explanation = "旧配置 light 未显式确认，回退到 standard；如需保持 light，请重新执行 team.py mode light"
            say("警告：" + explanation)
        else:
            explanation = "auto 缺少 PM 判定上下文，回退到 standard"
        return "standard", {"requested": requested, "source": "fallback",
                            "reason": f"{reason}；{explanation}" if reason else explanation}
    return requested, {"requested": requested, "source": source, "reason": reason or f"{source} 选择 {requested}"}


def mode_requirements(mode: str, *, contract_scope: str = "auto",
                      parties: list[str] | None = None) -> dict[str, Any]:
    if mode not in VALID_MODES:
        raise TeamError(f"任务实际协作模式非法：{mode!r}", 1)
    standard = MODE_RANK[mode] >= MODE_RANK["standard"]
    if contract_scope not in ("auto", "none", "shared"):
        raise TeamError("契约范围必须为 auto、none 或 shared", 1)
    if parties is not None and contract_scope != "shared":
        raise TeamError("仅 shared 可指定契约参与方", 1)
    required = contract_scope == "shared" or (contract_scope == "auto" and standard)
    signers = _roles(["FE", "BE"] if parties is None else parties, VALID_ROLES) if required else []
    if required and len(signers) < 2:
        raise TeamError("共享契约至少需要两个不同的参与角色", 1)
    return {
        "require_ac": standard,
        "require_contract": required,
        "required_contract_roles": signers,
        "require_independent_review": standard,
        "required_review_roles": ["PR", "TR"] if mode == "full" else [],
        "require_independent_acceptance": mode == "full",
    }


def _roles(values: list[str], allowed: tuple[str, ...] | frozenset[str]) -> list[str]:
    if not isinstance(values, list) or any(not isinstance(r, str) or r.strip().upper() not in allowed for r in values):
        raise TeamError(f"协作角色列表非法：{values!r}", 1)
    return list(dict.fromkeys(r.strip().upper() for r in values))


def effective_requirements(state: dict[str, Any]) -> dict[str, Any]:
    """Combine the highest mode reached with stricter task-specific requirements."""
    mode = state.get("mode")
    if mode not in VALID_MODES:
        raise TeamError("任务模式非法", 1)
    history = state.get("mode_history", [])
    if not isinstance(history, list):
        raise TeamError("mode_history 必须为列表", 1)
    for event in history:
        if not isinstance(event, dict) or event.get("to") not in VALID_MODES:
            raise TeamError("协作模式历史记录非法", 1)
        if MODE_RANK[event["to"]] > MODE_RANK[mode]:
            mode = event["to"]
    contract = state.get("contract") or {}
    scope = state.get("contract_scope", "auto")
    if scope == "none" and (contract.get("version") or contract.get("history") or contract.get("required")):
        raise TeamError("已启用的契约不能降为 none", 1)
    req = mode_requirements(mode, contract_scope=scope, parties=state.get("contract_parties"))
    rc = state.get("review_control") or {}
    contract_roles = _roles(contract.get("required_roles", []), VALID_ROLES)
    reviewers = _roles(rc.get("required_review_roles", []), ALLOWED_VERIFIER_ROLES)
    if state.get("cross_review"):
        req["required_review_roles"] = ["PR", "TR"]
        req["require_independent_review"] = True
    # Full requires two distinct independent roles. A valid custom pair can replace PR/TR.
    if len(reviewers) >= 2 and not state.get("cross_review"):
        req["required_review_roles"] = []
    req["required_review_roles"] = list(dict.fromkeys(reviewers + req["required_review_roles"]))
    req["required_contract_roles"] = list(dict.fromkeys(contract_roles + req["required_contract_roles"]))
    req["require_contract"] |= bool(contract.get("required") or contract_roles)
    req["require_independent_review"] |= bool(rc.get("require_independent_review") or reviewers)
    req["require_independent_acceptance"] |= bool(rc.get("require_independent_acceptance"))
    return req


def _matches_mode_version(value: Any, mode_version: int) -> bool:
    return type(value) is int and type(mode_version) is int and value == mode_version


def validate_mode_invariants(state: dict[str, Any]) -> dict[str, Any]:
    req = effective_requirements(state)
    history = state.get("mode_history", [])
    version = state.get("mode_version", 1)
    if type(version) is not int or version < 1:
        raise TeamError("mode_version 必须为正整数", 1)
    if history or version > 1 or state.get("schema_version") == "1.2":
        if len(history) != version or "mode_version" not in state:
            raise TeamError("mode_version 与模式历史不一致", 1)
        previous = None
        for index, event in enumerate(history, 1):
            if (type(event.get("version")) is not int or event["version"] != index or event.get("from") != previous
                    or (previous and MODE_RANK[event["to"]] <= MODE_RANK[previous])):
                raise TeamError("协作模式历史存在降档或版本不连续", 1)
            previous = event["to"]
        if previous != state["mode"]:
            raise TeamError("当前协作模式与历史最高档位不一致", 1)
    contract = state.get("contract") or {}
    rc = state.get("review_control") or {}
    if (req["require_contract"] and contract.get("required") is not True
            or not set(req["required_contract_roles"]).issubset(contract.get("required_roles", []))):
        raise TeamError("协作模式要求的接口契约或必要角色被削弱", 1)
    review_required = rc.get("require_independent_review", state.get("schema_version") != "1.2")
    if (req["require_independent_review"] and review_required is not True
            or not set(req["required_review_roles"]).issubset(rc.get("required_review_roles", []))):
        raise TeamError("协作模式要求的独立评审或必要角色被削弱", 1)
    if req["require_independent_acceptance"] and rc.get("require_independent_acceptance") is not True:
        raise TeamError("协作模式要求的独立业务验收被削弱", 1)
    return req


def _apply_mode_requirements(state: dict[str, Any]) -> bool:
    req = effective_requirements(state)
    contract, rc = state["contract"], state["review_control"]
    changed = (contract.get("required") is not req["require_contract"]
               or contract.get("required_roles") != req["required_contract_roles"]
               or rc.get("required_review_roles") != req["required_review_roles"])
    contract.update(required=req["require_contract"], required_roles=req["required_contract_roles"])
    rc["required_review_roles"] = req["required_review_roles"]
    for key in ("require_independent_review", "require_independent_acceptance"):
        changed |= rc.get(key) is not req[key]
        rc[key] = req[key]
    validate_mode_invariants(state)
    return changed


def init_task(
    folder: str,
    *,
    title: str,
    requirement: str,
    mode: str | None = None,
    mode_source: str | None = None,
    mode_reason: str | None = None,
    task_id: str | None = None,
    in_scope: list[str] | None = None,
    out_of_scope: list[str] | None = None,
    business_rules: list[str] | None = None,
    acceptance_criteria: list[dict[str, Any]] | None = None,
    role_ownership: dict[str, dict[str, list[str]]] | None = None,
    authorized_actions: list[str] | None = None,
    require_independent_acceptance: bool | None = None,
    required_contract_roles: list[str] | None = None,
    contract_scope: str = "auto",
    contract_parties: list[str] | None = None,
    cross_review: bool = False,
    required_review_roles: list[str] | None = None,
    review_verify_budget: int = DEFAULT_REVIEW_VERIFY_BUDGET,
) -> dict[str, Any]:
    mode, selection = resolve_task_mode(mode, mode_source=mode_source, mode_reason=mode_reason)
    req_rev_roles = _roles([] if required_review_roles is None else required_review_roles, ALLOWED_VERIFIER_ROLES)
    req_contract_roles = _roles([] if required_contract_roles is None else required_contract_roles, VALID_ROLES)

    initial = mode_requirements(mode, contract_scope=contract_scope, parties=contract_parties)
    if contract_scope == "none" and req_contract_roles:
        raise TeamError("无法同时指定 none 和必要契约角色", 1)
    if type(cross_review) is not bool or type(review_verify_budget) is not int or review_verify_budget < 1:
        raise TeamError("交叉评审标记须为布尔值，复核预算须为正整数", 1)

    # Establish the shared lock file before a newly created task can be previewed.
    if not os.path.exists(dir_leases_lock_path()):
        with file_lock(dir_leases_lock_path()):
            pass
    with file_lock(project_lock_path(folder)):
        tid = task_id or _next_task_id_unlocked(folder)
        tdir = task_dir(folder, tid)
        if os.path.exists(os.path.join(tdir, "state.json")):
            raise TeamError(f"任务 {tid} 已存在，请换一个编号或使用 task resume", 1)

        ac_map: dict[str, dict[str, Any]] = {}
        for idx, item in enumerate(acceptance_criteria or [], start=1):
            ac_id, ac_entry = _normalize_ac_item(item, f"AC-{idx:02d}", initial_seq=0)
            if ac_id in ac_map:
                raise TeamError(f"初始化验收条件存在重复编号：{ac_id}（大小写标准化后冲突）", 1)
            ac_map[ac_id] = ac_entry

        baseline_files_dir = os.path.join(tdir, "baseline_files")
        baseline = capture_baseline(folder, baseline_files_dir=baseline_files_dir)
        global_rules = discover_global_rules()
        project_rules = discover_project_rules(folder)

        now = utc_now_iso()
        req_clean = requirement.strip()
        ledger: dict[str, Any] = {"next_seq": 1, "issues": []}
        state: dict[str, Any] = {
            "schema_version": "1.2",
            "snapshot_schema_version": SNAPSHOT_SCHEMA_VERSION,
            "task_id": tid,
            "title": title.strip() or tid,
            "folder": os.path.realpath(folder),
            "mode": mode,
            "mode_version": 1,
            "mode_selection": selection,
            "mode_history": [{"version": 1, "from": None, "to": mode, "reason": selection["reason"], "at": now}],
            "state": "created",
            "requirement": req_clean,
            "requirement_version": 1,
            "requirement_history": [{"version": 1, "at": now, "summary": "initial requirement", "text": req_clean}],
            "created_at": now,
            "updated_at": now,
            "boundaries": {
                "in_scope": list(in_scope or []),
                "out_of_scope": list(out_of_scope or []),
                "business_rules": list(business_rules or []),
                "authorized_actions": list(authorized_actions or ["read", "edit_scoped", "run_tests"]),
                "forbidden_actions": ["git_commit", "git_push", "deploy", "prod_data_write", "unapproved_migration"],
            },
            "rules_refs": {
                "global": global_rules,
                "project": project_rules,
            },
            "ownership": role_ownership or {},
            "baseline": baseline,
            "latest_snapshot": baseline["snapshot"],
            "latest_snapshot_digest": baseline["snapshot_digest"],
            "code_change_seq": 0,
            "contract_scope": contract_scope,
            "contract_parties": initial["required_contract_roles"] if contract_scope == "shared" else None,
            "cross_review": cross_review,
            "contract": {
                "version": 0,
                "history": [],
                "adopted_by": {},
                "required_roles": req_contract_roles,
            },
            "sessions": {},
            "role_runs": [],
            "ingested_runs": {},
            "workspaces": {},
            "review_control": {
                "full_reviews_done": {},
                "review_records": {},
                "review_verdicts": {},
                "review_snapshots_by_role": {},
                "latest_review_snapshot": None,
                "latest_review_files_dir": "",
                "latest_verify_verdict": "",
                "verify_rounds": 0,
                "verify_budget": review_verify_budget,
                "required_review_roles": req_rev_roles,
                "require_independent_acceptance": require_independent_acceptance,
                "independent_acceptance_done": False,
                "independent_acceptance_session": "",
                "acceptance_verdict": "",
                "requested_evidence": [],
                "invalid_runs": [],
                "unresolved_conflicts": {},
            },
            "acceptance": ac_map,
            "evidence": {},
            "issues_ledger": ledger,
            "metrics": {
                "total_runs": 0,
                "total_elapsed_sec": 0.0,
                "fixes_submitted": 0,
                "first_pass_review": None,
            },
        }

        _apply_mode_requirements(state)
        brief_md = render_brief_markdown(tid, title, req_clean, state)
        os.makedirs(os.path.join(tdir, "runs"), exist_ok=True)
        os.makedirs(os.path.join(tdir, "evidence"), exist_ok=True)
        with file_lock(task_lock_path(tdir)):
            write_text_atomic(os.path.join(tdir, "brief.md"), brief_md)
            save_task(tdir, state, ledger)
        return {"task_id": tid, "task_dir": tdir, "state": state}


def render_brief_markdown(task_id: str, title: str, requirement: str, state: dict[str, Any]) -> str:
    b = state["boundaries"]
    lines = [
        f"# {task_id}: {title}",
        "",
        f"- **协作模式**：`{state['mode']}`",
        f"- **模式版本**：`v{state.get('mode_version', 1)}`",
        f"- **需求版本**：`v{state['requirement_version']}`",
        f"- **项目目录**：`{state['folder']}`",
        f"- **代码基线**：branch=`{state['baseline'].get('branch') or 'N/A'}`, head=`{(state['baseline'].get('head') or '')[:12]}`, digest=`{state['baseline']['snapshot_digest']}`",
        "",
        "## 原始需求",
        requirement.strip(),
        "",
        "## 本次实施范围 (In Scope)",
        *(["- " + x for x in b["in_scope"]] or ["- （待补充）"]),
        "",
        "## 明确排除范围 (Out of Scope)",
        *(["- " + x for x in b["out_of_scope"]] or ["- 与本次需求无关的历史模块改造与样式重构"]),
        "",
        "## 已确认业务规则",
        *(["- " + x for x in b["business_rules"]] or ["- 遵循项目现有业务规则与规范"]),
        "",
        "## 适用规范路径",
        *(["- [全局] `" + p + "`" for p in state["rules_refs"]["global"]] or ["- [全局] （未检测到全局规则文件）"]),
        *(["- [项目] `" + p + "`" for p in state["rules_refs"]["project"]] or ["- [项目] （未检测到项目规则文件）"]),
        "",
        "## 验收标准 (AC)",
    ]
    if state["acceptance"]:
        lines.append("| 编号 | 场景 | 预期结果 | 监控范围 |")
        lines.append("|---|---|---|---|")
        for ac_id, ac in state["acceptance"].items():
            scope = ", ".join(ac["watch_scope"]) or "全量"
            lines.append(f"| {ac_id} | {ac['scenario']} | {ac['expected']} | `{scope}` |")
    else:
        lines.append("- 轻量任务按需求核验。" if state["mode"] == "light" else "- 尚未登记 AC，请在编码前补充。")
    lines.append("")
    return "\n".join(lines)


def validate_evidence_content(kind: Any, summary: Any, command: Any, artifact_path: Any) -> list[str]:
    """Shared strict evidence content & type validator used at both registration and completion gate (closes Issue 3 & M4)."""
    errs: list[str] = []
    if not isinstance(kind, str) or not kind.strip():
        errs.append("证据类型（kind）必须为非空字符串")
        k = ""
    else:
        k = kind.strip().lower()
    if not isinstance(summary, str) or not summary.strip():
        errs.append("证据摘要（summary）必须为非空字符串")
    if command is not None and not isinstance(command, str):
        errs.append("证据命令（command）必须为字符串")
        c = ""
    else:
        c = (command or "").strip()
    if artifact_path is not None and not isinstance(artifact_path, str):
        errs.append("证据附件路径（artifact_path）必须为字符串")
        a = ""
    else:
        a = (artifact_path or "").strip()
    if k and k != "manual" and not c and not a:
        errs.append(f"证据类型 {k} 必须提供非空执行命令（command）或真实证据附件（artifact_path），拒绝空白证据")
    return errs


def _review_impacted_files(
    state: dict[str, Any],
    review_key: str,
    rec: dict[str, Any],
    changed_files: list[str],
    head_changed: bool,
) -> list[str]:
    """Determine which changed files invalidate a completed professional review by (role, lens, ownership)."""
    if head_changed:
        return list(changed_files) or ["<HEAD>"]
    if not changed_files:
        return []
    role = str(rec.get("role") or review_key.split(":", 1)[0]).strip().upper()
    lens = str(rec.get("lens") or (review_key.split(":", 1)[1] if ":" in review_key else "")).strip().lower()
    ownership = state.get("ownership") or {}
    fe_owned = list((ownership.get("FE") or {}).get("owned") or [])
    be_owned = list((ownership.get("BE") or {}).get("owned") or [])
    shared_globs = list((ownership.get("FE") or {}).get("shared") or []) + list((ownership.get("BE") or {}).get("shared") or [])
    # Conservative fallback when ownership boundaries are not defined
    if not fe_owned and not be_owned:
        return list(changed_files)

    def _is_pure_fe(f: str) -> bool:
        return (
            bool(fe_owned)
            and _match_any_glob(f, fe_owned)
            and not (be_owned and _match_any_glob(f, be_owned))
            and not (shared_globs and _match_any_glob(f, shared_globs))
        )

    def _is_pure_be(f: str) -> bool:
        return (
            bool(be_owned)
            and _match_any_glob(f, be_owned)
            and not (fe_owned and _match_any_glob(f, fe_owned))
            and not (shared_globs and _match_any_glob(f, shared_globs))
        )

    if role == "PR" and lens in ("product", "frontend", "ui", "prototype"):
        return [f for f in changed_files if not _is_pure_be(f)]
    if role == "TR" and lens in ("tech", "backend", "architecture"):
        return [f for f in changed_files if not _is_pure_fe(f)]
    # Cross-review, business review, or unspecified lens conservatively covers all changed files
    return list(changed_files)


def invalidate_stale_acs_for_changes(
    state: dict[str, Any],
    changed_files: list[str],
    new_digest: str,
    *,
    head_changed: bool = False,
) -> list[str]:
    """Advance code_change_seq and mark impacted ACs & scoped professional reviews (independent of each other)."""
    state["latest_snapshot_digest"] = new_digest
    if not changed_files and not head_changed:
        return []
    new_seq = int(state.get("code_change_seq", 0)) + 1
    state["code_change_seq"] = new_seq
    stale_ids: list[str] = []
    for ac_id, ac in state.get("acceptance", {}).items():
        scope = ac.get("watch_scope") or []
        impacted = head_changed or (not scope) or any(_match_any_glob(f, scope) for f in changed_files)
        if not impacted:
            continue
        ac["last_impacted_seq"] = new_seq
        if ac.get("status") == "passed":
            ac["status"] = "stale"
            reason = "HEAD 变化" if head_changed and not changed_files else "代码变更命中监控范围"
            ac["notes"] = (ac.get("notes", "") + f" [{reason}，快照 {new_digest} 需复验]").strip()
            stale_ids.append(ac_id)

    stale_reviews: list[str] = []
    rc = state.get("review_control") or {}
    rev_records = rc.setdefault("review_records", {})
    for rkey, rec in rev_records.items():
        if not isinstance(rec, dict):
            continue
        hit_files = _review_impacted_files(state, rkey, rec, changed_files, head_changed)
        if not hit_files:
            continue
        if rec.get("status") != "needs_verify":
            rec["stale_since_seq"] = new_seq
        rec["status"] = "needs_verify"
        rec["stale_files"] = sorted(set((rec.get("stale_files") or []) + hit_files))
        stale_reviews.append(rkey)

    if (stale_ids or stale_reviews) and state.get("state") == "completed":
        state["state"] = "accepting"
    return stale_ids


def _snapshot_has_ignored_entries(snap: Any) -> bool:
    if not isinstance(snap, dict):
        return False
    entries = snap.get("entries")
    if not isinstance(entries, dict):
        return False
    return any(isinstance(v, dict) and v.get("status") == "!!" for v in entries.values())


def _migrate_legacy_snapshots_unlocked(state: dict[str, Any]) -> bool:
    """Idempotently normalize legacy v1 snapshots (containing `!!` entries) to v2 code-only snapshots without bumping code_change_seq."""
    baseline = state.get("baseline")
    base_snap = baseline.get("snapshot") if isinstance(baseline, dict) else None
    last_snap = state.get("latest_snapshot")
    rc = state.get("review_control")
    snaps_by_role = rc.get("review_snapshots_by_role") if isinstance(rc, dict) else None

    needs_migration = (
        int(state.get("snapshot_schema_version") or 1) < SNAPSHOT_SCHEMA_VERSION
        or _snapshot_has_ignored_entries(base_snap)
        or _snapshot_has_ignored_entries(last_snap)
        or (
            isinstance(snaps_by_role, dict)
            and any(
                isinstance(rec, dict) and _snapshot_has_ignored_entries(rec.get("snapshot"))
                for rec in snaps_by_role.values()
            )
        )
    )
    if not needs_migration:
        return False

    if isinstance(baseline, dict):
        baseline.setdefault("preexisting_ignored_dirs", [])
        if isinstance(base_snap, dict):
            legacy_ign = [
                k for k, v in (base_snap.get("entries") or {}).items()
                if isinstance(v, dict) and v.get("status") == "!!"
            ]
            if legacy_ign:
                merged_pre = sorted(set(baseline.get("preexisting_ignored") or []) | set(legacy_ign))
                baseline["preexisting_ignored"] = merged_pre
            code_base = to_code_snapshot(base_snap)
            baseline["snapshot"] = code_base
            baseline["snapshot_digest"] = code_snapshot_digest(code_base)

    if isinstance(last_snap, dict):
        old_last_digest = snapshot_digest(last_snap)
        code_last = to_code_snapshot(last_snap)
        new_last_digest = code_snapshot_digest(code_last)
        state["latest_snapshot"] = code_last
        # Only rewrite latest_snapshot_digest if it matched the old snapshot (or was empty) so real tampering/drift isn't masked
        cur_stored = state.get("latest_snapshot_digest")
        if not cur_stored or cur_stored == old_last_digest:
            state["latest_snapshot_digest"] = new_last_digest

    if isinstance(snaps_by_role, dict):
        rev_records = rc.get("review_records") if isinstance(rc, dict) else None
        base_idx = {
            "files": (baseline.get("preexisting_ignored") or []) if isinstance(baseline, dict) else [],
            "dirs": (baseline.get("preexisting_ignored_dirs") or []) if isinstance(baseline, dict) else [],
        }
        for rkey, srec in snaps_by_role.items():
            if not isinstance(srec, dict) or not isinstance(srec.get("snapshot"), dict):
                continue
            rsnap = srec["snapshot"]
            old_rdigest = snapshot_digest(rsnap)
            legacy_role_ign = [
                k for k, v in (rsnap.get("entries") or {}).items()
                if isinstance(v, dict) and v.get("status") == "!!"
            ]
            srec["ignored_index"] = _merge_ignored_indexes(
                base_idx,
                srec.get("ignored_index"),
                {"files": legacy_role_ign, "dirs": []},
            )
            code_rsnap = to_code_snapshot(rsnap)
            srec["snapshot"] = code_rsnap
            if isinstance(rev_records, dict) and isinstance(rev_records.get(rkey), dict):
                rrec = rev_records[rkey]
                if not rrec.get("snapshot_digest") or rrec.get("snapshot_digest") == old_rdigest:
                    rrec["snapshot_digest"] = code_snapshot_digest(code_rsnap)

    state["snapshot_schema_version"] = SNAPSHOT_SCHEMA_VERSION
    return True


def _backfill_legacy_review_records_unlocked(state: dict[str, Any], cur_snap: dict[str, Any]) -> bool:
    """Single authoritative backfill for legacy tasks missing review_records; never borrows another role's snapshot (closes M-R6, M-04, Low 3!)."""
    rc = state.get("review_control")
    if not isinstance(rc, dict) or not _matches_mode_version(state.get("mode_version", 1), 1):
        return False
    done_map = rc.get("full_reviews_done") or {}
    if not done_map:
        return False
    rev_records = rc.setdefault("review_records", {})
    mutated = False
    cur_seq = int(state.get("code_change_seq", 0))
    snaps_by_role = rc.get("review_snapshots_by_role") or {}
    base_snap = (state.get("baseline") or {}).get("snapshot")
    base_matches_cur = isinstance(base_snap, dict) and code_snapshot_digest(base_snap) == code_snapshot_digest(cur_snap)
    for rkey, rsess in done_map.items():
        if rkey in rev_records:
            continue
        parts = rkey.split(":", 1)
        rec = {
            "role": parts[0].strip().upper(),
            "lens": parts[1].strip().lower() if len(parts) > 1 else "default",
            "session_id": _norm_session_id(rsess),
            "code_change_seq": cur_seq,
            "snapshot_digest": "",
            "status": "valid",
            "stale_files": [],
            "updated_at": utc_now_iso(),
        }
        snap_rec = snaps_by_role.get(rkey) or {}
        role_snap = snap_rec.get("snapshot") if isinstance(snap_rec, dict) else None
        if isinstance(role_snap, dict):
            rec["snapshot_digest"] = code_snapshot_digest(role_snap)
            delta = diff_code_snapshots(role_snap, cur_snap)
            if delta["changed_files"] or delta["head_changed"]:
                hit = _review_impacted_files(state, rkey, rec, delta["changed_files"], delta["head_changed"])
                if hit:
                    rec["status"] = "needs_verify"
                    rec["stale_files"] = sorted(set(hit))
                    rec["stale_since_seq"] = cur_seq
                    if state.get("state") == "completed":
                        state["state"] = "accepting"
        elif cur_seq > 0 or not base_matches_cur or len(done_map) > 1:
            # No role-specific snapshot exists and code/multi-role state cannot prove which version this role reviewed!
            rec["status"] = "needs_verify"
            rec["stale_files"] = ["旧版任务缺少该角色专属评审快照，需针对性增量复核确认"]
            rec["stale_since_seq"] = cur_seq
            if state.get("state") == "completed":
                state["state"] = "accepting"
        rev_records[rkey] = rec
        mutated = True
    return mutated


def _sync_workspace_unlocked(folder: str, state: dict[str, Any]) -> dict[str, Any]:
    """Check real current workspace code state against latest_snapshot and invalidate impacted ACs (incl. clean HEAD changes & legacy reviews)."""
    migrated = _migrate_legacy_snapshots_unlocked(state)
    cur_snap = code_snapshot(folder)
    cur_digest = code_snapshot_digest(cur_snap)
    base_snap = (state.get("baseline") or {}).get("snapshot") or {}
    last_snap = state.get("latest_snapshot") or base_snap
    delta_since_last = diff_code_snapshots(last_snap, cur_snap)
    delta_from_baseline = diff_code_snapshots(base_snap, cur_snap)

    backfilled = _backfill_legacy_review_records_unlocked(state, cur_snap)
    newly_stale: list[str] = []
    changed = (
        cur_digest != state.get("latest_snapshot_digest")
        or delta_since_last["head_changed"]
        or bool(delta_since_last["changed_files"])
    )
    if changed:
        newly_stale = invalidate_stale_acs_for_changes(
            state,
            delta_since_last["changed_files"],
            cur_digest,
            head_changed=delta_since_last["head_changed"],
        )
        state["latest_snapshot"] = cur_snap
        state["latest_snapshot_digest"] = cur_digest
    return {
        "changed": changed or backfilled or migrated,
        "cur_snap": cur_snap,
        "cur_digest": cur_digest,
        "delta_since_last": delta_since_last,
        "delta_from_baseline": delta_from_baseline,
        "newly_stale_acs": newly_stale,
    }


def _check_mode_leases(folder: str, state: dict[str, Any]) -> None:
    if state.get("active_write_runs"):
        raise TeamError("任务仍有活跃写入运行，暂不能升档", 2)
    paths = {os.path.realpath(folder)}
    for ws in (state.get("workspaces") or {}).values():
        for key in ("work_dir", "worktree_root"):
            if ws.get(key):
                paths.add(os.path.realpath(ws[key]))
    for path in paths:
        writer, readers = has_active_dir_leases_unlocked(folder, path, include_reads=True)
        if writer or readers:
            raise TeamError(f"目录 {path} 存在活跃读写租约，暂不能升档", 2)


def _invalidate_mode_approvals(state: dict[str, Any], passed: dict[str, Any]) -> list[str]:
    rc = state["review_control"]
    done = rc.get("full_reviews_done") or {}
    records = rc.get("review_records") or {}
    historical = rc.setdefault("historical_review_sessions", {})
    prior_reviews = set(rc.get("prior_mode_review_sessions", [])) | _all_historical_review_sessions(state)
    prior_qa = set(rc.get("prior_mode_acceptance_sessions", []))
    prior_qa.update(rc.pop("acceptance_sessions", []))
    prior_qa.add(_norm_session_id(rc.get("independent_acceptance_session")))
    prior_qa.add(_norm_session_id((state.get("sessions", {}).get("QA") or {}).get("session_id")))
    prior_qa.update(_norm_session_id(run.get("session_id")) for run in state.get("role_runs", [])
                    if run.get("scene") == "accept")
    for issue in state.get("issues_ledger", {}).get("issues", []):
        prior_reviews.add(_norm_session_id(issue.get("source_session")))
    for key, record in records.items():
        if record.get("session_id"):
            historical[key] = record["session_id"]
            prior_reviews.add(_norm_session_id(record["session_id"]))
    historical.update(done)
    # Preserve the last per-role baseline for tasks created before per-session snapshots.
    by_session = rc.setdefault("review_snapshots_by_session", {})
    for key, sid in historical.items():
        snap = (rc.get("review_snapshots_by_role") or {}).get(key)
        if sid and snap:
            by_session.setdefault(f"{key}@{_norm_session_id(sid)}", snap)
    rc["prior_mode_review_sessions"] = sorted(prior_reviews - {""})
    rc["prior_mode_acceptance_sessions"] = sorted(prior_qa - {""})
    rc["full_reviews_done"] = {}
    rc["review_records"] = {}
    rc["review_verdicts"] = {k: v for k, v in (rc.get("review_verdicts") or {}).items() if v == "blocked"}
    rc["independent_acceptance_done"] = False
    if rc.get("acceptance_verdict") == "accepted":
        rc["acceptance_verdict"] = ""
    for key, old in passed.items():
        ac = state["acceptance"][key]
        ac.setdefault("signoff_history", []).append(old)
        ac.update(status="stale", signed_off_by="", active_evidence_ids=[], verified_snapshot="",
                  verified_contract_version=0, verified_requirement_version=0, verified_mode_version=0,
                  runtime_verified="not_executed")
    return sorted(set(done) | set(records))


def _refresh_mode_files(tdir: str, state: dict[str, Any]) -> None:
    files = {"brief.md": render_brief_markdown(state["task_id"], state["title"], state["requirement"], state)}
    if os.path.isfile(os.path.join(tdir, "result.md")):
        files["result.md"] = (f"# {state['task_id']} 交付报告已过期\n\n协作模式已升至 {state['mode']} "
                              f"v{state['mode_version']}，请重新验收并生成报告。\n")
    for filename, content in files.items():
        try:
            write_text_atomic(os.path.join(tdir, filename), content)
        except OSError as err:
            say(f"警告：模式升档已提交，但 {filename} 刷新失败，请以 state.json 为准：{err}")


def upgrade_task_mode(
    folder: str, task_id: str, to_mode: str, reason: str, *,
    expected_mode: str | None = None, expected_mode_version: int | None = None, dry_run: bool = False,
) -> dict[str, Any]:
    if to_mode not in VALID_MODES or not isinstance(reason, str) or not reason.strip():
        raise TeamError("升档必须指定有效目标模式及非空原因", 1)
    if dry_run and not os.path.isfile(os.path.join(task_dir(folder, task_id), "state.json")):
        raise TeamError(f"找不到任务 {task_id}", 1)
    with (file_lock(dir_leases_lock_path()), file_lock(project_lock_path(folder)),
          locked_task(folder, task_id) as (tdir, state, ledger)):
        repaired = False
        if state.get("schema_version") == "1.1":
            # Legacy Python callers could override mandatory defaults.
            repaired = _apply_mode_requirements(state)
        else:
            validate_mode_invariants(state)
        previous, phase = state["mode"], state["state"]
        version = state.get("mode_version", 1)
        if expected_mode is not None and previous != expected_mode:
            raise TeamError(f"模式冲突：预期 {expected_mode}，当前 {previous}", 2)
        if expected_mode_version is not None and not _matches_mode_version(expected_mode_version, version):
            raise TeamError(f"模式版本冲突：预期 v{expected_mode_version}，当前 v{version}", 2)
        if MODE_RANK[to_mode] < MODE_RANK[previous]:
            raise TeamError(f"禁止协作模式降档：{previous} -> {to_mode}", 1)

        changed = previous != to_mode
        invalidated_acs: list[str] = []
        invalidated_reviews: list[str] = []
        if changed or repaired:
            _check_mode_leases(folder, state)
        if changed:
            # Capture approval data before workspace synchronization can mark it stale.
            passed = {key: {k: v for k, v in ac.items() if k != "signoff_history"}
                      for key, ac in state["acceptance"].items() if ac.get("status") == "passed"}
            _sync_workspace_unlocked(folder, state)
            now = utc_now_iso()
            if not state.get("mode_history"):
                legacy = "旧任务原始协作模式"
                state["mode_selection"] = {"requested": previous, "source": "explicit", "reason": legacy}
                state["mode_history"] = [{"version": 1, "from": None, "to": previous, "reason": legacy,
                                          "at": state.get("created_at", now)}]
            state.update(schema_version="1.2", mode=to_mode, mode_version=version + 1)
            invalidated_acs = sorted(passed)
            invalidated_reviews = _invalidate_mode_approvals(state, passed)
            state["mode_history"].append({
                "version": version + 1, "from": previous, "to": to_mode, "at": now,
                "reason": reason.strip(), "previous_state": phase, "invalidated_acs": invalidated_acs,
                "invalidated_reviews": invalidated_reviews,
            })
            _apply_mode_requirements(state)
            if phase not in TASK_EXCEPTION_STATES:
                fixing = phase == "fixing" and any(
                    i.get("status") in ("open", "reopened", "fixed_pending_verify") and _is_blocking_issue_record(i)
                    for i in ledger.get("issues", [])
                )
                state["state"] = "fixing" if fixing else "planning"
        else:
            # A retry must report a live gate without committing any new invalidations.
            _sync_workspace_unlocked(folder, state)
        gate = evaluate_completion(state, ledger)
        if (changed or repaired) and not dry_run:
            save_task(tdir, state, ledger)
            if changed:
                _refresh_mode_files(tdir, state)
        return {
            "task_id": task_id, "previous_mode": previous, "mode": state["mode"],
            "mode_version": state.get("mode_version", 1), "changed": changed, "dry_run": dry_run,
            **({"repaired": True} if repaired and not changed and not dry_run else {}),
            "state": state["state"], "required_actions": gate["blockers"], "invalidated_acs": invalidated_acs,
            "invalidated_reviews": invalidated_reviews, "can_complete": gate["can_complete"],
        }


def sync_workspace_staleness(folder: str, task_id: str) -> dict[str, Any]:
    """Re-scan workspace under lock and persist any newly stale ACs or demoted completed state."""
    with locked_task(folder, task_id) as (tdir, state, _):
        info = _sync_workspace_unlocked(folder, state)
        if info["changed"]:
            save_task(tdir, state)
        return info


def update_requirement(folder: str, task_id: str, new_requirement: str, summary: str = "requirement update") -> dict[str, Any]:
    """Bump requirement_version, invalidate old ACs & prior reviews/acceptance, and update brief.md."""
    with locked_task(folder, task_id) as (tdir, state, _):
        new_ver = int(state.get("requirement_version", 1)) + 1
        state["requirement_version"] = new_ver
        state["requirement"] = new_requirement.strip()
        state.setdefault("requirement_history", []).append(
            {"version": new_ver, "at": utc_now_iso(), "summary": summary, "text": new_requirement.strip()}
        )
        invalidated: list[str] = []
        for ac_id, ac in (state.get("acceptance") or {}).items():
            if ac.get("status") == "passed" and int(ac.get("verified_requirement_version", 0)) < new_ver:
                ac["status"] = "stale"
                ac["notes"] = (ac.get("notes", "") + f" [需求升级至 v{new_ver}，需重新验证]").strip()
                invalidated.append(ac_id)
        # Clear prior reviews, verify verdicts/budget/baselines, & acceptance bound to old requirement version
        rc = state["review_control"]
        rc["full_reviews_done"] = {}
        rc["review_records"] = {}
        rc["review_verdicts"] = {}
        rc["verify_verdicts_by_role"] = {}
        rc["latest_verify_verdict"] = ""
        rc["verify_rounds"] = 0
        rc.pop("verify_counts", None)
        rc["processed_verify_runs"] = []
        rc["review_snapshots_by_role"] = {}
        rc["review_snapshots_by_session"] = {}
        rc["latest_review_snapshot"] = None
        rc["latest_review_files_dir"] = ""
        rc["independent_acceptance_done"] = False
        rc["independent_acceptance_session"] = ""
        rc["acceptance_verdict"] = ""
        rc["requested_evidence"] = []
        rc["requested_evidence_seq"] = 0
        rc["requested_evidence_acs"] = []
        if state.get("state") == "completed":
            state["state"] = "planning"
        write_text_atomic(os.path.join(tdir, "brief.md"), render_brief_markdown(task_id, state["title"], state["requirement"], state))
        save_task(tdir, state)
        return {"requirement_version": new_ver, "invalidated_acs": invalidated}


def add_acceptance_criteria(
    folder: str,
    task_id: str,
    acceptance_criteria: list[dict[str, Any]],
) -> dict[str, Any]:
    """Add new acceptance criteria to an existing task (recovery path for 0-AC standard tasks, closes M10 & M-R8)."""
    if not acceptance_criteria:
        raise TeamError("必须提供至少一条验收条件（--ac）。", 1)
    with locked_task(folder, task_id) as (tdir, state, ledger):
        ac_map = state.setdefault("acceptance", {})
        cur_seq = int(state.get("code_change_seq", 0))
        added: list[str] = []
        pending: list[tuple[str, dict[str, Any]]] = []
        seen_new: set[str] = set()
        for idx, item in enumerate(acceptance_criteria, start=len(ac_map) + 1):
            ac_id, ac_entry = _normalize_ac_item(item, f"AC-{idx:02d}", initial_seq=cur_seq, require_descriptions=True)
            if ac_id in ac_map or ac_id in seen_new:
                raise TeamError(f"验收条件编号已存在或重复：{ac_id}", 1)
            seen_new.add(ac_id)
            pending.append((ac_id, ac_entry))
        for ac_id, ac_entry in pending:
            ac_map[ac_id] = ac_entry
            added.append(ac_id)
        _demote_completed_if_gate_fails(state, evaluate_completion(state, ledger))
        write_text_atomic(os.path.join(tdir, "brief.md"), render_brief_markdown(task_id, state["title"], state["requirement"], state))
        save_task(tdir, state, ledger)
        return {"task_id": task_id, "added_acs": added, "ac_total": len(ac_map)}


def release_write_lock(folder: str, task_id: str, run_id: str, note: str) -> dict[str, Any]:
    """Release an interrupted/orphaned write or read lease, persist task revocation FIRST then global dir lease (closes H-02, M-01, M-08)."""
    if not note.strip():
        raise TeamError("人工释放活跃租约必须提供核实说明（--note）。", 1)
    tid = "" if task_id in ("", "-") else task_id
    # Enforce global lock order: dir_leases_lock -> task_lock (deadlock-free single critical section!)
    with file_lock(dir_leases_lock_path()):
        lease_st = _read_dir_lease_state_unlocked(folder)
        proj_hit_dir: str | None = None
        proj_hit_rec: dict[str, Any] | None = None
        proj_hit_kind: str = ""
        for d, rec in list(lease_st["writes"].items()):
            if isinstance(rec, dict) and rec.get("run_id") == run_id:
                proj_hit_dir = d
                proj_hit_rec = rec
                proj_hit_kind = "write"
                break
        if proj_hit_dir is None:
            for d, clist in list((lease_st.get("legacy_conflicts") or {}).items()):
                hit_c = next((x for x in (clist or []) if isinstance(x, dict) and x.get("run_id") == run_id), None)
                if hit_c is not None:
                    proj_hit_dir = d
                    proj_hit_rec = hit_c
                    proj_hit_kind = "write_conflict"
                    break
        if proj_hit_dir is None:
            for d, rmap in list(lease_st["reads"].items()):
                if isinstance(rmap, dict) and run_id in rmap:
                    proj_hit_dir = d
                    proj_hit_rec = rmap[run_id]
                    proj_hit_kind = "read"
                    break

        if tid:
            with locked_task(folder, tid) as (tdir, state, ledger):
                active = state.setdefault("active_write_runs", {})
                hit_folder = next((k for k, v in active.items() if isinstance(v, dict) and v.get("run_id") == run_id), None)
                if not hit_folder and proj_hit_dir is None:
                    raise TeamError(f"未找到持有活跃租约的运行：{run_id}", 1)
                # Strict (project_dir, task_id) ownership check: prevents cross-project same-task_id & standalone mis-release (closes H-01-A & M-08!)
                if proj_hit_rec is not None:
                    lease_tid = str(proj_hit_rec.get("task_id") or "")
                    if lease_tid != tid or not _lease_matches_project(proj_hit_rec, folder):
                        if not lease_tid:
                            owner_label = "独立运行（请传 task_id='-'）"
                        elif not _lease_matches_project(proj_hit_rec, folder):
                            owner_label = f"其他项目（{proj_hit_rec.get('project_dir') or proj_hit_rec.get('project_id')}）的任务 {lease_tid}"
                        else:
                            owner_label = f"任务 {lease_tid}"
                        raise TeamError(
                            f"运行 {run_id} 属于{owner_label}，禁止在当前项目/任务 {tid} 下释放。",
                            1,
                        )
                released = active.pop(hit_folder) if hit_folder else (proj_hit_rec or {})
                rel_folder = hit_folder or proj_hit_dir or ""
                # Revoke BOTH write AND read runs so released runs can NEVER late-ingest (closes H-02!)
                revoked_all = state.setdefault("revoked_runs", [])
                if run_id not in revoked_all:
                    revoked_all.append(run_id)
                if proj_hit_kind != "read":
                    revoked_w = state.setdefault("revoked_write_runs", [])
                    if run_id not in revoked_w:
                        revoked_w.append(run_id)
                audit_entry = {
                    "at": utc_now_iso(),
                    "run_id": run_id,
                    "role": released.get("role", ""),
                    "folder": rel_folder,
                    "lease_kind": proj_hit_kind or "write",
                    "note": note.strip(),
                }
                state.setdefault("released_write_locks", []).append(audit_entry)
                _demote_completed_if_gate_fails(state, evaluate_completion(state, ledger))
                # Save task revocation & audit FIRST, then free global dir lease (closes M-01!)
                save_task(tdir, state, ledger)
            if proj_hit_dir is not None:
                if proj_hit_kind == "write":
                    c_map = lease_st.setdefault("legacy_conflicts", {})
                    c_list = c_map.get(proj_hit_dir) or []
                    if c_list:
                        lease_st["writes"][proj_hit_dir] = c_list.pop(0)
                        if not c_list:
                            c_map.pop(proj_hit_dir, None)
                    else:
                        lease_st["writes"].pop(proj_hit_dir, None)
                elif proj_hit_kind == "write_conflict":
                    c_map = lease_st.setdefault("legacy_conflicts", {})
                    new_list = [x for x in (c_map.get(proj_hit_dir) or []) if not (isinstance(x, dict) and x.get("run_id") == run_id)]
                    if new_list:
                        c_map[proj_hit_dir] = new_list
                    else:
                        c_map.pop(proj_hit_dir, None)
                elif proj_hit_kind == "read":
                    rmap = lease_st["reads"].get(proj_hit_dir)
                    if isinstance(rmap, dict):
                        rmap.pop(run_id, None)
                        if not rmap:
                            lease_st["reads"].pop(proj_hit_dir, None)
                _write_dir_lease_state_unlocked(folder, lease_st)
            return audit_entry
        else:
            if proj_hit_dir is None:
                raise TeamError(f"未找到持有活跃全局租约的独立运行：{run_id}", 1)
            if proj_hit_rec and proj_hit_rec.get("task_id"):
                raise TeamError(
                    f"运行 {run_id} 属于任务 {proj_hit_rec.get('task_id')}，请指定任务编号释放。",
                    1,
                )
            norm_req_dir = os.path.realpath(folder)
            if proj_hit_dir != norm_req_dir and not _lease_matches_project(proj_hit_rec or {}, folder):
                raise TeamError(
                    f"独立运行 {run_id} 属于其他目录（{proj_hit_dir}），禁止在当前项目目录 {norm_req_dir} 下跨项目释放。",
                    1,
                )
            audit_entry = {
                "at": utc_now_iso(),
                "run_id": run_id,
                "role": (proj_hit_rec or {}).get("role", ""),
                "folder": proj_hit_dir,
                "lease_kind": proj_hit_kind,
                "note": note.strip(),
            }
            # Persist standalone release audit FIRST, then release global lease (closes M-08 & M-01!)
            hist = read_json(standalone_lease_releases_path(), default=[])
            if not isinstance(hist, list):
                hist = []
            hist.append(audit_entry)
            write_json_atomic(standalone_lease_releases_path(), hist)
            if proj_hit_kind == "write":
                c_map = lease_st.setdefault("legacy_conflicts", {})
                c_list = c_map.get(proj_hit_dir) or []
                if c_list:
                    lease_st["writes"][proj_hit_dir] = c_list.pop(0)
                    if not c_list:
                        c_map.pop(proj_hit_dir, None)
                else:
                    lease_st["writes"].pop(proj_hit_dir, None)
            elif proj_hit_kind == "write_conflict":
                c_map = lease_st.setdefault("legacy_conflicts", {})
                new_list = [x for x in (c_map.get(proj_hit_dir) or []) if not (isinstance(x, dict) and x.get("run_id") == run_id)]
                if new_list:
                    c_map[proj_hit_dir] = new_list
                else:
                    c_map.pop(proj_hit_dir, None)
            else:
                rmap = lease_st["reads"].get(proj_hit_dir)
                if isinstance(rmap, dict):
                    rmap.pop(run_id, None)
                    if not rmap:
                        lease_st["reads"].pop(proj_hit_dir, None)
            _write_dir_lease_state_unlocked(folder, lease_st)
            return audit_entry


def clear_legacy_conflicts(folder: str, task_id: str, note: str) -> dict[str, Any]:
    """Explicit audited recovery path for legacy list-format unresolved conflicts (`_legacy` bucket, closes M-09)."""
    if not note.strip():
        raise TeamError("解除历史遗留冲突必须提供核实说明（--note）。", 1)
    with locked_task(folder, task_id) as (tdir, state, ledger):
        rc = state.get("review_control") or {}
        uc = rc.get("unresolved_conflicts")
        cleared: list[str] = []
        if isinstance(uc, list):
            cleared = [str(x) for x in uc if x]
            rc["unresolved_conflicts"] = {}
        elif isinstance(uc, dict) and "_legacy" in uc:
            cleared = list(uc.pop("_legacy") or [])
        rc.setdefault("resolved_legacy_conflicts", []).append(
            {"at": utc_now_iso(), "cleared": cleared, "note": note.strip()}
        )
        gate = evaluate_completion(state, ledger)
        _demote_completed_if_gate_fails(state, gate)
        save_task(tdir, state, ledger, prechecked_gate=gate)
        return {"cleared": cleared, "note": note.strip()}


def resolve_invalid_run(folder: str, task_id: str, run_id: str, note: str) -> dict[str, Any]:
    """Explicit recovery path to mark a previously invalid/violating run inspected and resolved."""
    if not note.strip():
        raise TeamError("解除无效运行阻断必须提供核实说明（--note）。", 1)
    with locked_task(folder, task_id) as (tdir, state, _):
        invalids = state.get("review_control", {}).get("invalid_runs") or []
        hit = next((r for r in invalids if r.get("run_id") == run_id), None)
        if not hit:
            raise TeamError(f"未找到无效运行记录：{run_id}", 1)
        hit["resolved"] = True
        hit["resolved_at"] = utc_now_iso()
        hit["resolved_note"] = note.strip()
        save_task(tdir, state)
        return dict(hit)


def _is_legal_state_transition(old_state: str, new_state: str) -> bool:
    if old_state == "blocked":
        old_state = "fixing"
    if old_state == new_state:
        return True
    if new_state in TASK_EXCEPTION_STATES or old_state in TASK_EXCEPTION_STATES:
        return True
    if new_state == "completed":
        return old_state in ("accepting", "reviewing", "fixing", "integrating", "developing")
    if old_state in TASK_PHASES and new_state in TASK_PHASES:
        return True
    return False


def set_task_state(folder: str, task_id: str, new_state: str, note: str = "") -> dict[str, Any]:
    if new_state not in ALL_TASK_STATES:
        raise TeamError(f"非法任务状态：{new_state!r}", 1)
    with locked_task(folder, task_id) as (tdir, state, issues):
        sync_info = _sync_workspace_unlocked(folder, state)
        if not _is_legal_state_transition(state["state"], new_state):
            raise TeamError(f"非法状态跳转：{state['state']} -> {new_state}", 1)
        gate: dict[str, Any] | None = None
        if new_state == "completed":
            gate = evaluate_completion(state, issues)
            if not gate["can_complete"]:
                demoted = _demote_completed_if_gate_fails(state, gate)
                if sync_info["changed"] or demoted:
                    save_task(tdir, state, issues, prechecked_gate=gate)
                raise TeamError(
                    "确定性完成门禁未通过，拒绝标记 completed：\n- " + "\n- ".join(gate["blockers"]),
                    3,
                )
        state["state"] = new_state
        if note:
            state.setdefault("notes", []).append({"at": utc_now_iso(), "state": new_state, "note": note})
        save_task(tdir, state, prechecked_gate=gate)
        return dict(state)


def update_contract(folder: str, task_id: str, content: str, summary: str, author_role: str = "PM",
                    *, parties: list[str] | None = None) -> dict[str, Any]:
    """Bump contract version under lock, record history, and mark old-contract ACs as stale."""
    with locked_task(folder, task_id) as (tdir, state, _):
        c = state["contract"]
        if not content.strip():
            raise TeamError("契约内容不可为空", 1)
        if parties is not None or state.get("contract_scope") == "none" or (
            state["mode"] == "light" and state.get("contract_scope", "auto") == "auto"
        ):
            existing = effective_requirements(state)["required_contract_roles"]
            signers = list(dict.fromkeys(existing + _roles(parties if parties is not None else ["FE", "BE"], VALID_ROLES)))
            mode_requirements(state["mode"], contract_scope="shared", parties=signers)
            state.update(contract_scope="shared", contract_parties=signers)
            _apply_mode_requirements(state)
        new_ver = int(c.get("version", 0)) + 1
        c["version"] = new_ver
        c.setdefault("history", []).append(
            {"version": new_ver, "at": utc_now_iso(), "author": author_role.upper(), "summary": summary}
        )
        c["adopted_by"][author_role.upper()] = new_ver
        c["required"] = True

        invalidated: list[str] = []
        for ac_id, ac in state["acceptance"].items():
            if ac["status"] == "passed" and int(ac.get("verified_contract_version", 0)) < new_ver:
                ac["status"] = "stale"
                ac["notes"] = (ac.get("notes") + f" [契约升级至 v{new_ver}，需重新验证]").strip()
                invalidated.append(ac_id)
        if invalidated and state.get("state") == "completed":
            state["state"] = "accepting"

        header = f"<!-- agent-team contract v{new_ver} | updated {utc_now_iso()} by {author_role.upper()} -->\n"
        write_text_atomic(os.path.join(tdir, "contract.md"), header + content.strip() + "\n")
        save_task(tdir, state)
        return {"contract_version": new_ver, "invalidated_acs": invalidated}


def confirm_contract_adoption(folder: str, task_id: str, role: str, version: int | None = None) -> dict[str, Any]:
    with locked_task(folder, task_id) as (tdir, state, _):
        cur = int(state["contract"].get("version", 0))
        adopted = cur if version is None else int(version)
        state["contract"].setdefault("adopted_by", {})[role.upper()] = adopted
        save_task(tdir, state)
        return dict(state["contract"])


def _validate_safe_artifact_path(artifact_path: str, project_folder: str, tdir: str) -> tuple[str, str]:
    """Cross-drive safe containment check + SHA256 digest binding for evidence artifacts."""
    if not artifact_path:
        return "", ""
    real_art = os.path.realpath(os.path.expanduser(artifact_path))
    if not os.path.isfile(real_art):
        raise TeamError(f"证据附件文件不存在：{artifact_path}", 1)
    real_proj = os.path.realpath(project_folder)
    real_ev_dir = os.path.realpath(os.path.join(tdir, "evidence"))
    in_proj = is_within_dir(real_art, real_proj)
    in_ev = is_within_dir(real_art, real_ev_dir)
    if not (in_proj or in_ev):
        raise TeamError("证据附件路径仅允许位于项目目录或当前任务 evidence/ 目录内，禁止引用外部路径。", 1)
    rel = os.path.relpath(real_art, real_proj if in_proj else real_ev_dir)
    if is_sensitive_path(rel):
        raise TeamError(f"禁止将敏感文件登记为验收证据附件：{rel}", 1)
    sha = file_sha256(real_art)
    if not sha:
        raise TeamError(f"无法计算证据附件摘要（读取失败或无权限），拒绝登记：{artifact_path}", 1)
    return real_art, sha


def add_evidence(
    folder: str,
    task_id: str,
    *,
    ac_ids: list[str],
    kind: str,
    summary: str,
    command: str = "",
    result: str = "passed",
    executor: str = "PM",
    artifact_path: str = "",
) -> dict[str, Any]:
    """Attach real runtime/test/browser/DB evidence under lock bound to code_change_seq, snapshot, and artifact SHA."""
    content_errs = validate_evidence_content(kind, summary, command, artifact_path)
    if content_errs:
        raise TeamError("拒绝登记无效/空白验收证据：\n- " + "\n- ".join(content_errs), 1)
    with locked_task(folder, task_id) as (tdir, state, ledger):
        sync_info = _sync_workspace_unlocked(folder, state)
        digest = sync_info["cur_digest"]
        seq = int(state.get("code_change_seq", 0))
        contract_ver = int(state["contract"].get("version", 0))
        safe_art, art_sha = _validate_safe_artifact_path(artifact_path, folder, tdir)

        ev_map = state.setdefault("evidence", {})
        ev_id = f"EV-{len(ev_map) + 1:03d}"
        next_seq = max((_evidence_order_num(k, v) for k, v in ev_map.items()), default=0) + 1
        record = {
            "id": ev_id,
            "seq": next_seq,
            "at": utc_now_iso(),
            "kind": str(kind).strip().lower(),
            "result": result,
            "executor": executor.upper(),
            "command": redact_secrets(str(command or "").strip()),
            "summary": redact_secrets(str(summary or "").strip()),
            "artifact_path": safe_art,
            "artifact_sha256": art_sha,
            "ac_ids": [a.upper() for a in ac_ids],
            "requirement_version": int(state["requirement_version"]),
            "contract_version": contract_ver,
            "code_snapshot": digest,
            "code_change_seq": seq,
        }
        ev_map[ev_id] = record
        for raw_ac in ac_ids:
            ac_id = raw_ac.upper()
            if ac_id in state["acceptance"]:
                ac = state["acceptance"][ac_id]
                if ev_id not in ac["evidence_ids"]:
                    ac["evidence_ids"].append(ev_id)
                if result == "passed":
                    ac["runtime_verified"] = "verified"
                elif result == "failed":
                    ac["runtime_verified"] = "failed"
                    ac["status"] = "failed"
        gate = evaluate_completion(state, ledger)
        _demote_completed_if_gate_fails(state, gate)
        save_task(tdir, state, ledger, prechecked_gate=gate)
        return record


def _latest_failed_evidence_for_ac(state: dict[str, Any], ac_id: str) -> tuple[int, str]:
    """Return (max_order, ev_id) of failed evidence for ac_id in current req/contract/code epoch."""
    ev_map = state.get("evidence") or {}
    cur_req = int(state.get("requirement_version", 1))
    cur_contract = int((state.get("contract") or {}).get("version", 0))
    ac_obj = (state.get("acceptance") or {}).get(ac_id.upper()) or {}
    last_impacted_seq = int(ac_obj.get("last_impacted_seq", 0))
    latest_failed_order = -1
    latest_failed_id = ""
    for other_id, other_ev in ev_map.items():
        if ac_id.upper() not in [a.upper() for a in (other_ev.get("ac_ids") or [])]:
            continue
        if other_ev.get("result") == "passed":
            continue
        if (
            int(other_ev.get("requirement_version", 0)) == cur_req
            and int(other_ev.get("contract_version", 0)) == cur_contract
            and int(other_ev.get("code_change_seq", -1)) >= last_impacted_seq
        ):
            ord_num = _evidence_order_num(other_id, other_ev)
            if ord_num > latest_failed_order:
                latest_failed_order = ord_num
                latest_failed_id = other_id
    return latest_failed_order, latest_failed_id


def _validate_evidence_refs_for_ac(
    state: dict[str, Any],
    ac_id: str,
    evidence_refs: list[str],
) -> tuple[list[str], list[str]]:
    """Strictly verify cited EV-xxx references: existence, AC match, result, req/contract/seq freshness, and artifact integrity."""
    ev_map = state.get("evidence") or {}
    cur_req = int(state.get("requirement_version", 1))
    cur_contract = int((state.get("contract") or {}).get("version", 0))
    ac_obj = (state.get("acceptance") or {}).get(ac_id.upper()) or {}
    last_impacted_seq = int(ac_obj.get("last_impacted_seq", 0))
    proj_dir = state.get("folder") or ""
    ev_root = os.path.join(task_dir(proj_dir, state["task_id"]), "evidence") if proj_dir and state.get("task_id") else ""

    latest_failed_order, latest_failed_id = _latest_failed_evidence_for_ac(state, ac_id)

    valid_ids: list[str] = []
    errors: list[str] = []
    for raw_ref in evidence_refs:
        ref = str(raw_ref).strip().upper()
        if not ref:
            continue
        ev = ev_map.get(ref)
        if not ev:
            errors.append(f"{ac_id} 引用了不存在的证据 {ref}")
            continue
        if ac_id.upper() not in [a.upper() for a in (ev.get("ac_ids") or [])]:
            errors.append(f"证据 {ref} 未关联验收条件 {ac_id}")
            continue
        if ev.get("result") != "passed":
            errors.append(f"证据 {ref} 执行结果为 {ev.get('result')}（非 passed）")
            continue
        ev_content_errs = validate_evidence_content(
            ev.get("kind"), ev.get("summary"), ev.get("command"), ev.get("artifact_path")
        )
        if ev_content_errs:
            errors.append(f"证据 {ref} 内容不合法：{'；'.join(ev_content_errs)}")
            continue
        if int(ev.get("requirement_version", 0)) != cur_req:
            errors.append(f"证据 {ref} 对应旧需求版本 v{ev.get('requirement_version')}（当前 v{cur_req}）")
            continue
        if int(ev.get("contract_version", 0)) != cur_contract:
            errors.append(f"证据 {ref} 对应旧契约版本 v{ev.get('contract_version')}（当前 v{cur_contract}）")
            continue
        ev_seq = int(ev.get("code_change_seq", -1))
        if ev_seq < last_impacted_seq:
            errors.append(
                f"证据 {ref} 已过期（采集于变更序 {ev_seq}，{ac_id} 监控代码已更新至变更序 {last_impacted_seq}），必须重新运行验证"
            )
            continue
        ev_order = _evidence_order_num(ref, ev)
        if latest_failed_order > ev_order:
            errors.append(
                f"证据 {ref} 已被更新的失败验证记录 {latest_failed_id} 推翻，必须重新运行通过验证后方可引用"
            )
            continue
        art = ev.get("artifact_path") or ""
        if art:
            if not os.path.isfile(art):
                errors.append(f"证据 {ref} 的附件文件已缺失：{art}")
                continue
            if proj_dir and not (is_within_dir(art, proj_dir) or (ev_root and is_within_dir(art, ev_root))):
                errors.append(f"证据 {ref} 的附件路径越出允许范围：{art}")
                continue
            expected_sha = ev.get("artifact_sha256") or ""
            actual_sha = file_sha256(art)
            if not expected_sha or not actual_sha or actual_sha != expected_sha:
                errors.append(f"证据 {ref} 的附件摘要缺失或内容已被修改，无法核实完整性")
                continue
        if ref not in valid_ids:
            valid_ids.append(ref)
    return valid_ids, errors


def signoff_ac(
    folder: str,
    task_id: str,
    *,
    ac_id: str,
    reviewer_role: str,
    evidence_ids: list[str],
    note: str = "",
) -> dict[str, Any]:
    """Explicit AC sign-off path for Standard/Light tasks (when independent QA is not mandatory)."""
    role_u = reviewer_role.upper()
    if role_u not in ALLOWED_SIGNOFF_ROLES:
        raise TeamError(
            f"签核角色非法：{reviewer_role!r}（仅允许非开发角色：{', '.join(sorted(ALLOWED_SIGNOFF_ROLES))}）",
            1,
        )
    ac_u = ac_id.upper()
    with locked_task(folder, task_id) as (tdir, state, _):
        req = validate_mode_invariants(state)
        sync_info = _sync_workspace_unlocked(folder, state)
        if req["require_independent_acceptance"]:
            raise TeamError("当前任务要求独立业务验收（QA），不能使用 signoff-ac 替代 `run accept`。", 1)
        if ac_u not in state.get("acceptance", {}):
            raise TeamError(f"找不到验收条件 {ac_u}", 1)
        if not evidence_ids:
            raise TeamError("签核验收条件必须指定至少一条真实有效的证据编号（--evidence EV-xxx）。", 1)

        valid_ids, errs = _validate_evidence_refs_for_ac(state, ac_u, evidence_ids)
        if errs or not valid_ids:
            raise TeamError("验收证据校验失败，拒绝签核：\n- " + "\n- ".join(errs or ["无有效证据"]), 1)

        ac = state["acceptance"][ac_u]
        ac["implemented"] = "yes"
        ac["runtime_verified"] = "verified"
        ac["status"] = "passed"
        ac["active_evidence_ids"] = valid_ids
        ac["cited_invalid_evidence"] = []
        ac["verified_snapshot"] = sync_info["cur_digest"]
        ac["verified_contract_version"] = int(state["contract"].get("version", 0))
        ac["verified_requirement_version"] = int(state["requirement_version"])
        ac["verified_mode_version"] = state.get("mode_version", 1)
        ac["signed_off_by"] = role_u
        if note:
            ac["notes"] = note
        save_task(tdir, state)
        return dict(ac)


def _find_duplicate_candidates(existing_issues: list[dict[str, Any]], fp: str, file_norm: str, ac_id: str) -> list[str]:
    candidates: list[str] = []
    for item in existing_issues:
        if item.get("fingerprint") == fp:
            candidates.append(item["id"])
        elif (
            file_norm
            and item.get("file", "").replace("\\", "/").lower() == file_norm
            and ac_id
            and item.get("ac_id", "").upper() == ac_id
        ):
            candidates.append(item["id"])
    return sorted(set(candidates))


def ingest_review_issues_unlocked(
    state: dict[str, Any],
    ledger: dict[str, Any],
    *,
    source_role: str,
    source_session: str,
    raw_issues: list[dict[str, Any]],
    is_verify_round: bool = False,
    source_run_id: str = "",
    source_lens: str = "",
) -> dict[str, Any]:
    """Mutate ledger in-memory (caller holds task_lock)."""
    added: list[dict[str, Any]] = []
    duplicate_flagged: list[dict[str, Any]] = []
    deferred_out_of_scope: list[dict[str, Any]] = []

    existing = ledger.setdefault("issues", [])
    if source_run_id and any(i.get("source_run_id") == source_run_id for i in existing):
        return {
            "added_active": [],
            "deferred_or_out_of_scope": [],
            "duplicate_candidates": [],
            "deduped_by_run_id": source_run_id,
        }

    seq = int(ledger.get("next_seq", 1))
    for raw in raw_issues:
        cat = raw.get("category", "new_defect")
        if cat not in ISSUE_CATEGORIES:
            cat = "new_defect"
        sev = raw.get("severity", "P2")
        if sev not in ISSUE_SEVERITIES:
            sev = "P2"
        scope = raw.get("scope_level", "L1")
        if scope not in ISSUE_SCOPES:
            scope = "L1"
        fp = compute_issue_fingerprint(raw)
        file_norm = str(raw.get("file") or "").replace("\\", "/").lower()
        ac_id = str(raw.get("ac_id") or "").upper()
        dups = _find_duplicate_candidates(existing, fp, file_norm, ac_id)

        status = "open"
        mandatory_blocking = _is_blocking_issue_record(raw)
        blocks_delivery = mandatory_blocking
        admission_note = ""

        # P0/P1 & missing_requirement MUST NEVER be auto-downgraded at ingest time (closes H-03!)
        if not mandatory_blocking and cat in ("legacy_issue", "optimization") and not blocks_delivery:
            status = "out_of_scope" if cat == "legacy_issue" else "deferred"
            blocks_delivery = False
        elif not mandatory_blocking and is_verify_round:
            caused_by_fix = bool(raw.get("caused_by_fix", False))
            violates_ac = bool(raw.get("violates_ac", False))
            blocks_core = bool(raw.get("blocks_core_flow", False))
            if not (caused_by_fix or violates_ac or blocks_core):
                status = "deferred"
                blocks_delivery = False
                admission_note = "复核轮次准入过滤：非本次修复引入且不违反核心 AC，记为后续观察项，不阻塞本轮关闭"

        reopen_warning = ""
        for dup_id in dups:
            prev = next((x for x in existing if x["id"] == dup_id), None)
            if prev and prev["status"] in ("verified_closed", "false_positive", "out_of_scope"):
                reopen_warning = f"与历史问题 {dup_id}（状态 {prev['status']}）指纹高度相似，请主助手核实是否存在新证据或回归"

        issue_id = f"BUG-{seq:03d}"
        seq += 1
        entry = {
            "id": issue_id,
            "title": str(raw.get("title") or "").strip(),
            "source_role": source_role.upper(),
            "source_session": _norm_session_id(source_session),
            "source_lens": source_lens,
            "fix_cycle": 0,
            "source_run_id": source_run_id,
            "category": cat,
            "severity": sev,
            "scope_level": scope,
            "file": str(raw.get("file") or "").replace("\\", "/"),
            "line": int(raw.get("line") or 0),
            "symbol": str(raw.get("symbol") or ""),
            "ac_id": ac_id,
            "trigger": str(raw.get("trigger") or ""),
            "actual": str(raw.get("actual") or ""),
            "expected": str(raw.get("expected") or ""),
            "evidence": redact_secrets(str(raw.get("evidence") or "")),
            "evidence_type": str(raw.get("evidence_type") or "verified_code"),
            "root_cause": str(raw.get("root_cause") or ""),
            "owner": str(raw.get("suggested_owner") or "UNASSIGNED").upper(),
            "blocks_delivery": blocks_delivery,
            "fingerprint": fp,
            "duplicate_candidates": dups,
            "status": status,
            "fix_summary": "",
            "verify_history": [],
            "no_progress_rounds": 0,
            "notes": "；".join(x for x in (admission_note, reopen_warning) if x),
            "created_at": utc_now_iso(),
            "updated_at": utc_now_iso(),
        }
        existing.append(entry)
        if dups:
            duplicate_flagged.append({"new_id": issue_id, "candidates": dups, "note": reopen_warning})
        if status in ("deferred", "out_of_scope"):
            deferred_out_of_scope.append(entry)
        else:
            added.append(entry)

    ledger["next_seq"] = seq
    return {
        "added_active": added,
        "deferred_or_out_of_scope": deferred_out_of_scope,
        "duplicate_candidates": duplicate_flagged,
    }


def ingest_review_issues(
    folder: str,
    task_id: str,
    *,
    source_role: str,
    source_session: str,
    raw_issues: list[dict[str, Any]],
    is_verify_round: bool = False,
    source_run_id: str = "",
) -> dict[str, Any]:
    """Lock-first atomic issue ingestion."""
    with locked_task(folder, task_id) as (tdir, state, ledger):
        res = ingest_review_issues_unlocked(
            state,
            ledger,
            source_role=source_role,
            source_session=source_session,
            raw_issues=raw_issues,
            is_verify_round=is_verify_round,
            source_run_id=source_run_id,
        )
        save_task(tdir, state, ledger)
        return res


def _all_historical_dev_sessions(state: dict[str, Any]) -> set[str]:
    dev_sess: set[str] = set()
    for r in ("FE", "BE"):
        sid = str(((state.get("sessions") or {}).get(r) or {}).get("session_id") or "")
        if sid:
            dev_sess.add(_norm_session_id(sid))
    for run in state.get("role_runs") or []:
        if run.get("role") in ("FE", "BE") or run.get("scene") == "implement":
            sid = str(run.get("session_id") or "")
            if sid:
                dev_sess.add(_norm_session_id(sid))
    return dev_sess


def review_sessions_by_lens(rc: dict[str, Any]) -> dict[str, str]:
    """Resume identities, never proof of a complete review in the current mode."""
    return {**(rc.get("historical_review_sessions") or {}), **(rc.get("full_reviews_done") or {})}


def _all_historical_review_sessions(state: dict[str, Any]) -> set[str]:
    rev_sess: set[str] = set()
    for r in ("PR", "TR"):
        sid = str(((state.get("sessions") or {}).get(r) or {}).get("session_id") or "")
        if sid:
            rev_sess.add(_norm_session_id(sid))
    for run in state.get("role_runs") or []:
        if run.get("scene") in ("review", "verify"):
            sid = str(run.get("session_id") or "")
            if sid:
                rev_sess.add(_norm_session_id(sid))
    for field in ("full_reviews_done", "historical_review_sessions"):
        done = state.get("review_control", {}).get(field) or {}
        rev_sess.update(_norm_session_id(s) for s in done.values())
    return rev_sess


def _prior_mode_session(rc: dict[str, Any], sid: str) -> bool:
    return sid in rc.get("prior_mode_review_sessions", []) or sid in rc.get("prior_mode_acceptance_sessions", [])


def _review_identity_error(state: dict[str, Any], role: str, sid: str, scene: str) -> str:
    if role in ("BE", "FE") or not _is_real_session_id(sid):
        return f"角色 {role} 或会话 ID 不能用于独立评审或复核"
    if sid in _all_historical_dev_sessions(state):
        return f"独立评审角色 {role} 复用了历史开发会话"
    rc = state.get("review_control") or {}
    previous = [(key.split(":", 1)[0], session) for key, session in (rc.get("full_reviews_done") or {}).items()]
    previous.extend((key.split(":", 1)[0], session) for key, session in (rc.get("historical_review_sessions") or {}).items())
    previous.extend((r.get("role", ""), r.get("session_id")) for r in state.get("role_runs", [])
                    if r.get("scene") in ("review", "verify"))
    for other, session in previous:
        other = other.strip().upper()
        if other != role and _norm_session_id(session) == sid:
            pair = " 与 ".join(sorted((role, other)))
            return f"独立评审角色 {pair} 复用了相同会话 ID"
    if scene == "review" or role != "QA":
        if (sid == _norm_session_id(rc.get("independent_acceptance_session"))
                or any(r.get("scene") == "accept" and _norm_session_id(r.get("session_id")) == sid
                       for r in state.get("role_runs", []))):
            return f"角色 {role} 复用了独立验收会话 ID"
    return ""


def update_issue_status(
    folder: str,
    task_id: str,
    issue_id: str,
    *,
    status: str,
    note: str = "",
    owner: str | None = None,
    fix_summary: str | None = None,
    verifier_role: str | None = None,
    verifier_session: str | None = None,
    duplicate_of: str | None = None,
    user_approved: bool = False,
) -> dict[str, Any]:
    """Enforce issue lifecycle under lock: blocks developer self-close and silent deferral of P0/P1."""
    if status not in ISSUE_STATUSES:
        raise TeamError(f"非法问题状态：{status!r}（可选：{', '.join(ISSUE_STATUSES)}）", 1)
    with locked_task(folder, task_id) as (tdir, state, ledger):
        issue = next((x for x in ledger.get("issues", []) if x["id"].upper() == issue_id.upper()), None)
        if not issue:
            raise TeamError(f"找不到问题 {issue_id}", 1)

        if status == "verified_closed":
            vrole = (verifier_role or "").strip().upper()
            src_role = str(issue.get("source_role") or "").strip().upper()
            owner_role = str(issue.get("owner") or "").strip().upper()
            if vrole not in ALLOWED_VERIFIER_ROLES or vrole == owner_role:
                raise TeamError(
                    f"禁止开发角色、非独立评审角色或问题负责人（{vrole or '未指定'}）关闭问题 {issue_id}，必须由独立评审/验收角色复核关闭。",
                    1,
                )
            if vrole != src_role:
                raise TeamError(
                    f"问题 {issue_id} 必须由原评审角色 {src_role} 复核关闭，当前为 {vrole}。",
                    1,
                )
            if issue.get("status") not in ("fixed_pending_verify", "verified_closed"):
                raise TeamError(
                    f"问题 {issue_id} 当前状态为 {issue.get('status')}，尚未标记 fixed_pending_verify，禁止直接关闭。",
                    1,
                )
            dev_sessions = _all_historical_dev_sessions(state)
            vsess = _norm_session_id(verifier_session)
            if (not _is_real_session_id(vsess) or vsess in dev_sessions
                    or vsess != _norm_session_id(issue.get("source_session"))):
                raise TeamError(f"复核会话 {vsess!r} 非法或属于历史开发会话，禁止用于关闭问题。", 1)
            cur_fix_cycle = int(issue.get("fix_cycle", 0))
            # Bind closure strictly to the CURRENT fix_cycle (prevents H-01 historical verify replay on reopened issues!)
            has_accepted_verify = any(
                vh.get("result") == "verified_fixed"
                and vh.get("accepted_for_close") is True
                and int(vh.get("fix_cycle", -1)) == cur_fix_cycle
                and vh.get("role") == vrole
                and vh.get("role") in ALLOWED_VERIFIER_ROLES
                and vh.get("role") != owner_role
                and vh.get("role") == src_role
                and _is_real_session_id(vh.get("session"))
                and _norm_session_id(vh.get("session")) not in dev_sessions
                and _norm_session_id(vh.get("session")) == vsess
                for vh in (issue.get("verify_history") or [])
            )
            if not has_accepted_verify:
                raise TeamError(
                    f"拒绝手工直接关闭 {issue_id}：当前修复轮次（cycle={cur_fix_cycle}）不存在由 {vrole} 通过资格校验的真实独立复核结论，请先执行 `verify`。",
                    1,
                )

        if status in ("deferred", "out_of_scope", "false_positive"):
            is_blocking_sev = _is_blocking_issue_record(issue)
            if is_blocking_sev:
                if duplicate_of and status == "deferred":
                    target_dup = next(
                        (x for x in ledger.get("issues", []) if x["id"].upper() == duplicate_of.upper() and x["id"] != issue["id"]),
                        None,
                    )
                    if not target_dup:
                        raise TeamError(f"--duplicate-of 指向的主问题 {duplicate_of} 不存在。", 1)
                    if target_dup.get("status") not in ("open", "fixed_pending_verify", "reopened", "needs_decision"):
                        raise TeamError(
                            f"--duplicate-of 指向的主问题 {target_dup['id']} 当前状态为 {target_dup.get('status')}（非活跃阻塞问题），不能作为归并目标。",
                            1,
                        )
                    if not _is_blocking_issue_record(target_dup):
                        raise TeamError(
                            f"--duplicate-of 指向的主问题 {target_dup['id']} 本身不阻塞交付，禁止将阻塞问题归并至非阻塞问题。",
                            1,
                        )
                    src_rank = SEVERITY_RANK.get(str(issue.get("severity") or "P2"), 2)
                    tgt_rank = SEVERITY_RANK.get(str(target_dup.get("severity") or "P3"), 3)
                    if tgt_rank > src_rank:
                        raise TeamError(
                            f"--duplicate-of 指向的主问题 {target_dup['id']} 严重度（{target_dup.get('severity')}）"
                            f"低于当前问题（{issue.get('severity')}），禁止借低优先级问题变相降级。",
                            1,
                        )
                    issue["duplicate_of"] = target_dup["id"]
                elif not user_approved:
                    raise TeamError(
                        f"禁止未经用户明确豁免将阻塞级问题 {issue_id}（{issue['severity']}）改为 {status} 绕过门禁；"
                        "若为重复问题请传 `--status deferred --duplicate-of BUG-xxx`，若为用户明确裁决/豁免请传 `--user-approved --note ...`。",
                        1,
                    )
                elif not note.strip():
                    raise TeamError("用户豁免或判定阻塞问题为误报/范围外时，必须填写 `--note` 说明依据。", 1)

        prev_status = issue.get("status")
        if status == "fixed_pending_verify" and prev_status != "fixed_pending_verify":
            metrics = state.setdefault("metrics", {})
            metrics["fixes_submitted"] = int(metrics.get("fixes_submitted", 0)) + 1
        if status == "reopened" or (status == "fixed_pending_verify" and prev_status != "fixed_pending_verify"):
            issue["fix_cycle"] = int(issue.get("fix_cycle", 0)) + 1
        issue["status"] = status
        if owner:
            issue["owner"] = owner.upper()
        if fix_summary is not None:
            issue["fix_summary"] = fix_summary
        if verifier_role:
            issue.setdefault("verify_history", []).append(
                {
                    "at": utc_now_iso(),
                    "role": verifier_role.upper(),
                    "session": _norm_session_id(verifier_session),
                    "fix_cycle": int(issue.get("fix_cycle", 0)),
                    "status": status,
                    "note": note,
                }
            )
        if note:
            issue["notes"] = (issue.get("notes", "") + f" [{status}] {note}").strip()
        issue["updated_at"] = utc_now_iso()
        gate = evaluate_completion(state, ledger)
        _demote_completed_if_gate_fails(state, gate)
        save_task(tdir, state, ledger, prechecked_gate=gate)
        return dict(issue)


def verify_usage(rc: dict[str, Any], role: str, lens: str) -> int:
    """Count unattributed legacy rounds against every scope, never reset on a new session."""
    if lens and lens not in VALID_LENSES:
        raise TeamError(f"未知复核视角：{lens}", 1)
    known = review_sessions_by_lens(rc)
    if any(k.startswith(role + ":") for k in known) and f"{role}:{lens or 'default'}" not in known:
        raise TeamError("复核视角未在该角色原评审中登记", 1)
    counts = rc.get("verify_counts", {})
    legacy = max(0, int(rc.get("verify_rounds", 0)) - sum(counts.values()))
    return legacy + counts.get(f"{role}:{lens or 'default'}", 0)


def apply_verify_results_unlocked(
    state: dict[str, Any],
    ledger: dict[str, Any],
    *,
    verifier_role: str,
    verifier_session: str,
    verify_payload: dict[str, Any],
    source_run_id: str = "",
    force: bool = False,
    lens: str = "",
    prepared_cycles: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Mutate state + ledger for verify output (caller holds lock); enforces identity, budget, idempotency, and duplicate-entry safety."""
    vrole = verifier_role.strip().upper()
    vsess = _norm_session_id(verifier_session)
    rc = state["review_control"]
    budget = int(rc.get("verify_budget", DEFAULT_REVIEW_VERIFY_BUDGET))
    lens = lens.strip().lower()
    if not lens:
        choices = [k.split(":", 1)[1] for k in review_sessions_by_lens(rc) if k.startswith(vrole + ":")]
        if len(choices) == 1 and choices[0] != "default":
            lens = choices[0]

    # Top-level run_id idempotency FIRST (before identity check & budget check, closes M-02 & M-03!)
    processed_verify = rc.setdefault("processed_verify_runs", [])
    if source_run_id and source_run_id in processed_verify:
        try:
            used = verify_usage(rc, vrole, lens)
        except TeamError:
            # A replay may lack its original lens. Never spend another round or reject an old run.
            used = int(rc.get("verify_rounds", 0))
        return {
            "verdict": str(rc.get("latest_verify_verdict") or ""),
            "duplicate_run_ignored": True,
            "updated_issues": [],
            "rejected_closures": [],
            "deadlocks": [],
            "verify_rounds": int(rc.get("verify_rounds", 0)),
            "verify_budget": budget,
            "budget_reached": used >= budget,
            "new_issues": {"added_active": [], "deferred_or_out_of_scope": [], "duplicate_candidates": []},
        }

    used = verify_usage(rc, vrole, lens)
    # Block developer role, blank/whitespace/synthetic session ID, or historical dev session!
    identity_error = _review_identity_error(state, vrole, vsess, "verify")
    if vrole not in ALLOWED_VERIFIER_ROLES or identity_error:
        if source_run_id:
            processed_verify.append(source_run_id)
        reason = identity_error or f"复核角色 {vrole} 或会话 {verifier_session!r} 非真实独立评审会话，禁止执行独立复核关闭问题"
        rc.setdefault("invalid_runs", []).append(
            {
                "run_id": source_run_id,
                "at": utc_now_iso(),
                "role": vrole,
                "scene": "verify",
                "lens": lens,
                "violation_type": "identity",
                "reason": reason,
                "resolved": False,
                "superseded_by": "",
            }
        )
        return {
            "verdict": "blocked",
            "rejected_reason": reason,
            "updated_issues": [],
            "rejected_closures": [],
            "deadlocks": [],
            "verify_rounds": int(rc.get("verify_rounds", 0)),
            "verify_budget": budget,
            "budget_reached": used >= budget,
            "new_issues": {"added_active": [], "deferred_or_out_of_scope": [], "duplicate_candidates": []},
        }

    # Lock-protected verify budget check (closes M-01 concurrent budget race!)
    if not force and used >= budget:
        if source_run_id:
            processed_verify.append(source_run_id)
        reason = f"已达针对性复核预算上限（{used}/{budget}），拒绝并发超额复核入库"
        return {
            "verdict": "blocked",
            "rejected_reason": reason,
            "updated_issues": [],
            "rejected_closures": [],
            "deadlocks": [],
            "verify_rounds": int(rc.get("verify_rounds", 0)),
            "verify_budget": budget,
            "budget_reached": True,
            "new_issues": {"added_active": [], "deferred_or_out_of_scope": [], "duplicate_candidates": []},
        }

    if source_run_id:
        processed_verify.append(source_run_id)

    deadlocks: list[str] = []
    updated: list[str] = []
    rejected_closures: list[str] = []

    # Preserve legacy scalar blocking verify verdict before first new-format verify creates verify_verdicts_by_role (closes H-02 & M-02!)
    verify_key = f"{vrole}:{lens or 'default'}"
    v_by_role = rc.setdefault("verify_verdicts_by_role", {})
    prev_scalar = str(rc.get("latest_verify_verdict") or "")
    if not v_by_role and prev_scalar in ("blocked", "rework_needed"):
        invalid_rids = {
            r.get("run_id") for r in (rc.get("invalid_runs") or []) if isinstance(r, dict) and r.get("run_id")
        }
        hist_key = ""
        for prev_run in reversed(state.get("role_runs") or []):
            # Skip current run AND any invalid/schema-failed/disqualified runs so they never mask TR's legacy verdict (closes H-02!)
            if source_run_id and prev_run.get("run_id") == source_run_id:
                continue
            if prev_run.get("schema_valid") is False or prev_run.get("run_id") in invalid_rids or prev_run.get("problems"):
                continue
            if prev_run.get("scene") == "verify" and str(prev_run.get("verdict") or "") in ("blocked", "rework_needed"):
                pr_role = str(prev_run.get("role") or "").strip().upper()
                pr_lens = str(prev_run.get("lens") or "").strip().lower() or "default"
                if pr_role:
                    hist_key = f"{pr_role}:{pr_lens}"
                    break
        if hist_key and hist_key != verify_key:
            v_by_role[hist_key] = prev_scalar
        elif not hist_key:
            done_keys = list(review_sessions_by_lens(rc))
            if done_keys != [verify_key]:
                v_by_role["_legacy"] = prev_scalar

    rc["verify_rounds"] = int(rc.get("verify_rounds", 0)) + 1
    rc["latest_verify_verdict"] = str(verify_payload.get("verdict") or "")
    counts = rc.setdefault("verify_counts", {})
    counts[verify_key] = counts.get(verify_key, 0) + 1

    # Two-pass grouping of checked_issues: detect duplicate/contradictory issue entries in the same verify run (closes H-02!)
    rows_by_issue: dict[str, list[dict[str, Any]]] = {}
    for chk in verify_payload.get("checked_issues") or []:
        iid = str(chk.get("issue_id") or "").strip().upper()
        rows_by_issue.setdefault(iid, []).append(chk)

    for iid, chk_rows in rows_by_issue.items():
        issue = next((x for x in ledger.get("issues", []) if x["id"].upper() == iid), None)
        if not issue:
            rejected_closures.append(f"无效复核问题编号：{iid!r}")
            continue
        cur_fix_cycle = int(issue.get("fix_cycle", 0))
        if prepared_cycles is not None and prepared_cycles.get(iid) != cur_fix_cycle:
            rejected_closures.append(f"{iid}: 准备后修复轮次已变化，请重新复核")
            continue
        if issue.get("source_lens") and issue["source_lens"] != lens:
            rejected_closures.append(f"{iid}: 复核视角与原问题不一致")
            continue
        if len(chk_rows) > 1:
            dup_msg = f"{iid}: 同一次复核结果中重复出现 {len(chk_rows)} 次，拒绝矛盾关单"
            rejected_closures.append(dup_msg)
            issue["status"] = "reopened"
            issue["fix_cycle"] = cur_fix_cycle + 1
            issue.setdefault("verify_history", []).append(
                {
                    "at": utc_now_iso(),
                    "role": vrole,
                    "session": vsess,
                    "run_id": source_run_id,
                    "fix_cycle": cur_fix_cycle,
                    "result": "rejected_duplicate",
                    "requested_result": ",".join(str(r.get("result") or "") for r in chk_rows),
                    "accepted_for_close": False,
                    "rejected_reason": dup_msg,
                    "evidence": "",
                    "remaining_risk": "",
                }
            )
            issue["updated_at"] = utc_now_iso()
            updated.append(iid)
            rc["latest_verify_verdict"] = "blocked"
            continue

        chk = chk_rows[0]
        res = str(chk.get("result") or "")
        accepted_for_close = False
        rejected_reason = ""
        recorded_result = res
        if res == "verified_fixed":
            src_role = str(issue.get("source_role") or "").strip().upper()
            if vrole == str(issue.get("owner") or "").strip().upper():
                rejected_reason = f"{iid}: 复核角色与问题负责人相同"
            elif vrole != src_role:
                rejected_reason = f"{iid}: 必须由原评审角色 {src_role} 复核关闭，当前为 {vrole}"
            elif vsess != _norm_session_id(issue.get("source_session")):
                rejected_reason = f"{iid}: 必须使用原评审会话复核关闭"
            elif verify_payload.get("verdict") == "blocked":
                rejected_reason = f"{iid}: 本轮复核被阻断，禁止关闭"
            elif issue.get("status") not in ("fixed_pending_verify", "verified_closed"):
                rejected_reason = f"{iid}: 当前状态为 {issue.get('status')}，尚未标记 fixed_pending_verify，不能直接关闭"
            else:
                accepted_for_close = True
                issue["status"] = "verified_closed"
                issue["no_progress_rounds"] = 0
            if rejected_reason:
                rejected_closures.append(rejected_reason)
                recorded_result = "rejected_close"
        elif res in ("still_broken", "partially_fixed", "regressed"):
            issue["status"] = "reopened" if res == "regressed" else "open"
            if res == "regressed":
                issue["fix_cycle"] = cur_fix_cycle + 1
            issue["no_progress_rounds"] = int(issue.get("no_progress_rounds", 0)) + 1
            if issue["no_progress_rounds"] >= 2:
                deadlocks.append(iid)

        issue.setdefault("verify_history", []).append(
            {
                "at": utc_now_iso(),
                "role": vrole,
                "session": vsess,
                "run_id": source_run_id,
                "fix_cycle": cur_fix_cycle,
                "result": recorded_result,
                "requested_result": res,
                "accepted_for_close": accepted_for_close,
                "rejected_reason": rejected_reason,
                "evidence": str(chk.get("evidence") or ""),
                "remaining_risk": str(chk.get("remaining_risk") or ""),
            }
        )
        issue["updated_at"] = utc_now_iso()
        updated.append(iid)

    if rc["latest_verify_verdict"] == "all_verified" and any(
        row.get("result") != "verified_fixed" for rows in rows_by_issue.values() for row in rows
    ):
        rejected_closures.append("all_verified 与逐项复核结果矛盾")
    if rejected_closures:
        rc["latest_verify_verdict"] = "blocked"
    verify_key = f"{vrole}:{lens or 'default'}"
    v_by_role = rc.setdefault("verify_verdicts_by_role", {})
    v_by_role[verify_key] = rc["latest_verify_verdict"]
    # Clear unattributed `_legacy` scalar verdict ONLY once EVERY recorded reviewer has cleanly verified `all_verified` (closes M-02!)
    if "_legacy" in v_by_role and rc["latest_verify_verdict"] == "all_verified":
        done_keys = list(review_sessions_by_lens(rc))
        if done_keys and all(v_by_role.get(k) == "all_verified" for k in done_keys):
            v_by_role.pop("_legacy", None)
    new_ingested = ingest_review_issues_unlocked(
        state,
        ledger,
        source_role=vrole,
        source_session=vsess,
        raw_issues=verify_payload.get("new_issues") or [],
        is_verify_round=True,
        source_run_id=source_run_id,
        source_lens=lens,
    )
    budget_reached = used + 1 >= budget
    return {
        "verdict": rc["latest_verify_verdict"],
        "updated_issues": updated,
        "rejected_closures": rejected_closures,
        "deadlocks": deadlocks,
        "verify_rounds": rc["verify_rounds"],
        "verify_budget": budget,
        "budget_reached": budget_reached,
        "scope_rounds": used + 1,
        "new_issues": new_ingested,
    }


def apply_verify_results(
    folder: str,
    task_id: str,
    *,
    verifier_role: str,
    verifier_session: str,
    verify_payload: dict[str, Any],
    source_run_id: str = "",
    lens: str = "",
) -> dict[str, Any]:
    with locked_task(folder, task_id) as (tdir, state, ledger):
        res = apply_verify_results_unlocked(
            state,
            ledger,
            verifier_role=verifier_role,
            verifier_session=verifier_session,
            verify_payload=verify_payload,
            source_run_id=source_run_id,
            lens=lens,
        )
        save_task(tdir, state, ledger)
        return res


def apply_acceptance_results_unlocked(
    folder: str,
    state: dict[str, Any],
    ledger: dict[str, Any],
    *,
    qa_role: str,
    qa_session: str,
    acceptance_payload: dict[str, Any],
    source_run_id: str = "",
    source_mode_version: int | None = None,
    lens: str = "",
) -> dict[str, Any]:
    """Apply QA acceptance payload under lock with strict role, completeness, contradiction, and freshness checks."""
    rc = state["review_control"]
    if source_run_id and (source_run_id in rc.get("processed_acceptance_runs", [])
                          or source_run_id in state.get("ingested_runs", {})):
        return {"verdict": rc.get("acceptance_verdict", ""), "duplicate_run_ignored": True,
                "requested_evidence": rc.get("requested_evidence", []), "evidence_errors": [], "ingested_issues": {}}
    validate_mode_invariants(state)
    mode_version = state.get("mode_version", 1)
    if source_mode_version is None and mode_version > 1:
        raise TeamError(f"任务已升档至 v{mode_version}，验收结果必须显式声明 source_mode_version", 1)
    if source_mode_version is not None and not _matches_mode_version(source_mode_version, mode_version):
        raise TeamError(f"协作模式版本漂移（v{source_mode_version} -> v{mode_version}），拒绝验收", 1)
    sync_info = _sync_workspace_unlocked(folder, state)
    cur_digest = sync_info["cur_digest"]
    contract_ver = int(state["contract"].get("version", 0))
    req_ver = int(state.get("requirement_version", 1))
    verdict = str(acceptance_payload.get("verdict") or "")
    requested_ev = [str(x).strip() for x in (acceptance_payload.get("requested_evidence") or []) if str(x).strip()]
    evidence_errors: list[str] = []
    if source_run_id:
        rc.setdefault("processed_acceptance_runs", []).append(source_run_id)

    qa_sess_norm = _norm_session_id(qa_session)
    prior_session = _prior_mode_session(rc, qa_sess_norm)
    if (qa_role.strip().upper() != "QA" or not _is_real_session_id(qa_sess_norm) or prior_session
            or qa_sess_norm in _all_historical_dev_sessions(state) | _all_historical_review_sessions(state)):
        reason = ("独立业务验收复用了升档前会话，请新建会话" if prior_session
                  else "独立业务验收必须由 QA 角色执行，使用与开发和评审隔离的真实会话 ID")
        rc.setdefault("invalid_runs", []).append(
            {
                "run_id": source_run_id,
                "at": utc_now_iso(),
                "role": qa_role.upper(),
                "scene": "accept",
                "lens": lens,
                "violation_type": "identity",
                "reason": reason,
                "resolved": False,
                "superseded_by": "",
            }
        )
        return {"verdict": "blocked", "requested_evidence": requested_ev, "evidence_errors": [reason], "ingested_issues": {}}

    # Two-pass validation BEFORE mutating ACs: reject duplicate ac_id entries and fabricated/undefined ACs!
    raw_rows = acceptance_payload.get("ac_results") or []
    known_acs = state.get("acceptance") or {}
    rows_by_ac: dict[str, list[dict[str, Any]]] = {}
    unknown_acs: list[str] = []
    for row in raw_rows:
        ac_id = str(row.get("ac_id") or "").strip().upper()
        if ac_id not in known_acs:
            unknown_acs.append(ac_id)
            continue
        rows_by_ac.setdefault(ac_id, []).append(row)

    if unknown_acs:
        evidence_errors.append(f"拒绝 QA 动态新增未预先定义的验收条件：{', '.join(sorted(set(unknown_acs)))}")

    reported_ac_ids: set[str] = set()
    cited_orders: dict[str, int] = {}
    for ac_id, rows in rows_by_ac.items():
        reported_ac_ids.add(ac_id)
        ac = known_acs[ac_id]
        if len(rows) > 1:
            dup_err = f"{ac_id} 在同一次验收结果中重复出现 {len(rows)} 次，拒绝覆盖合并"
            evidence_errors.append(dup_err)
            ac["cited_invalid_evidence"] = [dup_err]
            ac["status"] = "failed"
            ac["notes"] = (ac.get("notes", "") + f" [{dup_err}]").strip()
            continue

        row = rows[0]
        impl_val = str(row.get("implemented") or ac["implemented"])
        rt_val = str(row.get("runtime_verified") or ac["runtime_verified"])
        ac["implemented"] = impl_val
        ac["runtime_verified"] = rt_val
        cited = [str(r).strip().upper() for r in (row.get("evidence_refs") or []) if str(r).strip()]
        valid_ids, errs = _validate_evidence_refs_for_ac(state, ac_id, cited)

        claimed_status = str(row.get("status") or "unverified")
        contradictions: list[str] = []
        if claimed_status == "passed":
            if impl_val != "yes":
                contradictions.append(f"{ac_id} 声明 passed 但 implemented={impl_val}")
            if ac.get("requires_runtime", True):
                if rt_val != "verified":
                    contradictions.append(f"{ac_id} 声明 passed 但 runtime_verified={rt_val}")
                if not valid_ids:
                    contradictions.append(f"{ac_id} 声明 passed 但缺少真实有效的运行证据引用")
            else:
                lf_ord, lf_id = _latest_failed_evidence_for_ac(state, ac_id)
                if lf_ord >= 0 and not valid_ids:
                    contradictions.append(f"{ac_id} 存在未解决的失败证据 {lf_id}，必须补充新的通过证据后方可放行")
        elif verdict == "accepted":
            contradictions.append(f"总体裁决为 accepted，但 {ac_id} 状态为 {claimed_status}")

        if rt_val == "failed" and claimed_status == "passed":
            contradictions.append(f"{ac_id} 运行验证失败，不能声明通过")
        all_errs = errs + contradictions
        if valid_ids and not all_errs and claimed_status == "passed":
            cited_orders[ac_id] = max(_evidence_order_num(k, state["evidence"][k]) for k in valid_ids)
        evidence_errors.extend(all_errs)
        ac["active_evidence_ids"] = valid_ids
        ac["cited_invalid_evidence"] = all_errs
        for vid in valid_ids:
            if vid not in ac["evidence_ids"]:
                ac["evidence_ids"].append(vid)

        if claimed_status == "passed" and all_errs:
            ac["status"] = "unverified"
            ac["notes"] = (str(row.get("notes") or "") + " [验收核验未通过：" + "；".join(all_errs) + "]").strip()
        else:
            ac["status"] = claimed_status
            ac["notes"] = str(row.get("notes") or "")
            if claimed_status == "passed":
                ac["verified_snapshot"] = cur_digest
                ac["verified_contract_version"] = contract_ver
                ac["verified_requirement_version"] = req_ver
                ac["verified_mode_version"] = mode_version

    # Check AC coverage completeness & preserve prior requested_evidence until genuinely resolved (closes M-07 & M-13!)
    prev_req = list(rc.get("requested_evidence") or [])
    ev_map = state.get("evidence") or {}
    cur_max_ev_seq = max((_evidence_order_num(k, v) for k, v in ev_map.items()), default=0)
    prev_req_seq = int(rc.get("requested_evidence_seq", cur_max_ev_seq))
    pending_acs = set(rc.get("requested_evidence_acs") or [])
    fresh_acs = {k for k, order in cited_orders.items() if order > prev_req_seq}
    missing_acs = sorted(set(known_acs) - reported_ac_ids)
    if verdict == "accepted":
        if any(_is_blocking_issue_record(issue) for issue in acceptance_payload.get("issues", [])):
            evidence_errors.append("总体裁决为 accepted，但同时报告阻塞问题")
        if missing_acs:
            pending_acs.update(missing_acs)
            evidence_errors.append(f"独立验收未覆盖全部 AC，遗漏：{', '.join(missing_acs)}")
            requested_ev.append(f"补齐遗漏 AC 的独立验收裁决：{', '.join(missing_acs)}")
        if requested_ev:
            evidence_errors.append("仍有待补测场景，禁止直接验收通过")
        if prev_req and (not fresh_acs or pending_acs - fresh_acs):
            evidence_errors.append("本次验收必须引用补测要求提出后新增、有效且覆盖待补测条件的通过证据")
        if evidence_errors:
            verdict = "needs_more_evidence" if requested_ev or prev_req else "blocked"

    if verdict != "accepted":
        requested_ev = sorted(set(prev_req + requested_ev))
    if requested_ev:
        if set(requested_ev) != set(prev_req):
            prev_req_seq = cur_max_ev_seq
            pending_acs.update(k for k, rows in rows_by_ac.items()
                               if len(rows) != 1 or known_acs[k]["status"] != "passed")
            for item in requested_ev:
                pending_acs.update(k for k in known_acs if re.search(
                    rf"(?<![A-Z0-9_-]){re.escape(k)}(?![A-Z0-9_-])", item.upper()))
        rc["requested_evidence_seq"] = prev_req_seq
        rc["requested_evidence_acs"] = sorted(pending_acs)
    else:
        rc["requested_evidence_seq"] = 0
        rc["requested_evidence_acs"] = []

    rc["independent_acceptance_done"] = True
    rc["acceptance_mode_version"] = mode_version
    # Public Python callers need not create bridge role_runs.
    if qa_sess_norm not in rc.setdefault("acceptance_sessions", []):
        rc["acceptance_sessions"].append(qa_sess_norm)
    rc["independent_acceptance_session"] = qa_sess_norm
    rc["acceptance_verdict"] = verdict
    rc["requested_evidence"] = requested_ev
    ingested = ingest_review_issues_unlocked(
        state,
        ledger,
        source_role="QA",
        source_session=qa_sess_norm,
        raw_issues=acceptance_payload.get("issues") or [],
        is_verify_round=False,
        source_run_id=source_run_id,
    )
    _demote_completed_if_gate_fails(state, evaluate_completion(state, ledger))
    return {
        "verdict": verdict,
        "requested_evidence": requested_ev,
        "evidence_errors": evidence_errors,
        "ingested_issues": ingested,
    }


def apply_acceptance_results(
    folder: str,
    task_id: str,
    *,
    qa_role: str,
    qa_session: str,
    acceptance_payload: dict[str, Any],
    source_run_id: str = "",
    source_mode_version: int | None = None,
) -> dict[str, Any]:
    with locked_task(folder, task_id) as (tdir, state, ledger):
        res = apply_acceptance_results_unlocked(
            folder,
            state,
            ledger,
            qa_role=qa_role,
            qa_session=qa_session,
            acceptance_payload=acceptance_payload,
            source_run_id=source_run_id,
            source_mode_version=source_mode_version,
        )
        if not res.get("duplicate_run_ignored"):
            save_task(tdir, state, ledger)
        return res


def _flatten_conflicts(raw_conflicts: Any) -> list[str]:
    if isinstance(raw_conflicts, dict):
        items: list[str] = []
        for role, clist in raw_conflicts.items():
            for c in clist or []:
                items.append(f"{role}:{c}")
        return items
    if isinstance(raw_conflicts, list):
        return [str(x) for x in raw_conflicts if x]
    return []


def evaluate_completion(state: dict[str, Any], ledger: dict[str, Any]) -> dict[str, Any]:
    """Deterministic completion gate: strictly validates issues, verdicts, evidence, contracts, and session isolation."""
    blockers: list[str] = []
    warnings: list[str] = []
    try:
        req = validate_mode_invariants(state)
    except TeamError as err:
        blockers.append(str(err))
        # Keep reporting independent blockers even for malformed or downgraded tasks.
        req = mode_requirements("full")
    mode_version = state.get("mode_version", 1)

    issues = ledger.get("issues") or []
    active_blocking = [
        i
        for i in issues
        if i.get("status") in ("open", "fixed_pending_verify", "reopened", "needs_decision")
        and _is_blocking_issue_record(i)
    ]
    if active_blocking:
        ids = ", ".join(f"{i['id']}({i['severity']}/{i['status']})" for i in active_blocking)
        blockers.append(f"存在未关闭的阻塞问题：{ids}")

    pending_verify = [i for i in issues if i.get("status") == "fixed_pending_verify"]
    if pending_verify:
        ids = ", ".join(i["id"] for i in pending_verify)
        blockers.append(f"存在已修复但未独立复核的问题：{ids}")

    rc = state.get("review_control") or {}
    active_invalid = [
        r for r in (rc.get("invalid_runs") or []) if not r.get("resolved") and not r.get("superseded_by")
    ]
    if active_invalid:
        summaries = ", ".join(f"{r.get('role')}:{r.get('scene')}({r.get('reason', '')})" for r in active_invalid[-5:])
        blockers.append(f"存在未处理的权限违规或校验失败记录：{summaries}")

    for rkey, rverdict in (rc.get("review_verdicts") or {}).items():
        if rverdict == "blocked":
            blockers.append(f"独立评审 {rkey} 返回 blocked，尚未完成有效评审")

    verify_by_role = rc.get("verify_verdicts_by_role") or {}
    if verify_by_role:
        for vkey, vverdict in verify_by_role.items():
            if str(vverdict or "") in ("blocked", "rework_needed"):
                blockers.append(f"评审角色 {vkey} 针对性复核裁决为 {vverdict}，尚未通过复核")
    else:
        latest_verify_verdict = str(rc.get("latest_verify_verdict") or "")
        if latest_verify_verdict in ("blocked", "rework_needed"):
            blockers.append(f"最近一轮修复复核裁决为 {latest_verify_verdict}，尚未通过复核")

    # Acceptance criteria coverage + strict evidence freshness & consistency check
    ac_map = state.get("acceptance") or {}
    ac_total = len(ac_map)
    if req["require_ac"] and ac_total == 0:
        blockers.append(f"{state.get('mode')} 模式开发任务必须定义至少一条可核验的验收标准（AC）")

    ac_passed = 0
    ac_failed: list[str] = []
    ac_stale: list[str] = []
    ac_unverified: list[str] = []
    ac_evidence_invalid: list[str] = []

    for k, a in ac_map.items():
        st_ac = a.get("status", "unverified")
        if st_ac in ("failed", "blocked"):
            ac_failed.append(k)
        elif st_ac == "stale":
            ac_stale.append(k)
        elif st_ac == "unverified":
            ac_unverified.append(k)
        elif st_ac == "passed":
            if not _matches_mode_version(a.get("verified_mode_version", 1), mode_version):
                ac_stale.append(k)
                continue
            if a.get("implemented") != "yes":
                ac_evidence_invalid.append(f"{k} 标记通过但 implemented={a.get('implemented')}")
                continue
            if a.get("requires_runtime") and a.get("runtime_verified") != "verified":
                ac_evidence_invalid.append(f"{k} 标记通过但 runtime_verified={a.get('runtime_verified')}")
                continue
            if a.get("cited_invalid_evidence"):
                ac_evidence_invalid.extend(a["cited_invalid_evidence"])
                continue
            if a.get("requires_runtime"):
                active_refs = a.get("active_evidence_ids") or []
                if not active_refs:
                    ac_evidence_invalid.append(f"{k} 标记通过但缺少真实有效的运行证据引用")
                    continue
                valid_ids, errs = _validate_evidence_refs_for_ac(state, k, active_refs)
                if errs or not valid_ids:
                    ac_evidence_invalid.extend(errs or [f"{k} 无有效证据"])
                    continue
            else:
                lf_ord, lf_id = _latest_failed_evidence_for_ac(state, k)
                if lf_ord >= 0 or a.get("active_evidence_ids"):
                    active_refs = a.get("active_evidence_ids") or []
                    valid_ids, errs = _validate_evidence_refs_for_ac(state, k, active_refs)
                    if errs or not valid_ids:
                        ac_evidence_invalid.extend(errs or [f"{k} 存在未解决的失败证据 {lf_id}"])
                        continue
            ac_passed += 1
        else:
            ac_unverified.append(f"{k}(非法状态:{st_ac})")

    if ac_failed:
        blockers.append(f"验收条件未通过：{', '.join(ac_failed)}")
    if ac_stale:
        blockers.append(f"验收签核已因代码/契约/需求/模式更新失效，需复验：{', '.join(ac_stale)}")
    if ac_unverified:
        blockers.append(f"存在未验证或状态异常的验收条件：{', '.join(ac_unverified)}")
    if ac_evidence_invalid:
        blockers.append("验收证据有效性核验失败：" + "；".join(ac_evidence_invalid[:6]))
    if ac_passed != ac_total and not (ac_failed or ac_stale or ac_unverified or ac_evidence_invalid):
        blockers.append(f"验收通过数（{ac_passed}）与总数（{ac_total}）不一致，禁止放行")

    # Contract version alignment check
    contract = state.get("contract") or {}
    c_ver = int(contract.get("version", 0))
    if req["require_contract"]:
        if c_ver <= 0:
            blockers.append("当前任务需要接口契约，但尚未建立有效契约版本（v0）")
        else:
            adopted = contract.get("adopted_by") or {}
            req_roles = req["required_contract_roles"]
            # Older light tasks could activate a contract without recording its parties.
            if len(req_roles) < 2:
                req_roles = list(dict.fromkeys([*req_roles, "FE", "BE"]))
            missing_roles = [r for r in req_roles if r not in adopted]
            if missing_roles:
                blockers.append(f"以下角色尚未确认接口契约 v{c_ver}：{', '.join(missing_roles)}")
            lagging = [f"{r}(v{v} != v{c_ver})" for r, v in adopted.items() if int(v) != c_ver]
            if lagging:
                blockers.append(f"接口契约版本不一致（当前 v{c_ver}）：{', '.join(lagging)}")

    # Independent review & acceptance session isolation check using FULL normalized role_runs history
    dev_sessions = _all_historical_dev_sessions(state)
    review_sessions = _all_historical_review_sessions(state)

    # Check old ledgers too. A newer review can have replaced either side of a historical overlap.
    recorded = {r.get("run_id") for r in rc.get("invalid_runs", []) if r.get("violation_type") == "identity"}
    previous_reviewers: dict[str, str] = {}
    for run in state.get("role_runs", []):
        if run.get("scene") not in ("review", "verify"):
            continue
        sid = _norm_session_id(run.get("session_id"))
        reviewer = str(run.get("role") or "").strip().upper()
        if not _is_real_session_id(sid) or run.get("run_id") in recorded:
            continue
        previous = previous_reviewers.setdefault(sid, reviewer)
        if previous != reviewer:
            blockers.append(f"历史评审角色 {previous} 与 {reviewer} 复用了相同会话 ID")
            break

    if req["require_independent_review"]:
        done_reviews = rc.get("full_reviews_done") or {}
        if not done_reviews:
            blockers.append("尚未执行必要的有效独立评审")
        else:
            role_sessions: dict[str, set[str]] = {}
            for rkey, raw_sess in done_reviews.items():
                r_role = rkey.split(":", 1)[0].strip().upper()
                r_sess = _norm_session_id(raw_sess)
                record = (rc.get("review_records") or {}).get(rkey) or {}
                missing_record = not _matches_mode_version(mode_version, 1) and (
                    _norm_session_id(record.get("session_id")) != r_sess
                    or record.get("status") not in ("valid", "needs_verify")
                )
                if missing_record or not _matches_mode_version(record.get("mode_version", 1), mode_version):
                    blockers.append(f"独立评审 {rkey} 缺少当前模式版本的完整评审记录")
                    continue
                if not _is_real_session_id(r_sess):
                    blockers.append(f"独立评审 {rkey} 缺少真实独立会话 ID（不能用 run_id 或空白替代），无法证明会话隔离")
                elif _prior_mode_session(rc, r_sess):
                    blockers.append(f"独立评审 {rkey} 复用了升档前会话")
                elif r_sess in dev_sessions:
                    blockers.append(f"独立评审角色 {rkey} 复用了历史开发会话（{r_sess}），违反开发与评审分离原则")
                else:
                    role_sessions.setdefault(r_role, set()).add(r_sess)
            if state.get("cross_review"):
                for role in ("PR", "TR"):
                    key = f"{role}:cross"
                    cross = (rc.get("review_records") or {}).get(key) or {}
                    if (not done_reviews.get(key) or cross.get("status") not in ("valid", "needs_verify")
                            or cross.get("session_id") != done_reviews[key]):
                        blockers.append(f"尚未完成 {role} 独立交叉评审")
            req_rev_roles = req["required_review_roles"]
            missing_rev = [r for r in req_rev_roles if r not in role_sessions]
            if missing_rev:
                blockers.append(f"当前模式缺少必要独立评审角色：{', '.join(missing_rev)}")
            for idx_a in range(len(req_rev_roles)):
                for idx_b in range(idx_a + 1, len(req_rev_roles)):
                    ra, rb = req_rev_roles[idx_a], req_rev_roles[idx_b]
                    if ra in role_sessions and rb in role_sessions:
                        overlap = sorted(role_sessions[ra] & role_sessions[rb])
                        if overlap:
                            blockers.append(
                                f"独立评审角色 {ra} 与 {rb} 复用了相同会话 ID（{', '.join(overlap)}），违反独立双评审原则"
                            )

    qa_sess = _norm_session_id(rc.get("independent_acceptance_session"))
    if rc.get("independent_acceptance_done"):
        if _prior_mode_session(rc, qa_sess):
            blockers.append("独立业务验收复用了升档前会话")
        if not _matches_mode_version(rc.get("acceptance_mode_version", 1), mode_version):
            blockers.append("独立业务验收不属于当前模式版本")
    if req["require_independent_acceptance"]:
        if not rc.get("independent_acceptance_done"):
            blockers.append("尚未执行独立业务验收 (QA)")
        else:
            qa_verdict = str(rc.get("acceptance_verdict") or "")
            if qa_verdict != "accepted":
                blockers.append(f"独立业务验收裁决为 {qa_verdict or '未知'}（必须为 accepted）")
            if rc.get("requested_evidence"):
                blockers.append("独立验收要求补充验证场景：" + "；".join(rc["requested_evidence"][:5]))
            if not _is_real_session_id(qa_sess):
                blockers.append("独立验收缺少真实会话 ID，无法证明会话隔离")
            elif qa_sess in dev_sessions or qa_sess in review_sessions:
                blockers.append(f"独立验收会话（{qa_sess}）与开发或评审会话重叠，必须使用全新会话")
    else:
        qa_verdict = str(rc.get("acceptance_verdict") or "")
        if qa_verdict and qa_verdict != "accepted":
            blockers.append(f"已执行的业务验收裁决为 {qa_verdict}，尚未通过")
        elif rc.get("independent_acceptance_done"):
            if not _is_real_session_id(qa_sess):
                blockers.append("已执行的独立业务验收缺少真实会话 ID")
            elif qa_sess in dev_sessions or qa_sess in review_sessions:
                blockers.append(f"已执行的独立验收会话（{qa_sess}）与开发或评审会话重叠，违反会话隔离")
        if rc.get("requested_evidence"):
            blockers.append("业务验收要求补充验证场景：" + "；".join(rc["requested_evidence"][:5]))

    # Check scoped professional review freshness (Issue 5: targeted incremental verify after new code changes!)
    for rkey, rec in (rc.get("review_records") or {}).items():
        if isinstance(rec, dict) and rec.get("status") == "needs_verify":
            stale_list = ", ".join((rec.get("stale_files") or [])[:6]) or "代码已更新"
            blockers.append(f"受后续代码变更影响，独立评审 {rkey} 需针对性增量复核（涉及：{stale_list}）")

    # Check active write leases (Issue 4, M-R1 orphan lease, & M-02 any active writer on main repo regardless of task_id!)
    active_writes = state.get("active_write_runs") or {}
    if active_writes:
        active_desc = ", ".join(
            f"{v.get('role', '?')}({v.get('run_id', '?')})" for v in active_writes.values() if isinstance(v, dict)
        )
        blockers.append(f"存在尚未入库或释放的活跃写入运行：{active_desc}")
    proj_dir_for_lease = state.get("folder") or ""
    if proj_dir_for_lease and state.get("task_id"):
        norm_proj = os.path.realpath(proj_dir_for_lease)
        proj_lease_st = _read_dir_lease_state_unlocked(proj_dir_for_lease)
        seen_rids = {v.get("run_id") for v in active_writes.values() if isinstance(v, dict)}
        writes_map = proj_lease_st.get("writes") or {}
        conflicts_map = proj_lease_st.get("legacy_conflicts") or {}
        all_write_recs = list(writes_map.values()) + [
            x for lst in conflicts_map.values() if isinstance(lst, list) for x in lst
        ]
        orphan_proj = [
            v for v in all_write_recs
            if (
                isinstance(v, dict)
                and v.get("task_id") == state["task_id"]
                and _lease_matches_project(v, norm_proj)
                and v.get("run_id") not in seen_rids
            )
        ]
        if orphan_proj:
            orphan_desc = ", ".join(f"{v.get('role', '?')}({v.get('run_id', '?')})" for v in orphan_proj)
            blockers.append(f"存在残留的项目级活跃写租约：{orphan_desc}（请执行 `task release-write-lock` 释放）")
        main_writers = []
        if isinstance(writes_map.get(norm_proj), dict) and writes_map[norm_proj].get("run_id"):
            main_writers.append(writes_map[norm_proj])
        for cw in conflicts_map.get(norm_proj) or []:
            if isinstance(cw, dict) and cw.get("run_id"):
                main_writers.append(cw)
        for main_writer in main_writers:
            m_tid = str(main_writer.get("task_id") or "")
            if not (m_tid == state["task_id"] and _lease_matches_project(main_writer, norm_proj)):
                owner_tag = f"任务 {m_tid}" if m_tid else "独立运行"
                blockers.append(
                    f"主项目目录正被{owner_tag}（{main_writer.get('role', '?')}/{main_writer.get('run_id', '?')}）写入中，当前代码状态不稳定，禁止判定完成"
                )

    for ws_role, ws_meta in (state.get("workspaces") or {}).items():
        if not isinstance(ws_meta, dict):
            continue
        ws_check = inspect_workspace_unintegrated(ws_meta, mode="gate")
        if ws_check.get("error"):
            blockers.append(f"隔离工作区 {ws_role} 状态异常：{ws_check['error']}")
        elif ws_check.get("unintegrated"):
            files_desc = ", ".join((ws_check.get("changed_files") or [])[:8]) or "HEAD/分支变更"
            blockers.append(f"隔离工作区 {ws_role} 存在未整合修改（{files_desc}），请先执行 workspace integrate")

    conflicts_list = _flatten_conflicts(rc.get("unresolved_conflicts"))
    if conflicts_list:
        blockers.append(f"存在未解决的工作区合并冲突：{', '.join(conflicts_list)}")

    legacy_issues = [i for i in issues if i.get("category") == "legacy_issue" and i.get("status") == "out_of_scope"]
    if legacy_issues:
        warnings.append(f"记录了 {len(legacy_issues)} 项范围外历史问题（不阻塞本次交付）")

    if not blockers:
        delivery_status = "已完成"
    elif any("needs_decision" in b for b in blockers):
        delivery_status = "待用户决定"
    elif (
        active_blocking
        or ac_failed
        or active_invalid
        or conflicts_list
        or str(rc.get("acceptance_verdict") or "") in ("rejected", "blocked")
    ):
        delivery_status = "存在阻塞"
    else:
        delivery_status = "已实现，待验收"

    return {
        "can_complete": len(blockers) == 0,
        "delivery_status": delivery_status,
        "blockers": blockers,
        "warnings": warnings,
        "summary": {
            "ac_total": ac_total,
            "ac_passed": ac_passed,
            "ac_failed": len(ac_failed),
            "ac_stale": len(ac_stale),
            "ac_unverified": len(ac_unverified),
            "ac_evidence_invalid": len(ac_evidence_invalid),
            "blocking_issues": len(active_blocking),
            "legacy_issues": len(legacy_issues),
            "contract_version": c_ver,
            "requirement_version": int(state.get("requirement_version", 1)),
            "verify_rounds": int(rc.get("verify_rounds", 0)),
        },
    }


def _demote_completed_if_gate_fails(state: dict[str, Any], gate: dict[str, Any]) -> bool:
    """Guarantee `state == 'completed'` can never coexist with `can_complete == False`, using ONLY legal ALL_TASK_STATES (closes M-05 & M-06)."""
    if state.get("state") == "blocked" or (state.get("state") == "completed" and not gate.get("can_complete")):
        state["state"] = "fixing" if gate.get("delivery_status") == "存在阻塞" else "accepting"
        return True
    return False


def check_complete_live(folder: str, task_id: str) -> dict[str, Any]:
    """Re-verify live workspace staleness under lock, demote invalid completed state, then return completion gate."""
    with locked_task(folder, task_id) as (tdir, state, ledger):
        sync_info = _sync_workspace_unlocked(folder, state)
        gate = evaluate_completion(state, ledger)
        demoted = _demote_completed_if_gate_fails(state, gate)
        if sync_info["changed"] or demoted:
            save_task(tdir, state, ledger, prechecked_gate=gate)
        return gate


def resume_check(folder: str, task_id: str) -> dict[str, Any]:
    """Re-verify workspace code state, demote stale/failing completed state, and return actionable recovery view."""
    with locked_task(folder, task_id) as (tdir, state, ledger):
        sync_info = _sync_workspace_unlocked(folder, state)
        gate = evaluate_completion(state, ledger)
        demoted = _demote_completed_if_gate_fails(state, gate)
        if sync_info["changed"] or demoted:
            save_task(tdir, state, ledger, prechecked_gate=gate)
        open_issues = [
            i for i in ledger.get("issues", []) if i.get("status") in ("open", "reopened", "fixed_pending_verify")
        ]
        return {
            "task_id": task_id,
            "state": state["state"],
            "mode": state["mode"],
            "mode_version": state.get("mode_version", 1),
            "workspace_changed_since_baseline": sync_info["delta_from_baseline"]["changed_files"],
            "workspace_changed_since_last": sync_info["delta_since_last"]["changed_files"],
            "head_changed": sync_info["delta_from_baseline"]["head_changed"],
            "newly_stale_acs": sync_info["newly_stale_acs"],
            "open_issues": [
                {"id": i["id"], "severity": i["severity"], "owner": i["owner"], "status": i["status"], "title": i["title"]}
                for i in open_issues
            ],
            "sessions": state.get("sessions") or {},
            "completion_gate": gate,
        }


def render_delivery_report(folder: str, task_id: str) -> str:
    """Re-verify live workspace staleness, demote invalid completed state, render report, and persist to result.md."""
    with locked_task(folder, task_id) as (tdir, state, ledger):
        sync_info = _sync_workspace_unlocked(folder, state)
        gate = evaluate_completion(state, ledger)
        demoted = _demote_completed_if_gate_fails(state, gate)
        if sync_info["changed"] or demoted:
            save_task(tdir, state, ledger, prechecked_gate=gate)
        issues = ledger.get("issues") or []

        def count_sev(sev: str) -> tuple[int, int, int]:
            grp = [i for i in issues if i.get("severity") == sev and i.get("category") != "legacy_issue"]
            closed = sum(1 for i in grp if i.get("status") in ("verified_closed", "false_positive", "deferred"))
            return len(grp), closed, len(grp) - closed

        legacy = [i for i in issues if i.get("category") == "legacy_issue"]
        lines = [
            f"# {state['title']} 交付报告（{task_id}）",
            "",
            f"**交付结论：{gate['delivery_status']}**",
            "",
            "## 协作与执行概览",
            "| 角色 | 引擎 | 成员 | 请求模型 | 核实模型 | 会话 ID |",
            "|---|---|---|---|---|---|",
        ]
        for role, sinfo in (state.get("sessions") or {}).items():
            lines.append(
                f"| {role} | `{sinfo.get('engine', '')}` | `{sinfo.get('member', '')}` | "
                f"`{sinfo.get('requested_model', sinfo.get('model', ''))}` | "
                f"`{sinfo.get('reported_model') or 'unverified'}` | `{sinfo.get('session_id', '')}` |"
            )
        if not state.get("sessions"):
            lines.append("| — | — | — | — | — | 尚无记录 |")

        lines += [
            "",
            "## 问题处理统计",
            "| 分类 | 发现 | 已解决/结案 | 剩余 |",
            "|---|---:|---:|---:|",
        ]
        for sev in ("P0", "P1", "P2", "P3"):
            found, closed, rem = count_sev(sev)
            lines.append(f"| {sev} | {found} | {closed} | {rem} |")
        lines.append(f"| 范围外历史问题 | {len(legacy)} | 0 | {len(legacy)} |")

        s = gate["summary"]
        end = state.get("completed_at") or (state.get("updated_at") if state["state"] == "completed" else utc_now_iso())
        try:
            wall = str(int((datetime.fromisoformat(end) - datetime.fromisoformat(state["created_at"])).total_seconds()))
        except (KeyError, TypeError, ValueError):
            wall = "未知"
        runs = state.get("role_runs", [])
        cli_seconds = sum(run.get("elapsed_sec", 0) for run in runs if run.get("engine") == "cli")
        snap_seconds = sum(run.get("snapshot_sec", 0) for run in runs)
        coverage = sum("snapshot_sec" in run for run in runs)
        lines += [
            "", "## 耗时（秒）",
            f"任务经过 {wall}（含等待），外部 CLI 累计 {cli_seconds:.2f}，调用前后审计快照累计 {snap_seconds:.3f}（覆盖 {coverage}/{len(runs)} 次）。并行耗时不相加计算任务时长。",
            "",
            "## 验收覆盖",
            "| 指标 | 数量 |",
            "|---|---:|",
            f"| 验收条件总数 | {s['ac_total']} |",
            f"| 验证通过 | {s['ac_passed']} |",
            f"| 验证失败 | {s['ac_failed']} |",
            f"| 已失效需复验 | {s['ac_stale']} |",
            f"| 未验证 | {s['ac_unverified']} |",
            f"| 证据无效 | {s['ac_evidence_invalid']} |",
            f"| 需求版本 | v{s['requirement_version']} |",
            f"| 接口契约版本 | v{s['contract_version']} |",
            f"| 针对性复核总次数 | {s['verify_rounds']} |",
            f"| 提交修复的问题次数 | {state.get('metrics', {}).get('fixes_submitted', '未记录')} |",
        ]

        if gate["blockers"]:
            lines += ["", "## 阻塞项（尚未满足完成条件）", *["- " + b for b in gate["blockers"]]]
        if gate["warnings"]:
            lines += ["", "## 提示与记录事项", *["- " + w for w in gate["warnings"]]]

        base_head = (state.get("baseline") or {}).get("head") or ""
        cur_head = sync_info["cur_snap"].get("head") or ""
        if base_head and cur_head and base_head != cur_head:
            git_note = f"- 警告：检测到 Git HEAD 相比任务基线发生变化（`{base_head[:8]}` → `{cur_head[:8]}`），请人工核实是否为已授权提交。"
        else:
            git_note = "- 核实结果：Git HEAD 未相比任务基线发生变化（未自动提交、推送或部署）。"
        lines += ["", "## 授权与仓库状态", git_note]

        report = "\n".join(lines) + "\n"
        write_text_atomic(os.path.join(tdir, "result.md"), report)
        return report
