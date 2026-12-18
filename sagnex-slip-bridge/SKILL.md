---
name: sagnex-slip-bridge
description: Bridge Sagnex v10 (long-term planning source of truth) and Slip (standalone desktop sticky notes) with the AI Agent as the sole bridge. Use when the user asks to refresh today's Slip note from Sagnex Focus ("刷新今日便签", "拉取今天任务到 Slip"), review and write back daily Slip progress/notes to Sagnex ("同步便签", "回写便签进展", "把今天便签写回 Sagnex"), or inspect the private bridge ledger.
---

# Sagnex ↔ Slip Agent Bridge

## Repositories

三仓库保持完全独立（不合仓、不用 Submodule，统一打有 GitHub Topic `sagnex-suite`），换机或新开 Agent 会话时按此索引表即可快速找齐全部入口：

| 仓库 | GitHub 远端 | 本地约定目录 | 核心入口命令 / 路径 |
|---|---|---|---|
| **Sagnex**（长期规划主存 & Focus） | https://github.com/DestineG/Sagnex | `D:\Projects\tools\Sagnex` | CLI: `D:\Projects\tools\skills\sagnex\scripts\sagnex.cmd`<br>MCP: `node D:\Projects\tools\Sagnex\packages\mcp\dist\index.js` |
| **Slip**（独立桌面便签 · 0 耦合） | https://github.com/DestineG/Slip | `D:\Projects\tools\Slip` | Desktop: `D:\Projects\tools\Slip\desktop\src-tauri\target\release\slip-desktop.exe`<br>CLI: `D:\Projects\tools\Slip\target\release\slip.exe`<br>MCP: `node D:\Projects\tools\Slip\packages\slip-mcp\dist\index.js` |
| **skills**（Agent 技能与桥接账本） | https://github.com/DestineG/skills | `D:\Projects\tools\skills` | Sagnex Skill: `sagnex/SKILL.md`<br>Bridge Skill: `sagnex-slip-bridge/SKILL.md`<br>Ledger: `node D:\Projects\tools\skills\sagnex-slip-bridge\scripts\bridge-ledger.mjs` |

## Core Architectural Invariant
- **Slip (`D:\Projects\tools\Slip`) is 100% standalone and Sagnex-agnostic.**
- NEVER write `#1`, `!done`, `!local`, Sagnex UUIDs, or sync DSL onto the user's Slip paper. Keep Slip looking like clean, calm human paper!
- All `block_id ↔ sagnex_task_id` bindings and `lastSyncedRev` watermarks live strictly in the private bridge ledger: `%LOCALAPPDATA%\SagnexSlipBridge\ledger.json` (managed via `scripts/bridge-ledger.mjs`).

## Tooling Endpoints
- **Slip CLI**: `D:\Projects\tools\Slip\target\release\slip.exe` (or `@slip/mcp` at `D:\Projects\tools\Slip\packages\slip-mcp\dist\index.js`)
- **Sagnex CLI**: `D:\Projects\tools\skills\sagnex\scripts\sagnex.cmd` (or `@sagnex/mcp` at `D:\Projects\tools\Sagnex\packages\mcp\dist\index.js`)
- **Bridge Ledger Helper**: `node D:\Projects\tools\skills\sagnex-slip-bridge\scripts\bridge-ledger.mjs`

---

## Workflow 1: Morning Pull（把 Sagnex 今日关注铺到 Slip「今日」）

1. **Inspect current state**:
   - Run `sagnex.cmd focus` and `sagnex.cmd brief` (or MCP equivalents) to read current Focus cards, in-progress/ready tasks, and recent progress.
   - For each task selected into **`今日推进`**, fetch its task comments (e.g. `GET /api/tasks/<taskId>/comments` or `sagnex.cmd show <event>` / `history`) to check whether it has any progress comment.
   - Run `slip.exe read today` to get current `rev`, `casToken`, and check whether the user already has unsynced hand-written lines in `today`.
   - Run `node scripts/bridge-ledger.mjs status --note-id today`.
   - If `today.rev > lastSyncedRev` (the user edited `today` since last sync), first summarize any unsynced local lines or ask before replacing!
