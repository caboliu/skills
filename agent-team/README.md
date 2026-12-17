# Agent Team — 多模型协同研发 Skill

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

`agent-team` 是一个面向真实软件工程日常研发的**多模型协同研发 Skill**（基于 `agent-cast` 二次开发，独立仓库、独立配置、独立安装，无第三方 Python 依赖）。

用户只需要停留在单一 AI 客户端入口（默认 **Antigravity / Gemini 4 Neon**），由主助手统一协调 **Gemini** 与 **GPT（Codex / GPT 6.3 Astra）** 等多个独立角色，完成从需求边界、双模型方案分析、版本化接口契约、前后端协同开发、真实联调、多视角只读评审、定点修复复核到全新会话独立业务验收的完整闭环。

---

## V1.2.1 协作与配置

[新版操作手册（Markdown）](docs/Agent-Team操作手册.md) · [新版操作手册（PDF）](docs/Agent-Team操作手册.pdf)

1. 临时咨询或“先出方案等我确认”直接使用 ask、plan。批准后复用方案，开发方专项自检，主助手整合验证。详见 [工作流](references/workflow.md)。
2. 建档时要求双向交叉评审加 `--cross-review`。无共享接口加 `--contract-scope none`，有上下游用 `shared`。旧任务及未明确范围的 standard/full 保留双签。详见 [契约](references/contracts.md)。
3. 无指派的咨询、方案和单次评审优先另一模型。已建档或指定视角的评审保留专业分工。用 `--me` 指明宿主，`--to` 点名成员。推理深度跟随场景，已有显式偏好优先。复核预算按原评审角色和视角分别计算。
4. 源码目录执行 `python scripts/sync_skill.py --target "安装目录/agent-team"` 预览，可重复指定目标。确认差异后加 `--apply` 备份、安装和校验。只同步受管文件，保留用户配置和其他文件。失败时自动回滚本次写入，遇到并发修改保留现场并提示备份位置。

旧版配置先用 `setup` 查看哪些 high 会覆盖场景默认值。执行 `setup --migrate` 时先备份，只升级配置格式至 1.2。需要同时清除指定项时追加 `--reset-effort roles.BE` 等参数。用 `role PR --engine cli` 绑定 agy，`role PR --auto` 恢复自动调度。详见 [角色与调度](references/roles.md)。

## 核心特性

- **单一入口，混合调度**：Antigravity 主入口下，同系 Gemini 角色（`FE` / `PR`）优先使用原生 Subagent（真只读工具隔离、零冷启动），跨模型角色（`BE` / `TR` / `QA`）通过 Python 引擎调度 Codex / Claude / ACP CLI；统一走 `prepare -> execute -> ingest` 状态机。
- **双负责人与角色模型解耦**：Gemini 主责产品体验与整体协调，GPT 主责技术架构与业务数据正确性；六个逻辑角色（`PM` / `FE` / `BE` / `PR` / `TR` / `QA`）均可在配置中自由替换模型与推理深度。
- **自动选档与单向升档**：默认采用 `auto` 选档策略——用户直接描述需求即可，由 `PM` 先区分只读动作与开发风险并自动定档（`light` / `standard` / `full`，CLI 无上下文默认回退 `standard`）；执行中风险扩大时可通过 `task upgrade-mode` 单向升档，自动收紧门禁、保留历史审计与有效证据，严禁降档绕过评审或 `QA`。
- **六类任务边界 & L1–L4 评审分层**：明确区分本次新增缺陷、需求遗漏、关联回归与无关历史问题，不把历史问题或用户原有脏改动混入本次审查。
- **版本化接口契约**：记录契约版本演进（`v1 -> v2 -> ...`）与前后端各自采用版本，版本未对齐时完成门禁自动拦截。
- **分工具只读约束与工作区保护**：
  - Codex 只读评审启用原生 `-s read-only` + `--output-schema` + `--json`；
  - Claude 只读禁用写工具（`--disallowedTools Edit,Write,NotebookEdit`）；
  - ACP 客户端按策略拦截只读模式下的写入/执行/危险 Git 请求；
  - 隔离工作区（Git Worktree / 安全副本）支持脏依赖同步、归属白名单校验、冲突检测与串行安全合入（自动回滚保护，绝不自动 `commit`/`push`）。
