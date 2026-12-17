# 前后端接口契约版本管理 (Contracts)

## 选择契约范围

- 单方内部实现、独立文档等已确认无接口变化时，task init 加 `--contract-scope none`。该选择在升档时保留，AC、评审和 QA 照常按档位执行。
- API、共享结构及 CLI 与调用方联动使用 `--contract-scope shared`。默认 FE 和 BE，另选参与方时重复传入 `--contract-role PM --contract-role BE`，至少两个不同角色。
- 不确定或旧任务仍遵循保守默认 auto，standard/full 要求 FE 和 BE。light 一旦确定涉及共享接口，须明确 shared 或按风险升档。light 使用 auto 建档后首次用 `task contract` 启用契约时，默认要求 FE 和 BE 确认，也可显式指定参与方。
- 无接口任务中途发现接口变化，用 `task contract . ID "内容" --contract-role PM --contract-role BE` 启用。后续只能追加参与方，不能删减已生效的确认要求。每位参与方对照契约后运行 `task adopt-contract . ID 角色 --version N`。

## 1. 契约必须明确的要素

优先复用项目已有 OpenAPI / Swagger / TypeScript 类型定义，补齐以下信息：
- 接口地址、HTTP 方法、鉴权与数据权限要求；
- 请求参数、响应结构、字段类型、必填与精度（数量/金额）；
- 状态枚举及合法状态流转；
- 分页、筛选、排序与幂等键规则；
- 业务校验错误码与异常响应结构。

## 2. 版本推进与同步检查

```text
成员提交契约变更提案 -> PM 核实影响 -> task contract 升级 v(N+1)
   -> 受影响已通过 AC 自动标 stale -> 通知另一方同步调整
   -> task adopt-contract 确认双方均采用 v(N+1) -> 进入统一联调
```

- 确定性完成门禁会自动检查 `contract.adopted_by`：只要任一参与角色的采用版本落后于当前有效契约版本，系统拒绝标记任务完成。
- **模式升档与契约版本的关系**：执行 `task upgrade-mode`（如 `light → standard` 或 `light → full`）时，仅递增 `mode_version` 并按已声明范围检查契约要求，不会自动递增 `contract.version`；仅当接口契约内容实际变更时，才通过 `task contract` 升级契约版本。
