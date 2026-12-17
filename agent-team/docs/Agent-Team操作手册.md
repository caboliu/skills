# Agent Team 多模型协同研发插件操作手册

> **版本**：V1.2.1 | **适用对象**：新入职研发同学、首次使用 `agent-team` 的开发者、技术负责人
> **适用客户端**：Antigravity（默认主入口）、Codex、Claude Code 及 ACP 兼容工具  
> **系统要求**：Windows 10/11、macOS 或 Linux；Python 3.11+（推荐 3.12+，零第三方依赖）；Git

---

## 目录

1. [5 分钟认识 Agent Team](#一5-分钟认识-agent-team)
2. [环境准备与一句话安装（让 AI 帮你装）](#二环境准备与一句话安装让-ai-帮你装)
3. [核心概念速览（新手只需记住 4 件事）](#三核心概念速览新手只需记住-4-件事)
4. [9 个高频实战剧本（直接复制就能用）](#四9-个高频实战剧本直接复制就能用)
5. [日常协作最佳实践](#五日常协作最佳实践)
6. [常用配置与运维命令速查](#六常用配置与运维命令速查)
7. [常见问题排查（FAQ）](#七常见问题排查faq)
8. [附录：一页速查卡](#八附录一页速查卡)

---

## 一、5 分钟认识 Agent Team

### 1.1 它是什么？

`agent-team` 是一个**多模型协同研发 Skill**。你只需要停留在**一个** AI 编程客户端（默认 **Antigravity**）里，像对项目经理一样用自然语言提出需求，由主助手自动协调 **Gemini** 与 **GPT（Codex）** 等多个独立角色，完成以下全流程：

> **一句话总结**：一个操作入口、六个独立角色、统一任务边界、版本化接口契约、独立交叉评审、确定性业务验收。

```mermaid
flowchart TD
    U["用户<br/>提需求 · 业务拍板 · 最终授权"] --> PM["PM 主助手（Antigravity / Gemini）<br/>拆边界 · 管契约 · 调度 · 控门禁"]

    PM --> FE["FE 产品与前端开发<br/>Antigravity 原生 Subagent"]
    PM --> BE["BE 架构与后端开发<br/>Codex CLI（GPT）"]

    FE --> INT["工作区整合 & 真实联调取证"]
    BE --> INT

    INT --> PR["PR 产品/前端独立评审<br/>全新只读 Subagent"]
    INT --> TR["TR 技术/后端独立评审<br/>全新只读 Codex 会话"]

    PR --> FIX{"有阻塞问题？"}
    TR --> FIX
    FIX -->|是| DEV["原开发修复 + 原评审增量复核"]
    DEV --> FIX

    FIX -->|否| QA["QA 独立业务验收<br/>全新隔离 Codex 会话"]
    QA --> GATE["Python 确定性完成门禁<br/>check-complete"]
    GATE --> PM
    PM --> U
```

### 1.2 解决哪些日常研发痛点？

| 以前的做法 | 用了 `agent-team` 之后 |
|---|---|
| 在 Antigravity 和 Codex 之间反复切窗口、手动复制代码和需求 | 只跟当前主助手沟通，跨模型调度、上下文整理与会话管理全自动完成 |
| 前后端各干各的，接口字段改了没同步，联调一团糟 | 接口契约版本化（`v1 → v2`），前后端未确认同一版本无法通过完成门禁 |
| 自己写完自己审，存在共同盲区 | 正式评审和验收强制启用**未参与开发的全新只读会话** |
| 每次重审都冒出一堆无关历史问题，陷入无限评审 | 明确六类任务边界 + L1–L4 评审分层 + 首轮全量、后续增量复核 + 轮次预算 |
| AI 嘴上说“已完成”，实际没跑测试或改完代码没复测 | 必须提交真实运行证据并绑定代码快照；改代码后自动精准失效关联 AC 与评审 |
| 跨天或中断后要重新交代全部背景 | 任务状态、契约、问题库、证据与会话 ID 本地持久化，一句话断点恢复 |

---

## 二、环境准备与一句话安装（让 AI 帮你装）

### 2.1 前置检查

开始前请确认本机已具备：

1. **Python 3.11 或更高版本**（推荐 Python 3.12+；本项目纯 Python 标准库实现，**无需 `pip install`**）。
2. **Git**（用于拉取仓库、代码基线快照、范围 Diff 和隔离工作区 `git worktree`）。
3. **主客户端与协作 CLI**（按需登录对应账号）：
   - **Antigravity App**（默认主入口，内置 Gemini 原生 Subagent）
   - **Codex CLI**（默认负责架构、后端、技术评审与独立验收，需已完成 `codex` 登录）
   - **Antigravity CLI（`agy`）**（可选：如果你希望在 Codex 里反向调用 Gemini，需安装并登录 `agy`）
   - **Claude Code / OpenCode 等**（可选：按需扩展）

### 2.2 一句话让 AI 助手直接帮你安装

你**不需要手动敲命令行**，打开你正在使用的 AI 编程工具（Antigravity / Codex / Claude Code），把 GitHub 仓库地址和下面对应的提示词直接发给它，AI 会自动完成拉取、安装和初始化自检。

- **仓库地址**：`https://github.com/caboliu/skills`（插件位于仓库下的 `agent-team` 目录）

#### 方式 A：普通用户安装（推荐新手，最省心）

直接把下面这段话发给当前 AI 助手：

> `请帮我安装 agent-team 插件，GitHub 仓库地址是 https://github.com/caboliu/skills （插件在里面的 agent-team 子目录）。请安装到当前 AI 客户端的全局 skills 目录（如果我也会用 Codex，请一并装到 Codex 的全局 skills 目录）。注意：Windows 下顶层目录请保持为真实文件夹、不要把顶层整体做成 Junction，以确保能识别 /agent-team 斜杠命令。安装完成后请执行 setup 和 show 帮我完成初始化与环境自检，并把结果告诉我。`

#### 方式 B：开发者联动安装（仅联接的子目录自动更新）

如果你平时会在本地拉取仓库持续改插件源码，同样直接跟 AI 助手说一句即可（把路径换成你的本地仓库路径）：

> `请帮我以开发者联动方式安装 agent-team，仓库地址是 https://github.com/caboliu/skills ，我的本地目录在 <填你的本地路径>\agent-team 。请确保修改联接目录内的源码后插件立即生效，同时 Windows 下顶层 skills 目录保持真实文件夹（复制 SKILL.md、agents.json 等顶层文件，仅将 scripts/references/scenes/schemas/docs 子目录联接到本地仓库），保证 /agent-team 斜杠命令正常识别。装完后帮我执行 setup 和 show 验证。`

顶层文件仍需单独更新。独立安装使用源码中的 `scripts/sync_skill.py` 检查并同步，开发者联接目录不适用该脚本。

### 2.3 确认安装成功

AI 执行完初始化与自检（自动扫描本机已安装的 AI CLI 并生成独立配置 `~/.config/agent-team/config.json`）后，你会看到类似下面的反馈：

```text
Agent Team 1.2.1 | 当前宿主：antigravity | 默认模式策略：auto
无 PM 判定上下文时 CLI 回退模式：standard
配置路径：C:\Users\<你>\.config\agent-team\config.json
数据目录：C:\Users\<你>\.local\share\agent-team

【团队角色】
- PM / FE / PR -> antigravity-native (gemini-4-neon, 场景默认)
- BE / TR / QA -> codex (gpt-6.3-astra, 场景默认)
```

> **安装后只需注意 2 件事**：
> 1. 首次安装完成后请**新开一个 Antigravity 会话**（若输入 `/` 暂未刷新，重启一次客户端即可看到 `/agent-team`）。
> 2. 如果之前装过旧版 `agent-cast`，两者配置和数据目录完全独立互不覆盖，但触发词接近；直接跟 AI 说一句 **“帮我停用旧版 agent-cast，避免和 agent-team 误触发”** 即可。

---

## 三、核心概念速览（新手只需记住 4 件事）

你不需要背诵底层脚本命令，只要理解下面 4 张表，就能自如指挥整个 AI 研发团队。

### 3.1 六个逻辑角色（各司其职，开发与评审分离）

| 角色代号 | 角色名称 | 默认模型 / 引擎 | 核心职责 | 权限 |
|---|---|---|---|---|
| **PM** | 项目负责人 | Gemini（主会话） | 与你沟通、定义任务边界、契约同步、调度与最终交付 | 协调 |
| **FE** | 产品及前端工程师 | Gemini（原生 Subagent） | 产品交互、页面组件、前端业务逻辑与自检 | 可写前端目录 |
| **BE** | 技术架构及后端工程师 | GPT（Codex CLI） | 技术方案、数据模型、后端逻辑、SQL、事务与并发 | 可写后端目录 |
| **PR** | 产品及前端评审员 | Gemini（全新只读 Subagent） | 前端专业评审、原型一致性、后端产品体验交叉评审 | **严格只读** |
| **TR** | 技术及后端评审员 | GPT（全新只读 Codex） | 后端专业评审、数据/事务/权限、前端技术交叉评审 | **严格只读** |
| **QA** | 独立业务验收员 | GPT（全新隔离 Codex） | 从原始需求出发，核实代码与真实运行证据，逐项裁决 AC | **严格只读** |

> 角色和模型完全解耦：以后有新模型发布，只需改配置替换对应角色的模型，流程无需改动。

### 3.2 默认 `auto` 自动选档与三档执行模式

日常使用时**不需要先记或纠结选哪个模式**——新安装默认采用 **`auto` 自动选档策略**，你直接描述需求即可，由 `PM` 先区分“只读动作（咨询/方案/评审）”与“开发风险”，自动落到下面三档之一并在开工前**一句话告知**。若你在 CLI 中省略 `--mode`，系统按**已保存配置 `settings.default_mode`** 解析：已保存 `full` 或新确认的 `light` 直接按该档位建档；仅当配置为 `auto` 或旧版未显式确认的 `light` 时保守回退到 `standard`（旧版 `light` 会在 `stderr` 提示重新执行 `team.cmd mode light` 确认）。

| 模式 | 适用场景 | 团队组织方式 | 消耗 |
|---|---|---|---|
| **`light`（轻量）** | 局部 Bug、文案/样式微调、临时咨询、单次只读代码审查 | 主助手直接执行，按需调用另一个模型提供意见或评审（有升档可能的代码修改优先先建轻量档） | 低 |
| **`standard`（标准，`auto` 回退默认）** | 常规新功能、普通前后端协作、新增单个业务页面 | `PM` 兼任 `FE`、`codex` 负责 `BE`，独立评审 + 证据签核（高风险时开 `QA`） | 中 |
| **`full`（完整）** | 跨模块复杂业务（ERP/MES/PMS）、库存/订单/资金、改库、核心权限/事务/并发、原型同步、重要版本发版前验收 | `PM` 专职协调，6 个角色全隔离，必须执行双独立评审、交叉评审与 `QA` 全新会话验收 | 高 |

> **不知道选哪个 / 中途发现改大了怎么办？**
> - **直接提需求**：拿不准就别指定模式，交给 `PM` 判断；影响面不清时 `PM` 会先做只读调查或 `plan` 再定档。
> - **单向升档**：`light` / `standard` 做到一半发现要改表结构或跨模块时，可通过 `task upgrade-mode` 单向升到 `standard` / `full`（自动收紧门禁、保留历史问题与有效原始证据）；已建档任务禁止降档，防止规避评审或 `QA`。
> - **限档冲突保护**：如果你明确要求“只用轻量模式”，但代码核查命中 `full` 高风险，主助手会先暂停并向你说明风险，由你确认升档或缩小改动范围。

### 3.3 六个核心动作与五个评审视角

- **6 个核心动作**：
  - `ask`（咨询讨论） · `plan`（独立方案/方案核查） · `implement`（开发/修复）
  - `review`（独立只读评审） · `verify`（针对性增量复核） · `accept`（全新会话独立业务验收）
- **5 个评审视角（`review` 时可指定）**：
  - `tech`（技术/数据/并发/事务/权限） · `product`（产品流程/交互体验）
  - `cross`（前后端交叉契约与计算一致性） · `business`（完整业务规则与上下游链路）
  - `prototype`（对照原型图与 `DESIGN.md` 检查还原度，支持附截图）

### 3.4 确定性完成门禁与安全红线

`task check-complete` 会逐项检查交付条件。出现以下任一情况，系统会**强制拦截**并给出具体阻塞原因：

- 存在未整合的隔离工作区改动（含 Monorepo 同级目录改动或 Git 暂存区 `AD`/`AM`/`MM` 未同步内容）；
- `standard` / `full` 开发任务未定义验收条件（AC 数为 0）；
- 存在空白或缺少命令/附件佐证的虚假验收证据，或证据引用了不存在的编号；
- 前后端接口契约版本未对齐（例如后端升到 `v2`，前端还停留在 `v1`）；
- 存在未关闭的 `P0`/`P1` 或阻塞性缺陷，或复核/验收裁决为 `blocked` / `rework_needed` / `needs_more_evidence`；
- 评审或验收之后又改了代码，导致受监控范围（`watch_scope`）内的 AC 或对应专业评审自动变为 `stale` / `needs_verify`；
- 存在尚未结束或未释放的活跃写租约。

**绝对红线**：未经你明确授权，插件与所有 AI 角色**绝不自动执行** `git commit`、`git push`、对外发布或破坏性数据库变更。

---

## 四、9 个高频实战剧本（直接复制就能用）

日常使用时，在 Antigravity 会话中直接输入 **`/agent-team` + 你的需求**（无需提前指定档位，默认自动选档），或者直接用自然语言开口即可。

### 剧本 0：拿不准选哪个模式时（直接提需求，自动选档）

**直接这样发：**
> `/agent-team 给采购单列表增加按供应商筛选和导出功能，顺便确认一下会不会影响现有入库逻辑。`

**接下来会自动发生什么：**
1. 主助手先只读核查影响面，判定属于常规前后端功能（`standard`）还是涉及核心库存一致性的高风险改动（`full`），用一句话告知你档位后直接开工。
2. 如推进中发现实际影响超出预期，主助手通过 `task upgrade-mode` 单向升档并补齐对应评审与 `QA` 门禁。

---

### 剧本 1：常规前后端功能开发（`standard` 模式）

**直接这样发：**
> `/agent-team 用标准模式开发「采购分批入库」功能：支持多次入库、实时扣减剩余可入库数量、超量时给出明确提示。请先明确验收标准和接口契约，前后端分工开发、联调、独立评审并完成验收。`

**接下来会自动发生什么：**
1. 主助手整理任务边界、AC 验收标准和接口契约（`v1`）。
2. 前端与后端按契约各自实现并自检。
3. 跑通真实联调并登记运行证据（单测 / 接口 / 页面验证日志）。
4. 独立评审员只读审查，通过后签核 AC 并跑 `check-complete` 汇总交付给你。

---

### 剧本 2：核心高风险业务全流程（`full` 完整模式）

**适用**：库存、订单、财务金额、状态机改造、跨模块联动、改表结构。

**直接这样发：**
> `/agent-team 用完整模式完成库存扣减与分批入库重构：先让 Gemini 和 GPT 分别独立出方案再对照统一；定好接口契约后，用隔离工作区并行开发、串行整合联调；做双模型专业独立评审与前后端交叉评审，修完所有阻塞问题后新开 QA 会话独立验收。不要自动提交代码。`

**你只需要做**：在方案存在业务取舍时拍板，在最终验收报告出来后确认是否提交代码。

---

### 剧本 3：双模型独立出方案（只出方案，不写代码）

**直接这样发：**
> `/agent-team 你和 GPT 分别独立分析一下「多仓库调拨单审批流」的需求，不要提前参考对方结论，各自输出产品方案和技术架构方案，再汇总差异和风险点给我确认，暂时不要写代码。`

---

### 剧本 4：独立只读代码评审 / 交叉评审 / 对照原型检查

- **后端技术独立评审**：
  > `/agent-team 新开一个 GPT 独立只读会话，从 tech 和 business 视角评审刚才的后端改动，重点看事务一致性、并发重复提交和租户权限隔离。`
- **前后端交叉评审**：
  > `/agent-team 做一次前后端交叉评审：GPT 检查前端数量/金额计算、异常和契约一致性；Gemini 检查后端接口能否完整支撑页面交互流程。`
- **对照原型图检查还原度**：
  > `/agent-team 对照原型图 docs/prototype-inbound.png 和项目 DESIGN.md，从 prototype 视角只读检查当前入库页是否遗漏字段、状态或交互提示。`

---

### 剧本 5：修完缺陷后的定点增量复核（防无限评审）

**直接这样发：**
> `/agent-team BUG-001 和 BUG-002 已经按要求修复并通过单测了，请恢复原评审会话做针对性增量复核，只核对修复完整性和本次修改引入的关联回归，不要扩大到无关旧模块。`

---

### 剧本 6：全新会话独立业务验收

**直接这样发：**
> `/agent-team 用全新隔离的 QA 会话执行独立业务验收，对照原始需求、当前代码和实测证据逐项给出 AC 通过结论；如果证据不够充分请直接列出需要补测的场景。`

---

### 剧本 7：跨天继续 / 断点恢复 / 查询协作进度

**直接这样发：**
> `/agent-team 继续昨天的采购入库任务，先查一下当前进度、未关闭的缺陷、代码是否有新变化导致旧验收失效，然后把剩余阻塞项收尾。`

---

### 剧本 8：在 Codex 中反向调用 Gemini

如果你习惯以 **Codex** 作为主入口，在安装了 `agy` CLI 并登录后，在 Codex 里直接发：
> `$agent-team 让 Gemini 从产品体验和前端交互视角，独立只读评审这份接口契约和页面设计方案。`

---

## 五、日常协作最佳实践

1. **提需求时说清 3 件事，减少返工**
   - **明确边界**：本次要做什么、**明确不改哪些旧模块**（例如“不动原有销售导出模块”）。
   - **业务规则**：关键计算公式、状态流转、异常拦截口径（例如“超量入库直接拒绝，不允许负库存”）。
   - **项目规范**：如果项目里有 `AGENTS.md`、`DESIGN.md` 或 OpenAPI 文档，主助手会自动继承，无需你反复粘贴。
2. **明确区分“真验证”和“嘴上通过”**
   - 优先要求主助手在真实环境跑单测、接口测试、数据库核验或页面操作，并将真实命令或输出日志登记为验收证据。
   - 记住：仅“编译通过”或“Mock 数据通过”不能代替真实业务联调。
3. **同目录并行开发的正确姿势**
   - 如果多个写入任务要在**同一个目录**并发改代码，系统会默认**串行加锁（RWLock）**，避免互相覆盖或把前端改动误判成后端越权。
   - 需要前后端真正同时写代码时，只需说一句：**“前后端分别开隔离工作区并行开发，写完再串行整合”**。
4. **评审后又改了代码怎么办？**
   - 改了 `backend/**` 时，系统只会把监控 `backend/**` 的 AC 和后端相关评审标为过期，**无关的前端 AC 和产品评审保持有效**，只需针对受影响范围补测和增量复核，无需全盘重来。

---

## 六、常用配置与运维命令速查

> 日常操作你都可以**直接用自然语言让主助手帮你执行**；下面的命令仅作进阶查阅或排障参考。  
> Windows 入口：`<skill目录>\scripts\team.cmd`（macOS/Linux：`python3 <skill目录>/scripts/team.py`）。

### 6.1 配置与成员管理

| 目的 | 自然语言说法 | 对应 CLI 命令 |
|---|---|---|
| 初始化配置 | “帮我初始化 agent-team” | `team.cmd setup` |
| 查看成员/角色/模式 | “看看 agent-team 当前配置” | `team.cmd show` |
| 切换默认协作策略 | “把默认策略改成 auto / full” | `team.cmd mode <auto\|light\|standard\|full>` |
| 更换某角色的模型 | “把后端 BE 换成 claude” | `team.cmd role BE --member claude --effort high` |
| 探活某个外部 CLI | “测一下 codex 能不能调通” | `team.cmd test codex` |
| 查看可用模型清单 | “查一下 codex 有哪些模型” | `team.cmd models codex` |

#### 恢复自动调度

- `team.cmd role BE --model default` 清除角色模型覆盖，保留成员偏好和已有绑定。
- `team.cmd role PR --engine cli` 绑定外部 agy。改用 `--engine native` 则绑定 Antigravity 原生引擎。成员与引擎须兼容。
- `team.cmd role PR --auto` 恢复默认成员、模型和引擎，保留推理深度。旧版因修改模型而意外锁定角色时也可用此命令恢复。

#### 从 1.1 配置升级

先用 `team.cmd setup` 查看覆盖场景默认值的 high。使用 `team.cmd setup --migrate` 会在原配置旁生成 `config.json.<时间戳>.bak`，保留已有偏好并升级配置格式至 1.2。程序版本为 1.2.1。

如需在迁移时清除指定的 high，用下面的命令代替上述迁移命令。未点名的项保持不变。

```powershell
team.cmd setup --migrate --reset-effort roles.BE --reset-effort members.codex
```

### 6.2 任务、契约、证据与工作区管理

V1.2.1 下单次咨询、方案和独立只读评审可直接调用。进入开发与评审闭环时，首次修改前建档，后续带原任务 ID。举例：

```powershell
.\scripts\team.cmd task init . --mode light --contract-scope none --cross-review --title "修复筛选" --requirement "清空筛选后恢复列表"
```

- `--cross-review` 要求 PR、TR 独立执行 cross 评审。针对性复核按角色和视角各有两轮默认预算。满足要求即可结束，非阻塞建议单独记录。
- 无共享接口用 none，涉及接口用 shared，重复指定 `--contract-role` 可设置至少两个参与方。详见 [契约](../references/contracts.md)。
- 未指派的咨询、方案和无任务、无视角的单次评审优先选择另一模型。已建档评审保留角色分工。系统自动识别宿主，误识别时使用 `--me codex` 或 `--me antigravity`。新配置下 ask、verify、已建档 light 的 implement 默认 medium，其余 high。角色及成员已有偏好优先。
- 开发方执行专项自检，整合后由主助手统一安排全量验证。有效结果可共享，不能只凭快照一致推断测试仍然有效。交付报告分别显示自然经过时间、外部 CLI 和调用前后审计快照耗时。


| 目的 | 对应 CLI 命令 |
|---|---|
| 查看当前项目任务列表 | `team.cmd task list <项目目录>` |
| 查看任务状态与阻塞项 | `team.cmd task status <项目目录> <TASK-001>` |
| 断点恢复核查 | `team.cmd task resume <项目目录> <TASK-001>` |
| 任务中途单向升档 | `team.cmd task upgrade-mode <项目目录> <TASK-001> --to full --reason "涉及库存与订单一致性" [--dry-run]` |
| 补录验收条件（0-AC 恢复） | `team.cmd task add-ac <项目目录> <TASK-001> --ac "AC-01\|场景\|预期\|backend/**"` |
| 登记真实运行证据 | `team.cmd task add-evidence <项目目录> <TASK-001> --ac AC-01 --kind unit_test --summary "6/6通过" --command "pytest"` |
| Standard 模式签核 AC | `team.cmd task signoff-ac <项目目录> <TASK-001> --ac AC-01 --reviewer TR --evidence EV-001` |
| 运行确定性完成门禁 | `team.cmd task check-complete <项目目录> <TASK-001>` |
| 生成交付报告 | `team.cmd task report <项目目录> <TASK-001>` |
| 创建 / 整合 / 清理隔离工作区 | `team.cmd workspace create\|integrate\|cleanup <项目目录> <TASK-001> <FE\|BE>` |
| 放弃未整合工作区（需说明） | `team.cmd workspace cleanup <项目目录> <TASK-001> <角色> --discard-unintegrated --note "放弃原因"` |
| 释放异常中断残留的读写租约 | `team.cmd task release-write-lock <项目目录> <TASK-001\|-> <run_id> --note "中断核实说明"` |

---

## 七、常见问题排查（FAQ）

### Q1：在 Antigravity 输入 `/` 看不到 `/agent-team`？
1. 检查 `~/.gemini/config/skills/agent-team` 是否为**真实目录**（不是 Windows Junction），且目录内直接包含真实文件 `SKILL.md`。
2. **新开一个会话**，或重启一次 Antigravity 刷新斜杠命令缓存。
3. 即使不打 `/`，直接说“用团队协作模式……”同样会自动触发 `agent-team`。

### Q2：Windows 上执行脚本提示找不到 Python 或跳出微软商店？
- 原因是系统 `PATH` 里排在前面的是 `WindowsApps\python.exe` 空壳。
- 请务必使用内置的 `scripts\team.cmd` 或 `scripts\team.ps1`（会自动跳过 `WindowsApps` 定位本机真实 Python 3.11+/3.12+，并准确透传退出码）。

### Q3：`check-complete` 拦下了，常见阻塞原因怎么解？

| 门禁报错关键词 | 含义与处理方法 |
|---|---|
| `隔离工作区 XX 存在未整合修改` | 隔离工作区里有未合回主仓的代码，先执行 `workspace integrate`（或确认废弃时加 `--discard-unintegrated --note "..."`） |
| `开发任务必须定义至少一条可核验的验收标准` | 用 `task add-ac` 补录至少一条 AC，再取证验收 |
| `拒绝登记无效/空白验收证据` | 证据摘要不能为空，且非 `manual` 证据必须填写实跑的 `--command` 或 `--artifact` 路径 |
| `需针对性增量复核` / `AC 状态为 stale` | 评审或验收后又改了代码，只需针对受影响范围补跑验证并让原评审员增量复核即可 |
| `存在尚未入库或释放的活跃写入运行` | 某个写入任务正在执行，或上次进程异常中断；确认进程已退出后执行 `task release-write-lock` 释放（无任务号的独立运行传 `-`） |
| `契约版本未对齐` | 让落后的一方按最新契约同步代码后重新确认契约版本 |

### Q4：任务中途断网、电脑重启或某个子助手崩溃了怎么办？
- 所有任务状态、契约、问题库和证据均持久化在 `~/.local/share/agent-team/projects/<项目>/tasks/<TASK-ID>/`。
- 重新打开会话说一句：**“继续 `<TASK-ID>` 任务，先做断点恢复核查”**；主助手会自动检测磁盘最新代码变化、清理异常租约并从断点接着推进。

### Q5：为什么报告里有时显示 `model: gpt-6.3-astra (unverified)`？
- 部分 CLI（如当前版本的 Codex CLI / `agy` CLI）在 JSON 输出流里未显式回传服务端实际执行的模型名。为坚持**不伪造证据**原则，程序诚实标注 `(unverified)`，不影响正常功能。

#### 已绑定的成员不可用怎么办？

派发前会检查命令路径、最近一次探测结果与冷却状态。请先检查安装、登录及权限，再执行 `team.cmd test antigravity` 或 `team.cmd test codex`。指定成员和续聊会话不能静默换人。

### Q6：如何升级或临时停用 `agent-team`？
- **升级**：直接对当前 AI 助手说 **“帮我从 `https://github.com/caboliu/skills` 拉取最新版的 `agent-team` 并更新已安装的插件”**（配置文件和历史任务存放在用户数据目录，升级不会丢失任何历史记录）。
- **临时停用**：直接对 AI 助手说 **“帮我临时停用 `agent-team` 插件”**（移出全局 `skills/` 目录即可，需要时再移回）。

---

## 八、附录：一页速查卡

| 你想做的事 | 直接对主助手说 |
|---|---|
| 日常功能开发 | `/agent-team 用标准模式开发 XXX，先定契约和 AC，完成后联调评审验收` |
| 核心/高风险开发 | `/agent-team 用完整模式开发 XXX：双模型先出方案，隔离开发，双评审+交叉评审，最后新开 QA 独立验收` |
| 只讨论/出方案 | `/agent-team 你和 GPT 分别独立出方案再对照，先别改代码` |
| 独立只读代码评审 | `/agent-team 新开一个 GPT 只读评审刚才的改动，视角 tech + business` |
| 前后端交叉评审 | `/agent-team 做一次前后端交叉评审，检查契约、计算和交互覆盖` |
| 对照原型检查 | `/agent-team 对照原型图 <路径> 和 DESIGN.md 做 prototype 视角检查` |
| 修后增量复核 | `/agent-team 恢复原评审会话增量复核 BUG-001，确认无回归` |
| 独立业务验收 | `/agent-team 用全新会话做独立业务验收，逐项核实 AC 和运行证据` |
| 断点继续/查进度 | `/agent-team 查一下当前协作进度，继续把剩余阻塞项收尾` |

**CLI 退出码含义**：`0` = 命令执行成功（注：`task upgrade-mode` / `--dry-run` 成功执行时即使返回 `can_complete=false` 仍退出 `0`，需查看返回 JSON 中的 `changed` / `repaired` / `dry_run` / `can_complete` / `required_actions`） · `1` = 参数/规则/权限错误（含非法降档、空 `--reason`、矛盾 `--mode-source`） · `2` = 外部工具/环境异常、CLI 缺少必填参数、或并发冲突（如 `--expected-mode-version` 过期、活跃读写租约阻塞） · `3` = 完成门禁（`check-complete`）未通过、护栏审计失败或工作区存在合并冲突（正常业务阻断）。

> 更多架构细节与规范文档请参阅：[SKILL.md](../SKILL.md) · [DESIGN-V1.1.md](DESIGN-V1.1.md) · [roles.md](../references/roles.md) · [workflow.md](../references/workflow.md) · [boundaries.md](../references/boundaries.md) · [review.md](../references/review.md) · [acceptance.md](../references/acceptance.md)
