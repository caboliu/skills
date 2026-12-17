"""Configuration, member registry, role mapping, and global rule discovery."""

from __future__ import annotations

import glob
from pathlib import Path
import os
import re
import shutil
import time
from typing import Any

from .constants import (
    AGENTS_REGISTRY_PATH,
    DEFAULT_CONFIG_PATH,
    DEFAULT_DATA_DIR,
    DEFAULT_MAX_PARALLEL,
    DEFAULT_REVIEW_VERIFY_BUDGET,
    ENV_CONFIG,
    ENV_DATA,
    MEMBER_NAME_RE,
    ROLE_DESCRIPTIONS,
    SCENE_NAME_RE,
    VALID_EFFORTS,
    VALID_KINDS,
    VALID_MODE_POLICIES,
    VALID_ROLES,
)
from .errors import TeamError, say
from .fs_utils import file_lock, read_json, retry_cooldown_seconds, write_json_atomic


def config_path() -> str:
    return os.path.expanduser(os.environ.get(ENV_CONFIG) or DEFAULT_CONFIG_PATH)


def data_dir() -> str:
    return os.path.expanduser(os.environ.get(ENV_DATA) or DEFAULT_DATA_DIR)


def runtime_state_path() -> str:
    return os.path.join(os.path.dirname(config_path()), "runtime_state.json")


def config_lock_path() -> str:
    return os.path.join(os.path.dirname(config_path()), ".team.lock")


def custom_scenes_dir() -> str:
    return os.path.join(os.path.dirname(config_path()), "scenes")


def _version_key(path: str) -> list[tuple[int, Any]]:
    return [(0, int(tok)) if tok.isdigit() else (1, tok) for tok in re.split(r"(\d+)", path)]


def _is_runnable_file(path: str) -> bool:
    return os.path.isfile(path) and (os.name != "posix" or os.access(path, os.X_OK))


def newest_path(pattern: str) -> str | None:
    expanded = os.path.expanduser(pattern)
    if "*" in expanded:
        matches = [p for p in glob.glob(expanded) if _is_runnable_file(p)]
        return next(iter(sorted(matches, key=_version_key, reverse=True)), None)
    return expanded if _is_runnable_file(expanded) else None


def load_agents_registry(path: str | None = None) -> list[dict[str, Any]]:
    target = path or AGENTS_REGISTRY_PATH
    raw = read_json(target)
    if not isinstance(raw, list):
        raise TeamError(f"agents.json 根节点必须是数组：{target}", 1)
    seen: set[str] = set()
    specs: list[dict[str, Any]] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise TeamError(f"agents.json 第 {idx + 1} 项必须是对象", 1)
        for req in ("id", "short", "name", "kind", "find"):
            if req not in item:
                raise TeamError(f"agents.json 第 {idx + 1} 项缺少必填字段：{req}", 1)
        if not SCENE_NAME_RE.fullmatch(str(item["id"])):
            raise TeamError(f"agents.json 成员 id 非法：{item['id']!r}", 1)
        if item["kind"] not in VALID_KINDS:
            raise TeamError(f"agents.json 成员 {item['id']} 的 kind 非法：{item['kind']!r}", 1)
        if item["id"] in seen:
            raise TeamError(f"agents.json 中存在重复 id：{item['id']}", 1)
        seen.add(item["id"])
        specs.append(item)
    return specs


def default_roles_config() -> dict[str, dict[str, Any]]:
    roles: dict[str, dict[str, Any]] = {}
    for role_id, meta in ROLE_DESCRIPTIONS.items():
        roles[role_id] = {
            "name": meta["name"],
            "engine": meta["default_engine"],
            "member": meta["default_member"],
            "model": meta["default_model"],
            "effort": meta["default_effort"],
        }
    return roles


def default_config() -> dict[str, Any]:
    return {
        "version": "1.2",
        "settings": {
            "default_host": "antigravity",
            "default_mode": "auto",
            "default_mode_explicit": False,
            "max_parallel": DEFAULT_MAX_PARALLEL,
            "review_verify_budget": DEFAULT_REVIEW_VERIFY_BUDGET,
            "global_rules_paths": discover_global_rules(),
            "snapshot_ignore_dirs": [],
            "snapshot_ignore_globs": [],
        },
        "members": {},
        "tested": {},
        "roles": default_roles_config(),
        "scenes": {},
    }


