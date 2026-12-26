# ms-relay

通过 ModelScope **dataset** 仓库在本地、Colab 和远程训练机间中转文件。支持双站点、逐卷检查点、并发拉取、逐文件 SHA-256 校验和离线生成 ml-orch-v2 任务。Python ≥3.11。

## PowerShell 5.1 快速开始

在包含 `ms-relay` 的目录运行。命令逐条执行，检查 `$LASTEXITCODE` 后再继续。先在受保护位置准备仅含 Token 的文本文件，数据目录和回执位置应与凭据分开。

```powershell
uv sync --project ms-relay --dev
uv run --project ms-relay ms-relay doctor --endpoint auto --json
uv run --project ms-relay ms-relay push .\images --endpoint cn --transfer-id demo1234 --dry-run --json
uv run --project ms-relay ms-relay push .\images --endpoint cn --transfer-id demo1234 --receipt-out .\relay_receipt.json --json
uv run --project ms-relay ms-relay status --from-receipt .\relay_receipt.json --json
uv run --project ms-relay ms-relay pull .\restored --from-receipt .\relay_receipt.json --workers 4 --json
uv run --project ms-relay ms-relay clean --from-receipt .\relay_receipt.json --json
```

最后一条只列计划。检查站点、仓名、ID、路径和其他接收方需求后才加 `--yes`。没有配置站点默认仓时，临时私有仓为 `<username>/ms-relay-demo1234`。指定 `--repo alice/transfer` 则使用共享仓的 `relays/demo1234/`，后续以 `alice/transfer:demo1234` 寻址。TARGET 与 `--from-receipt` 互斥。

### 单文件双向示例

假设两端已各自配置同站点凭据，发送方用户名为 alice。按顺序运行，DEST 是接收目录，保留文件名。两个方向各用独立 ID。

| 顺序 | 位置 | 命令 |
|---|---|---|
| 1 | Windows 本机 | `uv run --project ms-relay ms-relay push .\train.zip --endpoint cn --transfer-id train2026` |
| 2 | Linux 训练机 | `python3 ms_relay_standalone.py pull alice/ms-relay-train2026 /mnt/datasets --endpoint cn` |
| 3 | Linux 训练机 | `python3 ms_relay_standalone.py push /mnt/runs/best.pt --endpoint cn --transfer-id best2026` |
| 4 | Windows 本机 | `uv run --project ms-relay ms-relay pull alice/ms-relay-best2026 .\models --endpoint cn` |

## 配置与网络

在 `~/.config/ms-relay/config.toml` 中为每个站点配置独立凭据。只用一站时，省略另一站的表和凭据即可。可用 `--config` 另选 TOML 文件。表内相对路径从该文件所在目录解析。

```toml
endpoint = "auto"
network = "direct"

[sites.cn]
token_file = "token_cn.txt"
default_repo = "alice_cn/transfer"

[sites.ai]
token_file = "token_ai.txt"
default_repo = "alice_global/transfer"
```

| 站点 | 凭据优先级，从左到右 |
|---|---|
| cn | `--token-file-cn` → `MODELSCOPE_API_TOKEN_CN` → `sites.cn.token_file` → `sites.cn.token` → `~/.config/ms-relay/token_cn.txt` |
| ai | `--token-file-ai` → `MODELSCOPE_API_TOKEN_AI` → `sites.ai.token_file` → `sites.ai.token` → `~/.config/ms-relay/token_ai.txt` |

从旧配置迁移时，把顶层的 `token_file`、`token`、`default_repo` 移入相应站点表。旧的 `token.txt` 仍受上传保护，不能用于自动认证。通用 `--token-file` 或 `MODELSCOPE_API_TOKEN` 仅在命令行显式指定 `--endpoint cn` 或 `--endpoint ai` 时绑定到该站。同一层内站点专用值优先，命令行优先于环境变量。两站令牌相同会退出 8。凭据文件应置于源树之外，禁止把明文放在参数、注释、提交记录或任务配置中。

### 选站与查询

```powershell
ms-relay doctor --endpoint auto --json
ms-relay push .\images --endpoint auto --receipt-out .\images.json
ms-relay ls --endpoint cn --repo alice_cn/transfer
ms-relay ls --all-sites --json
ms-relay status --from-receipt .\images.json
```

