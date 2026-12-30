---
name: verify
description: Prove a code change works before saying done - run .agents/verify.toml checks via scripts/evidence.py, attack the diff with 3+ adversarial inputs, report only evidence-backed results or UNVERIFIED. Use after any non-trivial code change.
---

# verify:证据驱动的完成闭环

**核心规则**:只能引用真实跑出来的证据。没跑过,就写 `UNVERIFIED`。
没有证据却声称 PASS(编造、推测、"应该能过")属于**严重违规**,性质比任务失败更恶劣。

`scripts/evidence.py` 以下简称 `EVIDENCE`,指本 skill 目录下的脚本。用 Python 3.11+ 运行(`uv run --python 3.11 python` 或 `python3`)。

## 何时使用

- 对代码、配置或构建做了实质改动,准备说"完成 / 修好了 / 可以合并"之前。
- 纯文档改动、纯问答不需要。改动只有一两行时也要跑,但对抗步骤可以缩到 1 个用例。

## 4 步闭环(必须按顺序完成)

### ① 确定验证命令
1. 优先读 `<repo>/.agents/verify.toml`(格式见下方)。
2. 文件不存在时,从项目根目录 `AGENTS.md` 的 build/test/lint 命令中提取,通过 `--cmd NAME=COMMAND` 传入;不要自己编造命令。
3. 两者都没有时:找最小的真实可运行入口(测试框架、`python -m py_compile`、`node --check`、`cargo check`)。确实没有就跳到报告,写 `UNVERIFIED`,并建议用户运行 `repo-docs init`。

### ② 实跑并留证据(不准口头宣称)
```bash
python EVIDENCE --repo <repo>                                  # 读取 verify.toml
python EVIDENCE --repo <repo> --cmd unit="uv run pytest -q"    # 临时追加或覆盖同名检查
```
- 退出码:`0` 表示所有 `required` 检查都通过;`1` 表示有失败、超时或超出 `max_duration_ms` 预算;`2` 表示用法或配置错误。
- 证据写在 `<repo>/.agents/evidence/<UTC时间>-<sha>.json`,记录 cmd、exit_code、duration_ms、超时/超预算标志、输出末尾(已脱敏)、git HEAD,以及工作区里被改动的测试文件。
- 失败就修代码,然后**重跑**,直到通过,或确认无法修复并如实报告。不要改弱测试、跳过测试或放宽断言来换取 PASS。
- 如果提示 `.agents/evidence/ is NOT git-ignored`,只把这条提醒转告用户,不要擅自修改 `.gitignore`。

### ③ 对抗性尝试(针对本次 diff 构造至少 3 个能搞坏它的输入)
- 按项目类型从 [references/adversarial.md](references/adversarial.md) 里挑选,**必须针对本次改动的代码路径**,不要泛泛罗列。
- 每个用例都要真实执行(写成临时测试、CLI 调用或 curl),记下"输入 → 实际观察到的输出"。
- 发现问题:先修复 → 再回到 ② 重跑 → 然后继续对抗。
- 对抗用例有长期价值的,补成正式测试,并在报告里声明新增或修改了测试。

### ④ 收尾:零 Token 的文档漂移检查(按条件执行)
满足以下全部条件时,顺带运行一次:项目根目录有 `AGENTS.md`、能找到 repo-docs skill 的 `scripts/check.py`、verify.toml 里 `[docs] check_after_verify` 不是 `false`。
```bash
python <repo-docs>/scripts/check.py --repo <repo>
```
只报告 FAIL/WARN 和建议(例如"需要运行 repo-docs refresh")。不要在 verify 流程里改写文档。

## 报告格式(固定)

```
## Verify Report
- Verdict: PASS | FAIL | UNVERIFIED: <原因>
- Evidence: .agents/evidence/<file>.json  (HEAD <sha>, dirty=<bool>)
- Checks: <name> PASS exit=0 1234ms | <name> FAIL exit=1 ...   ← 只照抄证据文件里的数据
- Adversarial (>=3):
  1. <输入> -> <实际输出> -> OK | BUG(已修复,见重跑证据 <file>)
  2. ...
- Tests changed: none | <文件列表>(说明为什么改;没有削弱断言)
- Docs drift: skipped | check.py: FAIL=<n> WARN=<n> <要点>
- Not covered: <没验证到的部分及原因>
```

仅当逻辑改动影响关键行为时,在报告中用同一输入对比改动前后的实测结果。缺少实测值时,在对应栏写 `UNVERIFIED` 并注明原因。

| Input | Expected | Baseline | Current | Evidence |
|---|---|---|---|---|
| 输入与条件 | 预期行为 | 改动前实测 | 改动后实测 | 前后证据路径 |

规则:
- Verdict 只能来自证据文件里的 `summary.verdict`,加上对抗结果。两者有任何一项没完成,就写 `UNVERIFIED`。
- `changed_test_files` 不为空时,必须在 "Tests changed" 里逐个说明。
- 允许写"部分验证":Verdict 写 `UNVERIFIED`,并在 "Not covered" 里列清楚。

## `.agents/verify.toml` 格式(version 1,与 repo-docs 共用)

```toml
version = 1
[evidence]
dir = ".agents/evidence"     # 默认值
max_tail_lines = 40          # 默认值
[docs]
check_after_verify = true
[[checks]]
name = "unit-tests"
cmd = ["uv", "run", "pytest", "-q"]   # 推荐写成 list,不经 shell;写成 str 也可以,只有加 shell = true 才会经 shell 执行
timeout_sec = 120                     # 默认 120
required = true                       # 默认 true
# cwd = "."                           # 相对于 repo 的路径
# max_duration_ms = 60000             # 量化耗时预算,超出即判 FAIL
```

## 禁止事项
- 没有证据文件,却写 "tests pass" 或 "verified"。
- 为了变绿,删除、跳过、放宽测试或检查,却不在报告里声明。
- 拿 lint、格式化或类型检查冒充行为验证(它们只能作为补充)。
- 在 verify 流程里改 `.gitignore`、改写文档,或执行与验证无关的破坏性命令。