def discover_global_rules() -> list[str]:
    """Locate existing global AGENTS.md / GEMINI.md / CLAUDE.md rule files on this machine."""
    candidates = [
        "~/.codex/AGENTS.md",
        "~/.gemini/GEMINI.md",
        "~/.gemini/AGENTS.md",
        "~/.claude/CLAUDE.md",
    ]
    found: list[str] = []
    for c in candidates:
        p = os.path.expanduser(c)
        if os.path.isfile(p):
            real = os.path.realpath(p)
            if real not in found:
                found.append(real)
    return found


def discover_project_rules(folder: str) -> list[str]:
    """Locate project-level AGENTS.md, DESIGN.md, and GEMINI.md inside workspace root."""
    candidates = ("AGENTS.md", "DESIGN.md", "GEMINI.md", "CLAUDE.md")
    found: list[str] = []
    for name in candidates:
        p = os.path.join(folder, name)
        if os.path.isfile(p):
            found.append(os.path.realpath(p))
    return found


def load_config(required: bool = True) -> dict[str, Any]:
    path = config_path()
    if os.path.exists(path):
        raw = read_json(path)
        if not isinstance(raw, dict):
            raise TeamError(f"配置文件必须是 JSON 对象：{path}", 1)
        cfg = default_config()
        cfg.update({k: v for k, v in raw.items() if k not in cfg})
        cfg["version"] = raw.get("version", "1.1")
        settings = raw.get("settings", {})
        if not isinstance(settings, dict):
            raise TeamError("配置 settings 必须为 JSON 对象", 1)
        cfg["settings"].update(settings)
        cfg["members"] = dict(raw.get("members") or {})
        cfg["tested"] = dict(raw.get("tested") or {})
        merged_roles = default_roles_config()
        for r, rv in (raw.get("roles") or {}).items():
            if r in VALID_ROLES and isinstance(rv, dict):
                merged_roles[r].update(rv)
        cfg["roles"] = merged_roles
        cfg["scenes"] = dict(raw.get("scenes") or {})
        return cfg
    if required:
        raise TeamError(
            f"Agent Team 尚未初始化（{path} 不存在）。请先运行 `setup` 扫描本机已安装的 AI 工具。",
            4,
        )
    return default_config()


def save_config(cfg: dict[str, Any]) -> None:
    write_json_atomic(config_path(), cfg)


def load_runtime_state() -> dict[str, Any]:
    raw = read_json(runtime_state_path(), default={})
    if not isinstance(raw, dict):
        return {"rounds": {}, "failed": {}}
    return {
        "rounds": dict(raw.get("rounds") or {}),
        "failed": dict(raw.get("failed") or {}),
    }


def save_runtime_state(state: dict[str, Any]) -> None:
    write_json_atomic(runtime_state_path(), state)


def note_member_failure(name: str, why: str) -> None:
    with file_lock(config_lock_path()):
        st = load_runtime_state()
        st["failed"][name] = {"at": time.time(), "why": why[:240]}
        save_runtime_state(st)


def note_member_success(name: str, session_key: str = "", round_no: int = 0) -> None:
    with file_lock(config_lock_path()):
        st = load_runtime_state()
        st["failed"].pop(name, None)
        if session_key:
            st["rounds"][session_key] = round_no
        save_runtime_state(st)


def detect_host(cfg: dict[str, Any], explicit: str | None = None) -> str | None:
    if explicit is not None:
        return None if explicit == "none" else explicit
    if os.environ.get("ANTIGRAVITY_AGENT") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID"):
        return "antigravity"
    if os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_CI") or os.environ.get("CODEX_SANDBOX"):
        return "codex"
    if os.environ.get("CLAUDECODE") or os.environ.get("CLAUDE_CODE_ENTRYPOINT"):
        return "claude"
    return cfg.get("settings", {}).get("default_host") or None


def high_overrides(cfg: dict[str, Any]) -> list[str]:
    return [f"{group}.{key}" for group in ("roles", "members")
            for key, item in cfg.get(group, {}).items() if isinstance(item, dict) and item.get("effort") == "high"]


