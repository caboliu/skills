# 动态协作模式与标准研发流程 (Workflow)

## 1. 三档执行模式与 `auto` 选档策略

`agent-team` 区分**选档策略**（`auto | light | standard | full`，用于全局配置与请求入口）与**实际执行模式**（`light | standard | full`，任务落盘后的确定性档位；`auto` 永不落盘为任务 `mode`）。

**解析优先级（CLI `task init` 与 Python `init_task()` 共用）**：
1. 显式传入 `--mode <light|standard|full>` → 直接采用（外部 `--mode-source` 仅接受 `explicit` 或 `pm_auto`，其中 `pm_auto` 须附带实际模式与非空 `--mode-reason`；`config` / `fallback` 仅由程序自动推导）。
2. 省略 `--mode` → 读取已保存配置 `settings.default_mode`：
   - 已保存 `full` 或通过 `team.py mode light` 显式确认的 `light` → **直接按该档位建档**；
   - 新安装默认 `auto`、显式传入 `--mode auto`、或旧版本未显式确认的遗留 `light` → 保守回退为 `standard`（遗留 `light` 同时向 `stderr` 提示确认命令，保持 `stdout` JSON 纯净）。

| 档位 | 适用场景 | 角色启用策略 | 任务记录 |
|---|---|---|---|
| `light` | 局部 Bug、小改动、文案调整、单次咨询或单次代码审查 | 主助手直接执行，按需调 1 个协作模型 | 纯咨询/评审免建档；涉及后续评审、修复或可能升档时在首次写入前建档 |
| `standard`（`auto`/旧配置回退默认） | 常规功能、普通前后端协作、单一模块开发 | 主助手兼 `FE`，`codex` 担 `BE`，独立会话评审，按风险开 `QA` | 标准 4 文件（`brief.md`、`contract.md`、`state.json`、`issues.json`） |
| `full` | ERP/MES/PMS 跨模块、库存/订单/资金、表结构改造、核心权限/事务/并发、原型同步、重要版本交付 | 主助手专职 `PM`，`FE`/`BE`/`PR`/`TR`/`QA` 全角色隔离（默认要求 `PR`/`TR` 双独立评审，亦兼容 Python API 显式指定的合法 `>=2` 独立评审角色对） | 完整记录 + 独立工作区 + 必须启用双评审与 `QA` |

### 1.1 用户未指定模式时的自动路由规则

1. **先判动作，再判档位**：如果用户只是提问（`ask`）、要方案（`plan`）或要求只读审查（`review`），直接执行对应只读动作；即便问题中出现“库存/资金/订单”字样，也不误扩展为 `full` 研发任务。
2. **与已保存全局策略的关系**：
   - 若用户全局配置已固定为非 `auto` 策略（例如 `team.py mode full`），`PM` 尊重该固定策略（不在固定 `full` 时私自降档）；若固定为 `light` 但代码核查命中 `full` 强风险条件，须暂停并请用户确认升档或缩小范围。
   - 当全局策略为 `auto`（默认）时，按下方六级优先级决策树自动选档，并在 `task init` 时传入判定结果与 `--mode-source pm_auto --mode-reason "..."`。
3. **六级优先级决策树**：
   1. **存在关联进行中任务** → 先 `task resume`，沿用原档位（若发现范围扩大再单向升档）。
   2. **明确只读动作** → 执行 `ask` / `plan` / `review`。
   3. **命中 `full` 强风险条件**（跨模块业务状态/数据一致性、库存/金额/资金/成本/结算/订单履约规则变化、数据库表结构/持久化迁移/历史数据兼容、核心权限/审批/事务/幂等/并发改造、严格原型同步或重要版本交付）→ **`full`**。
   4. **同时满足 `light` 全部条件**（范围局部明确、不改核心业务规则/库表/重要外部契约、无需跨模块联调、验证低成本）→ **`light`**（例：改库存页面错别字用 `light`，改一行库存扣减公式用 `full`）。
   5. **常规单模块或普通前后端开发** → **`standard`**。
   6. **影响面尚不确定** → 先只读调查或 `plan` 摸清上下游，再定档。
4. **告知与确认边界**：
   - 风险明确时，开工前用**一句话告知模式与原因**后直接推进（无需展示三档对比或每次要求回复确认）。
   - 仅在以下 4 种情况暂停请用户确认：**用户或配置限用 `light` 却命中 `full` 高风险**；涉及未授权操作（迁移/部署/提交/生产写入）；关键业务取舍未明；所需外部模型或独立 `QA` 不可用（严禁静默降级门禁）。

### 1.2 任务中途升档与禁止降档

