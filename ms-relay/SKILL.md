---
name: ms-relay
description: Use for verified, resumable ModelScope (.cn/.ai) dataset transfers across local machines, Colab, AutoDL, and remote Linux/Windows nodes—including `doctor` site probing, cross-border routing, `--resume-from` recovery, `replicate` dual-site mirrors, v2 receipt failover, `ls --all-sites`, safe cleanup, and `ml-orch-v2` recipe generation.
---

# ModelScope 双站数据中转

需要 Python 3.11+（托管隔离运行时，严禁 `uv run` 或回退系统 Python；Windows PowerShell 用 `python -I -B "<SKILL_DIR>\scripts\run.py" ...`，5.1 逐条执行并检查 `$LASTEXITCODE`，禁止 `&&`）。所有命令支持 `--json`（stdout 单行结果，诊断走 stderr）。完整参数与容量估算见 [README](README.md)。

```bash
python3 -I -B "<SKILL_DIR>/scripts/run.py" doctor --json
python3 -I -B "<SKILL_DIR>/scripts/run.py" push "<SRC>" --endpoint cn --receipt-out "<RECEIPT>" --dry-run --json
python3 -I -B "<SKILL_DIR>/scripts/run.py" push "<SRC>" --endpoint cn --receipt-out "<RECEIPT>" --json
python3 -I -B "<SKILL_DIR>/scripts/run.py" status --from-receipt "<RECEIPT>" --json
python3 -I -B "<SKILL_DIR>/scripts/run.py" pull "<DEST>" --from-receipt "<RECEIPT>" --json
python3 -I -B "<SKILL_DIR>/scripts/run.py" clean --from-receipt "<RECEIPT>" --json
```

## 站点路由决策

| 传输拓扑 | 推荐 `--endpoint` | 原因与约束 |
|---|---|---|
| 国内 ↔ 国内（本机 / AutoDL / 国内训练机） | `auto`（通常选 `cn`）或固定 `cn` | 均直连国内 `.cn` 最快且最稳 |
| 海外 ↔ 海外（Colab ↔ Colab / 海外节点） | `auto`（通常选 `ai`）或固定 `ai` | 均走 `.ai` 避免跨境绕行 |
| **单站跨境（`Colab → AutoDL` / `国内节点 → Colab`）** | **强制固定瓶颈接收端 `cn` 或 `ai`** | **新推送 `auto` 只测发送端 `whoami()` RTT！** 例如 `Colab → AutoDL` 必须固定 `--endpoint cn`（确保 AutoDL 国内直连拉取），严禁用 `auto` |

- 新 `push` 和 `doctor` 用 `auto` 且双站均配置时，由独立进程并发探测，SDK 初始化和 `whoami()` 共用 ≤5s 期限，超时终止并回收进程。选认证 RTT 更低者（差值 `<50ms` 选 `cn`）。单站故障时选健康站并报告各站诊断。仅配单站时跳过跨站探测。**推送一旦选站，全程锁定。**
- 网络默认 `--network direct`（屏蔽环境/WinINET 代理），需沿用代理时传 `--network env`；环境变量支持 `MS_RELAY_ENDPOINT`、`MS_RELAY_NETWORK`。

## 配置与凭据

`~/.config/ms-relay/config.toml`（或 `--config PATH`）**仅允许**顶层 `endpoint`、`network` 及 `[sites.cn]` / `[sites.ai]`（相对 `token_file` 按配置目录解析）：

```toml
endpoint = "auto"   # "auto" | "cn" | "ai"
network = "direct"  # "direct" | "env"
[sites.cn]
token_file = "token_cn.txt"
default_repo = "alice_cn/transfer"
[sites.ai]
token_file = "token_ai.txt"
default_repo = "alice_global/transfer"
```

- **分站优先级**：`--token-file-{cn,ai}` > `MODELSCOPE_API_TOKEN_{CN,AI}` > `sites.{cn,ai}.token_file` > `sites.{cn,ai}.token` > `~/.config/ms-relay/token_{cn,ai}.txt`。
- `--config`、`--token-file`、`--token-file-cn` 和 `--token-file-ai` 传空路径退出 2。
- **禁用旧式无绑定凭据**：`--token-file`（退出 2）和 `MODELSCOPE_API_TOKEN`（退出 3）**仅在命令行显式指定 `--endpoint cn|ai` 时允许**，严禁与 `--endpoint auto` 混用；旧顶层 `token`/`token_file`/`default_repo` 退出 2；旧 `token.txt` 仅受防泄密保护、永不认证；`cn`/`ai` 复用同一 Token 退出 8。
- 先跑 `doctor --json`：在 `auto` 下并行检测所有已配站点，返回 `sites.{cn,ai}`、推荐 `site`、`selection_reason` 与 `token_source`（无 Token 尾码预览）。