def migrate_config(reset_effort: list[str]) -> str:
    """Migrate only stored fields. Never run discovery or rewrite a user's tool paths."""
    with file_lock(config_lock_path()):
        path = Path(config_path())
        if not path.is_file():
            raise TeamError("没有旧配置，请先运行 setup。", 1)
        original = path.read_bytes()
        raw = read_json(str(path))
        if not isinstance(raw, dict) or raw.get("version", "1.1") not in ("1.1", "1.2"):
            raise TeamError("仅支持迁移 1.1 配置。", 1)
        if raw.get("version") == "1.2":
            if reset_effort:
                raise TeamError("配置已迁移，不再重复清除推理偏好。", 1)
            return ""
        if any(not isinstance(raw.get(group, {}), dict) for group in ("roles", "members", "settings")):
            raise TeamError("配置分组格式错误，请先检查旧配置。", 1)
        invalid = set(reset_effort) - set(high_overrides(raw))
        if invalid:
            raise TeamError("仅可选择标记为 high 的现有项：" + ", ".join(sorted(invalid)), 1)
        for key in reset_effort:
            group, name = key.split(".", 1)
            raw[group][name]["effort"] = ""
        raw["version"] = "1.2"
        backup = path.with_name(f"{path.name}.{time.time_ns()}.bak")
        with backup.open("xb") as f:
            f.write(original)
        if backup.read_bytes() != original or path.read_bytes() != original:
            raise TeamError("配置备份校验失败，未更新配置。", 1)
        write_json_atomic(str(path), raw)
        return str(backup)


def scan_and_setup() -> tuple[dict[str, Any], list[str], list[str]]:
    """Scan local CLI tools without executing slow probes; preserve user overrides."""
    known = load_agents_registry()
    discovered: list[str] = []
    repaired: list[str] = []

    with file_lock(config_lock_path()):
        cfg = load_config(required=False)
        cfg["settings"]["global_rules_paths"] = discover_global_rules()

        # Always register logical native Antigravity subagent capability
        if "antigravity-native" not in cfg["members"]:
            cfg["members"]["antigravity-native"] = {
                "kind": "native",
                "cmd": ["native:antigravity-subagent"],
                "label": "Antigravity 原生 Subagent (Gemini)",
                "short": "Gemini-Native",
                "model": "gemini-4-neon",
            }

        for spec in known:
            saved = found_path = next((p for p in map(shutil.which, spec["find"]) if p), None)
            if os.name == "nt" and found_path and found_path.lower().endswith(".ps1"):
                cmd_sibling = found_path[:-4] + ".cmd"
                if os.path.isfile(cmd_sibling):
                    saved = found_path = cmd_sibling
            for pattern in spec.get("paths", []):
                if not found_path:
                    matched = newest_path(pattern)
                    if matched:
                        found_path = matched
                        saved = pattern
            if not (found_path and saved):
                continue
            mid = spec["id"]
            if mid not in cfg["members"]:
                entry: dict[str, Any] = {
                    "kind": spec["kind"],
                    "cmd": [saved] + list(spec.get("args", [])),
                    "label": spec["name"],
                    "short": spec["short"],
                }
                if spec.get("login"):
                    entry["login"] = list(spec["login"])
                if mid == "codex":
                    entry["model"] = "gpt-6.3-astra"
                cfg["members"][mid] = entry
                discovered.append(mid)
            else:
                existing = cfg["members"][mid]
                old_bin = existing["cmd"][0]
                if existing.get("kind") != "native" and not (shutil.which(old_bin) or newest_path(old_bin)):
                    existing["cmd"] = [saved] + list(spec.get("args", []))
                    repaired.append(mid)

        # Migrate legacy native role configs (`engine="native", member="antigravity"`) to `antigravity-native` (closes M11!)
        for r in ("PM", "FE", "PR"):
            rcfg = cfg["roles"].get(r) or {}
            if rcfg.get("member") == "antigravity" and (rcfg.get("engine") == "native" or ("antigravity" not in cfg["members"] and not rcfg.get("pinned"))):
                rcfg["engine"] = "native"
                rcfg["member"] = "antigravity-native"

        save_config(cfg)
    return cfg, discovered, repaired


def cli_unavailable(cfg: dict[str, Any], key: str, failed: dict[str, Any], *, force: bool = False) -> str:
    entry = cfg["members"].get(key, {})
    cmd = entry.get("cmd") or []
    if (not cmd or entry.get("kind") == "native"
            or not (shutil.which(cmd[0]) or newest_path(cmd[0]))):
        return f"成员 {key} 的 CLI 不可用，请检查安装路径并运行 setup。"
    if force:
        return ""
    if (cfg.get("tested", {}).get(key) or {}).get("answers") is False:
        return f"成员 {key} 上次探测失败，请先用 test 重新验证。"
    recent = failed.get(key)
    if recent:
        elapsed = time.time() - float(recent.get("at", 0))
        if 0 <= elapsed < retry_cooldown_seconds():
            return f"成员 {key} 在 {int(elapsed)} 秒前刚失败，已触发防重试冷却，请稍后重试。"
    return ""