- `--endpoint` 覆盖 `MS_RELAY_ENDPOINT` 和配置。新推送在 auto 下只有一个凭据时直连该站。两站均配置时并行执行只读 `whoami()`，不重试，合计最多等待 `min(5 秒, --timeout)`。两站可用时选往返耗时较低的一站，差距小于 50 ms 时选 cn。仅一站可用时选该站，查看 `sites` 中另一站的诊断。上传一旦选站，后续错误均在原站处理。每次推送只写一站，不做跨站镜像。
- `doctor --endpoint auto` 报告各站认证结果、凭据来源、用户名、耗时、SDK 版本与代理状态，不显示令牌尾号。推荐站点见 `site`、`endpoint`，原因见 `selection_reason`。可固定站点单独诊断。
- 共享仓由 `--repo` 或该站的 `default_repo` 指定，`--namespace` 可显式选择临时仓。双站 auto 下 `ls` 须指定站点或 `--all-sites`。后者按 `sites.cn.transfers` 和 `sites.ai.transfers` 分组，使用各自的默认仓，或对两站使用同一个 `--repo` 名称。
- 双站 auto 下，`pull`、`status`、`clean` 用完整回执定位，直接提供 TARGET 时须固定站点。回执优先于默认站点和默认仓库。显式站点与回执冲突时在联网前退出 8，缺少该站凭据时退出 3。两站同名仓库彼此独立。
- `--network` 覆盖 `MS_RELAY_NETWORK` 和配置。默认 direct 屏蔽环境、WinINET 代理和 requests 会话继承。env 保留系统代理。两种模式均在启动探测线程、压缩进程和下载进程前移除三个令牌环境变量，退出后恢复。隔离为进程级，建议每个命令单独进程。API 超时默认 60 秒。用 `-v` 将诊断栈写到 stderr。

## 传输与恢复

自动 ID 为 UTC 时间加 8 位随机十六进制。手工 ID 用 4–64 位小写字母、数字、点、下划线或短横线，以字母或数字开头，并遵守 Windows 路径约束。默认只写私有仓，公开需显式 `--visibility public`。复用前复核可见性。禁用 SDK 上传器隐式建仓回调，缺少该回调时拒绝上传。单个 ID 同时只用一个写入者，清理时避免其他客户端改写仓库。

