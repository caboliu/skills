"""Constants, defaults, and taxonomy definitions for Agent Team."""

from __future__ import annotations

import os
import re

VERSION = "1.1.0"

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
SCRIPTS_DIR = os.path.join(ROOT_DIR, "scripts")
SCENES_DIR = os.path.join(ROOT_DIR, "scenes")
SCHEMAS_DIR = os.path.join(ROOT_DIR, "schemas")
REFERENCES_DIR = os.path.join(ROOT_DIR, "references")
AGENTS_REGISTRY_PATH = os.path.join(ROOT_DIR, "agents.json")

ENV_CONFIG = "AGENT_TEAM_CONFIG"
ENV_DATA = "AGENT_TEAM_DATA"
ENV_TIMEOUT = "AGENT_TEAM_TIMEOUT"
ENV_RETRY_COOLDOWN = "AGENT_TEAM_RETRY_COOLDOWN"
ENV_HEARTBEAT = "AGENT_TEAM_HEARTBEAT"
ENV_SNAPSHOT_IGNORE_DIRS = "AGENT_TEAM_SNAPSHOT_IGNORE_DIRS"
ENV_SNAPSHOT_IGNORE_GLOBS = "AGENT_TEAM_SNAPSHOT_IGNORE_GLOBS"
RECURSION_MARK = "AGENT_TEAM_ACTIVE"

DEFAULT_CONFIG_PATH = os.path.expanduser("~/.config/agent-team/config.json")
DEFAULT_DATA_DIR = os.path.expanduser("~/.local/share/agent-team")

DEFAULT_TIMEOUT_MINUTES = 60.0
DEFAULT_RETRY_COOLDOWN_SECONDS = 300.0
DEFAULT_HEARTBEAT_SECONDS = 60.0
DEFAULT_REVIEW_VERIFY_BUDGET = 2
DEFAULT_MAX_PARALLEL = 3
SNAPSHOT_SCHEMA_VERSION = 2
LARGE_IGNORED_WARN_BYTES = 10_000_000
AUDIT_EXTERNALIZE_MAX_ENTRIES = 2_000
AUDIT_EXTERNALIZE_MAX_BYTES = 524_288
AUDIT_EXTERNALIZE_MAX_UNCOMPRESSED_BYTES = 64 * 1024 * 1024

MAX_INLINE_DIFF_BYTES = 60_000
MAX_CLI_PROMPT_BYTES = 20_000 if os.name == "nt" else 100_000
CMD_SPECIAL_RE = re.compile(r"[\r\n&|<>^%]")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
AUTH_ERROR_RE = re.compile(
    r"login|sign.?in|登录|authenticat|unauthori[sz]ed|api.?key|not logged in|expired token",
    re.I,
)

HOST_SESSION_VARS: tuple[str, ...] = (
    "ANTIGRAVITY_AGENT",
    "ANTIGRAVITY_CONVERSATION_ID",
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CODEX_THREAD_ID",
    "CODEX_CI",
    "CODEX_SANDBOX",
    "AGENT_CAST_ACTIVE",
)

SENSITIVE_ENV_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r".*_SECRET.*", re.I),
    re.compile(r".*_PASSWORD$", re.I),
    re.compile(r".*_PASSWD$", re.I),
    re.compile(r".*_PRIVATE_KEY.*", re.I),
    re.compile(r"^DATABASE_URL$", re.I),
    re.compile(r"^DB_PASS.*", re.I),
    re.compile(r"^AWS_SECRET_ACCESS_KEY$", re.I),
    re.compile(r"^AWS_SESSION_TOKEN$", re.I),
    re.compile(r"^STRIPE_SECRET.*", re.I),
    re.compile(r"^GITHUB_TOKEN$", re.I),
    re.compile(r"^GH_TOKEN$", re.I),
    re.compile(r"^NPM_TOKEN$", re.I),
    re.compile(r"^JWT_SECRET.*", re.I),
)

# Secret redaction patterns applied to diffs, logs, and evidence text.
SECRET_VALUE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\b(sk-[A-Za-z0-9_-]{20,})\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"(?i)\b(ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"(?i)\b(AIza[0-9A-Za-z_-]{30,})\b"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"(?i)\b(AKIA[0-9A-Z]{16})\b"), "[REDACTED_AWS_KEY]"),
    (
        re.compile(r"(?im)^([+\- \t]*(?:export[ \t]+)?[\"']?[A-Z0-9_]*(?:PASSWORD|SECRET|TOKEN|API_KEY|PRIVATE_KEY)[A-Z0-9_]*[\"']?[ \t]*[=:][ \t]*)([^\r\n]+)"),
        r"\1[REDACTED]",
    ),
    (
        re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{16,}"),
        r"\1[REDACTED_BEARER]",
    ),
    (
        re.compile(r"(?i)(--?(?:password|passwd|pwd|secret|token|api[-_]?key|auth[-_]?token|access[-_]?token|private[-_]?key)(?:\s*=\s*|\s+))(\"[^\"]*\"|'[^']*'|[^\s\"']+)"),
        r"\1[REDACTED]",
    ),
    (
        re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^:\s/@]+:)([^@\s/]+)(@)"),
        r"\1[REDACTED]\3",
    ),
    (
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
        "[REDACTED_PRIVATE_KEY_BLOCK]",
    ),
)

