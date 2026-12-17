"""Workspace baseline, monorepo-safe snapshots, exact task-scoped diffs, and atomic worktree integration."""

from __future__ import annotations

import difflib
import fnmatch
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import stat
import tempfile
import uuid
from collections import Counter
from typing import Any

from .config import config_path
from .constants import (
    AUDIT_EXTERNALIZE_MAX_BYTES,
    AUDIT_EXTERNALIZE_MAX_ENTRIES,
    AUDIT_EXTERNALIZE_MAX_UNCOMPRESSED_BYTES,
    ENV_SNAPSHOT_IGNORE_DIRS,
    ENV_SNAPSHOT_IGNORE_GLOBS,
    LARGE_IGNORED_WARN_BYTES,
    PROTECTED_AUDIT_FILE_GLOBS,
    SNAPSHOT_SCHEMA_VERSION,
    VALID_ROLES,
)
from .errors import TeamError, say
from .fs_utils import (
    copy_file_atomic,
    is_junction,
    is_sensitive_path,
    is_within_dir,
    project_id_for,
    read_json,
    read_text_utf8,
    redact_secrets,
    rmtree_safe,
    utc_now_iso,
    write_bytes_atomic,
    write_json_atomic,
)

WORKTREE_META_FILE = ".agent-team-worktree.json"
RUNTIME_DIR_NAME = ".agent-team-runtime"
NON_GIT_WALK_EXCLUDED_DIRS = frozenset(
    {".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache", RUNTIME_DIR_NAME}
)
# Backward-compatible alias for non-Git os.walk exclusion
IGNORED_WALK_DIRS = NON_GIT_WALK_EXCLUDED_DIRS

# High-certainty build/cache directories safe to skip even during worktree cleanup checks (mode="cleanup")
CLEANUP_SAFE_GIT_IGNORED_DIRS = frozenset(
    {
        *NON_GIT_WALK_EXCLUDED_DIRS,
        "target",
        "dist",
        "unpackage",
        "coverage",
        "htmlcov",
        ".gradle",
        ".next",
        ".nuxt",
        ".vite",
        ".turbo",
        ".cache",
        ".parcel-cache",
        ".output",
        ".svelte-kit",
        ".angular",
        ".nyc_output",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".eggs",
        ".tmp",
    }
)

# Default Git `!!` ignored directories for run audit & completion gate checks (NEVER applied to tracked or `??` files)
DEFAULT_GIT_IGNORED_DIRS = frozenset(
    {
        *CLEANUP_SAFE_GIT_IGNORED_DIRS,
        "build",
        "out",
        "runtime",
        "logs",
        "log",
        ".idea",
    }
)

# Default Git `!!` ignored file globs (NEVER applied to tracked, `??`, or protected audit config files)
DEFAULT_GIT_IGNORED_GLOBS: tuple[str, ...] = (
    "*.log",
    "*.pid",
    "*.class",
    "*.pyc",
    "*.pyo",
    "*.tsbuildinfo",
    "*.hprof",
    "*.swp",
    "*.swo",
    ".DS_Store",
    "Thumbs.db",
)

_CATCHALL_GLOBS = frozenset({"*", "**", "**/*", "**/**", "*/**", "?", ".", "./*", "./**"})
_IGNORED_INDEX_FILE_CAP = 2_000
MAX_BASELINE_COPY_BYTES = 2_000_000