- **已建档任务单向升档**：执行中发现风险超出初始判断时，运行：
  ```text
  team.py task upgrade-mode <folder> <task_id> --to <standard|full> --reason "<原因>" [--expected-mode <mode>] [--expected-mode-version <N>] [--dry-run]
  ```
  - 仅支持 `light → standard`、`light → full`、`standard → full`（同档重复调用幂等返回 `changed: false`；若顺带修复旧任务削弱门禁则持久化并标记 `repaired: true`，不虚增 `mode_version` 或历史）。
  - 升档自动递增 `mode_version` 并记入 `mode_history`（不连带递增 `requirement_version` / `contract.version`），按目标档位收紧契约、双评审与 `QA` 门禁，将旧 `passed` AC 标为 `stale`（保留底层有效原始证据可复用），重置正向 QA 验收标记，要求新档位完整 `review` 与独立 `accept` 使用全新隔离会话（禁止复用升档前旧会话）；同时按会话保留历史评审会话与快照供遗留问题 `verify --resume auto` 复核，保留全部未关闭问题、复核轮次预算与负向记录，并拦截升档前 `prepare` 或旧验收结果的跨版本重放。
- **未建档 `light` 升档**：若尚未改代码，直接以目标档位 `task init`；若已修改代码，须立即暂停继续修改，核实已有改动归属后建档并显式纳入首次评审范围，防止先前改动被当作任务前脏文件过滤。
- **禁止降档**：已建档任务**严禁降档**（`full → standard` / `* → light` 一律拒绝），防止通过降档绕过评审或 `QA`。若中途确认选档偏重，可精简非必要协调讨论，但不得削弱已生效门禁。

## 2. 从方案转入开发

- 只读的独立请求直接执行，不创建任务。已有任务继续使用原 ID。任何“先给我确认”都在方案汇总后结束，未经确认不启动开发。
- 批准后沿用已有方案。新任务首次写入前由主助手执行一次 task init。低风险闭环示例为 `task init . --title "筛选修复" --requirement "修复列表筛选" --mode light --cross-review --contract-scope none`。无须为它编造 AC 或接口。单次普通修正且无后续评审、无升档风险可免建档。
- 入口负责及时建档，裸 run 不会从自然语言自动推断任务。明确要求交叉评审应在建档时传 `--cross-review`，完成检查会验证 PR 和 TR 各自独立的 cross 记录，不能用普通 tech 或 product 评审替代。
- 方案明确后立即按职责分工。共享目录遵循读写互斥，有冲突的写入先隔离，独立文档、实现、专项检查和只读评审按依赖并行。不得以提速为由解除锁、跳过用户确认或略过 QA。

## 3. 完整模式 10 步编排

1. **建边界与基线**：`task init` 记录代码基线、L1–L4 边界、业务规则、AC 列表（含 `watch_scope`）与文件归属。
2. **双模型独立方案**（已确认的方案直接复用）：`PM/FE`（Gemini）与 `BE`（GPT `plan`）在隔离状态下独立分析，再由 `PM` 对照核实并定稿统一实施方案。
3. **涉及接口时定版**：`task contract` 生成 `v1` 接口契约，双方通过 `task adopt-contract` 确认采用版本。
4. **并行或分工开发**：高冲突风险时先 `workspace create` 隔离工作区；`FE`（原生 Subagent `prepare -> subagent -> ingest`）与 `BE`（`run implement`）并行开发并自检。
5. **串行整合与真实联调**：`workspace integrate` 检查归属与冲突并串行合入统一工作区（绝不自动提交/推送），启动环境执行真实前后端联调。
6. **独立专业与交叉评审**：`PR`（原生只读 Subagent：`product` / `cross` / `prototype`）与 `TR`（Codex `-s read-only`：`tech` / `cross` / `business`）输出符合 `schemas/review.json` 的结构化清单并自动入库。
7. **定点修复与针对性复核**：`PM` 核实问题真伪后分派原开发者修复；修复后通过 `verify` 恢复原评审会话增量复核（默认预算 2 轮）。
8. **验收执行与取证**：在授权环境运行 API / E2E / 浏览器 / 数据库核验，使用 `task add-evidence` 登记绑定代码快照与契约版本的证据。
9. **全新会话独立验收**：`QA`（`run accept`，严禁复用开发或评审会话）审阅原始需求、代码与证据，逐项输出 `schemas/acceptance.json`；证据不足则补充执行。
10. **确定性门禁与交付**：运行 `task check-complete` 与 `task report`，门禁通过后方可标记 `completed` 并向用户提交简洁交付报告。

## 4. 中断恢复

客户端重启、上下文压缩或次日续做时，首先运行 `task resume <folder> <task_id>`：程序自动对比当前工作区快照与基线，把受代码变更影响的 AC 标为 `stale`，列出未关闭问题与可恢复会话 ID，杜绝基于过期状态盲目继续。
