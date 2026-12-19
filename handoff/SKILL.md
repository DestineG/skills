---
name: handoff
description: >-
  Session self-summary & cross-machine resume. Distill the CURRENT session into a minimal,
  self-contained resume prompt (goal, anchors, verified state, decisions & dead ends, next step),
  save it to a central handoff store, and later resume it on a new machine / new session / another
  tool (Antigravity, Claude Code, Codex). Use when the user says handoff, save/checkpoint this
  session, summarize session for resume, before reinstalling or switching machines, resume/restore
  context, or 存档 / 总结会话 / 保存会话上下文 / 换机前保存 / 跨机恢复 / 恢复上下文 / 恢复 XXX / 继续上次的任务.
---

# Skill: Handoff（会话自总结 & 跨机恢复）

把当前会话压成一份**快照，而不是日记**，让新 Agent 读完就能接着干。快照只写两类内容：
1. 此刻为真的状态（以命令输出为准）；
2. 新 Agent 不知道就会做错或白费时间的信息。

两个动作：**save**（写入）和 **resume**（恢复）。

## 存储与脚本

- 存档根目录：默认 `~/handoffs`。它和 skills 仓库是分开的，**绝不能把存档写进 skills 仓库**。目录结构：`active/<slug>.md`、`archive/YYYY-MM/<slug>.md`，`INDEX.md` 由脚本生成，不要手改。
- 将 `<SKILL_DIR>` 替换为本文件所在目录。下文用 `HP` 代表 `uv run python "<SKILL_DIR>/scripts/handoff.py"`。脚本只依赖标准库，没有 uv 时可直接用 `python`。
- 目录解析优先级：`--dir` > 环境变量 `HANDOFF_DIR` > `~/.handoff-config.json` 中的 `handoff_dir` > 默认值。
- 用你所在工具自带的 shell / 文件读写能力执行即可，本 Skill 不依赖任何特定工具名。

| 命令 | 作用 |
|---|---|
| `HP list [--project p] [--status active\|paused\|all] [--stale-days 14] [--format table\|json]` | 列出存档 |
| `HP show <slug> [--raw]` | 输出恢复 Prompt 正文；`--raw` 连 frontmatter 一起输出 |
| `HP save <slug> --project p --summary "一句话" [--status active\|paused] [--head sha7] [--source tool] [--allow-secret-pattern kind]` | 从 stdin 读正文，原地写入，并重建 INDEX |
| `HP archive <slug> [--note "一行结果"]` | 结案归档 |
| `HP reindex [--stale-days 14]` | 重建 INDEX |

- `show` 优先读取 active。没有时取最近归档月份中编号最大的版本，同月依次为 `<slug>.md`、`<slug>--2.md`、`<slug>--3.md` 等。可用 `HP show <slug>--2` 指定版本。
- `save`、`archive`、`reindex` 共用存档根目录的 `.handoff.lock`。等待超时后脚本会报错。超时秒数必须是大于 0 的有限数，按以下优先级取值：`--lock-timeout` > 环境变量 `HANDOFF_LOCK_TIMEOUT` > `~/.handoff-config.json` 中的 `lock_timeout` > 默认值 `10.0`。例如，`HP reindex --lock-timeout 2.5` 最多等待 2.5 秒。
- 归档时若检测到外部修改，脚本会保留归档副本和当前文件并报错，请先核对两份内容。

---

## save：总结当前会话

### 1. 探测现状（只信命令输出，不凭记忆）
如果是代码项目，在仓库目录里运行下面这些命令（PowerShell 和 bash 都能跑）：
```
git rev-parse --show-toplevel
git remote get-url origin
git branch --show-current
git rev-parse --short HEAD
git status -sb --porcelain
git stash list
git log -3 --oneline
```
- 准备写进存档的每个文件路径，都要先确认它确实存在，不存在就删掉。不要写没核实过的“已完成”。
- 如果工作区 dirty、有未 push 的提交（ahead）或者有 stash，**只提醒一次**：“这些改动只在本机，存档恢复不了代码，要不要先 WIP commit 再推到 `wip/<slug>`？”用户说不用就照常保存，并在【现状】里如实写明“未推送”。
- 非代码会话（讨论、排查、运维）跳过 git，锚点改写成主机别名、笔记路径或文档链接。

### 2. 确定 slug（一个任务一个文件，不是一个会话一个文件）
- 格式 `<repo或领域>--<task>`，全小写，ASCII kebab-case，例如 `sglang--gdn-int8`、`ops--frp-reconnect`。
- 先运行 `HP list --status all --format json`。如果已有同一任务的存档，**沿用它的 slug**。
- 如果当前会话的主题已经明显偏离原存档，问一句：“覆盖 `<slug>`，还是新开一个 `<new-slug>`？”

### 3. 合并已有存档（原地覆盖 + 合并，不追加新文件）
如果 slug 已存在，先运行 `HP show <slug> --raw` 读出旧内容，按以下规则合并：
- 【现状】和【下一步】：用本次的最新内容整体替换。
- 【决策与避坑】：新旧取并集并去重。已经失效的条目删掉。
- 结论互相矛盾、又无法从现场判断谁对：写成 `⚠冲突待定：A vs B`，留给用户拍板，不要默默挑一个。
- 旧存档的 `updated` 或 `head` 比你本会话开始时看到的更新，说明另一个会话改过它。这时先重读、再合并，不要直接覆盖。

### 4. 提炼正文（用下面的模板，空区块直接省略）
写之前对每一行做**删减测试**：删掉这一行，新 Agent 会做错，或者多浪费 10 分钟以上吗？不会就删。