SENSITIVE_FILE_GLOBS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*id_rsa*",
    "*id_ed25519*",
    "*credentials*.json",
    "*secrets*.json",
    "*secrets*.yaml",
    "*secrets*.yml",
)

PROTECTED_AUDIT_FILE_GLOBS: tuple[str, ...] = (
    *SENSITIVE_FILE_GLOBS,
    "local.config",
    "*.secret",
    "*.secrets",
    "application-local.yml",
    "application-local.yaml",
    "application-local.properties",
    "application-dev.yml",
    "application-dev.yaml",
    "application-dev.properties",
)

VALID_KINDS: tuple[str, ...] = ("codex", "claude", "agy", "zcode", "openclaw", "acp", "native")
VALID_ACCESS: tuple[str, ...] = ("read", "write")
VALID_EFFORTS: tuple[str, ...] = ("", "none", "low", "medium", "high", "xhigh", "max")
VALID_MODES: tuple[str, ...] = ("light", "standard", "full")
VALID_MODE_POLICIES = ("auto", *VALID_MODES)
MODE_RANK = {"light": 1, "standard": 2, "full": 3}
CALLER_MODE_SOURCES = ("explicit", "pm_auto")
MODE_SOURCES = (*CALLER_MODE_SOURCES, "config", "fallback")
VALID_LENSES: tuple[str, ...] = ("tech", "product", "cross", "business", "prototype")
VALID_ROLES: tuple[str, ...] = ("PM", "FE", "BE", "PR", "TR", "QA")
VALID_SCENES: tuple[str, ...] = ("ask", "plan", "implement", "review", "verify", "accept")

ROLE_DESCRIPTIONS: dict[str, dict[str, str]] = {
    "PM": {
        "name": "项目负责人 (PM)",
        "default_engine": "native",
        "default_member": "antigravity-native",
        "default_model": "gemini-4-neon",
        "default_effort": "high",
        "duty": "用户沟通、需求整理、任务边界、契约协调、最终交付",
    },
    "FE": {
        "name": "产品及前端工程师 (FE)",
        "default_engine": "native",
        "default_member": "antigravity-native",
        "default_model": "gemini-4-neon",
        "default_effort": "high",
        "duty": "产品设计、UI、交互逻辑、前端开发与前端自检",
    },
    "BE": {
        "name": "技术架构及后端工程师 (BE)",
        "default_engine": "cli",
        "default_member": "codex",
        "default_model": "gpt-6.3-astra",
        "default_effort": "high",
        "duty": "技术架构、数据模型、核心业务规则、后端开发与测试",
    },
    "PR": {
        "name": "产品及前端评审员 (PR)",
        "default_engine": "native",
        "default_member": "antigravity-native",
        "default_model": "gemini-4-neon",
        "default_effort": "high",
        "duty": "独立新会话执行产品体验、前端质量及后端产品支持能力评审",
    },
    "TR": {
        "name": "技术及后端评审员 (TR)",
        "default_engine": "cli",
        "default_member": "codex",
        "default_model": "gpt-6.3-astra",
        "default_effort": "high",
        "duty": "独立新会话执行技术质量、数据一致性、并发安全及前端技术评审",
    },
    "QA": {
        "name": "独立业务验收员 (QA)",
        "default_engine": "cli",
        "default_member": "codex",
        "default_model": "gpt-6.3-astra",
        "default_effort": "high",
        "duty": "全新隔离会话从原始需求与运行证据出发逐项核验业务验收标准",
    },
}

TASK_PHASES: tuple[str, ...] = (
    "created",
    "analyzing",
    "planning",
    "developing",
    "integrating",
    "reviewing",
    "fixing",
    "accepting",
    "completed",
)

TASK_EXCEPTION_STATES: tuple[str, ...] = (
    "partial",
    "awaiting_auth",
    "awaiting_decision",
    "blocked_env",
    "failed",
    "paused",
)

ALL_TASK_STATES: tuple[str, ...] = TASK_PHASES + TASK_EXCEPTION_STATES

ISSUE_CATEGORIES: tuple[str, ...] = (
    "new_defect",
    "missing_requirement",
    "regression",
    "legacy_issue",
    "optimization",
    "false_positive",
    "needs_confirmation",
)

ISSUE_SEVERITIES: tuple[str, ...] = ("P0", "P1", "P2", "P3")
ISSUE_SCOPES: tuple[str, ...] = ("L1", "L2", "L3", "L4")
ISSUE_STATUSES: tuple[str, ...] = (
    "open",
    "fixed_pending_verify",
    "verified_closed",
    "false_positive",
    "out_of_scope",
    "needs_decision",
    "deferred",
    "reopened",
)

MEMBER_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")
SCENE_NAME_RE = re.compile(r"^[a-z][a-z0-9-]*$")
TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

SCENE_META_KEYS: frozenset[str] = frozenset(
    {
        "no",
        "name",
        "say",
        "gist",
        "when",
        "access",
        "exec",
        "effort",
        "prefer",
        "role",
        "max_rounds",
        "diff",
        "schema",
        "lenses",
        "task",
        "after",
        "isolate_from_dev",
    }
)