- **结构化问题库 & 防无限评审**：
  - 评审（`review`）、复核（`verify`）、验收（`accept`）强制 JSON Schema 结构化输出并自动入库 `issues.json`；
  - 程序指纹辅助去重 + 模型语义核实；
  - 首轮全量、后续增量复核、复核新问题准入过滤、轮次预算与连续两轮无进展僵局熔断。
- **执行取证与独立裁决分离 + 确定性完成门禁**：
  - 真实运行证据绑定到 `AC-XX`、代码快照与契约版本，修复改动精准命中 `watch_scope` 时自动标 `stale`；
  - 最终状态由 Python 程序确定性计算（`task check-complete`），存在未关闭阻塞问题、未复核修复、未验证/失效 AC、契约不一致或会话未隔离时，严禁标记“已完成”。
- **Windows 一等公民兼容**：
  - 内置 `scripts/team.cmd` / `scripts/team.ps1`，自动跳过 Windows Store `WindowsApps\python.exe` 空壳定位真实 Python 3.11+（推荐 3.12+）；
  - 全链路无 BOM UTF-8 原子写入、`msvcrt` 文件锁、进程树清理（`taskkill /T /F`）与沙箱可读运行时附件投射（`.agent-team-runtime/`）。

---

## 目录结构

```text
agent-team/
├── SKILL.md                  # Skill 入口说明与混合调度规范
├── LICENSE                   # MIT 协议（保留原作者版权声明）
├── agents.json               # 内置 15 个 CLI / ACP 工具发现清单
├── agents/openai.yaml        # Codex Skill 元数据
├── scripts/
│   ├── team.py               # CLI 主入口
│   ├── team.cmd              # Windows CMD 自动寻址 Python 封装器
│   ├── team.ps1              # Windows PowerShell 自动寻址 Python 封装器
│   └── agent_team/           # 零依赖 Python 标准库核心包
│       ├── constants.py      # 常量、角色定义、敏感信息过滤规则
│       ├── errors.py         # 异常与退出码规范
│       ├── fs_utils.py       # UTF-8 原子写入、跨平台文件锁、脱敏与环境净化
│       ├── schema_utils.py   # 纯标准库 JSON Schema 校验与问题指纹
│       ├── config.py         # 独立配置、角色映射、全局/项目规则发现
│       ├── workspace.py      # 基线快照、范围 Diff、归属校验、Worktree 整合
│       ├── adapters.py       # Codex / Claude / agy / ACP / ZCode / OpenClaw 适配器
│       ├── scenes.py         # 6 核心场景 + 5 评审视角 + Context Pack 组装
│       ├── tasks.py          # 状态机、契约版本、问题生命周期、证据失效与完成门禁
│       └── bridge.py         # 原生 Subagent & CLI 统一两段式桥接（prepare/ingest）
├── scenes/                   # ask / plan / implement / review / verify / accept
├── schemas/                  # review.json / verify.json / acceptance.json
├── references/               # 角色、流程、边界、契约、评审、验收、扩展文档
├── docs/PHASE0-REPORT.md     # Windows 本机实测验证报告
└── tests/                    # 静态校验器 + 全量单元测试与回归测试
```

---

## 快速安装

### 方式一：克隆仓库并挂载到多客户端

```powershell
# 1. 克隆 skills 仓库（或直接使用本地工作目录）
git clone https://github.com/caboliu/skills.git "$env:USERPROFILE\.agents\skills-repo"

# 2. 挂载到 Antigravity（Windows 目录联接，无需管理员权限）
New-Item -ItemType Directory -Force "$env:USERPROFILE\.gemini\config\skills" | Out-Null
cmd /c mklink /J "$env:USERPROFILE\.gemini\config\skills\agent-team" "$env:USERPROFILE\.agents\skills-repo\agent-team"

# 3. 如需在 Codex 中同样使用，挂载到 Codex skills 目录
New-Item -ItemType Directory -Force "$env:USERPROFILE\.codex\skills" | Out-Null
cmd /c mklink /J "$env:USERPROFILE\.codex\skills\agent-team" "$env:USERPROFILE\.agents\skills-repo\agent-team"
```