def select_member(cfg: dict[str, Any], scene: dict[str, Any], role: str, *,
                  host: str | None, explicit: str | None, resume: str | None,
                  model: str | None, explicit_role: bool, solo_review: bool = False,
                  failed: dict[str, Any] | None = None, force: bool = False) -> str | None:
    """Keep assigned roles and sessions. Only unassigned one-shot requests prefer another provider."""
    if explicit:
        return explicit
    members = cfg["members"]
    rc = cfg["roles"].get(role, {})
    default = ROLE_DESCRIPTIONS.get(role, {})
    name = rc.get("member")
    # Older role --engine cli saved the flag but left the native member in place.
    if name == "antigravity-native" and rc.get("engine") == "cli" and not resume:
        return "antigravity"
    if (name in ("antigravity-native", "antigravity") and rc.get("engine") == "native"
            and host and host != "antigravity"):
        if resume or rc.get("pinned") or default.get("default_member") != "antigravity-native":
            raise TeamError("当前宿主无法执行绑定的原生角色，请在原宿主续聊，或用 role <角色> --auto 恢复自动调度。", 1)
        if members.get("antigravity", {}).get("kind") != "agy":
            raise TeamError("当前宿主需要 agy CLI，请安装后运行 setup 或指定 --to。", 1)
        return "antigravity"
    if (not host or resume or explicit_role or model
            or (scene["id"] not in ("ask", "plan") and not solo_review)
            or rc.get("pinned") or name != default.get("default_member")
            or rc.get("model") not in ("", None, default.get("default_model"))):
        return None

    partner = "antigravity" if host == "codex" else "codex"
    host_kind = "agy" if host == "antigravity" else host
    for key in dict.fromkeys([partner, *scene["prefer"], *members]):
        if (key != host and members.get(key, {}).get("kind") != host_kind
                and not cli_unavailable(cfg, key, failed or {}, force=force)):
            return key
    say("没有可用的异模型成员，将按默认角色调度，本次不能保证跨模型。")
    return None


def resolve_role_target(
    cfg: dict[str, Any],
    role: str,
    explicit_member: str | None = None,
    explicit_model: str | None = None,
    explicit_effort: str | None = None,
    scene_default_effort: str = "",
) -> dict[str, str]:
    """Resolve effective engine, member, model, and effort for a logical role."""
    role_key = role.upper()
    role_cfg = cfg["roles"].get(role_key, {}) if role_key in VALID_ROLES else {}
    member = explicit_member or role_cfg.get("member") or ""
    if not member:
        raise TeamError(f"无法解析角色 {role} 对应的成员，请指定 --to 或检查角色配置。", 1)
    # Honor legacy native role config even when standalone `agy` CLI is installed (closes M11!)
    if (
        not explicit_member
        and member == "antigravity"
        and role_cfg.get("engine") == "native"
        and "antigravity-native" in cfg["members"]
    ):
        member = "antigravity-native"
    if member not in cfg["members"]:
        raise TeamError(f"成员 {member!r} 不存在，现有：{', '.join(cfg['members'])}", 1)

    m_cfg = cfg["members"][member]
    engine = "native" if m_cfg.get("kind") == "native" else "cli"
    switched_member = bool(explicit_member and explicit_member != role_cfg.get("member"))
    if explicit_model is not None:
        model = explicit_model
    elif switched_member:
        model = m_cfg.get("model") or ""
    else:
        model = role_cfg.get("model") or m_cfg.get("model") or ""
    if explicit_effort is not None:
        effort = explicit_effort
    elif switched_member:
        effort = m_cfg.get("effort") or scene_default_effort or ""
    else:
        effort = role_cfg.get("effort") or m_cfg.get("effort") or scene_default_effort or ""
    if effort and effort not in VALID_EFFORTS:
        raise TeamError(f"推理深度非法：{effort!r}", 1)
    return {
        "role": role_key or "CUSTOM",
        "engine": engine,
        "member": member,
        "model": model,
        "effort": effort,
    }