def _git(
    folder: str,
    *args: str,
    check: bool = False,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = ["git", "--no-optional-locks", "-C", folder, "-c", "core.quotePath=false", *args]
    proc = subprocess.run(cmd, input=input_text, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and proc.returncode != 0:
        raise TeamError(f"git {' '.join(args)} 失败：{proc.stderr.strip()[:300]}", 1)
    return proc


def is_git_repo(folder: str) -> bool:
    return _git(folder, "rev-parse", "--is-inside-work-tree").returncode == 0


def git_toplevel_and_prefix(folder: str) -> tuple[str, str]:
    """Return (git_toplevel_realpath, sub_prefix_with_trailing_slash_or_empty) for subdirectory-safe git paths."""
    proc = _git(folder, "rev-parse", "--show-toplevel")
    if proc.returncode != 0 or not proc.stdout.strip():
        return os.path.realpath(folder), ""
    top = os.path.realpath(proc.stdout.strip())
    real_folder = os.path.realpath(folder)
    try:
        rel = os.path.relpath(real_folder, top).replace("\\", "/")
    except ValueError:
        return top, ""
    if rel in (".", ""):
        return top, ""
    return top, rel.rstrip("/") + "/"


def _strip_sub_prefix(repo_rel: str, sub_prefix: str) -> str | None:
    norm = repo_rel.replace("\\", "/")
    if not sub_prefix:
        return norm
    if norm.startswith(sub_prefix):
        return norm[len(sub_prefix) :]
    return None


def _is_internal_rel(rel: str) -> bool:
    norm = rel.replace("\\", "/")
    return norm == WORKTREE_META_FILE or norm.startswith(RUNTIME_DIR_NAME + "/") or norm == RUNTIME_DIR_NAME


def file_sha256(path: str) -> str | None:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def resolve_project_context(
    exec_folder: str,
    explicit_project_dir: str | None = None,
    explicit_task_id: str | None = None,
) -> tuple[str, str | None, dict[str, Any] | None]:
    """Resolve authoritative project root (for task storage) plus optional worktree metadata for cross-validation."""
    real_exec = os.path.realpath(exec_folder)
    if explicit_project_dir:
        return os.path.realpath(explicit_project_dir), explicit_task_id, None
    meta_path = os.path.join(real_exec, WORKTREE_META_FILE)
    if os.path.isfile(meta_path):
        meta = read_json(meta_path, default={})
        if isinstance(meta, dict) and meta.get("project_dir"):
            proj = os.path.realpath(str(meta["project_dir"]))
            tid = explicit_task_id or (str(meta.get("task_id") or "") or None)
            return proj, tid, meta
    return real_exec, explicit_task_id, None


def is_protected_audit_path(rel_path: str) -> bool:
    """Return True if a relative path is a protected config/secret file that must never be skipped by file globs."""
    norm = rel_path.replace("\\", "/").removeprefix("./")
    base = os.path.basename(norm)
    if base.lower() in (".env.example", ".env.sample", ".env.template"):
        return False
    base_l = base.lower()
    norm_l = norm.lower()
    for pat in PROTECTED_AUDIT_FILE_GLOBS:
        pat_l = pat.lower()
        if fnmatch.fnmatch(base_l, pat_l) or fnmatch.fnmatch(norm_l, pat_l):
            return True
    return False


def _validate_ignore_dir(item: Any) -> str:
    if not isinstance(item, str):
        raise TeamError(f"snapshot_ignore_dirs 元素必须为字符串：{item!r}", 1)
    cleaned = item.strip()
    if (
        not cleaned
        or "\x00" in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or cleaned in (".", "..")
        or any(ch in cleaned for ch in "*?[]")
    ):
        raise TeamError(f"snapshot_ignore_dirs 包含非法目录名（仅允许单个目录段，不含路径分隔符或通配符）：{item!r}", 1)
    return cleaned


def _validate_ignore_glob(item: Any) -> str:
    if not isinstance(item, str):
        raise TeamError(f"snapshot_ignore_globs 元素必须为字符串：{item!r}", 1)
    cleaned = item.strip().replace("\\", "/")
    if not cleaned or "\x00" in cleaned:
        raise TeamError(f"snapshot_ignore_globs 包含空值或非法字符：{item!r}", 1)
    if os.path.isabs(cleaned) or cleaned.startswith("/") or (len(cleaned) >= 2 and cleaned[1] == ":"):
        raise TeamError(f"snapshot_ignore_globs 禁止使用绝对路径或盘符：{item!r}", 1)
    stripped = cleaned.removeprefix("./")
    parts = [p for p in stripped.split("/") if p]
    if ".." in parts:
        raise TeamError(f"snapshot_ignore_globs 禁止包含父目录遍历 '..'：{item!r}", 1)
    norm_check = stripped.rstrip("/")
    if not norm_check or norm_check in _CATCHALL_GLOBS or stripped in _CATCHALL_GLOBS:
        raise TeamError(f"snapshot_ignore_globs 禁止配置全量豁免通配符：{item!r}", 1)
    return cleaned


def _parse_env_ignore_list(env_name: str) -> list[str]:
    raw = os.environ.get(env_name)
    if not raw or not raw.strip():
        return []
    return [tok.strip() for tok in re.split(r"[,;]", raw) if tok.strip()]


def load_custom_snapshot_ignores(folder: str | None = None) -> tuple[list[str], list[str]]:
    """Load validated custom snapshot ignore dirs/globs from global config.json + env vars (never from target repo)."""
    cfg_dirs: list[str] = []
    cfg_globs: list[str] = []
    cfg_p = config_path()
    if os.path.isfile(cfg_p):
        real_cfg = os.path.realpath(cfg_p)
        in_target_repo = bool(folder and is_within_dir(real_cfg, os.path.realpath(folder)))
        if in_target_repo:
            say(f"安全警告：全局配置路径位于目标仓库内部（{cfg_p}），已忽略其中的自定义快照豁免规则。")
        else:
            raw = read_json(cfg_p, default={})
            if not isinstance(raw, dict):
                raise TeamError(f"配置文件必须是 JSON 对象：{cfg_p}", 1)
            settings = raw.get("settings")
            if settings is not None and not isinstance(settings, dict):
                raise TeamError(f"配置文件 settings 必须是对象：{cfg_p}", 1)
            settings = settings or {}
            if "snapshot_ignore_dirs" in settings:
                raw_dirs = settings["snapshot_ignore_dirs"]
                if not isinstance(raw_dirs, list):
                    raise TeamError("配置 settings.snapshot_ignore_dirs 必须是字符串数组（list[str]）", 1)
                cfg_dirs = [_validate_ignore_dir(x) for x in raw_dirs]
            if "snapshot_ignore_globs" in settings:
                raw_globs = settings["snapshot_ignore_globs"]
                if not isinstance(raw_globs, list):
                    raise TeamError("配置 settings.snapshot_ignore_globs 必须是字符串数组（list[str]）", 1)
                cfg_globs = [_validate_ignore_glob(x) for x in raw_globs]

    env_dirs = [_validate_ignore_dir(x) for x in _parse_env_ignore_list(ENV_SNAPSHOT_IGNORE_DIRS)]
    env_globs = [_validate_ignore_glob(x) for x in _parse_env_ignore_list(ENV_SNAPSHOT_IGNORE_GLOBS)]
    return sorted(set(cfg_dirs) | set(env_dirs)), sorted(set(cfg_globs) | set(env_globs))


def resolve_snapshot_policy(folder: str | None = None, *, mode: str = "run") -> dict[str, Any]:
    """Resolve effective snapshot ignore policy for `mode` ('run' | 'gate' | 'cleanup')."""
    if mode not in ("run", "gate", "cleanup"):
        raise TeamError(f"非法的快照策略模式：{mode!r}", 1)
    if mode == "cleanup":
        dirs = sorted(CLEANUP_SAFE_GIT_IGNORED_DIRS)
        globs = sorted(DEFAULT_GIT_IGNORED_GLOBS)
    else:
        custom_dirs, custom_globs = load_custom_snapshot_ignores(folder)
        dirs = sorted(set(DEFAULT_GIT_IGNORED_DIRS) | set(custom_dirs))
        globs = sorted(set(DEFAULT_GIT_IGNORED_GLOBS) | set(custom_globs))
    return {
        "version": SNAPSHOT_SCHEMA_VERSION,
        "mode": mode,
        "ignore_dirs": dirs,
        "ignore_globs": globs,
        "case_sensitive": os.name != "nt",
    }


def validate_snapshot_policy(policy: Any) -> dict[str, Any]:
    """Validate and normalize a frozen snapshot policy loaded from prep.json or workspace metadata."""
    if not isinstance(policy, dict):
        raise TeamError("快照审计策略缺失或格式非法", 1)
    mode = str(policy.get("mode") or "run")
    if mode not in ("run", "gate", "cleanup"):
        raise TeamError(f"快照审计策略 mode 非法：{mode!r}", 1)
    raw_dirs = policy.get("ignore_dirs")
    raw_globs = policy.get("ignore_globs")
    if not isinstance(raw_dirs, list) or not isinstance(raw_globs, list):
        raise TeamError("快照审计策略缺少有效的 ignore_dirs 或 ignore_globs 数组", 1)
    dirs = sorted({_validate_ignore_dir(x) for x in raw_dirs})
    globs = sorted({_validate_ignore_glob(x) for x in raw_globs})
    case_sensitive = bool(policy.get("case_sensitive", os.name != "nt"))
    return {
        "version": int(policy.get("version") or SNAPSHOT_SCHEMA_VERSION),
        "mode": mode,
        "ignore_dirs": dirs,
        "ignore_globs": globs,
        "case_sensitive": case_sensitive,
    }


def policy_digest(policy: dict[str, Any]) -> str:
    """Deterministic SHA-256 digest of a normalized snapshot policy."""
    norm = validate_snapshot_policy(policy)
    return hashlib.sha256(json.dumps(norm, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


class _CompiledIgnorePolicy:
    """Precompiled directory-segment and glob matcher for Git `!!` paths."""

    def __init__(self, policy: dict[str, Any]) -> None:
        norm = validate_snapshot_policy(policy)
        self.policy = norm
        self.case_sensitive = norm["case_sensitive"]
        self.dir_set = frozenset(d if self.case_sensitive else d.lower() for d in norm["ignore_dirs"])
        self.file_globs: list[tuple[bool, re.Pattern[str]]] = []
        self.dir_subtree_globs: list[re.Pattern[str]] = []
        for pat in norm["ignore_globs"]:
            p = pat.replace("\\", "/").strip().removeprefix("./")
            if not p:
                continue
            if p.endswith("/"):
                dir_pat = p.rstrip("/")
                if dir_pat:
                    self.dir_subtree_globs.append(_glob_to_regex(dir_pat, case_sensitive=self.case_sensitive))
                self.file_globs.append((False, _glob_to_regex(p + "**", case_sensitive=self.case_sensitive)))
            elif p.endswith("/**"):
                dir_pat = p[:-3]
                if dir_pat:
                    self.dir_subtree_globs.append(_glob_to_regex(dir_pat, case_sensitive=self.case_sensitive))
                self.file_globs.append((False, _glob_to_regex(p, case_sensitive=self.case_sensitive)))
            else:
                is_base = "/" not in p
                self.file_globs.append((is_base, _glob_to_regex(p, case_sensitive=self.case_sensitive)))

    def first_exempt_dir_prefix(self, rel: str, *, is_dir: bool) -> str | None:
        norm = rel.replace("\\", "/").removeprefix("./").rstrip("/")
        if not norm:
            return None
        parts = [p for p in norm.split("/") if p]
        check_parts = parts if is_dir else parts[:-1]
        for idx, seg in enumerate(check_parts):
            key = seg if self.case_sensitive else seg.lower()
            if key in self.dir_set:
                return "/".join(parts[: idx + 1]) + "/"
        return None

    def is_exempt_dir(self, rel_dir: str) -> bool:
        if self.first_exempt_dir_prefix(rel_dir, is_dir=True) is not None:
            return True
        clean = rel_dir.replace("\\", "/").removeprefix("./").rstrip("/")
        return any(rx.match(clean) for rx in self.dir_subtree_globs)

    def is_exempt_file(self, rel_file: str) -> bool:
        if self.first_exempt_dir_prefix(rel_file, is_dir=False) is not None:
            return True
        if is_protected_audit_path(rel_file):
            return False
        norm = rel_file.replace("\\", "/").removeprefix("./")
        base = os.path.basename(norm)
        for is_base, rx in self.file_globs:
            if rx.match(base if is_base else norm):
                return True
        return False


def _git_status_porcelain(real_folder: str, ignored_mode: str) -> tuple[subprocess.CompletedProcess[str], str]:
    proc = _git(real_folder, "status", "--porcelain", "-uall", f"--ignored={ignored_mode}", "-z", "--", ".")
    if ignored_mode == "matching" and proc.returncode != 0:
        err_l = (proc.stderr or "").lower()
        if "ignored" in err_l and any(k in err_l for k in ("unsupported", "invalid", "unknown", "usage:")):
            fallback = _git(real_folder, "status", "--porcelain", "-uall", "--ignored=traditional", "-z", "--", ".")
            return fallback, "traditional"
    return proc, ignored_mode


def _finalize_ignored_index(raw_files: set[str], raw_dirs: set[str]) -> dict[str, list[str]]:
    """Compact raw ignored files & collapsed dir prefixes into a bounded, deduplicated H1 protection index."""
    # Remove redundant nested dirs already covered by a parent dir prefix
    norm_dirs = sorted({d.replace("\\", "/").removeprefix("./").rstrip("/") + "/" for d in raw_dirs if d.strip("/")})
    pruned_dirs: list[str] = []
    for d in norm_dirs:
        if any(d.startswith(p) for p in pruned_dirs):
            continue
        pruned_dirs.append(d)

    pruned_files = sorted(
        f for f in {p.replace("\\", "/").removeprefix("./") for p in raw_files if p}
        if not any(f.startswith(d) for d in pruned_dirs)
    )
    # If an unconfigured repo still has thousands of scattered ignored files outside exempt dirs,
    # roll up the noisiest parent directories into `dirs` to keep state.json compact without losing H1 protection.
    if len(pruned_files) > _IGNORED_INDEX_FILE_CAP:
        dir_counts = Counter(f.rsplit("/", 1)[0] + "/" for f in pruned_files if "/" in f)
        for parent_dir, _ in dir_counts.most_common():
            if len(pruned_files) <= _IGNORED_INDEX_FILE_CAP:
                break
            if not any(parent_dir.startswith(d) for d in pruned_dirs):
                pruned_dirs.append(parent_dir)
                pruned_files = [f for f in pruned_files if not f.startswith(parent_dir)]
        pruned_dirs = sorted(set(pruned_dirs))
    return {"files": pruned_files, "dirs": pruned_dirs}


def _path_matches_ignored_index(rel: str, ignored_files: set[str], ignored_dirs: tuple[str, ...]) -> bool:
    norm = rel.replace("\\", "/").removeprefix("./")
    if norm in ignored_files:
        return True
    return any(norm.startswith(d) for d in ignored_dirs)


def _merge_ignored_indexes(*indexes: dict[str, Any] | None) -> dict[str, list[str]]:
    files: set[str] = set()
    dirs: set[str] = set()
    for idx in indexes:
        if not isinstance(idx, dict):
            continue
        for f in idx.get("files") or []:
            if isinstance(f, str) and f:
                files.add(f)
        for d in idx.get("dirs") or []:
            if isinstance(d, str) and d:
                dirs.add(d)
    return _finalize_ignored_index(files, dirs)


def snapshot(
    folder: str,
    *,
    include_ignored: bool = True,
    policy: dict[str, Any] | None = None,
    out_ignored_index: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """Capture HEAD, branch, and changed/untracked (plus optional audited ignored) file stats relative to `folder`."""
    real_folder = os.path.realpath(folder)
    large_ignored_warnings: list[tuple[str, int]] = []

    def stat_entry(rel: str, *, warn_large_ignored: bool = False) -> dict[str, Any] | None:
        full = os.path.join(real_folder, rel)
        try:
            st = os.lstat(full)
            if stat.S_ISLNK(st.st_mode):
                sha = hashlib.sha256(os.fsencode(os.readlink(full))).hexdigest()
            elif stat.S_ISREG(st.st_mode):
                if warn_large_ignored and st.st_size > LARGE_IGNORED_WARN_BYTES:
                    large_ignored_warnings.append((rel, st.st_size))
                sha = file_sha256(full)
                if not sha:
                    raise TeamError(f"无法读取快照文件摘要：{rel}", 2)
            else:
                sha = None
            return {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha": sha}
        except FileNotFoundError:
            return None
        except OSError as err:
            raise TeamError(f"无法读取快照文件属性：{rel}", 2) from err

    ignored_mode = "matching" if include_ignored else "no"
    listed, _ = _git_status_porcelain(real_folder, ignored_mode)
    if listed.returncode and is_git_repo(real_folder):
        raise TeamError("无法获取 Git 工作区状态，拒绝使用不完整快照", 2)
    if listed.returncode == 0:
        eff_policy: dict[str, Any] | None = None
        compiled: _CompiledIgnorePolicy | None = None
        if include_ignored:
            eff_policy = validate_snapshot_policy(policy) if policy is not None else resolve_snapshot_policy(real_folder, mode="run")
            compiled = _CompiledIgnorePolicy(eff_policy)

        _, sub_prefix = git_toplevel_and_prefix(real_folder)
        head = _git(real_folder, "rev-parse", "HEAD").stdout.strip()
        branch = _git(real_folder, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        entries: dict[str, dict[str, Any]] = {}
        raw_ignored: list[str] = []
        tokens = listed.stdout.split("\0")
        idx = 0
        while idx < len(tokens):
            entry = tokens[idx]
            idx += 1
            if len(entry) <= 3:
                continue
            status, raw_rel = entry[:2], entry[3:].replace("\\", "/")
            rel = _strip_sub_prefix(raw_rel, sub_prefix)
            if rel is not None and not _is_internal_rel(rel):
                if status == "!!":
                    if include_ignored:
                        raw_ignored.append(rel)
                else:
                    entries[rel] = {"status": status, "stat": stat_entry(rel)}
            if ("R" in status or "C" in status) and idx < len(tokens):
                raw_old = tokens[idx].replace("\\", "/")
                idx += 1
                old_rel = _strip_sub_prefix(raw_old, sub_prefix)
                if old_rel is not None and not _is_internal_rel(old_rel):
                    entries[old_rel] = {"status": status + "<-", "stat": stat_entry(old_rel)}

        idx_files: set[str] = set()
        idx_dirs: set[str] = set()
        if include_ignored and compiled is not None:
            def _ign_walk_error(err: OSError) -> None:
                raise TeamError(f"无法扫描忽略目录：{err.filename}", 2) from err

            for rel in raw_ignored:
                is_dir_entry = rel.endswith("/")
                if out_ignored_index is not None:
                    if is_dir_entry:
                        idx_dirs.add(rel)
                    else:
                        ex_pref = compiled.first_exempt_dir_prefix(rel, is_dir=False)
                        if ex_pref:
                            idx_dirs.add(ex_pref)
                        else:
                            idx_files.add(rel)

                if is_dir_entry:
                    if compiled.is_exempt_dir(rel):
                        continue
                    clean_rel = rel.rstrip("/")
                    dir_full = os.path.join(real_folder, clean_rel)
                    if not os.path.lexists(dir_full):
                        continue
                    if os.path.islink(dir_full) or is_junction(dir_full):
                        if clean_rel not in entries and not compiled.is_exempt_file(clean_rel):
                            entries[clean_rel] = {"status": "!!", "stat": stat_entry(clean_rel)}
                        continue
                    if not is_within_dir(dir_full, real_folder):
                        raise TeamError(f"忽略目录越出工作区边界：{rel}", 2)
                    if not os.path.isdir(dir_full):
                        continue
                    for root, dirs, names in os.walk(dir_full, followlinks=False, onerror=_ign_walk_error):
                        kept_dirs: list[str] = []
                        for d in dirs:
                            d_full = os.path.join(root, d)
                            d_rel = os.path.relpath(d_full, real_folder).replace("\\", "/")
                            if os.path.islink(d_full) or is_junction(d_full):
                                if d_rel not in entries and not _is_internal_rel(d_rel) and not compiled.is_exempt_dir(d_rel + "/"):
                                    entries[d_rel] = {"status": "!!", "stat": stat_entry(d_rel)}
                                continue
                            if _is_internal_rel(d_rel) or compiled.is_exempt_dir(d_rel + "/"):
                                continue
                            kept_dirs.append(d)
                        dirs[:] = kept_dirs
                        for name in names:
                            f_full = os.path.join(root, name)
                            f_rel = os.path.relpath(f_full, real_folder).replace("\\", "/")
                            if f_rel in entries or _is_internal_rel(f_rel) or compiled.is_exempt_file(f_rel):
                                continue
                            entries[f_rel] = {"status": "!!", "stat": stat_entry(f_rel, warn_large_ignored=True)}
                else:
                    if compiled.is_exempt_file(rel):
                        continue
                    if rel not in entries:
                        entries[rel] = {"status": "!!", "stat": stat_entry(rel, warn_large_ignored=True)}

            if out_ignored_index is not None:
                compacted = _finalize_ignored_index(idx_files, idx_dirs)
                out_ignored_index.clear()
                out_ignored_index.update(compacted)

            if large_ignored_warnings:
                top_large = sorted(large_ignored_warnings, key=lambda x: x[1], reverse=True)[:3]
                desc = ", ".join(f"{p} ({sz / 1_048_576:.1f} MB)" for p, sz in top_large)
                say(
                    f"快照提示：检测到 {len(large_ignored_warnings)} 个未豁免的大忽略文件（如 {desc}），"
                    "仍已执行完整 SHA-256 审计；如属构建/数据产物，建议在全局 config.json 的 settings.snapshot_ignore_dirs / snapshot_ignore_globs 中追加豁免。"
                )

        snap_out: dict[str, Any] = {
            "snapshot_version": SNAPSHOT_SCHEMA_VERSION,
            "kind": "audit" if include_ignored else "code",
            "is_git": True,
            "head": head,
            "branch": branch,
            "captured_at": utc_now_iso(),
            "entries": entries,
        }
        if eff_policy is not None:
            snap_out["policy_digest"] = policy_digest(eff_policy)
        return snap_out

    files: dict[str, dict[str, Any]] = {}

    def walk_error(err: OSError) -> None:
        raise TeamError(f"无法扫描目录：{err.filename}", 2) from err

    for root, dirs, names in os.walk(real_folder, onerror=walk_error):
        dirs[:] = [d for d in dirs if d not in NON_GIT_WALK_EXCLUDED_DIRS]
        for name in names:
            if name in (".DS_Store", "Thumbs.db", WORKTREE_META_FILE):
                continue
            rel = os.path.relpath(os.path.join(root, name), real_folder).replace("\\", "/")
            files[rel] = {"status": "??", "stat": stat_entry(rel)}
    if out_ignored_index is not None:
        out_ignored_index.clear()
        out_ignored_index.update({"files": [], "dirs": []})
    return {
        "snapshot_version": SNAPSHOT_SCHEMA_VERSION,
        "kind": "audit" if include_ignored else "code",
        "is_git": False,
        "head": "",
        "branch": "",
        "captured_at": utc_now_iso(),
        "entries": files,
    }


def code_snapshot(folder: str) -> dict[str, Any]:
    """Capture a fast code-only snapshot (Git `--ignored=no`, zero `!!` scanning or hashing)."""
    return snapshot(folder, include_ignored=False)


def to_code_snapshot(snap: dict[str, Any]) -> dict[str, Any]:
    """Project any snapshot (legacy or v2 audit/code) onto code-only entries without mutating the input."""
    entries = {
        k: v for k, v in (snap.get("entries") or {}).items()
        if isinstance(v, dict) and v.get("status") != "!!"
    }
    return {
        "snapshot_version": SNAPSHOT_SCHEMA_VERSION,
        "kind": "code",
        "is_git": bool(snap.get("is_git", False)),
        "head": str(snap.get("head") or ""),
        "branch": str(snap.get("branch") or ""),
        "captured_at": str(snap.get("captured_at") or ""),
        "entries": entries,
    }


def snapshot_digest(snap: dict[str, Any]) -> str:
    """Compute a deterministic hash representing the exact snapshot entries (full entries as given)."""
    parts = [snap.get("head", ""), snap.get("branch", "")]
    for rel in sorted(snap.get("entries", {})):
        ent = snap["entries"][rel]
        sha = (ent.get("stat") or {}).get("sha") or "DELETED"
        parts.append(f"{rel}:{ent.get('status', '')}:{sha}")
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def code_snapshot_digest(snap: dict[str, Any]) -> str:
    """Compute a deterministic digest of effective code state only (excluding `!!` ignored entries)."""
    return snapshot_digest(to_code_snapshot(snap))


def diff_snapshots(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Compare two snapshots to identify files touched between before and after."""
    b_entries = before.get("entries", {})
    a_entries = after.get("entries", {})
    changed: list[str] = []
    for rel in sorted(set(b_entries) | set(a_entries)):
        b_val = b_entries.get(rel)
        a_val = a_entries.get(rel)
        if b_val == a_val:
            continue
        b_sha = (b_val.get("stat") or {}).get("sha") if b_val else None
        a_sha = (a_val.get("stat") or {}).get("sha") if a_val else None
        if b_val and a_val and b_sha is not None and b_sha == a_sha and b_val.get("status") == a_val.get("status"):
            continue
        changed.append(rel)
    return {
        "head_changed": before.get("head", "") != after.get("head", ""),
        "head_before": before.get("head", ""),
        "head_after": after.get("head", ""),
        "branch_changed": before.get("branch", "") != after.get("branch", ""),
        "changed_files": changed,
    }


def diff_code_snapshots(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Compare two snapshots strictly on effective code entries (projecting both sides to code-only)."""
    return diff_snapshots(to_code_snapshot(before), to_code_snapshot(after))


def externalize_ignored_entries(snap: dict[str, Any], manifest_path: str) -> tuple[dict[str, Any], list[str]]:
    """Externalize oversized `!!` audit entries into a SHA-256-verified gzip manifest to keep prep.json small."""
    entries = snap.get("entries") or {}
    ign_entries = {k: v for k, v in entries.items() if isinstance(v, dict) and v.get("status") == "!!"}
    if not ign_entries:
        return snap, []
    needs_ext = len(ign_entries) > AUDIT_EXTERNALIZE_MAX_ENTRIES
    payload_bytes: bytes | None = None
    if not needs_ext:
        payload_bytes = json.dumps({"version": 1, "entries": ign_entries}, ensure_ascii=False, sort_keys=True).encode("utf-8")
        needs_ext = len(payload_bytes) > AUDIT_EXTERNALIZE_MAX_BYTES
    if not needs_ext:
        return snap, []

    if payload_bytes is None:
        payload_bytes = json.dumps({"version": 1, "entries": ign_entries}, ensure_ascii=False, sort_keys=True).encode("utf-8")
    gz_bytes = gzip.compress(payload_bytes, compresslevel=6, mtime=0)
    write_bytes_atomic(manifest_path, gz_bytes)
    gz_sha = hashlib.sha256(gz_bytes).hexdigest()

    code_entries = {k: v for k, v in entries.items() if not (isinstance(v, dict) and v.get("status") == "!!")}
    slim_snap = {
        **snap,
        "entries": code_entries,
        "ignored_manifest": {
            "version": 1,
            "format": "json.gz",
            "count": len(ign_entries),
            "sha256": gz_sha,
            "size": len(gz_bytes),
        },
    }
    top_dirs = Counter(k.split("/", 1)[0] for k in ign_entries if "/" in k).most_common(5)
    hint = ", ".join(f"{d}/({c})" for d, c in top_dirs) or "(根目录文件)"
    warn = (
        f"未豁免的忽略文件达 {len(ign_entries)} 条，已自动外置至受校验审计清单（Top 目录：{hint}）；"
        "如属构建/缓存产物，建议追加至全局 config.json 的 settings.snapshot_ignore_dirs。"
    )
    return slim_snap, [warn]


def materialize_audit_snapshot(snap: dict[str, Any], manifest_path: str) -> dict[str, Any]:
    """Verify and reload externalized `!!` entries from manifest_path; fail closed on any tampering or corruption."""
    manifest = snap.get("ignored_manifest")
    if not manifest:
        return snap
    if (
        not isinstance(manifest, dict)
        or manifest.get("version") != 1
        or manifest.get("format") != "json.gz"
        or not isinstance(manifest.get("sha256"), str)
        or len(manifest["sha256"]) != 64
        or not isinstance(manifest.get("size"), int)
        or manifest["size"] < 0
        or not isinstance(manifest.get("count"), int)
        or manifest["count"] < 0
    ):
        raise TeamError("外置审计快照清单元数据非法，拒绝降级审计", 2)
    if not os.path.exists(manifest_path) or os.path.islink(manifest_path) or not os.path.isfile(manifest_path):
        raise TeamError(f"外置审计快照清单缺失或非普通文件：{manifest_path}", 2)
    try:
        actual_size = os.path.getsize(manifest_path)
    except OSError as err:
        raise TeamError(f"无法读取外置审计快照清单属性：{manifest_path}", 2) from err
    if actual_size != manifest["size"]:
        raise TeamError(f"外置审计快照清单体积不匹配（期望 {manifest['size']}，实际 {actual_size}）", 2)
    actual_sha = file_sha256(manifest_path)
    if actual_sha != manifest["sha256"]:
        raise TeamError("外置审计快照清单 SHA-256 校验失败，可能已被篡改或损坏", 2)
    try:
        chunks: list[bytes] = []
        total = 0
        with gzip.open(manifest_path, "rb") as gf:
            while True:
                buf = gf.read(65536)
                if not buf:
                    break
                total += len(buf)
                if total > AUDIT_EXTERNALIZE_MAX_UNCOMPRESSED_BYTES:
                    raise TeamError("外置审计快照清单解压体积超出安全上限", 2)
                chunks.append(buf)
        parsed = json.loads(b"".join(chunks).decode("utf-8"))
    except TeamError:
        raise
    except Exception as err:
        raise TeamError(f"外置审计快照清单解析失败：{err}", 2) from err
    ign_entries = parsed.get("entries") if isinstance(parsed, dict) else None
    if not isinstance(ign_entries, dict) or len(ign_entries) != manifest["count"]:
        raise TeamError("外置审计快照清单条目数量与声明不一致", 2)
    for k, v in ign_entries.items():
        if not isinstance(k, str) or not isinstance(v, dict) or v.get("status") != "!!":
            raise TeamError(f"外置审计快照清单包含非法条目：{k!r}", 2)
    merged = dict(ign_entries)
    merged.update(snap.get("entries") or {})
    out = dict(snap)
    out["entries"] = merged
    out.pop("ignored_manifest", None)
    return out


def save_dirty_file_snapshots(folder: str, snap: dict[str, Any], dest_dir: str) -> tuple[list[str], list[str]]:
    """Copy current non-sensitive dirty/untracked files to dest_dir for exact incremental diffing later."""
    real_folder = os.path.realpath(folder)
    os.makedirs(dest_dir, exist_ok=True)
    saved: list[str] = []
    warnings: list[str] = []
    for rel in sorted(snap.get("entries", {})):
        if snap["entries"][rel]["status"] == "!!" or is_sensitive_path(rel) or _is_internal_rel(rel):
            continue
        src = os.path.join(real_folder, rel)
        dst = os.path.join(dest_dir, rel)
        if os.path.islink(src) or not is_within_dir(src, real_folder) or not is_within_dir(dst, dest_dir):
            warnings.append(f"跳过越界基线路径：{rel}")
            continue
        if os.path.isfile(src):
            try:
                sz = os.path.getsize(src)
                if sz <= MAX_BASELINE_COPY_BYTES:
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    shutil.copy2(src, dst)
                    saved.append(rel)
                else:
                    warnings.append(f"预存脏文件超过 {MAX_BASELINE_COPY_BYTES} 字节未保存基线副本：{rel}")
            except OSError as err:
                warnings.append(f"保存基线副本失败（{rel}）：{err}")
    return saved, warnings


def capture_baseline(folder: str, baseline_files_dir: str | None = None) -> dict[str, Any]:
    """Capture task baseline as a code-only snapshot plus zero-I/O H1 ignored path index."""
    real_folder = os.path.realpath(folder)
    pre_ign_files: list[str] = []
    pre_ign_dirs: list[str] = []

    if is_git_repo(real_folder):
        # Single fast Git pass (`--ignored=matching`) computes full SHA-256 ONLY for tracked/untracked code files,
        # while recording zero-I/O ignored file & collapsed dir prefixes for H1 diff anti-leak!
        listed, _ = _git_status_porcelain(real_folder, "matching")
        if listed.returncode != 0:
            raise TeamError("无法获取 Git 工作区状态，拒绝使用不完整快照", 2)
        compiled = _CompiledIgnorePolicy(resolve_snapshot_policy(real_folder, mode="run"))
        _, sub_prefix = git_toplevel_and_prefix(real_folder)
        head = _git(real_folder, "rev-parse", "HEAD").stdout.strip()
        branch = _git(real_folder, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        entries: dict[str, dict[str, Any]] = {}
        raw_ign_files: set[str] = set()
        raw_ign_dirs: set[str] = set()

        def _stat_code(rel: str) -> dict[str, Any] | None:
            full = os.path.join(real_folder, rel)
            try:
                st = os.lstat(full)
                if stat.S_ISLNK(st.st_mode):
                    sha = hashlib.sha256(os.fsencode(os.readlink(full))).hexdigest()
                elif stat.S_ISREG(st.st_mode):
                    sha = file_sha256(full)
                    if not sha:
                        raise TeamError(f"无法读取快照文件摘要：{rel}", 2)
                else:
                    sha = None
                return {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha": sha}
            except FileNotFoundError:
                return None
            except OSError as err:
                raise TeamError(f"无法读取快照文件属性：{rel}", 2) from err

        tokens = listed.stdout.split("\0")
        idx = 0
        while idx < len(tokens):
            entry = tokens[idx]
            idx += 1
            if len(entry) <= 3:
                continue
            status, raw_rel = entry[:2], entry[3:].replace("\\", "/")
            rel = _strip_sub_prefix(raw_rel, sub_prefix)
            if rel is not None and not _is_internal_rel(rel):
                if status == "!!":
                    if rel.endswith("/"):
                        raw_ign_dirs.add(rel)
                    else:
                        ex_pref = compiled.first_exempt_dir_prefix(rel, is_dir=False)
                        if ex_pref:
                            raw_ign_dirs.add(ex_pref)
                        else:
                            raw_ign_files.add(rel)
                else:
                    entries[rel] = {"status": status, "stat": _stat_code(rel)}
            if ("R" in status or "C" in status) and idx < len(tokens):
                raw_old = tokens[idx].replace("\\", "/")
                idx += 1
                old_rel = _strip_sub_prefix(raw_old, sub_prefix)
                if old_rel is not None and not _is_internal_rel(old_rel):
                    entries[old_rel] = {"status": status + "<-", "stat": _stat_code(old_rel)}

        compacted = _finalize_ignored_index(raw_ign_files, raw_ign_dirs)
        pre_ign_files = compacted["files"]
        pre_ign_dirs = compacted["dirs"]
        snap = {
            "snapshot_version": SNAPSHOT_SCHEMA_VERSION,
            "kind": "code",
            "is_git": True,
            "head": head,
            "branch": branch,
            "captured_at": utc_now_iso(),
            "entries": entries,
        }
    else:
        snap = code_snapshot(real_folder)

    dirty_tracked = sorted(
        rel for rel, info in snap["entries"].items() if info.get("status", "").strip() not in ("??", "!!")
    )
    untracked = sorted(
        rel for rel, info in snap["entries"].items() if info.get("status", "").strip() == "??"
    )
    saved_copies: list[str] = []
    copy_warnings: list[str] = []
    if baseline_files_dir:
        saved_copies, copy_warnings = save_dirty_file_snapshots(real_folder, snap, baseline_files_dir)
    return {
        "folder": real_folder,
        "is_git": snap["is_git"],
        "branch": snap["branch"],
        "head": snap["head"],
        "snapshot_digest": code_snapshot_digest(snap),
        "captured_at": snap["captured_at"],
        "preexisting_dirty": dirty_tracked,
        "preexisting_ignored": pre_ign_files,
        "preexisting_ignored_dirs": pre_ign_dirs,
        "preexisting_untracked": untracked,
        "baseline_files_dir": baseline_files_dir or "",
        "saved_baseline_copies": saved_copies,
        "baseline_copy_warnings": copy_warnings,
        "snapshot": snap,
    }


def _glob_to_regex(pat: str, *, case_sensitive: bool = True) -> re.Pattern[str]:
    """Compile a POSIX path glob (supporting multiple `**` segments) to an anchored regex."""
    pat = re.sub(r"(?<![^/])\*\*(?:/\*\*)+(?=/|$)", "**", pat)
    i = 0
    n = len(pat)
    out: list[str] = ["^"]
    while i < n:
        if pat.startswith("/**/", i):
            out.append("(?:/|/.+/)")
            i += 4
        elif i == 0 and pat.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pat.startswith("/**", i) and i + 3 == n:
            out.append("(?:/.*)?")
            i += 3
        elif pat.startswith("**", i):
            out.append(".*" if pat == "**" else "[^/]*")
            i += 2
        elif pat[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pat[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pat[i]))
            i += 1
    out.append(r"\Z")
    flags = re.DOTALL if case_sensitive else (re.DOTALL | re.IGNORECASE)
    return re.compile("".join(out), flags)


def _match_any_glob(rel_path: str, patterns: list[str]) -> bool:
    norm = rel_path.replace("\\", "/").removeprefix("./")
    for pat in patterns:
        p = pat.replace("\\", "/").strip().removeprefix("./")
        if not p:
            continue
        if p.endswith("/"):
            p += "**"
        if _glob_to_regex(p).match(norm):
            return True
    return False


def check_file_ownership(
    changed_files: list[str],
    owned_globs: list[str] | None = None,
    shared_globs: list[str] | None = None,
    excluded_globs: list[str] | None = None,
) -> dict[str, list[str]]:
    """Classify changed files against role ownership boundaries."""
    owned = owned_globs or []
    shared = shared_globs or []
    excluded = excluded_globs or []

    allowed_hits: list[str] = []
    shared_hits: list[str] = []
    excluded_violations: list[str] = []
    outside_owned: list[str] = []

    for f in changed_files:
        norm = f.replace("\\", "/")
        if excluded and _match_any_glob(norm, excluded):
            excluded_violations.append(norm)
        elif shared and _match_any_glob(norm, shared):
            shared_hits.append(norm)
        elif owned:
            if _match_any_glob(norm, owned):
                allowed_hits.append(norm)
            else:
                outside_owned.append(norm)
        else:
            allowed_hits.append(norm)

    return {
        "allowed": allowed_hits,
        "shared_touched": shared_hits,
        "excluded_violations": excluded_violations,
        "outside_owned": outside_owned,
    }


def _unified_file_diff(old_path: str | None, new_path: str | None, rel: str) -> str:
    old_lines: list[str] = []
    new_lines: list[str] = []
    if old_path:
        try:
            old_lines = read_text_utf8(old_path).splitlines(keepends=True)
        except (OSError, UnicodeDecodeError):
            return ""
    if new_path:
        try:
            new_lines = read_text_utf8(new_path).splitlines(keepends=True)
        except (OSError, UnicodeDecodeError):
            return ""
    diff_lines = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"a/{rel}",
            tofile=f"b/{rel}",
            n=0,
        )
    )
    if not diff_lines:
        return ""
    return redact_secrets("".join(diff_lines).rstrip())


def collect_incremental_diff_since(
    folder: str,
    prev_snapshot: dict[str, Any],
    prev_files_dir: str | None = None,
    *,
    prev_ignored_index: dict[str, Any] | None = None,
    baseline: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute exact diff of changes made AFTER prev_snapshot (for targeted verify rounds)."""
    real_folder = os.path.realpath(folder)
    cur_snap = code_snapshot(real_folder)
    delta = diff_code_snapshots(prev_snapshot, cur_snap)
    chunks: list[str] = []
    skipped_sensitive: list[str] = []
    baseline_omitted: list[str] = []
    prev_entries = prev_snapshot.get("entries") or {}

    # Build combined H1 historical ignored protection index (prev_snapshot `!!` + prev_ignored_index + task baseline)
    hist_ign_files: set[str] = {
        k for k, v in prev_entries.items() if isinstance(v, dict) and v.get("status") == "!!"
    }
    hist_ign_dirs: set[str] = set()
    for src_idx in (
        prev_ignored_index,
        {
            "files": (baseline.get("preexisting_ignored") or []),
            "dirs": (baseline.get("preexisting_ignored_dirs") or []),
        }
        if isinstance(baseline, dict)
        else None,
    ):
        if isinstance(src_idx, dict):
            hist_ign_files.update(f for f in (src_idx.get("files") or []) if isinstance(f, str) and f)
            hist_ign_dirs.update(d for d in (src_idx.get("dirs") or []) if isinstance(d, str) and d)
    hist_ign_dirs_t = tuple(sorted(hist_ign_dirs))

    for rel in delta["changed_files"]:
        if (
            is_sensitive_path(rel)
            or (prev_entries.get(rel) or {}).get("status") == "!!"
            or (cur_snap["entries"].get(rel) or {}).get("status") == "!!"
        ):
            skipped_sensitive.append(rel)
            continue
        if _path_matches_ignored_index(rel, hist_ign_files, hist_ign_dirs_t):
            baseline_omitted.append(rel)
            chunks.append(
                f"# [提示] 文件 {rel} 在基线或上轮评审快照中属于 Git 忽略路径；"
                "为防止历史私有内容在取消忽略后泄漏至上下文，已跳过展开，请人工核对。"
            )
            continue
        cur_full = os.path.join(real_folder, rel)
        prev_copy = os.path.join(prev_files_dir, rel) if prev_files_dir else None
        expected = ((prev_entries.get(rel) or {}).get("stat") or {}).get("sha")
        if os.path.islink(cur_full) or not is_within_dir(cur_full, real_folder):
            skipped_sensitive.append(rel)
            continue
        if (expected and prev_copy and is_within_dir(prev_copy, prev_files_dir)
                and file_sha256(prev_copy) == expected):
            ud = _unified_file_diff(prev_copy, cur_full if os.path.isfile(cur_full) else None, rel)
            if ud:
                chunks.append(ud)
        elif rel in prev_entries:
            # File was ALREADY dirty/untracked at prev_snapshot, but snapshot copy is missing/oversized.
            # NEVER fall back to `git diff HEAD` or full-file dump (would leak pre-existing user edits)!
            baseline_omitted.append(rel)
            chunks.append(
                f"# [提示] 上轮评审快照中已存在脏文件 {rel}，但其快照副本缺失或超限；"
                "为防止泄漏预存用户内容，此处未回退完整 HEAD Diff，请人工核对增量改动。"
            )
        elif (cur_snap["entries"].get(rel) or {}).get("status") == "??":
            if os.path.isfile(cur_full):
                chunks.append(_unified_file_diff(None, cur_full, rel))
        elif cur_snap["is_git"]:
            if os.path.isfile(cur_full):
                proc = _git(real_folder, "diff", "HEAD", "--", rel)
                if proc.returncode != 0:
                    raise TeamError(
                        f"获取文件 {rel} 相对 HEAD 的 Git 增量失败（退出码 {proc.returncode}）：{proc.stderr.strip()}",
                        1,
                    )
                if proc.stdout.strip():
                    chunks.append(redact_secrets(proc.stdout.rstrip()))

            else:
                chunks.append(f"--- a/{rel}\n+++ /dev/null\n@@ file deleted @@")

    # Handle clean HEAD-only changes (M8 / M-R7): emit git diff <prev_head>..<cur_head> scoped to folder (fail-closed on Git error!)
    combined_changed_files = list(delta["changed_files"])
    if delta["head_changed"] and cur_snap.get("is_git"):
        prev_head = str(delta.get("head_before") or "").strip()
        cur_head = str(delta.get("head_after") or "").strip()
        if prev_head and cur_head and prev_head != cur_head:
            _, sub_prefix = git_toplevel_and_prefix(real_folder)
            names_p = _git(real_folder, "diff", f"{prev_head}..{cur_head}", "--name-only", "-z", "--", ".")
            if names_p.returncode != 0:
                raise TeamError(
                    f"获取 Git HEAD 增量变更列表失败（{prev_head[:8]}..{cur_head[:8]}，退出码 {names_p.returncode}）："
                    f"{names_p.stderr.strip() or 'git diff --name-only 失败'}",
                    1,
                )
            head_selected: list[str] = []
            for raw in [p for p in names_p.stdout.split("\0") if p]:
                rel = _strip_sub_prefix(raw, sub_prefix)
                if rel is None or _is_internal_rel(rel):
                    continue
                if is_sensitive_path(rel):
                    skipped_sensitive.append(rel)
                    continue
                if _path_matches_ignored_index(rel, hist_ign_files, hist_ign_dirs_t):
                    baseline_omitted.append(rel)
                    chunks.append(
                        f"# [提示] 提交变更文件 {rel} 在基线或上轮评审快照中属于 Git 忽略路径，已跳过展开以防泄漏历史私有内容，请人工核对。"
                    )
                    continue
                head_selected.append(rel)
            if head_selected:
                combined_changed_files = sorted(set(combined_changed_files) | set(head_selected))
                diff_p = _git(real_folder, "diff", f"{prev_head}..{cur_head}", "--", *head_selected)
                if diff_p.returncode != 0:
                    raise TeamError(
                        f"获取 Git HEAD 增量 Diff 失败（{prev_head[:8]}..{cur_head[:8]}，退出码 {diff_p.returncode}）："
                        f"{diff_p.stderr.strip() or 'git diff 失败'}",
                        1,
                    )
                if diff_p.stdout.strip():
                    chunks.insert(0, redact_secrets(diff_p.stdout.rstrip()))
            elif not chunks:
                chunks.append(f"# [提示] Git HEAD 已变更（{prev_head[:8]} -> {cur_head[:8]}），当前目录内无文本差异。")

    return {
        "diff": "\n".join(chunks),
        "label": "incremental fix diff (since last review)",
        "changed_files": combined_changed_files,
        "skipped_sensitive": sorted(set(skipped_sensitive)),
        "excluded_preexisting": [],
        "baseline_omitted": sorted(set(baseline_omitted)),
    }


def _collect_untracked_diffs(
    folder: str,
    skip_paths: set[str],
    include_files: set[str] | None = None,
    baseline_files_dir: str = "",
    preexisting_untracked: set[str] | None = None,
    preexisting_ignored_dirs: tuple[str, ...] = (),
) -> tuple[str, list[str], list[str], list[str]]:
    real_folder = os.path.realpath(folder)
    listed = _git(real_folder, "ls-files", "--others", "--exclude-standard", "-z", "--", ".")
    if listed.returncode != 0:
        raise TeamError(
            f"获取未跟踪文件列表失败（git ls-files 退出码 {listed.returncode}）：{listed.stderr.strip()}",
            1,
        )
    if not listed.stdout:
        return "", [], [], []
    chunks: list[str] = []
    skipped_sensitive: list[str] = []
    truncated_files: list[str] = []
    baseline_omitted: list[str] = []
    pre_untracked = preexisting_untracked or set()
    total_bytes = 0
    for raw_rel in [p for p in listed.stdout.split("\0") if p]:
        rel = raw_rel.replace("\\", "/")
        if _is_internal_rel(rel) or rel in skip_paths:
            continue
        if include_files is not None and rel not in include_files:
            continue
        if is_sensitive_path(rel):
            skipped_sensitive.append(rel)
            continue
        full = os.path.join(real_folder, rel)
        if os.path.islink(full) or not is_within_dir(full, real_folder):
            skipped_sensitive.append(rel)
            continue
        try:
            size = os.path.getsize(full)
        except OSError:
            continue
        if len(chunks) >= 60 or total_bytes + size > 240_000:
            truncated_files.append(rel)
            continue
        base_copy = os.path.join(baseline_files_dir, rel) if baseline_files_dir else ""
        if base_copy and os.path.isfile(base_copy):
            ud = _unified_file_diff(base_copy, full, rel)
            if ud:
                chunks.append(ud)
                total_bytes += len(ud.encode("utf-8", errors="replace"))
            continue
        if _path_matches_ignored_index(rel, pre_untracked, preexisting_ignored_dirs):
            baseline_omitted.append(rel)
            chunks.append(f"# [提示] 预存未跟踪或历史忽略文件 {rel} 基线副本缺失/超限，已跳过展开以防混入用户原有内容，请人工核对。")
            continue
        proc = _git(real_folder, "diff", "--no-index", "--", "/dev/null", rel)
        if proc.returncode not in (0, 1) or (proc.returncode == 1 and not proc.stdout.strip() and proc.stderr.strip()):
            raise TeamError(
                f"获取新建文件 {rel} 差异失败（git diff --no-index 退出码 {proc.returncode}）：{proc.stderr.strip()}",
                1,
            )
        if proc.stdout.strip():
            redacted = redact_secrets(proc.stdout.rstrip())
            chunks.append(redacted)
            total_bytes += len(redacted.encode("utf-8", errors="replace"))
    if truncated_files:
        chunks.append(f"# 另有 {len(truncated_files)} 个新建文件超长未展开：{', '.join(truncated_files[:20])}")
    return "\n".join(chunks), skipped_sensitive, truncated_files, baseline_omitted


def collect_scoped_diff(
    folder: str,
    diff_base: str | None = None,
    baseline: dict[str, Any] | None = None,
    include_files: list[str] | None = None,
    exclude_preexisting: bool = True,
) -> dict[str, Any]:
    """Collect redacted git diff strictly scoped to task changes (monorepo-safe & strips pre-existing user edits)."""
    real_folder = os.path.realpath(folder)
    if not is_git_repo(real_folder):
        return {"diff": "", "label": "non-git", "skipped_sensitive": [], "excluded_preexisting": []}

    _, sub_prefix = git_toplevel_and_prefix(real_folder)
    preexisting: set[str] = set()
    preexisting_ign_files: set[str] = set()
    preexisting_ign_dirs: tuple[str, ...] = ()
    baseline_files_dir = ""
    if exclude_preexisting and baseline:
        preexisting = set(baseline.get("preexisting_dirty") or []) | set(baseline.get("preexisting_untracked") or [])
        preexisting_ign_files = set(baseline.get("preexisting_ignored") or [])
        preexisting.update(preexisting_ign_files)
        preexisting_ign_dirs = tuple(sorted(d for d in (baseline.get("preexisting_ignored_dirs") or []) if isinstance(d, str) and d))
        baseline_files_dir = str(baseline.get("baseline_files_dir") or "")
    inc_set = {p.replace("\\", "/") for p in include_files} if include_files else None

    if diff_base and diff_base != "HEAD":
        names_p = _git(real_folder, "diff", f"{diff_base}...HEAD", "--name-only", "-z", "--", ".", check=True)
        selected: list[str] = []
        skipped_sens: list[str] = []
        omitted_base: list[str] = []
        omitted_notes: list[str] = []
        for raw in [p for p in names_p.stdout.split("\0") if p]:
            rel = _strip_sub_prefix(raw, sub_prefix)
            if rel is None or _is_internal_rel(rel):
                continue
            if inc_set is not None and rel not in inc_set:
                continue
            if is_sensitive_path(rel):
                skipped_sens.append(rel)
                continue
            if exclude_preexisting and _path_matches_ignored_index(rel, preexisting_ign_files, preexisting_ign_dirs):
                omitted_base.append(rel)
                omitted_notes.append(
                    f"# [提示] 文件 {rel} 在任务基线中属于 Git 忽略路径，已跳过展开以防混入历史私有内容，请人工核对。"
                )
                continue
            selected.append(rel)
        diff_parts: list[str] = []
        if selected:
            proc = _git(real_folder, "diff", f"{diff_base}...HEAD", "--", *selected, check=True)
            if proc.stdout.strip():
                diff_parts.append(redact_secrets(proc.stdout.rstrip()))
        diff_parts.extend(omitted_notes)
        return {
            "diff": "\n".join(diff_parts),
            "label": f"git diff {diff_base}...HEAD",
            "skipped_sensitive": sorted(set(skipped_sens)),
            "excluded_preexisting": sorted(preexisting),
            "baseline_omitted": sorted(set(omitted_base)),
        }

    head_p = _git(real_folder, "rev-parse", "--verify", "HEAD")
    if head_p.returncode == 0:
        diff_ref = "HEAD"
    else:
        # Distinguish legitimate unborn HEAD (`No commits yet`) from genuine Git/HEAD/show-ref errors (closes M-04 & Low 1!)
        sym_p = _git(real_folder, "symbolic-ref", "-q", "HEAD")
        sym_ref = sym_p.stdout.strip() if sym_p.returncode == 0 else ""
        if not sym_ref:
            raise TeamError(
                f"解析 Git HEAD 失败（退出码 {head_p.returncode}）：{head_p.stderr.strip() or 'HEAD 无效或仓库状态异常'}",
                1,
            )
        show_p = _git(real_folder, "show-ref", "--verify", "-q", sym_ref)
        if show_p.returncode != 1:
            raise TeamError(
                f"核验 Git HEAD 引用 {sym_ref} 失败（show-ref 退出码 {show_p.returncode}）："
                f"{show_p.stderr.strip() or ('引用已存在但 HEAD 损坏' if show_p.returncode == 0 else 'Git 仓库状态异常')}",
                1,
            )
        empty_p = _git(real_folder, "hash-object", "-t", "tree", "/dev/null")
        if empty_p.returncode != 0 or not empty_p.stdout.strip():
            raise TeamError(
                f"计算 Git 空树基准失败（退出码 {empty_p.returncode}）：{empty_p.stderr.strip()}",
                1,
            )
        diff_ref = empty_p.stdout.strip()

    names_proc = _git(real_folder, "diff", diff_ref, "--name-only", "-z", "--", ".")
    if names_proc.returncode != 0:
        raise TeamError(
            f"获取 Git 变更文件列表失败（git diff {diff_ref} --name-only 退出码 {names_proc.returncode}）：{names_proc.stderr.strip()}",
            1,
        )
    tracked_files: list[str] = []
    for raw in [p for p in names_proc.stdout.split("\0") if p]:
        rel = _strip_sub_prefix(raw, sub_prefix)
        if rel is not None and not _is_internal_rel(rel):
            tracked_files.append(rel)

    skipped_sensitive: list[str] = []
    selected_tracked_clean_at_base: list[str] = []
    baseline_delta_chunks: list[str] = []
    skipped_preexisting: list[str] = []
    baseline_omitted: list[str] = []

    current_snap = code_snapshot(real_folder) if baseline else None
    baseline_entries = (baseline.get("snapshot") or {}).get("entries", {}) if baseline else {}

    # Also detect pre-existing dirty files that were later reverted to HEAD during task
    handled_preexisting: set[str] = set()
    for rel in tracked_files:
        if inc_set is not None and rel not in inc_set:
            continue
        if is_sensitive_path(rel):
            skipped_sensitive.append(rel)
            continue
        if exclude_preexisting and _path_matches_ignored_index(rel, preexisting, preexisting_ign_dirs) and current_snap:
            handled_preexisting.add(rel)
            cur_sha = ((current_snap["entries"].get(rel) or {}).get("stat") or {}).get("sha")
            old_sha = ((baseline_entries.get(rel) or {}).get("stat") or {}).get("sha")
            if cur_sha is not None and cur_sha == old_sha:
                skipped_preexisting.append(rel)
                continue
            base_copy = os.path.join(baseline_files_dir, rel) if baseline_files_dir else ""
            if base_copy and os.path.isfile(base_copy):
                full_cur = os.path.join(real_folder, rel)
                ud = _unified_file_diff(base_copy, full_cur if os.path.isfile(full_cur) else None, rel)
                if ud:
                    baseline_delta_chunks.append(ud)
                continue
            # Do NOT fall back to full `git diff HEAD` when baseline copy is missing/oversized!
            baseline_omitted.append(rel)
            baseline_delta_chunks.append(
                f"# [提示] 预存脏文件或历史忽略文件 {rel} 基线副本缺失或超过 {MAX_BASELINE_COPY_BYTES} 字节限制，"
                "已跳过回退完整 HEAD Diff 以防混入用户原有修改，请人工核对。"
            )
            continue
        selected_tracked_clean_at_base.append(rel)

    # Check pre-existing dirty files that disappeared from `git diff HEAD` (e.g. reverted to HEAD during task)
    if exclude_preexisting and baseline and baseline_files_dir:
        for rel in baseline.get("preexisting_dirty") or []:
            if rel in handled_preexisting or is_sensitive_path(rel):
                continue
            if inc_set is not None and rel not in inc_set:
                continue
            base_copy = os.path.join(baseline_files_dir, rel)
            full_cur = os.path.join(real_folder, rel)
            if os.path.isfile(base_copy) and os.path.isfile(full_cur):
                if file_sha256(base_copy) != file_sha256(full_cur):
                    ud = _unified_file_diff(base_copy, full_cur, rel)
                    if ud:
                        baseline_delta_chunks.append(ud)

    tracked_diff = ""
    if selected_tracked_clean_at_base:
        proc = _git(real_folder, "diff", diff_ref, "--", *selected_tracked_clean_at_base)
        if proc.returncode != 0:
            raise TeamError(
                f"获取 Git Diff 失败（git diff {diff_ref} 退出码 {proc.returncode}）：{proc.stderr.strip()}",
                1,
            )
        tracked_diff = redact_secrets(proc.stdout.rstrip())

    untracked_skip = set()
    pre_untracked_set = preexisting
    if exclude_preexisting and baseline and current_snap:
        for rel in baseline.get("preexisting_untracked") or []:
            if is_sensitive_path(rel):
                skipped_sensitive.append(rel)
                untracked_skip.add(rel)
                continue
            cur_sha = ((current_snap["entries"].get(rel) or {}).get("stat") or {}).get("sha")
            old_sha = ((baseline_entries.get(rel) or {}).get("stat") or {}).get("sha")
            if cur_sha is not None and cur_sha == old_sha:
                untracked_skip.add(rel)
                skipped_preexisting.append(rel)

    untracked_diff, extra_sens, _, untracked_omitted = _collect_untracked_diffs(
        real_folder,
        untracked_skip,
        inc_set,
        baseline_files_dir,
        preexisting_untracked=pre_untracked_set,
        preexisting_ignored_dirs=preexisting_ign_dirs,
    )
    skipped_sensitive.extend(extra_sens)
    baseline_omitted.extend(untracked_omitted)

    parts = [tracked_diff, *baseline_delta_chunks, untracked_diff]
    combined = "\n".join(part for part in parts if part.strip())
    return {
        "diff": combined,
        "label": "git diff (task-scoped from task baseline)",
        "skipped_sensitive": sorted(set(skipped_sensitive)),
        "excluded_preexisting": sorted(set(skipped_preexisting)),
        "baseline_omitted": sorted(set(baseline_omitted)),
    }


def _exclude_internal_in_worktree(work_dir: str) -> None:
    git_dir_proc = _git(work_dir, "rev-parse", "--git-dir")
    if git_dir_proc.returncode != 0:
        raise TeamError("无法定位 worktree Git 目录", 2)
    gdir = git_dir_proc.stdout.strip()
    if not os.path.isabs(gdir):
        gdir = os.path.join(work_dir, gdir)
    excl = os.path.join(gdir, "info", "exclude")
    os.makedirs(os.path.dirname(excl), exist_ok=True)
    cur = read_text_utf8(excl) if os.path.isfile(excl) else ""
    additions = [p for p in (f"{RUNTIME_DIR_NAME}/", WORKTREE_META_FILE) if p not in cur]
    if additions:
        suffix = "" if (not cur or cur.endswith("\n")) else "\n"
        with open(excl, "a", encoding="utf-8", newline="\n") as f:
            f.write(suffix + "\n".join(additions) + "\n")


def create_isolated_workspace(
    repo_dir: str,
    work_root: str,
    task_id: str,
    role: str,
    sync_dirty_files: list[str] | None = None,
) -> dict[str, Any]:
    """Create a project-scoped isolated git worktree (or safe copy) with strict path boundary checks."""
    role_u = role.upper()
    if role_u not in VALID_ROLES:
        raise TeamError(f"隔离工作区角色非法：{role!r}（仅允许：{', '.join(VALID_ROLES)}）", 1)

    real_repo = os.path.realpath(repo_dir)
    proj_ws_root = os.path.join(work_root, project_id_for(real_repo))
    os.makedirs(proj_ws_root, exist_ok=True)
    work_dir = os.path.join(proj_ws_root, f"{task_id}-{role_u.lower()}")
    if not is_within_dir(work_dir, proj_ws_root):
        raise TeamError(f"隔离工作区路径越界：{work_dir}", 1)
    if os.path.lexists(work_dir):
        raise TeamError(f"隔离工作区已存在：{work_dir}，请先清理或复用", 1)

    # Pre-validate ALL sync_dirty_files BEFORE creating worktree/copy (must exist & be regular files inside repo!)
    validated_sync: list[str] = []
    for rel in sync_dirty_files or []:
        norm = rel.replace("\\", "/").strip()
        if (not norm or os.path.isabs(norm) or ":" in norm or ".." in norm.split("/")
                or ".git" in norm.lower().split("/") or is_sensitive_path(norm) or _is_internal_rel(norm)):
            raise TeamError(f"同步文件路径不合法或敏感：{rel!r}", 1)
        src = os.path.join(real_repo, norm)
        if not is_within_dir(src, real_repo):
            raise TeamError(f"同步文件路径越界：{rel!r}", 1)
        if not os.path.isfile(src):
            raise TeamError(f"同步文件不存在或不是普通文件：{rel!r}", 1)
        validated_sync.append(norm)

    strategy = "copy"
    base_head = ""
    effective_work_dir = work_dir
    os.mkdir(work_dir)  # Reserve this path exclusively before enabling failure cleanup.
    try:
        if is_git_repo(real_repo) and _git(real_repo, "rev-parse", "HEAD").returncode == 0:
            base_head = _git(real_repo, "rev-parse", "HEAD").stdout.strip()
            _, sub_prefix = git_toplevel_and_prefix(real_repo)
            strategy = "git-worktree"
            proc = _git(real_repo, "worktree", "add", "--detach", work_dir, "HEAD")
            if proc.returncode == 0:
                _exclude_internal_in_worktree(work_dir)
                if sub_prefix:
                    effective_work_dir = os.path.join(work_dir, sub_prefix.rstrip("/"))
            else:
                raise TeamError(f"创建 git worktree 失败：{proc.stderr.strip()[:300]}", 1)
        else:
            shutil.copytree(
                real_repo,
                work_dir,
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns(".git", "node_modules", "__pycache__", ".venv", RUNTIME_DIR_NAME, WORKTREE_META_FILE),
            )

        real_work = os.path.realpath(effective_work_dir)
        synced: list[str] = []
        for norm in validated_sync:
            src = os.path.join(real_repo, norm)
            dst = os.path.join(real_work, norm)
            if not is_within_dir(src, real_repo) or not is_within_dir(dst, real_work):
                raise TeamError(f"同步文件路径越界：{norm!r}", 1)
            copy_file_atomic(src, dst)
            synced.append(norm)

        write_json_atomic(
            os.path.join(real_work, WORKTREE_META_FILE),
            {"project_dir": real_repo, "task_id": task_id, "role": role_u, "created_at": utc_now_iso()},
        )

        base_snap = snapshot(real_work)
        real_wt_root = os.path.realpath(work_dir)
        root_base_snap = snapshot(real_wt_root) if real_wt_root != real_work else None
    except BaseException:
        if os.path.exists(work_dir) and not os.path.islink(work_dir) and not is_junction(work_dir):
            cleanup_isolated_workspace(
                {
                    "strategy": strategy,
                    "repo_dir": real_repo,
                    "worktree_root": os.path.realpath(work_dir),
                    "work_dir": os.path.realpath(effective_work_dir),
                }
            )
        raise

    return {
        "task_id": task_id,
        "role": role_u,
        "strategy": strategy,
        "repo_dir": real_repo,
        "worktree_root": real_wt_root,
        "work_dir": real_work,
        "base_head": base_head,
        "synced_files": synced,
        "created_at": utc_now_iso(),
        "initial_snapshot": base_snap,
        "last_integrated_snapshot": base_snap,
        "last_integrated_digest": snapshot_digest(base_snap),
        "last_integrated_at": "",
        "integration_status": "active",
        "root_initial_snapshot": root_base_snap,
        "last_integrated_root_snapshot": root_base_snap,
    }


def _git_check_ignore(folder: str, rel_paths: list[str]) -> set[str]:
    """Batch-check which relative paths match Git ignore rules (--no-index catches force-staged paths too); fail closed on Git error."""
    if not rel_paths or not is_git_repo(folder):
        return set()
    real_folder = os.path.realpath(folder)
    payload = "\0".join(p.replace("\\", "/") for p in rel_paths) + "\0"
    proc = _git(real_folder, "check-ignore", "--no-index", "--stdin", "-z", input_text=payload)
    if proc.returncode not in (0, 1):
        raise TeamError(
            f"核验 Git 忽略规则失败（git check-ignore 退出码 {proc.returncode}）：{proc.stderr.strip()[:300]}",
            2,
        )
    if proc.returncode == 1 or not proc.stdout:
        return set()
    return {p.replace("\\", "/") for p in proc.stdout.split("\0") if p}


def _git_tracked_in_head(folder: str, rel_paths: list[str]) -> set[str]:
    """Return subset of relative paths that exist in HEAD tree of `folder`."""
    if not rel_paths or not is_git_repo(folder):
        return set()
    real_folder = os.path.realpath(folder)
    if _git(real_folder, "rev-parse", "--verify", "HEAD").returncode != 0:
        return set()
    proc = _git(real_folder, "ls-tree", "--name-only", "-z", "HEAD", "--", *rel_paths)
    if proc.returncode != 0:
        raise TeamError(
            f"核验 Git HEAD 跟踪路径失败（git ls-tree 退出码 {proc.returncode}）：{proc.stderr.strip()[:300]}",
            2,
        )
    return {p.replace("\\", "/") for p in proc.stdout.split("\0") if p}


def _filter_snapshot_for_policy(snap: dict[str, Any], compiled: _CompiledIgnorePolicy) -> dict[str, Any]:
    """Drop `!!` entries from a snapshot that are exempt under `compiled` (for consistent legacy/upgraded diffing)."""
    if not snap.get("is_git"):
        return snap
    entries = snap.get("entries") or {}
    filtered: dict[str, Any] = {}
    for rel, info in entries.items():
        if isinstance(info, dict) and info.get("status") == "!!":
            is_dir = rel.endswith("/")
            if compiled.is_exempt_dir(rel) if is_dir else compiled.is_exempt_file(rel):
                continue
        filtered[rel] = info
    if len(filtered) == len(entries):
        return snap
    return {**snap, "entries": filtered}


def integrate_isolated_workspace(
    ws_meta: dict[str, Any],
    owned_globs: list[str] | None = None,
    shared_globs: list[str] | None = None,
    excluded_globs: list[str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Serially integrate changes from isolated workspace with HEAD, deletion, boundary, TOCTOU, and rollback guards."""
    ws_role = str(ws_meta.get("role") or "").upper()
    if ws_role not in VALID_ROLES:
        raise TeamError(f"隔离工作区元数据角色非法：{ws_meta.get('role')!r}", 1)
    repo_dir = os.path.realpath(ws_meta["repo_dir"])
    work_dir = os.path.realpath(ws_meta["work_dir"])
    if not os.path.isdir(work_dir):
        raise TeamError(f"隔离工作区不存在：{work_dir}", 1)
    if not os.path.isdir(repo_dir):
        raise TeamError(f"目标项目目录不存在：{repo_dir}", 1)
    if (work_dir != os.path.abspath(ws_meta["work_dir"]) or repo_dir != os.path.abspath(ws_meta["repo_dir"])
            or work_dir == repo_dir):
        raise TeamError("工作区或主项目路径已重定向，拒绝整合", 1)

    before_snap = ws_meta.get("last_integrated_snapshot") or ws_meta["initial_snapshot"]
    after_snap = snapshot(work_dir)
    delta = diff_snapshots(before_snap, after_snap)
    changed = delta["changed_files"]

    ownership = check_file_ownership(
        changed,
        owned_globs=owned_globs,
        shared_globs=shared_globs,
        excluded_globs=excluded_globs,
    )
    conflicts: list[dict[str, str]] = []
    applied: list[str] = []
    deleted: list[str] = []

    if delta["head_changed"] or delta["branch_changed"]:
        conflicts.append(
            {
                "file": "<WORKTREE_HEAD>",
                "reason": f"隔离工作区内发生了未经授权的 Git 提交或切分支（{delta['head_before'][:8]} -> {delta['head_after'][:8]}）",
            }
        )

    # Guard against Git index vs working-tree divergence (e.g., AD staged-then-deleted, AM/MM partially staged, closes H-03!)
    if after_snap.get("is_git"):
        for rel, entry in sorted((after_snap.get("entries") or {}).items()):
            st = str(entry.get("status") or "")
            if len(st) == 2 and st[0] not in (" ", "?", "!") and st[1] != " ":
                conflicts.append(
                    {
                        "file": rel,
                        "reason": f"隔离工作区存在暂存区与工作树不一致的改动（Git 状态 {st!r}），直接整合会丢失暂存区内容；请先在工作区同步或取消暂存后再整合",
                    }
                )

    def _read_sha_strict(path: str, label: str) -> tuple[bool, str | None]:
        try:
            mode = os.lstat(path).st_mode
        except FileNotFoundError:
            return False, None
        except OSError as err:
            raise TeamError(f"无法确认{label}是否存在：{path}", 2) from err
        if not stat.S_ISREG(mode):
            raise TeamError(f"{label}不是普通文件：{path}", 2)
        sha = file_sha256(path)
        if sha is None:
            raise TeamError(f"无法读取{label}摘要：{path}，已中止整合。", 2)
        return True, sha

    # Git omits clean tracked files. Pin those bytes too, before taking the status snapshot.
    pinned_targets = {}
    for rel in changed:
        dst = os.path.join(repo_dir, rel)
        if is_within_dir(dst, repo_dir):
            pinned_targets[rel] = _read_sha_strict(dst, "目标文件")
    target_snap = snapshot(repo_dir)
    base_head = ws_meta.get("base_head", "")
    if base_head and target_snap.get("head") != base_head:
        conflicts.append(
            {
                "file": "<HEAD>",
                "reason": f"目标仓库 HEAD 已变化（{base_head[:8]} -> {target_snap.get('head', '')[:8]}），请人工/主助手核实后再整合",
            }
        )

    if ownership["excluded_violations"]:
        for rel in ownership["excluded_violations"]:
            conflicts.append({"file": rel, "reason": "修改了明确排除的文件"})
    if ownership["outside_owned"]:
        for rel in ownership["outside_owned"]:
            conflicts.append({"file": rel, "reason": "修改了角色归属白名单之外的文件"})

    expected_target_state: dict[str, tuple[bool, str | None]] = {}
    expected_work_state: dict[str, tuple[bool, str | None]] = {}
    work_ignored_candidates = _git_check_ignore(work_dir, changed) if after_snap.get("is_git") else set()
    work_head_tracked = _git_tracked_in_head(work_dir, sorted(work_ignored_candidates)) if work_ignored_candidates else set()
    repo_ignored_candidates = _git_check_ignore(repo_dir, changed) if target_snap.get("is_git") else set()
    repo_head_tracked = _git_tracked_in_head(repo_dir, sorted(repo_ignored_candidates)) if repo_ignored_candidates else set()

    for rel in changed:
        if any(c["file"] == rel for c in conflicts):
            continue
        src_path = os.path.join(work_dir, rel)
        dst_path = os.path.join(repo_dir, rel)
        if not is_within_dir(src_path, work_dir) or not is_within_dir(dst_path, repo_dir):
            conflicts.append({"file": rel, "reason": "解析路径越出允许工作区边界"})
            continue

        base_entry = before_snap.get("entries", {}).get(rel)
        base_sha = ((base_entry or {}).get("stat") or {}).get("sha")
        target_exists, target_sha = _read_sha_strict(dst_path, "目标文件")
        work_exists, work_sha = _read_sha_strict(src_path, "隔离源文件")
        if not os.path.isdir(work_dir) or not os.path.isdir(repo_dir):
            raise TeamError("整合目录消失，拒绝继续", 2)
        ignored_conflict = False
        if base_entry and base_entry.get("status") == "!!":
            conflicts.append({"file": rel, "reason": "忽略文件仅审计，不自动整合"})
            ignored_conflict = True
        if not ignored_conflict:
            for snap, actual, label in ((target_snap, target_sha, "目标文件"), (after_snap, work_sha, "隔离源文件")):
                entry = snap["entries"].get(rel)
                if entry and (entry.get("stat") or {}).get("sha") != actual:
                    raise TeamError(f"{label} {rel} 在快照后发生变化，已中止整合", 3)
                if entry and entry.get("status") == "!!":
                    conflicts.append({"file": rel, "reason": "忽略文件仅审计，不自动整合"})
                    ignored_conflict = True
                    break
        if not ignored_conflict and rel in work_ignored_candidates and rel not in work_head_tracked:
            conflicts.append({"file": rel, "reason": "忽略文件仅审计，不自动整合"})
            ignored_conflict = True
        if not ignored_conflict and target_exists and rel in repo_ignored_candidates and rel not in repo_head_tracked:
            conflicts.append({"file": rel, "reason": "目标路径在主仓库属于忽略文件，仅审计不自动覆盖"})
            ignored_conflict = True
        if ignored_conflict:
            continue
        if pinned_targets.get(rel) != (target_exists, target_sha):
            raise TeamError(f"目标文件 {rel} 在快照期间被并发修改，已中止整合", 3)
        expected_target_state[rel] = (target_exists, target_sha)
        expected_work_state[rel] = (work_exists, work_sha)

        if base_entry is not None and base_sha is None:
            # File was KNOWN DELETED in last_integrated_snapshot (M1): no conflict if target is still deleted!
            if target_exists and (work_exists != target_exists or work_sha != target_sha):
                conflicts.append({"file": rel, "reason": "目标工作区已独立重建该文件，存在合并冲突，请人工/主助手合并"})
                continue
        elif base_sha is None:
            target_is_dirty = rel in target_snap.get("entries", {})
            if target_is_dirty and (work_exists != target_exists or work_sha != target_sha):
                conflicts.append({"file": rel, "reason": "目标工作区文件已独立变更，存在合并冲突，请人工/主助手合并"})
                continue
        elif (not target_exists or target_sha != base_sha) and (work_exists != target_exists or work_sha != target_sha):
            reason = (
                "目标工作区已删除该文件，与隔离工作区修改冲突"
                if not target_exists
                else "目标工作区文件已独立变更，存在合并冲突，请人工/主助手合并"
            )
            conflicts.append({"file": rel, "reason": reason})
            continue

    if not conflicts:
        # Also catch a formerly clean Git source becoming dirty after status was read.
        for root, initial in ((work_dir, after_snap), (repo_dir, target_snap)):
            change = diff_snapshots(initial, snapshot(root))
            if change["head_changed"] or change["branch_changed"] or set(change["changed_files"]).intersection(changed):
                raise TeamError("整合预检期间工作区发生并发变化，拒绝写入", 3)

    if conflicts or dry_run:
        return {
            "status": "conflicts" if conflicts else "dry_run_ok",
            "changed_files": changed,
            "ownership": ownership,
            "conflicts": conflicts,
            "applied": [],
            "deleted": [],
        }

    # Phase 1: Full verified backup BEFORE mutating any target file (strictly verifying target & source state)
    backup_dir = os.path.join(tempfile.gettempdir(), "agent-team-rollback-" + uuid.uuid4().hex)
    os.mkdir(backup_dir, mode=0o777 if os.name == "nt" else 0o700)

    def guarded_copy(src: str, dst: str, source_sha: str, expected_dst: tuple[bool, str | None]) -> None:
        def check_staged(staged: str) -> None:
            if file_sha256(staged) != source_sha:
                raise TeamError(f"复制期间源文件发生变化：{src}", 3)
            if not is_within_dir(dst, repo_dir) or _read_sha_strict(dst, "目标文件") != expected_dst:
                raise TeamError(f"原子替换前目标文件发生变化：{dst}", 3)

        copy_file_atomic(src, dst, before_replace=check_staged)

    backed_up_files: dict[str, str] = {}
    try:
        for rel in changed:
            src = os.path.join(work_dir, rel)
            dst = os.path.join(repo_dir, rel)
            cur_t_state = _read_sha_strict(dst, "目标文件")
            if cur_t_state != expected_target_state.get(rel):
                raise TeamError(f"整合前目标文件 {rel} 发生并发变更，已中止以防覆盖。", 3)
            cur_w_state = _read_sha_strict(src, "隔离源文件")
            if cur_w_state != expected_work_state.get(rel):
                raise TeamError(f"整合前隔离源文件 {rel} 发生变更或消失，已中止整合。", 3)
            if cur_t_state[0]:
                bak = os.path.join(backup_dir, rel)
                copy_file_atomic(dst, bak)
                if file_sha256(bak) != cur_t_state[1]:
                    raise TeamError(f"备份校验失败（{rel}），已中止整合。", 2)
                backed_up_files[rel] = bak
    except BaseException:
        _remove_private_tree(backup_dir)
        raise

    # Phase 2: Atomic application — record mutated/created ONLY AFTER operation succeeds (closes H-06!)
    created_new: dict[str, str] = {}
    mutated_existing: dict[str, str | None] = {}
    rollback_failed = False
    try:
        for rel in changed:
            src = os.path.join(work_dir, rel)
            dst = os.path.join(repo_dir, rel)
            existed = rel in backed_up_files
            cur_t_state = _read_sha_strict(dst, "目标文件")
            if cur_t_state != expected_target_state.get(rel):
                raise TeamError(f"写入前检测到目标文件 {rel} 被并发修改/创建，已中止并回滚已改动文件。", 3)
            cur_w_state = _read_sha_strict(src, "隔离源文件")
            if cur_w_state != expected_work_state.get(rel):
                raise TeamError(f"写入前检测到隔离源文件 {rel} 发生变更或消失，已中止并回滚已改动文件。", 3)

            if cur_w_state[0]:
                guarded_copy(src, dst, cur_w_state[1], cur_t_state)
                if existed:
                    mutated_existing[rel] = cur_w_state[1]
                else:
                    created_new[rel] = cur_w_state[1] or ""
                applied.append(rel)
            elif existed:
                if (not os.path.isdir(work_dir) or not is_within_dir(dst, repo_dir)
                        or _read_sha_strict(dst, "目标文件") != cur_t_state):
                    raise TeamError(f"删除前工作区或目标文件发生变化：{rel}", 3)
                os.remove(dst)
                mutated_existing[rel] = None
                deleted.append(rel)
    except BaseException as apply_err:
        # Phase 3: Roll back ONLY confirmed mutations whose current disk content still matches what WE wrote!
        for rel, written_sha in {**created_new, **mutated_existing}.items():
            dst = os.path.join(repo_dir, rel)
            try:
                if not is_within_dir(dst, repo_dir):
                    rollback_failed = True
                    continue
                current = _read_sha_strict(dst, "回滚目标")
                if rel in created_new and not current[0]:
                    continue
                if current != (written_sha is not None, written_sha):
                    rollback_failed = True
                elif rel in created_new:
                    os.remove(dst)
                else:
                    guarded_copy(backed_up_files[rel], dst, expected_target_state[rel][1], current)
            except BaseException:
                rollback_failed = True
        if rollback_failed:
            raise TeamError(
                f"整合失败且自动回滚不完整或检测到并发用户修改（原始错误：{apply_err}）；完整备份已保留于：{backup_dir}",
                2,
            ) from apply_err
        _remove_private_tree(backup_dir)
        raise

    _remove_private_tree(backup_dir)
    real_wt_root = os.path.realpath(str(ws_meta.get("worktree_root") or work_dir))
    integrated_root_snap = None
    if real_wt_root != work_dir and os.path.isdir(real_wt_root):
        # Advance ONLY entries inside integrated work_dir sub_rel; NEVER absorb unintegrated sibling-dir edits (closes H1!)
        cur_root = snapshot(real_wt_root)
        prev_root = ws_meta.get("last_integrated_root_snapshot") or ws_meta.get("root_initial_snapshot")
        sub_rel = os.path.relpath(work_dir, real_wt_root).replace("\\", "/").strip("/")
        if isinstance(prev_root, dict) and sub_rel and sub_rel != ".":
            prefix = sub_rel + "/"
            merged_entries = {
                k: v for k, v in (prev_root.get("entries") or {}).items()
                if not (k == sub_rel or k.startswith(prefix))
                or (isinstance(v, dict) and v.get("status") == "!!")
            }
            for k, v in (cur_root.get("entries") or {}).items():
                if (k == sub_rel or k.startswith(prefix)) and not (isinstance(v, dict) and v.get("status") == "!!"):
                    merged_entries[k] = v
            integrated_root_snap = {**prev_root, "entries": merged_entries}
        else:
            integrated_root_snap = prev_root if isinstance(prev_root, dict) else None
    # Never absorb unintegrated `!!` entries into `integrated_snapshot`
    prev_ws_entries = before_snap.get("entries") or {}
    safe_after_entries = {
        k: v for k, v in (after_snap.get("entries") or {}).items()
        if not (isinstance(v, dict) and v.get("status") == "!!")
    }
    for k, v in prev_ws_entries.items():
        if isinstance(v, dict) and v.get("status") == "!!" and k not in safe_after_entries:
            safe_after_entries[k] = v
    safe_integrated_snap = {**after_snap, "entries": safe_after_entries}
    return {
        "status": "integrated",
        "changed_files": changed,
        "ownership": ownership,
        "conflicts": [],
        "applied": applied,
        "deleted": deleted,
        "integrated_snapshot": safe_integrated_snap,
        "integrated_digest": snapshot_digest(safe_integrated_snap),
        "integrated_root_snapshot": integrated_root_snap,
    }


def inspect_workspace_unintegrated(ws_meta: dict[str, Any], *, mode: str = "gate") -> dict[str, Any]:
    """Inspect full worktree_root & work_dir relative to last integrated snapshot (`mode`: 'gate' | 'cleanup')."""
    if mode not in ("gate", "cleanup"):
        raise TeamError(f"非法的隔离工作区检查模式：{mode!r}", 1)
    role = str(ws_meta.get("role") or "").upper()
    raw_work = str(ws_meta.get("work_dir") or "")
    raw_repo = str(ws_meta.get("repo_dir") or "")
    wt_root = str(ws_meta.get("worktree_root") or raw_work)
    if not raw_work or not os.path.isdir(raw_work):
        return {"role": role, "unintegrated": True, "error": f"隔离工作区目录缺失：{raw_work}", "changed_files": []}
    real_work = os.path.realpath(raw_work)
    real_wt_root = os.path.realpath(wt_root)
    real_repo = os.path.realpath(raw_repo) if raw_repo else ""
    if (
        real_work != os.path.abspath(raw_work)
        or real_wt_root != os.path.abspath(wt_root)
        or os.path.islink(wt_root)
        or is_junction(wt_root)
        or (real_repo and real_work == real_repo)
    ):
        return {"role": role, "unintegrated": True, "error": f"隔离工作区路径异常或已重定向：{raw_work}", "changed_files": []}
    base_snap = ws_meta.get("last_integrated_snapshot") or ws_meta.get("initial_snapshot")
    if not isinstance(base_snap, dict):
        return {"role": role, "unintegrated": True, "error": "隔离工作区缺少有效基线快照", "changed_files": []}
    try:
        eff_policy = resolve_snapshot_policy(real_work, mode=mode)
        compiled = _CompiledIgnorePolicy(eff_policy)
        cur_snap = snapshot(real_work, policy=eff_policy)
    except BaseException as err:
        return {"role": role, "unintegrated": True, "error": f"隔离工作区快照读取失败：{err}", "changed_files": []}
    delta = diff_snapshots(_filter_snapshot_for_policy(base_snap, compiled), cur_snap)
    changed_files = list(delta["changed_files"])
    head_changed = bool(delta["head_changed"])
    branch_changed = bool(delta["branch_changed"])

    # Detect Git staged-only / index-divergent entries (e.g., AD, AM, MM) so cleanup never deletes staged work (closes H-03!)
    if cur_snap.get("is_git"):
        for rel, info in (cur_snap.get("entries") or {}).items():
            st = str(info.get("status") or "")
            if len(st) == 2 and st[0] not in (" ", "?", "!") and st[1] != " " and rel not in changed_files:
                changed_files.append(rel)

    # For monorepo subdirectory worktrees, ALSO scan full worktree_root so cleanup never silently deletes sibling-dir edits!
    if real_wt_root != real_work:
        try:
            root_policy = resolve_snapshot_policy(real_wt_root, mode=mode)
            root_compiled = _CompiledIgnorePolicy(root_policy)
            cur_root_snap = snapshot(real_wt_root, policy=root_policy)
        except BaseException as err:
            return {"role": role, "unintegrated": True, "error": f"隔离工作树根目录快照读取失败：{err}", "changed_files": changed_files}
        root_base = ws_meta.get("last_integrated_root_snapshot") or ws_meta.get("root_initial_snapshot")
        if isinstance(root_base, dict):
            root_delta = diff_snapshots(_filter_snapshot_for_policy(root_base, root_compiled), cur_root_snap)
            extra = [f for f in root_delta["changed_files"] if f not in changed_files]
            changed_files.extend(extra)
            head_changed = head_changed or bool(root_delta["head_changed"])
            branch_changed = branch_changed or bool(root_delta["branch_changed"])
        else:
            # Legacy monorepo worktree without root baseline: conservatively flag ANY file outside project sub_prefix (incl. ignored !!, closes M-07!)
            sub_rel = os.path.relpath(real_work, real_wt_root).replace("\\", "/").rstrip("/") + "/"
            outside_dirty = [
                f for f in (cur_root_snap.get("entries") or {})
                if not f.startswith(sub_rel)
            ]
            if outside_dirty:
                changed_files.extend(outside_dirty)
        if cur_root_snap.get("is_git"):
            for rel, info in (cur_root_snap.get("entries") or {}).items():
                st = str(info.get("status") or "")
                if len(st) == 2 and st[0] not in (" ", "?", "!") and st[1] != " " and rel not in changed_files:
                    changed_files.append(rel)

    unintegrated = bool(changed_files or head_changed or branch_changed)
    return {
        "role": role,
        "unintegrated": unintegrated,
        "error": "",
        "changed_files": sorted(set(changed_files)),
        "head_changed": head_changed,
        "branch_changed": branch_changed,
        "cur_digest": snapshot_digest(cur_snap),
    }


def _remove_private_tree(root: str) -> None:
    rmtree_safe(root)


def cleanup_isolated_workspace(ws_meta: dict[str, Any]) -> None:
    wt_root = ws_meta.get("worktree_root") or ws_meta["work_dir"]
    repo_dir = ws_meta["repo_dir"]
    if not os.path.exists(wt_root):
        return
    if os.path.islink(wt_root) or is_junction(wt_root) or is_within_dir(repo_dir, wt_root):
        raise TeamError("清理路径已重定向或包含主项目，拒绝删除", 1)
    if ws_meta.get("strategy") == "git-worktree" and is_git_repo(repo_dir):
        proc = _git(repo_dir, "worktree", "remove", "--force", wt_root)
        if proc.returncode and os.path.isfile(os.path.join(wt_root, ".git")):
            raise TeamError(f"工作树清理失败，请核实：{wt_root}", 2)
    if os.path.exists(wt_root):
        _remove_private_tree(wt_root)
