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
4. 预演后按相同 ID 和参数上传或续传。默认 2 GiB 分卷，压缩应指定 `--mode pack`。确认 status 的 state 为 complete 且 missing_parts 为空。pull 默认保留远端。预留分卷和最终数据空间。
5. 仅在已获明确授权时使用 `--consume`、`--overwrite` 或执行删除。消费前加 `--dry-run` 检查 would_consume_files。只消费可写临时数据。每个源文件的所有卷都须有匹配的远端 SHA-256。列表缺哈希时，程序会回读分卷并计算 SHA-256，需额外下载流量和单卷临时空间。仅大小相同、回读失败或清单变化均不能授权删源。已消费的其他文件无法回滚。
6. clean 默认预演，核对 paths 后才用 `--yes`。有清单时，预演与实删均先核验整个计划，包括各卷内容和当前传输 data/ 下的额外文件。发现替换或外来载荷即停止，`--files-only` 也不例外。失败时检查 deleted_count（已确认删除的路径数）、partial_deletion 和 deletion_unconfirmed。无法确认时先重查远端。无清单残骸仅可用显式站点和 `--force-no-manifest --yes` 清理白名单数字卷。多机分发期间禁止提前清理。自动清理需要 `pull --clean --yes`，禁止联用 `--allow-incomplete`。

## 拉取与重试

- DEST 含清单以外的文件或目录（包括空目录）时，默认退出 8。使用 `--merge` 保留它们、补齐缺失文件并跳过内容相同的文件。同名内容不同仍退出 8，只有 `--overwrite` 允许覆盖。仅有本清单文件、其父目录和根部 `.ms-relay-staging` 时，可直接重复拉取。
- `--workers` 默认 4，范围 1 到 16。每卷下载使用独立子进程。`--stall-timeout` 默认 180 秒，仅当有效载荷字节数超过历史最高值才重置计时。达到预期大小后，SDK 合并与校验最多再用两倍超时时间。超时先终止并回收进程，再清理本次临时目录并重试。耗尽重试返回 6。无法回收则保留现场并退出 8。
- `--tmp-dir` 可由不同目标共用。传输 ID、清单摘要和目标绝对路径共同确定暂存目录。同一目录被占用时退出 8。空的 `.active.lock` 会保留，请勿删除。需要将 DEST 再次作为推送源时，拉取时请把 `--tmp-dir` 放在 DEST 之外。
- push、pull、status、ls 和 clean 的清单读取、列表查询遇瞬时错误时按 `--retries` 重试，默认 3 次，范围 0 到 10。删除请求不会因确认失败而盲目重发。

## 单文件往返与中断

假设同一账号 alice 在 cn 站传输，本地使用已安装的 ms-relay，训练机使用独立脚本。按两端次序执行。

```text
本地    ms-relay push train.zip --endpoint cn --transfer-id train2026
训练机  python3 ms_relay_standalone.py pull alice/ms-relay-train2026 /mnt/data --endpoint cn
训练机  python3 ms_relay_standalone.py push /mnt/runs/best.pt --endpoint cn --transfer-id best2026
本地    ms-relay pull alice/ms-relay-best2026 ./models --endpoint cn
```

- `--consume` 时指定源树外的 `--receipt-out`。首次删源前写入 `in_progress`，仅供找回定位信息。中断后从该文件或失败 JSON 的 data 读原 ID、仓库和站点，核对 status，原路径和参数加 `--resume --transfer-id 原ID` 继续。源已空也沿用原路径。完整回执才可用于 `--from-receipt`。
- 估算容量时推送额外留最大卷的 1.1 倍、tar 头和 64 MiB，多根工作副本再留一份源大小。接收留所有卷加还原数据及缓存余量，归档另留一份。40 GiB 未压缩数据的接收端约需 80 GiB 加余量。
- 新建临时仓的 `.gitattributes`、`README.md` 按 `initial_boilerplate` 的路径、SHA-256、字节数核对。缺基线、文件改动或额外文件均跳过整删，检查 `skip_reason`。实测删仓权限 403 可降级，配额 403 返回 4。严格整删资格不符返回 8，权限拒绝返回 3，均保留载荷。显式 `--files-only` 优先。

## ml-orch-v2

使用 `recipe KIND --token-uri store://private/auth.txt --out task.json` 离线生成，具体参数见 [README](README.md)。单文件 `standalone/ms_relay_standalone.py` 对应默认 `store://data/code/ms_relay_standalone.py`，需要 modelscope ≥1.40.3 和 modelscope-hub ≥0.7.3。凭据置于 inputs，数据置于 input_roots，input_cache 固定 off，env 无密钥。

节点默认用 `python3`。Windows 节点仅有 `python.exe` 时，生成配方时加 `--python python`，确保所有节点都能运行该命令。`--prep-cmd` 和 `--ensure-modelscope` 需要 POSIX `sh`。ms-to-drive 和 colab-to-remote 可将 `--workers`、`--stall-timeout`、`--merge` 传给拉取步骤。纯上传配方传这些参数会退出 2。多根复制和归档包装脚本透传子进程退出码，拉取失败时不打包。

- drive-to-ms 选 `--input-root` 的数据子树，禁止推整个 inputs。
- preprocess-to-ms 的可信 `--prep-cmd` 生成 `../work/payload`，只对可写工作副本使用 consume。
- ms-to-drive 指定仓库或 namespace 和 transfer ID，输出单文件 `../out/payload.tar`。
- colab-to-remote 通过 `@push_colab/relay_receipt.json` 传递回执，必须设置 `--pull-needs` 和接收机持久绝对路径 `--pull-dest`。自动启用 `--require-persistent-dest`，拒绝接收机的相对路径和沙箱目录。确认挂载在任务结束后仍保留。

假设已授权 Colab T4 推送和远端 A100 接收，替换硬件名和 GRANT 后先预演。硬件偏好可能命中多台设备，核对实际候选节点。`wf plan` 校验工作流与依赖，单任务用 `ml-orch-v2 --json plan GRANT '@task.json'` 另查预算、存储与磁盘。

```powershell
ms-relay recipe colab-to-remote --input-root store://data/images --token-uri store://private/auth.txt --push-needs T4 --pull-needs A100 --disk-gb 120 --pull-dest /home/alice/work/datasets/demo --out workflow.json
ml-orch-v2 --json wf plan GRANT '@workflow.json'
```

## 结果

成功读 ok、cmd、data、duration_s。失败读 error.class、message、retryable。退出码 0 OK，1 UNKNOWN，2 USAGE，3 AUTH，4 UNAVAILABLE，5 NOT_FOUND，6 TRANSIENT，7 INTEGRITY，8 GUARDRAIL，9 BUDGET，10 WAIT_TIMEOUT。遇到 7 或 8 停止写删，保留现场并核查原因。
