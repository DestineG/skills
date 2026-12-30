---
name: repo-docs
description: Generate, initialize, drift-check, and refresh project-specific rules and repo docs (AGENTS.md, CLAUDE.md, .agents/verify.toml, docs/) from real codebases ("生成/初始化项目规则"). Use rules-manager for generic rule presets.
---

# `repo-docs` — 项目文档初始化、漂移检查与修剪

管理项目内文档的完整生命周期：`init`（按成熟度分级生成）、`check`（零 Token 确定性漂移检查）、`refresh`（按需更新与修剪）。

## 0. 准入边界（防污染红线）

- **仅显式触发写入**：绝不静默创建或修改项目文档；仅在用户明确要求生成/初始化或更新/刷新项目规则与文档（如“生成这个项目的规则”、`repo-docs init` / `repo-docs refresh`）时才写文件（全局规则只允许对白名单仓库 `DestineG/*` 或 `D:\Projects\` 路径做一句话建议）。
- **外部 / 第三方开源仓库禁写**：严禁向第三方开源仓库写入 `AGENTS.md`、`CLAUDE.md`、`docs/*.md` 或 `.agents/verify.toml`。若确需个人本地笔记，只允许写入 `AGENTS.local.md` 并登记到 `.git/info/exclude`。
- **宁留空不编造**：所有命令与约定必须来自仓库真实探测或用户回答，探测不到一律写 `> TODO(owner): ...`，严禁编造虚构命令、架构或安全假设。
- **不覆盖已有内容**：生成前先检查目标文件是否存在，已有文件必须展示 diff 并征得用户同意后再改。

## 1. `init` — 按成熟度分级生成

基于本技能 `templates/` 下的模板实例化，按仓库成熟度分级落地：

### Tier 1：基础骨架（所有自有新/旧仓库首次必建）
1. **`AGENTS.md`（≤ 60 行）**：基于 `templates/AGENTS.md.tmpl`。
   - 从 `package.json`、`pyproject.toml`、`Makefile`、`Cargo.toml`、`go.mod` 探测真实 build / test / lint 命令；探测不到写 `> TODO(owner): ...`。
   - 仅列出核心目录地图与**实际存在**的 `docs/*.md` 按需阅读条件链接（绝不内联 `docs/` 正文，不留指向不存在文档的死链）。
2. **`CLAUDE.md`（仅在尚不存在时创建）**：只写一行 `@AGENTS.md`，绝不复制内容。
3. **`.agents/verify.toml`**：基于 `templates/verify.toml.tmpl`，严格对齐 `verify` 技能统一 Schema（`version = 1`、`[evidence]`、`[docs]`、`[[checks]]` 每项含 `name` 和 `cmd`）。同时提醒用户确认 `.gitignore` 已忽略 `.agents/evidence/`（绝不静默改 `.gitignore`）。

### Tier 2：`docs/DESIGN.md`（≤ 120 行，代码成熟后生成）
- 仅当仓库已有清晰源码模块结构及 lint / formatter / 类型检查配置时，基于 `templates/DESIGN.md.tmpl` 生成。
- 只记录从代码与配置文件中**直接观察到的事实约定**，不臆造未落地的理想架构。

### Tier 3：`docs/SECURITY.md`（≤ 120 行，按攻击面信号生成）
- 先检查仓库是否存在真实攻击面信号（网络监听/HTTP 服务、鉴权与权限、secret/凭据、不可信外部输入解析、部署/容器配置）。
- 有信号才基于 `templates/SECURITY.md.tmpl` 详写威胁模型与信任边界；无信号时经用户确认，仅写一句简洁事实声明（如“本地单用户工具，不暴露网络监听面”）即可。

### Tier 4：`docs/PRODUCT.md`（≤ 120 行，仅限访谈生成）
- **严禁仅凭源码臆测产品定位**。必须先向用户发起 **≤ 5 题**精炼访谈：① 目标用户；② 核心使用场景；③ 明确的 Non-goals（不做什么）；④ 关键技术/产品取舍；⑤ 量化成功标准。
- 基于用户真实回答填充 `templates/PRODUCT.md.tmpl`。

### 证据锚点 Frontmatter
每份生成的 `AGENTS.md` 和 `docs/*.md` 顶部写入轻量 YAML frontmatter：

```yaml
---
verified_at: <git_sha>
anchors:
  - src/**
---
```

生成完毕后立刻运行 `scripts/check.py` 确认退出码 `0`。

## 2. `check` — 零 Token 确定性漂移检查

运行纯标准库脚本（Python 3.11+，零第三方依赖，不消耗 LLM 额度）：

```bash
uv run --python 3.11 python <skill-dir>/scripts/check.py --repo <repo-path>
# 可选参数：--drift-threshold 5（默认 5）、--json
```

> 若系统 `python3` 已是 3.11+，可直接用 `python3 <skill-dir>/scripts/check.py --repo <repo-path>`。

检查项：
- `AGENTS.md`（≤ 60 行）与每份 `docs/*.md`（≤ 120 行）行数预算；
- Frontmatter 中 `verified_at` + `anchors` 的 Git 漂移统计（`git diff --name-only <verified_at>..HEAD` 命中数 ≥ 阈值报 `FAIL`，1..阈值-1 报 `WARN`；非 git 目录优雅降级为 `INFO`）；
- 文档内反引号与 Markdown 相对路径断链检查（自动排除代码块、URL、命令、通配符与 `.agents/evidence/`）；
- `.agents/verify.toml` 存在性与 `tomllib` + Schema 校验；
- `CLAUDE.md` 若存在且非 `@AGENTS.md` 指针且 > 30 行报 `WARN`。

退出码：`0` 通过（无 FAIL）｜`1` 存在 FAIL｜`2` 参数或路径错误。

## 3. `refresh` — 按需更新与严格修剪

1. **先跑确定性检查**：仅在 `scripts/check.py` 标红（`FAIL` 或需要处理的 `WARN`）时才进入 `refresh`。
2. **修剪优先**：优先删除过时条目、原地修正失效路径与命令，绝不往末尾无休止追加；若文件达到或超出预算（`AGENTS.md` ≤ 60 行，`docs/*.md` ≤ 120 行），**必须先删旧内容再加新内容**。
3. **只出 diff 给人审**：向用户展示精确 diff 与更新理由，经确认后落盘并把 `verified_at` 更新为当前 `HEAD` SHA，严禁静默改写。
4. **复检闭环**：落盘后重跑 `scripts/check.py` 确认退出码 `0`。
