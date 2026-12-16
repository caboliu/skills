# Skills Collection

AI 编程助手技能（Skills）合集仓库，面向 Antigravity、Codex、Claude Code 等多客户端日常软件研发场景。

## 已收录 Skills

| Skill | 路径 | 说明 |
|---|---|---|
| **agent-team** | [agent-team/](agent-team/README.md) | 多模型协同研发团队 Skill：单一入口混合调度 Gemini / GPT (Codex) / Claude / ACP，支持任务边界、版本化接口契约、工作区隔离整合、多视角只读独立评审、防无限复核与确定性业务验收门禁 |

## 通用安装方式

```powershell
# 克隆仓库到本地
git clone https://github.com/caboliu/skills.git "$env:USERPROFILE\.agents\skills-repo"

# 将指定 skill 挂载到 Antigravity / Codex（以 agent-team 为例）
New-Item -ItemType Directory -Force "$env:USERPROFILE\.gemini\config\skills" | Out-Null
cmd /c mklink /J "$env:USERPROFILE\.gemini\config\skills\agent-team" "$env:USERPROFILE\.agents\skills-repo\agent-team"

New-Item -ItemType Directory -Force "$env:USERPROFILE\.codex\skills" | Out-Null
cmd /c mklink /J "$env:USERPROFILE\.codex\skills\agent-team" "$env:USERPROFILE\.agents\skills-repo\agent-team"
```

各 Skill 的独立使用说明、依赖与许可协议请查看对应子目录中的 `README.md` 与 `LICENSE`。
