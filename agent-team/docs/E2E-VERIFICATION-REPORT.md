# Agent Team 真实多模型端到端验证报告 (V1.1)

- **验证时间**：2026-12-16
- **操作系统**：Windows (PowerShell 5.1 + `team.cmd`)
- **测试案例**：采购分批入库全链路（`full` 模式，含 `AC-01` 分批入库与超量拦截、`AC-02` 幂等防重复提交、`AC-03` 前端非负展示、`legacy/sales_export.py` L4 排除范围）

## 一、真实执行过程与角色会话记录

| 阶段 | 角色 | 引擎 / 工具 | 请求模型 | 核实模型 | 真实会话 ID | 实测结果 |
|---|---|---|---|---|---|---|
| 初始门禁检查 | — | `team.cmd` | — | — | — | 未完成时正确返回退出码 `3` |
| 隔离 Worktree 后端开发 | `BE` | Codex CLI (`workspace-write`) | `gpt-6.3-astra` | `unverified` | `01a27f33-bcb5-7973-a528-dbdff65ee201` | 通过 `.agent-team-worktree.json` 自动关联原任务 `TASK-001`，实现 `backend/receipt.py` 与 `tests/test_receipt.py` 并无冲突串行整合回主目录 |
| 前端开发 | `FE` | Antigravity 原生桥接 | `gemini-4-neon` | `gemini-4-neon` | `ag-fe-e2e-001` | 实现 `frontend/receipt.ts` 并对齐契约 v1 |
| 产品与前端独立评审 | `PR` | Antigravity 原生只读 Subagent (`EnableWriteTools=false`) | `gemini-4-neon` | `gemini-4-neon` | `3aba89a0-da9c-439d-ae97-00c46b2dddce` | 严格只读通过，二次重复 `ingest` 实证 `run_id` 幂等未重复入库 |
| 技术独立只读评审 | `TR` | Codex CLI (`-s read-only`, `--output-schema`) | `gpt-6.3-astra` | `unverified` | `01a27f35-e3f7-79c3-934c-a23a3689063e` | 检出真实并发原子性缺陷 `BUG-001`（P1），严守 L4 排除边界 |
| 首次修复受阻 & 护栏验证 | `TR` / `QA` | Codex CLI (`verify` + `accept`) | `gpt-6.3-astra` | `unverified` | `TR`: `01a27f35-...` / `QA`: `01a27f39-...` | 暴露旧工作树会话跨目录续聊受限问题；`TR` 判 `rework_needed`、`QA` 核对真实日志 `EV-001` 揪出摘要不符判 `needs_more_evidence`，门禁正确拦下并返回退出码 `3` |
| 主目录真实修复 | `BE` | Codex CLI（新会话自动切换机制修复后） | `gpt-6.3-astra` | `unverified` | `01a27f3a-ab19-70b2-9ac0-dd082585e599` | 为 `PurchaseOrder` 增加 `threading.Lock` 原子加锁，补充两项 `threading.Barrier` 并发单测，实跑 6/6 全通过 |
| 真实运行取证 | `PM` | Python `unittest` + `node` | — | — | — | 落盘 `evidence/be_unittest_v2.log`（`EV-003`）与 `evidence/fe_check_v2.log`（`EV-004`） |
| 增量复核（第 2 轮） | `TR` | Codex CLI (`--resume auto`) | `gpt-6.3-astra` | `unverified` | `01a27f35-e3f7-79c3-934c-a23a3689063e` | 自动附带最新修复增量 Diff 与 `EV-003`，复核通过关闭 `BUG-001` 与 `BUG-004` |
| 独立业务验收 | `QA` | Codex CLI（全新隔离会话） | `gpt-6.3-astra` | `unverified` | `01a27f3c-e37a-7830-8047-ecbc24f0499c` | 自动收到原始需求 `REAL_E2E_REQ_2026` 与可读证据文件，3/3 AC 全部裁决 `passed`，`verdict=accepted` |
| 最终完成门禁 | — | `team.cmd task check-complete` | — | — | — | 退出码 `0`，交付结论 `已完成`，状态流转 `completed` |
| 验收后改代码实时失效 | — | `team.cmd task check-complete` + `resume` | — | — | — | 修改 `frontend/receipt.ts` 后无需先跑 `resume`，`check-complete` 立即返回退出码 `3`，精准仅将 `AC-03` 标为 `stale`，`AC-01`/`AC-02` 保持有效 |

## 二、自动化校验与回归测试

- 静态校验 `tests/lint_agent_team.py`：通过（语法、无 BOM UTF-8、`agents.json`、Strict JSON Schema、场景、链接、密钥扫描）
- 核心单元测试 `tests/test_agent_team.py`：10/10 通过
- 异常反例与并发回归测试 `tests/test_regressions_v11.py`：21/21 通过（覆盖 T01–T21，含 6 线程并发入库、`team.cmd` 退出码、`EV-404` 假证据拦截、`blocked`/`needs_more_evidence` 阻断、只读违权作废、同文件预存修改剥离、跨目录可写会话切换等）

## 三、实机边界与已知限制说明