2. **Draft clean human-readable blocks** (NO IDs, NO DSL, NO metadata tags):
   - Structure `today` cleanly using Slip's 4 flat blocks:
     - `heading`: `今日推进` (max 3-4 concrete `check` items).
       - **Latest Progress Context Rule (Mandatory)**: For each `check` item inside `今日推进`, if its bound Sagnex task has **at least 1 progress comment**, immediately add **1** indented `text` block (`indent: 1`, block ID `b_<key>_ctx`, format `上次进展：<concise 1-line summary of the newest comment>`) directly beneath that `check` block. If the task has **no** comments, omit the indented block completely (NEVER write placeholders like `暂无进展`). Do **not** attach progress context blocks under `顺手推进` to keep secondary items compact.
     - `heading`: `顺手推进` (2-4 secondary `check` items)
     - `divider`
     - `text`: quiet routine line / light admin reminder (or leave space for freehand notes)
   - Generate deterministic short block IDs (e.g. `b_...`) or let `slip.exe replace` return the created block IDs.
3. **Write to Slip safely (CAS + idempotency)**:
   - Call `slip.exe replace` (or `note_replace` MCP tool) with `expectedRev`, `archivePrevious: true` (so yesterday's sheet is always preserved in Slip history/archive), and a unique `requestId` (e.g. `pull-2026-12-18-01`).
4. **Record private bindings in ledger**:
   - Pipe `{ replaceBindings: true, bindings: [{ blockId, sagnexEventId, sagnexEventTitle, sagnexTaskId, sagnexTaskTitle }, ...] }` into:
     `node scripts/bridge-ledger.mjs record-pull --note-id today --rev <newRev>`
5. Report concisely to the user what was placed on `今日`.

---

## Workflow 2: Evening / Anytime Write-Back（把 Slip 进展回写 Sagnex）

1. **Read ledger watermark & compute semantic diff**:
   - Run `node scripts/bridge-ledger.mjs status --note-id today` to obtain `lastSyncedRev`.
   - Run `slip.exe diff today --since-rev <lastSyncedRev>` (or `note_diff` MCP tool).
   - If `note_diff` returns **`SNAPSHOT_EXPIRED`**, silently fall back to `slip.exe read today` (`note_read`) and reconcile current blocks against `blockBindings` & `committedKeys` (if it returns `NOTE_NOT_FOUND`, stop and inform the user).
   - Pipe the diff JSON into:
     `node scripts/bridge-ledger.mjs match-diff --note-id today`
2. **Interpret the 3 buckets with human judgment**:
   - `checkedMapped`: User ticked a checkbox bound to a Sagnex task.
     - **CRITICAL RULE**: Ticking a daily sticky-note checkbox means "today's step was done", NOT automatically closing a multi-week Sagnex task!
     - Propose either adding a `comment` (default) OR calling `sagnex done` (only if the whole Sagnex task looks completed — always highlight and ask confirmation before calling `done`!).
   - `indentedNotesMapped`: User pressed `Tab` under a mapped task and wrote natural notes (`parentId` automatically inferred by `slip-core`).
     - Propose writing a concise progress `comment` onto the mapped `sagnexTaskId`.
     - **Seeded Context Guard**: Never write back unchanged Agent-seeded `上次进展：...` (`b_*_ctx`) lines from Morning Pull (including during `SNAPSHOT_EXPIRED` full-read fallback); only sync newly added or user-edited indented notes.
   - `unmappedItems`: New freehand items written on `today` (or check `scratch` if the user asks).
     - Propose either routing to Sagnex Inbox/event OR leaving purely local in Slip.
3. **Preview & Confirm before mutating Sagnex**:
   - Present a crisp 3-5 bullet preview showing exact Sagnex actions (`comment` vs `done` vs `skip`).
   - Once the user confirms (or if the user explicitly asked for direct write-back of comments), execute via `sagnex.cmd comment` / `sagnex.cmd done` (NEVER direct SQLite writes; respect 409 soft-block / 403 guards).
4. **Advance ledger watermark ONLY after Sagnex writes succeed**:
   - Run `node scripts/bridge-ledger.mjs mark-synced --note-id today --rev <toRev>` with the committed `dedupeKey` list so re-running sync NEVER duplicates Sagnex comments.
