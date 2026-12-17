---
name: agent-team
description: 多模型协作研发。用于邀请 GPT、Gemini、Claude 或 ACP 成员咨询、独立出方案、分工开发、交叉评审、复核修复、业务验收和恢复任务。支持“讨论后给我确认”“按方案执行”“交叉评审后交付”等自然语言请求。
---

主助手负责核实结论、分工、验收和对外汇报。遵守项目 AGENTS.md、DESIGN.md 和用户授权。提交、推送、发布、迁移、生产写入须另有明确授权。

## 先识别意图

- 单次咨询、方案、只读评审直接 `run ask|plan|review <目录> <任务>`。已有任务的评审/复核带原 `--task-id`。要求“待我确认”时，只核实和汇总方案、列出关键取舍，停在方案阶段。
- “按方案执行”沿用已确认结论和边界。分工明确就直接派发，用户要求协商时尽量在方案阶段完成。只有实质分歧或信息缺口才追加讨论。
- 续做先 `task resume <目录> <ID>`。新开发按显式要求、已保存策略和 [选档规则](references/workflow.md) 执行。`auto` 由主助手按风险选择 light、standard 或 full，简述原因。发现风险扩大用 `task upgrade-mode <目录> <ID> --to full --reason "..."`，禁止降档绕过验收。

## 运行入口

Windows 用本目录 `scripts/team.cmd` 或 `scripts/team.ps1`，其他平台用 `python3 scripts/team.py`。首次 `setup`，按需 `show`。仅在确有执行权限限制时报告阻塞。

- 未指派的 `ask`、`plan` 和未建档、未指定视角的单次 `review` 优先另一模型。用户点名用 `--to <成员>`，宿主误识别用 `--me codex|antigravity|claude`。按需指定 `--model`、`--effort`。保留明确偏好与原会话身份。详见 [角色与调度](references/roles.md)。
- 原生角色用 `prepare`，或直接使用 `run` 返回的已有 prep，切勿重复准备。由 Antigravity 原生独立子会话读取 prompt_path，评审禁用写工具（EnableWriteTools=false），再 `ingest <prep_path> <output_file> --session-id <真实会话ID>`。外部角色用 `run`。

## 开发与交付

1. 单次低风险修改可直接完成。进入开发、评审、修复闭环或可能升档时，**首次修改前**用 `task init <目录> --title ... --requirement ... --mode light|standard|full` 建档，后续复用 ID。自动选档附 `--mode-source pm_auto --mode-reason "..."`。明确要求交叉评审加 `--cross-review`。standard/full 登记可核验的 `--ac "AC-01|场景|预期|监控路径"`。
2. 无共享接口加 `--contract-scope none`，有上下游用 `shared` 并按 [契约规则](references/contracts.md) 同步。独立工作并行，冲突写入先按 [工作区规则](references/boundaries.md) 隔离，再串行整合。开发方执行专项自检，主助手统筹整合验证，等待期间推进其他独立工作。
3. 首次 `review` 使用独立只读会话。交叉评审由 PR 和 TR 各自 `--lens cross`。合并同根问题，核实阻塞项及本次回归。非阻塞优化与无关旧问题单列。提示 `needs_verify` 时无需全量重审。修复后标记 `fixed_pending_verify`，由原评审员 `verify --resume auto` 检查修复增量和关联回归。详见 [评审规则](references/review.md)。
4. 复用有效验证，按影响补测。standard/full 用 `task add-evidence` 登记真实证据，standard 无独立 QA 时 `task signoff-ac`，full 必须由全新 QA 会话 `accept`。按 [验收规则](references/acceptance.md) 执行。有任务档时交付前运行 `task check-complete` 和 `task report`。未通过如实报告缺口，不宣称完成。达到标准后及时交付。

[扩展与测试](references/extend.md)