## 回执优先、续传锁站与列举

- `status`/`pull`/`clean` **优先用回执（`--from-receipt`）**，与 `TARGET` 互斥。v1 本地先校验并自动锁定 `site`、`repo_id`（覆盖 `default_repo`）和对应站点凭据。CLI `--endpoint` 冲突直接退出 8（零网络请求）。缺少目标站点 Token 退出 3（绝不借用另一站凭据）。
- **双站 `auto` 显式寻址**：未传 `--from-receipt` 时，`status`/`pull`/`clean` 必须显式 `--endpoint cn|ai`（退出 2）；`ls` 必须传 `--endpoint cn|ai` 或 `--all-sites`（二者互斥；`--all-sites` 按 `sites.{cn,ai}` 分组列举，每站需 `--repo` 或 `sites.<site>.default_repo`）。
- **续传锁站（`--resume-from`）**：`push --receipt-out` 在首次远端写入前原子落盘 `state=in_progress` 定位文件，完成后替换为完整 v1 回执。中断后用 `push "<SRC>" --resume-from "<RECEIPT>" --receipt-out "<RECEIPT>"`（或失败 JSON `resume_hint` 中的 `--endpoint cn|ai --resume --transfer-id <ID>`）续传；**严禁续传中途切站（尤其 `--consume` 时）**。
- **防分叉门禁**：双站 `auto` 下显式传 `--transfer-id` 或 `--resume` 必须配 `--endpoint cn|ai` 或 `--resume-from`（否则退出 2，防止跨站裂脑）；`--resume`/`--resume-from` 原清单缺失直接退出 5，绝不静默切站重建；双站 `auto` + `--consume` 强制要求源树外 `--receipt-out`（退出 2）。

## 双站镜像（v2）

