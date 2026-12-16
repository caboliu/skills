# Phase 0 本机环境技术可行性验证报告

- **验证时间**：2026-12-16
- **操作系统**：Windows (PowerShell 5.1)
- **工作区**：`d:\Workstation\01-products\skills\agent-team`

## 验证结果总览

| 验证项 | 结果 | 实测细节与工程结论 |
|---|---|---|
| Python 运行时 | 发现坑并已解决 | 系统 `PATH` 中的 `WindowsApps\python.exe` / `python3.exe` 为 Microsoft Store 空壳（退出码 9009）；真实 Python 为 `C:\Users\caboliu\.local\bin\python3.12.exe` (3.12.13) 与 `python3.11.exe`，且安装有 `uv.exe`。已通过 `scripts/team.cmd` 与 `scripts/team.ps1` 自动跳过 WindowsApps 空壳定位真实 Python。 |
| UTF-8 BOM 问题 | 发现坑并已解决 | PowerShell 5.1 `Set-Content -Encoding UTF8` 会写 BOM，导致 Rust/Serde（`codex-cli` `--output-schema`）报错 `expected value at line 1 column 1`。全链路读写统一由 Python 无 BOM UTF-8 执行。 |
| Antigravity 原生 Subagent | 通过 | `define_subagent(EnableWriteTools=False)` 创建独立只读子会话，获得独立 `conversationId`，完全无写入与命令工具，且可读取外部路径文件。 |
| Codex CLI (`0.177.3`) `-s read-only` | 通过（含重要边界） | 在常规项目目录下可正常读取源码，尝试创建文件被 Windows 沙箱硬拦截（`UnauthorizedAccessException / PermissionDenied`）。**关键边界**：`tempfile.mkdtemp()` 临时目录和工作区外目录会被只读沙箱拒绝读取，因此上下文与 Diff 必须优先通过 stdin 传入，超长附件投射到工作区内 `.agent-team-runtime/`（加入 `.git/info/exclude` 并在结束后清理）。 |
| Codex `--output-schema` + `--json` | 通过 | `codex exec` 与 `codex exec resume` 均严格遵守 Strict JSON Schema（要求 `additionalProperties: false` 且全部属性列入 `required`），`--json` JSONL 稳定输出 `thread.started.thread_id`。 |
| Codex `resume` 只读继承 | 通过 | `codex exec resume -c sandbox_mode="read-only" --output-schema ...` 正常运行，写文件尝试继续被拦截。 |
| 模型选择 (`gpt-6.3-astra`) | 通过 | 使用 `-m gpt-6.3-astra -c model_reasoning_effort="..."` 正常调用，不再依赖已弃用的 `-c model=...`。 |
| Claude CLI (`claude.exe`) | 已检测（冷启动较慢） | 位于 `~/.local/bin/claude.exe`，支持 `--disallowedTools`、`--allowedTools`、`--json-schema`、`--permission-mode`。单次 `--help` 冷启动约 14 秒，因此 `setup` 严禁同步探活未用工具。 |
| 独立 `agy` CLI | 本机未安装 | 本机安装了 Antigravity 桌面端，未安装独立 `agy` CLI。Antigravity 主入口通过原生 Subagent 完成 `Gemini-A/B` 协作；Codex 反向调用 Gemini（Phase 3）已预留完整 `agy` 适配器，安装 `agy` 后即插即用。 |
| 全局规范路径 | 发现双端差异 | 本机存在 `~/.codex/AGENTS.md`，不存在 `~/.gemini/GEMINI.md`。`agent-team` 自动扫描并把全局/项目规则路径统一纳入任务上下文，消除两端规则偏差。 |

## 对架构落地的直接指导

1. **统一入口封装**：`SKILL.md` 指导 Windows 优先调用 `scripts/team.cmd` / `scripts/team.ps1`（或明确 Python 3.9+），彻底规避 WindowsApps 空壳问题。
2. **混合调度桥接**：`team.py` 提供 `prepare` + `ingest` 两段式协议，让 Antigravity 原生 Subagent 与外部 CLI 适配器共享同一套快照、文件归属校验、JSON Schema 校验和问题库。
3. **沙箱可读附件**：超过 stdin 阈值的 Diff/证据文件统一投射到工作区内 `.agent-team-runtime/`，确保 Codex `-s read-only` 始终可读且不污染 Git。
