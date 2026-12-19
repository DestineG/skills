---
name: sagnex
description: >-
  Manage Sagnex v10 events (project/domain/practice/collection), Focus working
  set, task dependency graphs (DAG), task progress/moves/archives, typed
  comments (note/decision/milestone), cross-event relations, timelines,
  digests, and backups via `@sagnex/cli` or `@sagnex/mcp`. Use when the user
  asks to check Focus workset or ready tasks, plan a new event/task graph,
  start/pause/complete/move/archive tasks, record notes/decisions/milestones,
  inspect history/timeline, manage relations/labels, search deeply, or generate
  daily/weekly progress digests in Sagnex.
---

# Skill: Sagnex Agent Operator (v10)

Use the Sagnex CLI wrapper (`@sagnex/cli`) or stdio MCP server (`@sagnex/mcp`) to inspect, plan, advance, reorganize, and review Sagnex v10 via Bearer API Token authentication.

## Invocation (Windows)

Run CLI commands through the thin wrapper script:

```powershell
D:\Projects\tools\skills\sagnex\scripts\sagnex.cmd <command> [args...]
```

MCP server entry point (stdio, shares `~/.config/sagnex/config.json` & `@sagnex/sdk/node` profile/TLS/SSH config):

```powershell
node "D:\Projects\tools\Sagnex\packages\mcp\dist\index.js"
```

All CLI commands support:
- `--profile <name>`: select a configured profile (`prod`, `prod-ssh`, `local`, etc.)
- `--json`: emit structured JSON for programmatic parsing
- `--idempotency-key <key>`: explicit idempotency key for write commands
- `--expected-revision <n>`: optimistic CAS concurrency guard on revision-aware mutations

Preflight check (connectivity, auth, destructive 403 guardrail):

```powershell
D:\Projects\tools\skills\sagnex\scripts\sagnex.cmd doctor
```

## Core v10 Mental Model

- **Four orthogonal dimensions**:
  - `kind`: `project` (阶段战役) | `domain` (长期能力) | `practice` (持续修炼) | `collection` (收件箱/愿望/事务清单)
  - `status`: factual execution progress (`not_started` / `in_progress` / `paused` / `completed`)
  - `priority`: resource allocation (`high` / `medium` / `low`)
  - `focus`: L2 working set (`FocusItem`, event-level or task-level), completely decoupled from task status and DAG computation
- **Non-blocking relations (`EventRelation`)**: `follows` (event → event) and `contributes_to` (event → event or event → task), separate from blocking `Dependency` edges.
- **Typed comments (`CommentKind`)**: `note` | `decision` | `milestone` on either a task or an event.
- **Soft archive / retire (no hard delete)**: prefer `archive` for events/tasks and `retire` (with reason) for dependencies to preserve full life-process history.

## Agent Operating Iron Rules (Mandatory)

以下 6 条铁律在任何情况下都必须严格遵守：

1. **模糊匹配绝不盲猜**：所有 `<event>` / `<task>` 参数支持完整 UUID、前 8 位短 ID 或标题子串；若命中多个候选（`AMBIGUOUS_MATCH`），绝不自行猜测，必须向用户确认或改用明确短 ID。
2. **`plan` 建图与 `task move` 迁移前必须先预览**：
   - `plan` 必须先执行 `--dry-run`（MCP 传 `input.dryRun: true`）校验契约、环检测与拓扑分层，确认后再正式执行。
   - `task move` 跨事件迁移任务必须先执行预览（CLI 默认预览，加 `--apply` 才落库；MCP 先调 `sagnex_move_tasks_preview` 再传 `planHash` + 双端 `revision` 调 `sagnex_move_tasks_apply`），涉及边界依赖退役时必须展示清单并征得用户同意填写 `--retire-reason`。
3. **遇 `409` 软依赖阻塞或并发版本冲突先确认**：
   - 执行 `start` / `done` 遇到 `409 SOFT_DEPENDENCY_CONFIRMATION`，先向用户展示未完成前置任务，征得明确同意后再附加 `--force`（MCP `force: true`）。
   - 遇到 `409 REVISION_CONFLICT`，先重新读取最新状态再向用户确认，不要盲目覆盖。
4. **普通进展与完成严格区分**：日常行动完成默认写 `comment`（`note` / `decision` / `milestone`），绝不擅自把主任务标 `done`；v10 支持事务性直跳 `not_started -> completed`，但仍应在确认满足任务完成标准后才调用 `done`。
5. **所有 MCP 持久写工具必须传稳定 `idempotencyKey`**：重试同一逻辑动作时复用同一个 `idempotencyKey`（`sagnex_plan_event` 仅在 `dryRun: true` 时可省略）。
6. **严禁绕过服务端破坏性硬护栏**：Bearer Token 默认被服务端硬护栏拦截以下 7 个破坏性端点（返回 `403` + `destructiveBlocked: true`），**绝不得尝试绕过、诱导修改服务端开关或删除生产数据**：
   - `POST /api/backups/import`
   - `POST /api/webdav/backups/:name/restore`
   - `PUT /api/webdav/config`
   - `DELETE /api/webdav/backups/:name`
   - `DELETE /api/events/:id`
   - `DELETE /api/tasks/:id`
   - `DELETE /api/comments/:id`
   - 注：只读备份导出 `GET /api/backups/export`（`backup export`）始终可用。

## Command Cheat Sheet (`@sagnex/cli`)

以下示例均以 `$sagnex = "D:\Projects\tools\skills\sagnex\scripts\sagnex.cmd"` 简写：

### 1. Diagnostics & Profiles
```powershell
& $sagnex doctor
& $sagnex doctor --profile prod-ssh
& $sagnex profile list
& $sagnex profile show
```