- 确认允许跨站复制后，在有两站独立凭据的机器执行 `python3 -I -B "<SKILL_DIR>/scripts/run.py" replicate --from-receipt cn.json --to ai --receipt-out both.json --dry-run --json`。预演检查暂存与回执路径、已有目标仓可见性和前缀冲突，列举失败即停，不下载数据卷。核对目标仓、ID 与卷大小后去掉 `--dry-run`。反向用 `--to cn`。禁用 `--endpoint`、`--consume`。
- 输入完整 v1 或仅含源站的 v2，默认沿用源 ID 和可见性。上传前扫描凭据，逐文件核验 SHA-256（tar 逐成员校验，分片文件额外下载一遍跨卷扫描），据此重算内容摘要。严格校验时 SDK 每卷只用单流下载，调高 `--workers` 也不会并行分段。目标卷全部通过校验后才发布 `complete`，缺哈希时回读。发布后再次回读无稳定标识的卷并复查列表和对象身份，再原子写 v2（可同路径）。失败查 `data.target`、`data.rollback`、`data.receipt`。v2 不可用于 `push --resume-from`。
- `status --from-receipt both.json` 默认查全部站，`--endpoint cn|ai` 可固定单站。清单须与列表中的路径、大小和可用哈希一致。缺哈希的卷列入 `unverified_parts`，该站 `complete=false`。`pull DEST --from-receipt both.json` 按 RTT 选站，显式配置失效的站点报告 `AUTH`。仅自动选站且还原前遇 4/5/6 可切换一次，卷校验失败保留退出码 7。任一任务清理、回收或关闭失败均阻止切换。
- `clean --from-receipt both.json` 默认预演所有站。实删须 `--yes --site cn|ai|all`，单站也可用 `--endpoint cn|ai` 代替 `--site`。所选站全部预检通过才逐站复核删除方式、路径、对象身份和已验证的平台文件摘要。只删文件的计划不能升级为整仓删除。失败或中断即停。仅跳过站点不会标为部分删除。查 `sites`、`skipped_sites`、`partial_site_cleanup` 与 `deletion_unconfirmed`。禁用 `--force-no-manifest`。
- `--site` 仅用于 v2 清理，与 `--endpoint` 互斥。不得用于 v1 或 `TARGET`（退出 2）。
- v2 `pull --clean --yes` 必须显式指定 `--site cn|ai|all`。清理范围独立于实际下载站点；显式 `--transfer-id` 须同时匹配全部下载候选站和选定清理站。清理失败仍保留还原结果，详情见 `data.clean`。仍有接收方时不要清理。完整流程见 [README](README.md#双站镜像v2)。

## 远程配方（ml-orch-v2）与独立脚本

- **显式站点 + 最小凭据挂载**：`recipe` 离线生成**必须显式 `--endpoint cn|ai`（严禁 `auto`，退出 2）**。传 `--token-uri-cn` / `--token-uri-ai`（或单站 `--token-uri`），配方**仅挂载目标站单份凭据**到 `inputs`（`input_cache: "off"`、`env: {}`，绝不同时挂载双站 Token；双 URI 相同退出 8）。
- 独立脚本 `standalone/ms_relay_standalone.py`（默认 `store://data/code/ms_relay_standalone.py`）需 `modelscope>=1.40.3` 与 `modelscope-hub>=0.7.3`。Windows 节点加 `--python python`；`--prep-cmd`/`--ensure-modelscope` 需 POSIX `sh`；`--workers`/`--stall-timeout`/`--merge` 仅用于 `ms-to-drive` 与 `colab-to-remote`。
- `colab-to-remote` 经 `@push_colab/relay_receipt.json` 传递回执，必填 `--pull-needs` 与持久绝对路径 `--pull-dest`（自动开启 `--require-persistent-dest` 拒绝沙箱/相对路径）；提交前先跑 `ml-orch-v2 --json wf plan` / `plan`。

```bash
python3 -I -B "<SKILL_DIR>/scripts/run.py" recipe colab-to-remote --endpoint cn --input-root store://data/images --token-uri-cn store://private/ms_cn.txt --push-needs T4 --pull-needs Pro6000 --disk-gb 120 --pull-dest /autodl-fs/data/demo --out workflow.json
ml-orch-v2 --json wf plan GRANT '@workflow.json'
```

## 安全红线与拉取/清理约束

- **零跨站发 Token & 子进程隔离**：严格按选定站构建 `HubApi` 并拦截异常重定向带权；`direct` 与 `env` 模式下均先剥离环境中的 `MODELSCOPE_API_TOKEN*` 再起线程/`zstd`/下载子进程。
- **双站凭据全量防泄密**：即使未选中某站点，其凭据路径/哈希/原文及旧 `token.txt` 同样禁止被打包，并在 stdout/stderr/JSON/日志/回执/配方中全量脱敏；严禁将明文放入参数、注释或任务配置。
- **不可逆 `--consume` 强校验**：仅获明确授权且用于可写临时源；先跑 `--dry-run` 核对 `would_consume_files`；每源文件全卷均须通过远端 SHA-256 正向核验（列表缺哈希时自动回读分卷，需额外流量与单卷空间）；已删文件无法回滚。
- **写入与空间**方面，`push` 默认临时私有仓 `owner/ms-relay-ID`（公开需明确授权 `--visibility public`），共享仓用 `--repo owner/name`（单 ID 仅单写入者）。默认 2 GiB 分卷，压缩需 `--mode pack`。接收端至少预留分卷+还原双份空间。
- **拉取防覆盖与假死熔断**：DEST 含无关文件或空目录默认退出 8，用 `--merge` 保留它们并跳过同内容文件（冲突仍退出 8，覆盖须授权 `--overwrite`）。`--workers` 默认 4（1–16），每卷独立可强杀子进程；`--stall-timeout` 默认 180s（仅有效载荷增长重置，合并校验享 2× 宽限，超时先终止回收再清理重试，耗尽退出 6，无法回收留现场退出 8）；`--tmp-dir` 跨目标隔离并保留空 `.active.lock`，需再推送 DEST 时将 `--tmp-dir` 置于 DEST 外。
- **清理预检**：`clean` 默认预演，核对 `paths` 后才 `--yes`。有清单时全量预检各卷与 `data/` 外来文件，`--files-only` 亦然。无清单残骸仅限显式 `--endpoint cn|ai --force-no-manifest --yes`（白名单数字卷）。多机分发期间禁止提前清理。`pull --clean --yes` 禁联用 `--allow-incomplete`。
- 清理与回滚遇对象身份变化即停，删除前复读无稳定标识的卷。每批只发一次删除请求，逐批确认，最后单独删清单。整删须确认仓库已不存在。期间避免并发写入。结果不明先查 `deleted_count`、`partial_deletion`、`deletion_unconfirmed`、`unconfirmed_paths`。

## 退出码与结果

成功读 `ok, cmd, data, duration_s`。失败读 `error.{class,message,retryable}`，推送恢复查 `resume_hint`。会话关闭失败时，`data` 保留已完成操作的结果及分站 `close_errors`，暂存清理错误查 `cleanup_error`。
退出码为 `0 OK | 1 UNKNOWN | 2 USAGE | 3 AUTH | 4 UNAVAILABLE | 5 NOT_FOUND | 6 TRANSIENT | 7 INTEGRITY | 8 GUARDRAIL | 9 BUDGET | 10 WAIT_TIMEOUT`。4/6/10 先查 `retryable` 和远端状态，**遇 7 或 8 立即停止写删并保留现场核查**。
