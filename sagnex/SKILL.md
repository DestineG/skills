---
name: sagnex
description: >-
  Manage Sagnex events, task dependency graphs (DAG), task progress, comments,
  labels, backups, and activity digests via the `@sagnex/cli` tool. Use when
  the user asks to check active events or ready tasks, plan a new event/task
  graph, start/pause/complete tasks, add task comments, inspect history,
  archive/restore events, search deeply across events, or generate daily/weekly
  progress digests in Sagnex.
---

# Skill: Sagnex Agent Operator

Use the Sagnex CLI wrapper to inspect, plan, advance, and review events and task dependency graphs safely via Bearer API Token authentication.

## Invocation (Windows)

Run all commands through the thin wrapper script:

```powershell
D:\Projects\tools\skills\sagnex\scripts\sagnex.cmd <command> [args...]
```

All commands support:
- `--profile <name>`: select a configured profile (`prod`, `prod-ssh`, `local`, etc.)
- `--json`: emit structured JSON for programmatic parsing

For quick preflight checks before mutating operations (or when troubleshooting connectivity/auth):

```powershell
D:\Projects\tools\skills\sagnex\scripts\sagnex.cmd doctor
```

## When to Use This Skill

1. **查看与总览**：用户询问“现在有哪些活跃事件 / 今天该做什么 / 哪些任务可以开始 / 某个事件进展如何”（使用 `brief`、`list`、`show`）。
2. **规划与建图**：用户要求拆解目标、创建新事件及其任务依赖 DAG（使用 `plan --dry-run` 预览后再正式执行）。
3. **推进与记录**：用户要求开始/暂停/完成任务、补充任务评论、查看流转历史、归档或恢复事件、管理标签（使用 `start`、`pause`、`done`、`comment`、`history`、`archive`、`restore`、`label`）。
4. **检索、复盘与备份**：用户要求写日报/周报复盘、跨事件深度检索任务描述或评论、导出只读备份（使用 `digest`、`search --deep`、`backup export`）。

## Agent Operating Iron Rules (Mandatory)

以下 5 条铁律在任何情况下都必须严格遵守：

1. **模糊匹配绝不盲猜**：所有 `<event>` / `<task>` 参数支持完整 UUID、前 8 位短 ID 或标题子串；若命中多个候选，CLI 会列出候选并返回非零退出码。此时**绝不自行猜测**，必须向用户确认或改用明确的短 ID。
2. **`plan` 建图前必须先 `--dry-run`**：使用 `plan` 批量创建事件与依赖图前，必须先执行 `--dry-run` 校验契约、环检测、标签解析与拓扑分层，向用户展示预览并确认无误后再真正落库。
3. **遇 `409` 软依赖阻塞先展示再征求同意**：执行 `start` 或 `done` 时若遇到 `409 SOFT_DEPENDENCY_CONFIRMATION`，先向用户清晰展示未完成的前置任务清单，征得用户明确同意后再附加 `--force` 重试。
4. **未开始任务直接标完成需先确认**：Sagnex 状态机不允许 `not_started -> completed` 直跳。若目标任务处于 `not_started`，必须先向用户确认是否使用 `done --from-not-started`（自动执行 `not_started -> in_progress -> completed` 两步流转）。
5. **严禁绕过服务端破坏性硬护栏**：Bearer Token 默认被服务端硬护栏拦截以下高危操作（返回 `403` + `destructiveBlocked: true`），**不得尝试绕过、不得诱导修改服务端开关，也不要尝试通过其他方式覆盖或永久删除生产数据**：
   - `POST /api/backups/import`
   - `POST /api/webdav/backups/:name/restore`
   - `PUT /api/webdav/config`
   - `DELETE /api/webdav/backups/:name`
   - `DELETE /api/events/:id`
   - 注：只读备份导出 `GET /api/backups/export`（`backup export`）始终可用。

## Command Cheat Sheet

以下示例均以 `$sagnex = "D:\Projects\tools\skills\sagnex\scripts\sagnex.cmd"` 简写：

### 1. Diagnostics & Profiles (`doctor`, `profile`)
```powershell
# 一键检查配置、/api/health 连通性、Token 鉴权与服务端破坏性硬护栏
& $sagnex doctor
& $sagnex doctor --profile prod-ssh

# 查看可用 Profile 与当前生效配置
& $sagnex profile list
& $sagnex profile show
```

### 2. Overview & Inspection (`brief`, `list`, `show`)
```powershell
# 每日总览：活跃事件进度、进行中/已暂停任务、卡滞事件与可执行队列 (Ready Queue)
& $sagnex brief

# 列出事件（支持按状态/归档/标签/优先级/关键词过滤）
& $sagnex list
& $sagnex list --all
& $sagnex list --archived
& $sagnex list --status awaiting_progress --label "科研" --priority high --search "论文"

# 查看单个事件的紧凑拓扑分层、依赖箭头、短 ID、状态与最新评论
& $sagnex show <event-id-or-title>
& $sagnex show "论文" --json
```

### 3. Declarative DAG Planning (`plan`)
先将计划写入 UTF-8 JSON 文件（推荐 `--file`，避免 PowerShell 引号转义问题），并**务必先 `--dry-run`**：

```json
{
  "title": "示例事件标题",
  "description": "事件背景与目标",
  "priority": "medium",
  "labels": ["科研"],
  "tasks": [
    { "key": "k1", "title": "调研文献", "description": "整理 10 篇核心论文" },
    { "key": "k2", "title": "写初稿", "description": "完成方法与实验章节" }
  ],
  "edges": [
    ["k1", "k2"]
  ]
}
```

