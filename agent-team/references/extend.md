# 扩展接入、自定义场景与二次开发 (Extend)

## 1. 独立配置与数据目录

- 配置文件：`~/.config/agent-team/config.json`（可通过环境变量 `AGENT_TEAM_CONFIG` 覆盖）
- 任务数据：`~/.local/share/agent-team/`（可通过环境变量 `AGENT_TEAM_DATA` 覆盖）
- 自定义场景：`~/.config/agent-team/scenes/*.md`（同名时覆盖内置场景，升级 Skill 不丢失）
- 与原版 `agent-cast` 完全独立，不共用配置、不互相覆盖。

## 2. 添加自定义成员与角色配置

```bash
# 添加外部 CLI 或 ACP 成员（敏感密钥放个人 env 文件，不写入 config.json）
scripts/team.cmd member claude-custom claude claude --model sonnet --env-file ~/.config/my-claude.env
scripts/team.cmd member my-acp acp -- my-agent --acp

# 调整团队角色绑定
scripts/team.cmd role BE --member codex --model gpt-6.3-astra --effort high
scripts/team.cmd role PR --engine native --member antigravity-native --model gemini-4-neon
```

## 3. 原生 Subagent 两段式桥接协议

当某个角色配置为 `engine=native`（如 Antigravity 内置 Subagent 承担 `FE`/`PR`）时：
1. `prepare`：生成 pre-snapshot、Context Pack 提示词与 `*.prep.json`；
2. 宿主用原生 `define_subagent` + `invoke_subagent` 执行（只读角色必须设 `EnableWriteTools: false`）；
3. `ingest <prep.json> <output_file> --session-id <conversationId>`：审计 post-snapshot、校验 JSON Schema、入库问题并推进状态机。

## 4. 可调节环境变量

- `AGENT_TEAM_PYTHON`：显式指定 Python 3.11+（推荐 3.12+）解释器路径（Windows 自动跳过 WindowsApps 空壳）
- `AGENT_TEAM_CONFIG`：自定义配置文件路径
- `AGENT_TEAM_DATA`：自定义任务持久化目录
- `AGENT_TEAM_TIMEOUT`：单次调用超时分钟数（默认 `60`）
- `AGENT_TEAM_RETRY_COOLDOWN`：成员失败后冷却秒数（默认 `300`）
- `AGENT_TEAM_HEARTBEAT`：长时间等待心跳间隔秒数（默认 `60`）

## 5. 开发校验命令

```bash
python3.12 tests/lint_agent_team.py
python3.12 -m unittest discover -s tests -p "test_*.py" -v
```