- `push` 扫描并冻结文件身份和摘要。auto 对单文件、至多 20 个文件且嵌套不超过 3 层、低于 1 MiB 的文件至多 10 个的目录使用 raw。其他目录采用 PAX tar。仅传普通文件，空目录不保留。单个文件超过卷上限时分成数字切片，即使在 pack 中也用原始切片。业务文件与控制清单物理隔离。
- `--part-size` 默认 2GiB，范围 1MiB 到 50GiB，按未压缩字节规划。仅 pack 可用 `--compress gzip` 或 `zstd`。zstd 依次探测 compression.zstd、zstandard、zstd 命令。临时目录一次保留一卷，预留头部、10% 和 64 MiB。每卷确认后发布清单，末卷直接进入 complete。
- 自动生成 ID 可用于双站 auto 的新推送。手工给出 `--transfer-id` 时请固定 `--endpoint cn` 或 `--endpoint ai`，或用 `--resume-from` 锁定原任务。确认只新建时可以加 `--no-resume`，它拒绝复用已有清单。缺少未提交卷的源文件会中止。已提交卷在远端缺失或大小、已提供的 SHA 异常时停止。
- 推送临时目录按站点、仓库、远端前缀和 ID 隔离。共用同一临时目录时，同一传输的并发写入会以 8 退出。结束后释放系统锁并保留空的 `.active.lock`，请勿在推送期间删除它。不同机器或不同临时目录之间仍需自行保证单写。
- 建议每次推送都指定源树外的 `--receipt-out`，双站 auto 加 `--consume` 时必填。首次远端写入前原子保存 `state=in_progress` 定位文件，成功后替换为完整 v1 回执。只有完整回执可用于 `--from-receipt`。
- 中断后可执行 `ms-relay push .\images --resume-from .\images.json --receipt-out .\images.json`，沿用原源路径、可见性、分卷和消费选项。定位文件或完整回执锁定站点、仓库、模式、ID 和前缀。也可以按失败 JSON 中的 `resume_hint` 指定原站、仓库和 `--resume --transfer-id 原ID`。这两种显式续传都要求原清单存在，原站不可达时停止。若在首个检查点前失败，先在原站核对仓库和清单，再决定是否按原站和 ID 启动新推送。源已全部消费时仍保留原路径参数。
- **不可逆**的 `--consume` 只用于已获授权的可写临时源。先用 `--consume --dry-run` 检查清单。每个文件所有卷上传并确认清单后再校验身份与内容，逐文件 unlink。失败前已消费的文件不会回滚。根目录、工作目录及祖先、家目录、Drive、只读沙箱、链接和重复身份均受保护。远端副本仍需独立备份。
- `--consume` 在删源前核验每卷 SHA-256。列表缺少哈希时会回读，需额外流量和单卷临时空间。无法验证时保留尚未消费的源文件。
- `pull` 默认并发下载 4 卷，可选 1 到 16。每卷独立运行，`--stall-timeout` 默认 180 秒。只有载荷字节数超过历史最高值才重置计时，收齐后合并与校验另有一次两倍时长的宽限期。超时先终止并回收子进程，再清理和重试。瞬时错误及下载损坏默认重试 3 次。清单读取和列表查询同样遵循 `--retries`。
- 暂存目录按传输 ID、清单摘要和目标路径隔离。保留空的 `.active.lock`，同一暂存目录被占用时退出 8。`--keep-staging` 保留分卷。后续拉取可以复用校验通过的分卷，仅清理本次新建的分卷和临时目录。若要再次推送整个目标目录，请将 `--tmp-dir` 置于目标之外。
- DEST 含无关文件或目录时，用 `--merge` 保留它们并添加新文件。同名文件内容相同则跳过，内容不同返回 8，覆盖需显式授权 `--overwrite`。仅有清单文件、其父目录及根部 `.ms-relay-staging` 时可直接重拉。先预检所有路径和归档，再在目标同盘核验并原子发布每个文件。操作整体不提供事务回滚。确保有分卷和解包两份空间。
- 有清单时，clean 先核验全部待删分卷，缺哈希时回读。当前传输 data/ 下有外来文件时，即使 `--files-only` 也会在首次删除前停止。预演与实删返回计划路径 paths。中断时检查已确认删除数 deleted_count 和 partial_deletion。若有 deletion_unconfirmed，请先核实远端状态。
- 默认拒绝未完成清单。`--allow-incomplete` 仅恢复完整文件且不得联用清理。多机分发保留默认远端副本。仅在最后一台接收机验证成功且已授权时使用 `pull --clean --yes`。
- `clean` 默认预演，`--dry-run` 高于 `--yes`。ModelScope 新建 dataset 可能自带 `.gitattributes` 和 `README.md`。仅对明确新建且无其他文件的临时仓，在首卷上传前记录 `initial_boilerplate`（路径、SHA-256 和字节数，空仓为 `[]`）。整仓删除要求基线完整匹配。已有仓、缺基线的旧清单、平台文件改动或外来文件都会阻止整删，查看 `skip_reason` 和 `manual_delete_url`。
- 实测删仓可能返回权限拒绝 403 或 10020301011。默认降级为只清本次载荷和清单，保留平台文件，检查 `degraded`、`files_deleted` 和 `repo_deleted`。配额类 403 返回 4，不降级。`--strict-delete` 在整删资格不符时返回 8，权限拒绝返回 3，两种情况均不删载荷。显式 `--files-only` 优先。共享仓、残骸清理均逐文件删除。无清单残骸需 `--force-no-manifest --endpoint cn|ai --yes`，仅处理白名单数字卷。每批至多 100 个精确路径，清空 data 后最后删清单。Git LFS 历史仍可能占配额。

### 容量估算

设源文件共 S，上传卷总量 P，最大卷 V。推送端在已有源之外预留约 `1.1 × V + 64 MiB` 和 tar 头部余量。多根收集另需 S。接收端默认同盘至少预留 `P + S` 和缓存余量，分盘时 staging 留 P，目标盘留 S。解包后再打包的任务还需另留 S。以 40 GiB 不压缩数据、2 GiB 分卷为例，多根推送的工作副本和单卷约需 43 GiB，接收约需 80 GiB，另计输入挂载、旧版本 staging、输出归档和安全余量。

## 独立脚本和 ml-orch-v2

单独复制 `standalone/ms_relay_standalone.py` 到目标机，安装 `modelscope>=1.40.3` 与 `modelscope-hub>=0.7.3`。可用 `python3 ms_relay_standalone.py --help`。脚本与包共用解析器。以下生成 JSON 并预演，不提交任务。

配方默认用 `python3`。Windows 节点仅有 `python.exe` 时，在生成配方的命令中加 `--python python`。此选项作用于配方的所有节点。`--prep-cmd` 和 `--ensure-modelscope` 需要 POSIX `sh`，原生 Windows 可预装依赖并使用直接执行的配方。