- **Codex 反向调用 Gemini（`agy` CLI `1.5.32`）已在本机实测通过**：通过 `team.cmd setup` 自动发现并注册 `antigravity (agy)` 成员（默认角色仍保留 `antigravity-native`，仅显式指定 `--to antigravity` 或配置 `engine="cli"` 时走 `agy` CLI）。实机执行 `team.cmd run ask ... --to antigravity --json` 与 `--resume` 续聊均成功（详见第四节）。
- Codex CLI `0.177.3` 与 `agy` CLI `1.5.32` 在 JSON 事件流中均未显式回传实际模型名，故记录中诚实标注 `reported_model=""` / `unverified`，未将请求模型冒充为已核实模型。

## 四、第二轮 6 项专项修复、双版本兼容、实机 `agy` 反向验证与交叉评审闭环（2026-12-16）

- **分工协作**：经 Gemini 与 GPT 预对齐（`codex:01a27fa8-caf8-7150-b007-e0b843f541c9`），由 Gemini 执行全部 6 项定点修复及回归测试补齐，随后由 GPT 通过多轮独立只读对抗复核（`codex:01a27fb8-b30d-7141-8c2d-cb10643f6e58`、`codex:01a27fe8-6cac-7802-91d2-116500ceadbe`、`codex:01a28009-04a4-7760-a037-6b45bff463e2`、`codex:01a2801a-c742-7a71-aa7a-2c2e338795ef`、`codex:01a28021-7fa5-71a1-951c-4dab24438ad6`、`codex:01a28029-3a37-7f32-bd0c-ef5da49eac8e`）逐轮检出并收口所有 High/Medium 边界缺陷，最终终核裁决 **`PASS`**。
- **6 项专项修复与扩展加固**：
  1. **P0 隔离工作区未整合阻断**：跟踪 `last_integrated_snapshot` 与 Monorepo `last_integrated_root_snapshot`（仅更新已整合子目录前缀，不吞没同级目录未整合修改），拦截 Git 暂存区与工作树不一致（`AD`/`AM`/`MM`），阻断完成与普通 `cleanup`，支持 `--discard-unintegrated --note` 审计清除及冲突同步清理。
  2. **P1 标准模式 0-AC 阻断**：`standard` / `full` 开发任务强制 `ac_total >= 1`（`light` 不受影响），新增 `task add-ac` CLI 恢复入口并共用严格 `_normalize_ac_item` 校验（拒绝裸字符串 `watch_scope`、显式 JSON `null` 与空白描述）。
  3. **P1 空白/无佐证验收证据拦截**：在 `add-evidence` 登记与完成门禁双处强制校验非空字符串类型，非 `manual` 证据必须具备 `command` 或 `artifact_path`。
  4. **P1 共享工作区全局 RWLock 互斥**：以 `data_dir()/dir_leases.json`（锁序严格遵循 `dir_leases_lock -> project_lock -> task_lock`）统一管理物理目录读写租约，覆盖跨任务、无 `task_id` 独立运行、跨 `--project-dir`、`workspace integrate/cleanup` 与旧版 `projects/*/active_write_leases.json` 无缝安全迁移；支持 `task release-write-lock <folder> <task_id|-> <run_id> --note` 可审计释放与读写撤销防迟到入库。
  5. **P1 专业评审按修改范围绑定最新代码**：`review_records` 按 `(role, lens, ownership)` 精确失效（与 AC `watch_scope` 解耦，无关 AC 保持 `passed`），按角色视角独立维护 `verify_verdicts_by_role` 与旧任务安全回填，仅在原会话、无未检查项、无漂移且无新增阻塞问题 `all_verified` 时推进评审快照并恢复 `valid`。
  6. **P2 Python 3.11+ 兼容 & Windows 子目录 Git 差异**：以 `is_junction` / `rmtree_safe` 替换 3.12 专属 API，文档与启动脚本统一对齐 `Python 3.11+`（推荐 `3.12+`）；修复无提交 Git 仓库（`No commits yet`）与 Windows 子目录 `/dev/null` 差异收集。
- **实机 `agy` CLI 反向调用证据**：
  - 本机 `agy --version`：`1.5.32`（`C:\Users\caboliu\AppData\Local\agy\bin\agy.exe`）。
  - 首次调用：`team.cmd run ask ... --to antigravity --json` -> `exit=0`，`session_id=897bec2f-1636-4040-b5c3-580dc80b6f3d`，`sandbox=agy-sandbox`，`changed_files=[]`，`problems=[]`，`8.41s`。
  - 会话续聊：`--resume 897bec2f-1636-4040-b5c3-580dc80b6f3d` -> `exit=0`，沿用同 `session_id`，`changed_files=[]`，`problems=[]`，`7.97s`。
  - `constants.py` / `config.py` 修复后复测：`team.cmd run ask ... --to antigravity --json` -> `exit=0`，`session_id=8c52792c-584e-4c2f-91ce-39394d034488`，`sandbox=agy-sandbox`，`changed_files=[]`，`problems=[]`，`9.24s`（回复 `AGY终验反向调用通过。`）。
- **最终双 Python 全量验证结果**：
  - **Python 3.12.13**：`tests/lint_agent_team.py` **LINT PASSED**；`-m unittest discover -s tests -p "test_*.py" -v` **88 / 88 OK**（472.121s）。
  - **Python 3.11.15**：`tests/lint_agent_team.py` **LINT PASSED**；`-m unittest discover -s tests -p "test_*.py" -v` **88 / 88 OK**（486.898s）。
  - 仓库状态：`d:\Workstation\01-products\skills` 洁净无临时残留，未执行 `git commit` / `git push`（待用户授权）。