- **砍掉**：过程和时间线（“先…后来…”）；仓库里已经有的代码、diff、目录树、README 里的背景；大段日志和堆栈；客套话和角色设定；遥远的愿望清单。
- **保留**：被证伪的路线（负向知识，仓库里不会记录）；硬约束；根因结论。如果某条仓库里查不到的关键命令、参数或报错本身就是事实，可以内联 1–2 行。

**篇幅**：核心部分默认在 200–350 字左右。这是软目标，不是上限。复杂任务里通过了删减测试、但会撑大核心的内容，放进【附录（按需查阅）】，不要硬砍。

### 5. 安全底线（写入前自查，脚本也会强制扫描）
- 凭据**只写引用，不写值**，例如“凭据：env `OPENAI_API_KEY`（值不入档）”。不抄 `.env`、cookie、连接串、私钥。
- 路径写成 `<repo>/相对路径`，用户目录写成 `~`。绝对路径只放进 `repo_hint`。
- 如果 `save` 因为疑似密钥返回 exit 1：先确认命中的确实不是密钥，并告诉用户，再用脚本报出的 kind 加上 `--allow-secret-pattern <kind>` 重试。**真是密钥就改成引用**，不要放行。

### 6. 落盘
把正文写进临时文件，路径放在仓库外，例如 `$env:TEMP\handoff-<slug>.md` 或 `/tmp/handoff-<slug>.md`。然后通过 stdin 传给脚本：

PowerShell 5.1 必须先设置管道编码，否则中文会变成 `?`：
```powershell
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Get-Content -Raw -Encoding UTF8 $env:TEMP\handoff-<slug>.md | uv run python "<SKILL_DIR>/scripts/handoff.py" save <slug> --project <p> --summary "<≤25字>" --head <sha7> --source <antigravity|claude-code|codex>
```
bash：
```bash
uv run python "<SKILL_DIR>/scripts/handoff.py" save <slug> --project <p> --summary "…" --head <sha7> --source claude-code < /tmp/handoff-<slug>.md
```
脚本如果对字数给出提示，**这只是提示，不是错误**，不用为它删内容。成功后删除临时文件。

**没有 Python 时的降级方案**：直接写 `<dir>/active/<slug>.md`，开头放 frontmatter（`id`/`project`/`status`/`updated: YYYY-MM-DD`/`head`/`source`/`summary`），正文放在 `---` 之后。不要手改 INDEX，以后有 Python 时运行 `HP reindex` 补上。

### 7. 回显 + 弹性提问（最多问一次）
- 先把正文原样放进一个代码块回显，方便用户直接复制到新机器。
- **只有一种情况**才在回显后追加一句话：另有仓库里查不到的重要内容，而且写进去会明显超出预算。提问时列出具体候选，例如：
  “另有 3 条我判断可能有用但没写：①… ②… ③…，要补进附录吗？[全补 / 挑选 / 不用]”
  不要在写入之前发问卡住流程。用户不回复，就保持精简版。
- 如果从现场看任务已完成（分支已合并、PR 已合入、用户说完事了），顺手问一句：“要归档 `<slug>` 吗？”得到确认后再运行 `HP archive <slug> --note "<一行结果>"`。**绝不自动归档。**

---

## 正文模板（即恢复 Prompt）

```markdown
# 恢复：<slug>　[快照 <YYYY-MM-DD> | <tool> | <active|paused>]
先核对再动手：进入仓库 <remote 或项目名>（上次位于 <repo_hint>），确认 branch=<b>、HEAD=<sha7>。如果不一致或文件缺失，以现场为准，先向我报告差异。不要重做「避坑」里已经否决的方案。附录按需查阅。

目标：<一句话 + 完成标准>
锚点：<repo>@<branch>；<repo>/path/a.py::func、<repo>/path/b.toml
现状：
- <已验证事实 / 当前阻塞 / 是否未推送>
决策与避坑：
- <决策> —— 因为 <原因>
- 勿用 <方案 X> —— <被证伪的原因>
下一步：
1. <新会话可以直接执行的第一步>
待我拍板：<⚠冲突待定 / 需要用户决定的事项>

【附录（按需查阅）】
- <关键命令 / 参数 / 根因证据，只放仓库里查不到的>
```
非代码会话：删掉第二行的仓库核对和“锚点”中的仓库部分，其余照用。

---

## resume：恢复

**路径 A：用户直接粘贴一段恢复 Prompt**（新机器上可能没装本 Skill，Prompt 本身是自包含的）
按 Prompt 第二行执行，先核对再动手。

**路径 B：用户说“恢复 <slug/关键词>”或“继续上次的任务”**
1. 运行 `HP list --format json`。用户没给 slug，或者关键词匹配到多条时，列出 active/paused 让用户选；标了 `stale` 的要说明可能已过期。
2. 运行 `HP show <slug>`，读出正文。
3. **漂移校验**：在当前机器上找到仓库。先试 `repo_hint`；找不到就按 remote 在常用目录（如 `~/projects`）里找；还找不到就问用户在哪，或者问是否需要 clone。然后运行 save 第 1 步的那组探测命令，和存档对比：分支是否一致，HEAD 是否一致（不一致就看 `git log <old>..HEAD --oneline`），锚点文件是否存在，距今多少天。
4. 用 3 行简报加差异清单汇报给用户，例如“存档说 X，现场是 Y”。**结论冲突时以现场为准**。
5. 没有阻塞性差异，就直接执行【下一步】第 1 条；有阻塞性差异，先等用户确认。
6. 恢复后的会话结束时如果再次 save，沿用同一个 slug，按合并规则更新。

---

## 不可放松的三条
1. 凭据只写引用，不写值。
2. 恢复时先核对，以现场为准。快照可能已经过期。
3. 结论冲突时标 `⚠`，不默默选边。

其余数字（字数、条数、14 天 stale）都只是默认习惯，可以按任务弹性处理。