> **与原版 `agent-cast` 共存提醒**：`agent-team` 使用完全独立的配置路径（`~/.config/agent-team/config.json`）和数据目录（`~/.local/share/agent-team/`），不会覆盖原版。但由于两者自然语言触发意图高度接近，建议在验证 `agent-team` 满足日常需要后，移除或停用原版 `agent-cast` 以避免误触发。

### 方式二：初始化与查看配置

```powershell
# Windows
.\scripts\team.cmd setup
.\scripts\team.cmd show

# macOS / Linux
python3 scripts/team.py setup
python3 scripts/team.py show
```

---

## 日常使用示例（自然语言直接开口，无需先记模式）

- **直接提需求（推荐，自动选档）**：
  > /agent-team 给采购单列表增加按供应商筛选和导出功能，顺便帮我确认一下会不会影响现有入库逻辑。
- **完整研发模式（显式指定或高风险自动触发）**：
  > 使用团队完整模式完成采购分批入库模块，你负责产品和前端，GPT 负责架构和后端，完成后做独立评审、修复和真实业务验收。
- **双模型独立出方案**：
  > 你和 GPT 分别分析这个需求，各自出方案后再对照整合成最终方案，暂时不要写代码。
- **独立只读代码/业务评审**：
  > 新开一个 GPT 只读会话，从 `business` 和 `tech` 视角独立评审本次开发改动，只审查不修改。
- **前后端交叉评审**：
  > 让你们两个交叉评审一下，重点检查接口契约、数量计算和状态流转有没有理解偏差。
- **原型一致性审查**：
  > 让 Gemini 对照原型图和 `DESIGN.md` 检查正式实现是否遗漏字段或交互状态。
- **增量复核与断点恢复**：
  > 让上次的评审员复核刚才修复的 BUG-001 和 BUG-002。
  > 继续昨天的采购模块任务，先核实工作区状态再接着把剩余问题处理完。

---

## 平台与工具兼容矩阵

| 工具 / 入口 | 优先级 | 接入方式 | 本机验证状态 |
|---|---|---|---|
| **Antigravity App (Gemini)** | P1 | 原生 Subagent + `prepare/ingest` 桥接 | 已在 Windows 实测通过（硬只读、独立会话） |
| **Codex CLI (GPT 6.3 Astra)** | P1 | `codex exec` (`-s read-only`, `--output-schema`, `--json`, `resume`) | 已在 Windows (`codex-cli 0.177.3`) 实测通过 |
| **Antigravity CLI (`agy`)** | P1 (反向调用) | `agy -p --output-format json --sandbox` | 适配器与测试已就绪；需本机安装独立 `agy` CLI 后启用 Codex 反向调 Gemini |
| **Claude Code CLI** | P2 | `claude -p --disallowedTools --json-schema` | Windows 已检测；只读工具禁用与 Schema 协议已适配 |
| **ACP 协议工具** (OpenCode / Gemini CLI / Qwen / Kimi / DeepSeek 等) | P3 | 内置策略受控 ACP JSON-RPC 客户端 | 协议与只读权限拦截已通过模拟测试；实机账号按需验证 |
| **ZCode / OpenClaw** | P3 | 无头单轮 CLI + 目录快照护栏 | 已保留兼容适配；标注不支持原生只读沙箱 |

详细实测数据见 [docs/PHASE0-REPORT.md](docs/PHASE0-REPORT.md)。

---

## 测试与静态校验

```powershell
# 静态结构、Schema、场景、链接与密钥扫描
C:\Users\caboliu\.local\bin\python3.12.exe tests\lint_agent_team.py

# 全量单元与集成测试（覆盖 AC-01 ~ AC-24）
C:\Users\caboliu\.local\bin\python3.12.exe -m unittest discover -s tests -p "test_*.py" -v
```

---

## 开源许可

本项目采用 [MIT License](LICENSE) 开源，部分底层调用思想衍生自 `agent-cast`（`khazix-skills`），已按协议完整保留原项目版权声明。
