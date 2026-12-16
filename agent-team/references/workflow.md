# 动态协作模式与标准研发流程 (Workflow)

## 1. 三档协作模式

| 档位 | 适用场景 | 角色启用策略 | 任务记录 |
|---|---|---|---|
| `light` | 局部 Bug、小改动、文案调整、单次咨询或单次代码审查 | 主助手直接执行，按需调 1 个协作模型 | 无需建任务目录 |
| `standard`（默认） | 常规功能、普通前后端协作、单一模块开发 | 主助手兼 `FE`，`codex` 担 `BE`，独立会话评审，按风险开 `QA` | 标准 4 文件（`brief.md`、`contract.md`、`state.json`、`issues.json`） |
| `full` | ERP/MES/PMS 跨模块、库存/订单/资金、表结构改造、原型同步、重要版本交付 | 主助手专职 `PM`，`FE`/`BE`/`PR`/`TR`/`QA` 全角色隔离 | 完整记录 + 独立工作区 + 必须启用 `QA` |

## 2. 完整模式 10 步编排

1. **建边界与基线**：`task init` 记录代码基线、L1–L4 边界、业务规则、AC 列表（含 `watch_scope`）与文件归属。
2. **双模型独立方案**：`PM/FE`（Gemini）与 `BE`（GPT `plan`）在隔离状态下独立分析，再由 `PM` 对照核实并定稿统一实施方案。
3. **契约版本定版**：`task contract` 生成 `v1` 接口契约，双方通过 `task adopt-contract` 确认采用版本。
4. **并行或分工开发**：高冲突风险时先 `workspace create` 隔离工作区；`FE`（原生 Subagent `prepare -> subagent -> ingest`）与 `BE`（`run implement`）并行开发并自检。
5. **串行整合与真实联调**：`workspace integrate` 检查归属与冲突并串行合入统一工作区（绝不自动提交/推送），启动环境执行真实前后端联调。
6. **独立专业与交叉评审**：`PR`（原生只读 Subagent：`product` / `cross` / `prototype`）与 `TR`（Codex `-s read-only`：`tech` / `cross` / `business`）输出符合 `schemas/review.json` 的结构化清单并自动入库。
7. **定点修复与针对性复核**：`PM` 核实问题真伪后分派原开发者修复；修复后通过 `verify` 恢复原评审会话增量复核（默认预算 2 轮）。
8. **验收执行与取证**：在授权环境运行 API / E2E / 浏览器 / 数据库核验，使用 `task add-evidence` 登记绑定代码快照与契约版本的证据。
9. **全新会话独立验收**：`QA`（`run accept`，严禁复用开发或评审会话）审阅原始需求、代码与证据，逐项输出 `schemas/acceptance.json`；证据不足则补充执行。
10. **确定性门禁与交付**：运行 `task check-complete` 与 `task report`，门禁通过后方可标记 `completed` 并向用户提交简洁交付报告。

## 3. 中断恢复

客户端重启、上下文压缩或次日续做时，首先运行 `task resume <folder> <task_id>`：程序自动对比当前工作区快照与基线，把受代码变更影响的 AC 标为 `stale`，列出未关闭问题与可恢复会话 ID，杜绝基于过期状态盲目继续。