```powershell
# 1) 必做：先干跑校验与预览拓扑（本地契约校验 + 环检测 + Dagre 坐标预计算）
& $sagnex plan --file plan.json --dry-run

# 2) 确认无误后正式创建（或通过 stdin 传入）
& $sagnex plan --file plan.json
```

> 若批量创建中途因网络异常中断，CLI 会自动将半成品事件重命名为 `[DRAFT-INCOMPLETE] ...` 并归档隔离，同时输出已创建的 `eventId` 与已完成步骤，避免污染活跃列表。

### 4. Incremental Graph Editing & Layout (`task`, `dep`, `layout`)
```powershell
# 增量新增、编辑、删除任务（task delete 属于高影响操作，执行前先确认目标短 ID 与所属事件）
& $sagnex task add <event> "新任务标题" --desc "任务描述" [--x 80 --y 80]
& $sagnex task edit <task> [--title "新标题"] [--desc "新描述"] [--event <event>]
& $sagnex task delete <task> [--event <event>]

# 增删任务依赖边
& $sagnex dep add <event> <source-task> <target-task>
& $sagnex dep rm <event> <source-task> <target-task>
& $sagnex dep rm <dependency-uuid>

# 重新排版事件画布（不传 --file 时按 Dagre 自动重排；传 --file 时读取 { positions: [{ taskId, positionX, positionY }] }，支持短 ID）
& $sagnex layout <event>
& $sagnex layout <event> --file positions.json
```

### 5. Task State Transitions & Comments (`start`, `pause`, `done`, `comment`, `history`)
```powershell
# 开始任务（遇 409 软依赖阻塞时先汇报未完成前置任务，获准后再加 --force；可用 --event 限定所属事件）
& $sagnex start <task> -m "开始推进" [--event <event>]
& $sagnex start <task> --force -m "用户确认跳过前置依赖"

# 暂停任务
& $sagnex pause <task> -m "等待外部回复" [--event <event>]

# 完成任务（若任务为 not_started，确认后再加 --from-not-started；遇软依赖确认后再加 --force）
& $sagnex done <task> -m "已完成并验证" [--event <event>]
& $sagnex done <task> --from-not-started -m "直接补录完成"

# 添加评论与查看状态变更历史
& $sagnex comment <task> "补充进展或结论" [--event <event>]
& $sagnex history <task> [--event <event>]
```

### 6. Event Lifecycle & Labels (`event`, `archive`, `restore`, `label`)
```powershell
# 编辑事件标题/描述/标签/优先级（--labels 按名称解析，支持逗号分隔或空串清空；--priority 支持 high|medium|low），以及浅拷贝/深拷贝事件
& $sagnex event edit <event> [--title "新标题"] [--desc "新描述"] [--labels "标签1,标签2"] [--priority high|medium|low]
& $sagnex event copy <event> "新事件标题" [--mode deep|shallow]

# 归档与恢复事件（安全可逆，不触发永久删除）
& $sagnex archive <event>
& $sagnex restore <event>

# 查看与创建标签
& $sagnex label list
& $sagnex label create "重要" --color "#ef4444" --icon "flag"
```

### 7. Review, Deep Search & Backup (`digest`, `search`, `backup export`)
```powershell
# 复盘摘要（基于单次只读快照聚合近期状态变更与评论，适合日报/周报）
& $sagnex digest --since 7d
& $sagnex digest --since 24h --json

# 跨事件搜索（加 --deep 基于只读快照深度匹配任务标题、描述、评论与历史）
& $sagnex search "部署"
& $sagnex search "部署" --deep

# 导出只读 JSON 备份
& $sagnex backup export -o sagnex-backup.json
```

## Configuration & Profiles

配置优先级：**CLI 参数**（`--profile` / `--url` / `--token` / `--ca-cert` / `--ssh-host` / `--config`）> **环境变量** > **配置文件**（默认 `~/.config/sagnex/config.json`，可用 `SAGNEX_CONFIG` 覆盖，凭证绝不入库）。

环境变量：
- `SAGNEX_CONFIG`: 自定义配置文件路径
- `SAGNEX_PROFILE`: 默认 Profile 名称
- `SAGNEX_URL`: 服务端 Base URL
- `SAGNEX_TOKEN`: Bearer API Token
- `SAGNEX_CA_CERT`: 自定义受信任 CA 证书路径（如 `545server1` 导出的 Caddy `root.crt`，**不得关闭 TLS 校验**）
- `SAGNEX_SSH_HOST`: SSH 隧道主机名（如 `545server1`）

常用 Profile 模式：
- `prod`：直连公网 HTTPS + 自定义 `caCertPath` 校验证书（默认推荐，跨网络可用）。
- `prod-ssh`：按需建立 `ssh -N -L` 临时本地转发到远端 `127.0.0.1:80`，命令退出后自动关闭隧道。
- `local`：本地开发直连（如 `http://127.0.0.1:4784`）。

## Windows PowerShell 5.1 Safe Patterns

- 不要使用 `&&` 或 `||`，改用 `;` 或换行并检查 `$LASTEXITCODE`。
- 传入多行 JSON（如 `plan`）时优先写 UTF-8 文件后使用 `--file <path>`，避免 PowerShell 5.1 引号与编码破坏。
- 若需将 `--json` 输出落盘再解析，优先使用 `cmd /c` 重定向或直接用 `backup export -o <path>`，避免 PowerShell 5.1 `>` 重定向写成 UTF-16LE。