def add_member(
    name: str,
    kind: str,
    cmd: list[str],
    model: str = "",
    effort: str = "",
    env_file: str = "",
    short: str = "",
    label: str = "",
) -> dict[str, Any]:
    if not MEMBER_NAME_RE.fullmatch(name) or name in ("default", "none"):
        raise TeamError(f"成员名非法：{name!r}", 1)
    if kind not in VALID_KINDS:
        raise TeamError(f"不支持的接入方式：{kind!r}（可选：{', '.join(VALID_KINDS)}）", 1)
    if effort and effort not in VALID_EFFORTS:
        raise TeamError(f"推理深度非法：{effort!r}", 1)
    if not cmd:
        raise TeamError("必须提供启动命令", 1)
    resolved_cmd = [shutil.which(cmd[0]) or os.path.expanduser(cmd[0])] + cmd[1:]
    entry: dict[str, Any] = {
        "kind": kind,
        "cmd": resolved_cmd,
        "short": short or name,
        "label": label or name,
    }
    if model:
        entry["model"] = model
    if effort:
        entry["effort"] = effort
    if env_file:
        entry["env_file"] = env_file

    with file_lock(config_lock_path()):
        cfg = load_config(required=False)
        cfg["members"][name] = entry
        cfg["tested"].pop(name, None)
        save_config(cfg)
    return entry


def configure_role(
    role: str,
    member: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    engine: str | None = None,
    auto: bool = False,
) -> dict[str, Any]:
    role_key = role.upper()
    if role_key not in VALID_ROLES:
        raise TeamError(f"未知角色 {role!r}，可选：{', '.join(VALID_ROLES)}", 1)
    if effort and effort != "default" and effort not in VALID_EFFORTS:
        raise TeamError(f"推理深度非法：{effort!r}", 1)
    if auto and (member or engine or model is not None):
        raise TeamError("--auto 不能同时指定成员、引擎或模型。", 1)
    if engine and engine not in ("native", "cli"):
        raise TeamError(f"调度引擎非法：{engine!r}（可选：native, cli）", 1)
    with file_lock(config_lock_path()):
        cfg = load_config(required=False)
        if member and member not in cfg["members"]:
            raise TeamError(f"成员 {member!r} 不存在，现有：{', '.join(cfg['members'])}", 1)
        rc = cfg["roles"][role_key]
        if auto:
            defaults = default_roles_config()[role_key]
            rc.update({k: defaults[k] for k in ("member", "engine", "model")})
            rc.pop("pinned", None)
        if member or engine:
            chosen = member or rc["member"]
            if not member and chosen in ("antigravity", "antigravity-native"):
                chosen = "antigravity-native" if engine == "native" else "antigravity"
            if chosen not in cfg["members"]:
                raise TeamError(f"未安装 {chosen}，请先运行 setup。", 1)
            actual = "native" if cfg["members"][chosen].get("kind") == "native" else "cli"
            if engine and engine != actual:
                raise TeamError(f"成员 {chosen} 不支持 {engine} 引擎。", 1)
            if chosen != rc.get("member") and model is None:
                same_family = {chosen, rc.get("member")} == {"antigravity", "antigravity-native"}
                if not same_family or rc.get("model") == ROLE_DESCRIPTIONS[role_key]["default_model"]:
                    rc["model"] = ""
            rc.update(member=chosen, engine=actual, pinned=True)
        if model is not None:
            rc["model"] = "" if model == "default" else model
        if effort is not None:
            rc["effort"] = "" if effort == "default" else effort
        save_config(cfg)
        return dict(rc)


def default_mode_policy(settings: dict[str, Any]) -> tuple[str, bool]:
    policy = settings.get("default_mode", "auto")
    if policy not in VALID_MODE_POLICIES:
        raise TeamError(f"配置 default_mode 非法：{policy!r}", 1)
    return policy, policy == "light" and settings.get("default_mode_explicit") is not True


def set_default_mode(mode: str) -> None:
    if mode not in VALID_MODE_POLICIES:
        raise TeamError(f"未知协作模式：{mode!r}（可选：{', '.join(VALID_MODE_POLICIES)}）", 1)
    with file_lock(config_lock_path()):
        cfg = load_config(required=False)
        cfg["settings"]["default_mode"] = mode
        cfg["settings"]["default_mode_explicit"] = True
        save_config(cfg)