### 2. Focus Working Set & Overview (`brief`, `focus`, `list`, `show`)
```powershell
# 默认仅输出 Focus 工作集；--all 看全盘；--cache 生成本地 L1 便签投影
& $sagnex brief
& $sagnex brief --all
& $sagnex brief --cache

# 管理 Focus 关注（不改变任务状态）
& $sagnex focus list
& $sagnex focus add <event> [--task <task>]
& $sagnex focus rm <event> [--task <task>] [--all]

# 查询主存事件与单个事件详情
& $sagnex list [--kind project|domain|practice|collection] [--focused] [--archived] [--priority high|medium|low] [--label <name>] [--search <q>]
& $sagnex show <event-id-or-title>
```

### 3. Declarative Planning & Graph Editing (`plan`, `task`, `dep`, `layout`)
```powershell
# 1) 必做：先干跑校验与预览拓扑
& $sagnex plan --file plan.json --dry-run
# 2) 确认无误后原子落库
& $sagnex plan --file plan.json

# 任务增量编辑、节点类型切换（普通任务 / 可选头节点）、软归档/恢复与跨事件无损迁移
& $sagnex task add <event> "新任务标题" [--due YYYY-MM-DD] [--desc "描述"] [--node-kind task|head]
& $sagnex task comments <task-uuid>
& $sagnex task edit <task> [--due YYYY-MM-DD | --clear-due] [--title "新标题"] [--desc "描述"] [--node-kind task|head]
& $sagnex task archive <task> [--restore]
& $sagnex task move <task1,task2> --to <target-event> [--from <source-event>]
& $sagnex task move <task1,task2> --to <target-event> --apply [--retire-reason "拆分为独立项目"]

# 依赖边新增与软退役（保留历史）
& $sagnex dep add <event> <source-task> <target-task>
& $sagnex dep rm <dependency-uuid> --retire-reason "原因"

# 重排画布
& $sagnex layout <event> [--file positions.json]
```

普通任务的 `--due` 使用真实公历日期，留空参数不可用。编辑省略时保留，显式 `--clear-due` 清空，两者互斥。Event、head 无截止日期。MCP sagnex_mutate_task 使用 mutation.input.dueDate，清除传 null，sagnex_plan_event 的 input.tasks[] 同理。保留 revision 和幂等键。不得从题名推断日期。

`task comments <task-uuid>` 只读，返回 createdAt、id 降序的 JSON 数组。history 记录状态变化，show 展示事件图。focus list 的 upcomingDue 与 brief 的 workspace.upcomingDue 同源，均以上海自然日为准，独立于 readyTasks 和 Focus。08:30 便签拉取遵循 sagnex-slip-bridge 的 inspect → apply，额外非 Focus 仅限榜内 −3 到 +6 天且无阻塞的精确任务对，最多两条。暂停只放顺手检查。勾选只写进展，不改状态或日期。

### 4. Progress, Typed Comments & Relations (`start`, `pause`, `done`, `comment`, `relation`, `history`)
```powershell
& $sagnex start <task> [-m "开始推进"] [--force]
& $sagnex pause <task> [-m "暂停原因"]
& $sagnex done <task> [-m "验收结论"] [--force]

# 任务级或事件级评论（支持 note / decision / milestone）
& $sagnex comment <task> "进展记录" [--kind note|decision|milestone]
& $sagnex comment <event> "阶段方向决策" --event --kind decision

# 非阻塞关联（follows / contributes_to）
& $sagnex relation add <event> follows <target-event>
& $sagnex relation add <event> contributes_to <target-event-or-task> [--task]
& $sagnex relation rm <relation-id>

& $sagnex history <task>
```

### 5. Event Lifecycle, Labels, Review & Backup
```powershell
& $sagnex event edit <event> [--title "..."] [--desc "..."] [--kind project|domain|practice|collection] [--priority high|medium|low] [--summary "..."] [--labels "HPC,LLM"]
& $sagnex event copy <event> "新事件标题" [--mode shallow|deep]
& $sagnex archive <event>
& $sagnex restore <event>

& $sagnex label list
& $sagnex label create "HPC" --color "#2563eb" --icon "cpu"

& $sagnex digest --since 7d
& $sagnex timeline --since 30d
& $sagnex search "关键词"
& $sagnex backup export -o sagnex-backup.json
```

## MCP Tools Summary (`@sagnex/mcp`, 15 Non-Destructive Tools)

- **Read (5)**: `sagnex_brief`, `sagnex_query_events`, `sagnex_get_task`, `sagnex_search`, `sagnex_review`
- **Write (10, require `idempotencyKey` except `dryRun`/preview)**: `sagnex_add_comments`, `sagnex_transition_task`, `sagnex_capture_inbox`, `sagnex_set_focus`, `sagnex_plan_event`, `sagnex_update_event`, `sagnex_mutate_task`, `sagnex_move_tasks_preview`, `sagnex_move_tasks_apply`, `sagnex_set_relation`

## Configuration & Profiles

配置优先级：**CLI 参数** > **环境变量**（`SAGNEX_CONFIG` / `SAGNEX_PROFILE` / `SAGNEX_URL` / `SAGNEX_TOKEN` / `SAGNEX_CA_CERT` / `SAGNEX_SSH_HOST`）> **配置文件**（`~/.config/sagnex/config.json`，凭证绝不入库）。

## Windows PowerShell 5.1 Safe Patterns

- 不要使用 `&&` 或 `||`，改用 `;` 或换行并检查 `$LASTEXITCODE`。
- 传入多行 JSON（如 `plan`）时优先写 UTF-8 文件后使用 `--file <path>`。
- 若需将 `--json` 输出落盘，避免 PowerShell 5.1 `>` 写成 UTF-16LE（优先用 `backup export -o` 或 `Set-Content -Encoding utf8`）。