离线配方必须显式指定 `--endpoint cn` 或 `--endpoint ai`。提供 `--token-uri-cn`、`--token-uri-ai` 时只挂载所选站点的凭据，缺少对应参数时可用 `--token-uri` 指定该站凭据。Colab → AutoDL 跨境中转建议两端固定 `--endpoint cn`，确认两端均能访问同一私有仓并获准传输数据。自动探测只反映发起端的链路。

```powershell
uv run --project ms-relay ms-relay recipe drive-to-ms --endpoint cn --input-root store://data/images --token-uri-cn store://private/auth-cn.txt --transfer-id demo1234 --out push.json
uv run --project ms-relay ms-relay recipe preprocess-to-ms --endpoint ai --input-root store://data/images --token-uri-ai store://private/auth-ai.txt --prep-cmd 'mkdir -p payload && cp -r ../inputs/images payload/ && chmod -R u+w payload' --out prep.json
uv run --project ms-relay ms-relay recipe ms-to-drive --endpoint cn --token-uri store://private/auth-cn.txt --namespace alice --transfer-id demo1234 --out pull.json
uv run --project ms-relay ms-relay recipe colab-to-remote --endpoint cn --input-root store://data/images --token-uri-cn store://private/auth-cn.txt --push-needs T4 --pull-needs A100 --disk-gb 120 --pull-dest /home/alice/work/datasets/demo1234 --out workflow.json
ml-orch-v2 --json plan GRANT '@push.json'
ml-orch-v2 --json wf plan GRANT '@workflow.json'
```

将脚本预放到 `store://data/code/ms_relay_standalone.py` 或指定 `--code-uri`。存储路径需在 Grant 范围内且对目标可达。凭据用只读 inputs 单独挂载，关闭 input_cache。单根只传数据子树，多根会复制选定子树到 work/payload，需要额外磁盘。可信的预处理命令应在 work/payload 生成数据，严禁复制整个 inputs。可用 `--ensure-modelscope` 安装依赖。推送声明并写入 `../out/relay_receipt.json`。ms-to-drive 输出单个未压缩 tar，默认 `../out/payload.tar`。DAG 通过上游回执寻址，远端必须提供持久绝对路径。提交前按设备、预算和授权范围核对资源偏好、存储、可用空间及超时。

ms-to-drive 和 colab-to-remote 支持将 `--workers`、`--stall-timeout`、`--merge` 传给拉取步骤。生成的包装脚本透传子命令退出码。ms-to-drive 在拉取成功后归档，排除暂存目录。

示例假设 Grant 含 Colab T4 和远端 A100。替换 GRANT、硬件名和路径，接收偏好 `--pull-needs` 必填。硬件偏好不能唯一指定机器时，请先核对可选设备和各自的挂载点。`wf plan` 检查模板、依赖和输入树，具体任务另用 `plan` 核验存储可达性、预算和磁盘。跨机配方自动带 `--require-persistent-dest`，接收端按本机语义拒绝相对路径、工作目录和 ML 沙箱路径。请确认该目录在任务结束后仍挂载。多根复制只调整副本权限。预处理命令需要可信。推送会检查两站已知凭据的路径、硬链接、完整副本，并流式检查载荷中的明文和 URL 编码形式。请勿依赖扫描来识别压缩包内或经其他编码处理的密钥。

## 自动化与开发

`--json` 的 stdout 只有一行，诊断走 stderr。成功含 `ok, cmd, data, duration_s`。失败含 `ok, cmd, error`，其中 error 包含 class、message、retryable。push 失败另含 `data` 定位字段和 `resume_hint`，连接前尚未确定的字段可能为 null。

| 退出码 | 类别 | 处理 |
|---|---|---|
| 0 | OK | 查看 dry_run、degraded 和实际结果 |
| 1 / 2 | UNKNOWN / USAGE | 查诊断或修正参数 |
| 3 / 4 | AUTH / UNAVAILABLE | 检查权限或配额 |
| 5 / 6 | NOT_FOUND / TRANSIENT | 检查对象或稍后重试 |
| 7 / 8 | INTEGRITY / GUARDRAIL | 停止写删并核实数据与范围 |
| 9 / 10 | BUDGET / WAIT_TIMEOUT | 保留 |

4、6、10 的 retryable 为真。修改核心后重建脚本，再运行离线测试。测试通过严格模拟 SDK 服务避免云端读写。Python 3.12 及以上且存在本机 ml-orchestrator-v2 源码时额外验证实际解析器。

```powershell
uv run --project ms-relay python ms-relay/scripts/build_standalone.py
uv run --project ms-relay pytest ms-relay/tests -v
```
