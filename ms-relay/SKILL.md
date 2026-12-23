---
name: ms-relay
description: Use for verified, resumable ModelScope dataset transfers between local machines, Colab and remote training nodes, safe cleanup, or generation of ml-orch-v2 task and workflow JSON.
---

# ModelScope 数据中转

## 调用

使用 Python 3.11+ 和 uv。PowerShell 5.1 逐条执行并检查 `$LASTEXITCODE`，不要用 `&&` 串联命令。命令支持 `--json`，stdout 单行结果，诊断走 stderr。

```powershell
uv run --project "<SKILL_DIR>" ms-relay doctor --json
uv run --project "<SKILL_DIR>" ms-relay push "<SRC>" --transfer-id "<ID>" --dry-run --json
uv run --project "<SKILL_DIR>" ms-relay push "<SRC>" --transfer-id "<ID>" --receipt-out "<RECEIPT>" --json
uv run --project "<SKILL_DIR>" ms-relay status --from-receipt "<RECEIPT>" --json
uv run --project "<SKILL_DIR>" ms-relay pull "<DEST>" --from-receipt "<RECEIPT>" --json
uv run --project "<SKILL_DIR>" ms-relay clean --from-receipt "<RECEIPT>" --json
```

1. 确认源、目标、站点、仓库、数据可见性和授权。先 doctor。凭据优先级为 `--token-file`、`MODELSCOPE_API_TOKEN`、`~/.config/ms-relay/config.toml` 中的 token_file 或 token、同目录 token.txt。严禁将明文放入参数、日志、任务配置或数据树。
2. 默认 `--endpoint auto` 先 cn，仅明确凭据拒绝才试 ai。可固定站点。默认 `--network direct` 绕过系统代理，需沿用代理时选 env。环境变量为 MS_RELAY_ENDPOINT、MS_RELAY_NETWORK。
3. 默认临时私有仓 `owner/ms-relay-ID`。共享仓用 `--repo owner/name`，通过 `ls --repo owner/name` 枚举，以 `owner/name:ID` 或回执定位。优先使用回执，禁止与 TARGET 同传。一个 ID 只允许一个写入者。公开发布需明确授权。
4. 预演后按相同 ID 和参数上传或续传。默认 2GiB 分卷，压缩应指定 `--mode pack`。确认 status 的 state 为 complete 且 missing_parts 为空。pull 默认保留远端；默认 4 线程，允许 1 到 16。预留分卷和最终数据空间。
5. 仅在已获明确授权时使用 `--consume`、`--overwrite` 或执行删除。消费前加 `--dry-run` 检查 would_consume_files。只消费可写临时数据，每个源文件在所有卷和清单均确认后才删除，无法整体回滚。不要绕过链接、保护目录、站点、可见性、哈希和路径护栏。
6. clean 默认预演，核对精确范围后才用 `--yes`。`--files-only` 保留仓库。仅自建且无外来文件的临时仓可整仓删除。403 或业务码 10020301011 默认逐文件清理，检查 degraded、repo_deleted、files_deleted 和 manual_delete_url，不承诺 LFS 历史立即释放。`--strict-delete` 禁止降级。无清单残骸仅可用显式站点和 `--force-no-manifest --yes` 删除白名单数字卷。多机分发期间禁止提前清理。自动清理需要 `pull --clean --yes`，禁止联用 `--allow-incomplete`。

## ml-orch-v2

使用 `recipe KIND --token-uri store://private/auth.txt --out task.json` 离线生成，具体参数见 [README](README.md)。单文件 `standalone/ms_relay_standalone.py` 对应默认 `store://data/code/ms_relay_standalone.py`，需要 modelscope ≥1.40.3 和 modelscope-hub ≥0.7.3。凭据置于 inputs，数据置于 input_roots，input_cache 固定 off，env 无密钥。

- drive-to-ms 选 `--input-root` 的数据子树，禁止推整个 inputs。
- preprocess-to-ms 的可信 `--prep-cmd` 生成 `../work/payload`，只对可写工作副本使用 consume。
- ms-to-drive 指定仓库或 namespace 和 transfer ID，输出单文件 `../out/payload.tar`。
- colab-to-remote 通过 `@push_colab/relay_receipt.json` 传递回执，必须设置持久绝对路径 `--pull-dest`。提交任务另遵循设备、预算、授权和存储限制。

## 结果

成功读 ok、cmd、data、duration_s。失败读 error.class、message、retryable。退出码 0 OK，1 UNKNOWN，2 USAGE，3 AUTH，4 UNAVAILABLE，5 NOT_FOUND，6 TRANSIENT，7 INTEGRITY，8 GUARDRAIL，9 BUDGET，10 WAIT_TIMEOUT。遇到 7 或 8 停止写删，保留现场并核查原因。
