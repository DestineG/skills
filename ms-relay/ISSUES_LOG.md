# ms-relay 实盘问题与现象记录

> 记录口径：仅记录真实运行过程中遇到的异常问题与现场现象，不写猜测性修复方案。

---

## #1 — `ms_relay_standalone.py pull` 大分片下载出现单个分片长时间无进展卡死（2026-12-24）— [已修复 2026-12-25]
- **环境**：`545server4`（Ubuntu Linux，直连 `--network direct`），通过 `ml-orch-v2` SSH 提交执行。
- **命令**：`ms_relay_standalone.py pull /data/sixfunny/datasets/v3_phase3_wp/wp_core_sat_era5_1d --from-receipt ../inputs/relay_receipt_wp_core.json --token-file ../inputs/ms_token.txt --network direct --require-persistent-dest --json`（共 16 个分片，总计 25.77 GiB）。
- **现象**：
  - 09:31 启动下载；`000002`–`000015` 共 14 个分片（合计 23 GiB）在 10:27 前全部下载完毕。
  - 剩余 2 个最早启动的分片临时目录（`tmpeno905bw`、`tmpvhl11mnh`，时间戳仍停留在 09:31）在 10:27 至 11:10 期间超过 43 分钟（距启动 100 分钟）无任何字节增长与超时退出，进程累计 CPU 仅增加 9 秒且不主动中断重试。
  - 手动终止该次运行并保留 `.ms-relay-staging` 后，重新发起 `pull` 可进入断点续传。
- **首次修复（2026-12-25）**：加入分卷停滞计时与 `--merge` 参数。后续离线复现表明，旧版超时后后台线程仍可写入，修改时间变化也会重置计时。
- **加固（2026-12-26）**：每次 SDK 分卷下载在独立子进程执行。`--stall-timeout` 默认 180 秒，仅载荷字节数超过历史最高值时重置。达到预期大小后，合并与 SDK 校验有一次两倍超时的宽限期。超时后先终止进程，必要时强制结束并回收，再清理本次暂存目录并按 `--retries` 重试。重试耗尽返回 6。无法回收则退出 8，保留暂存目录。
- **验证范围**：离线测试让子进程持有分卷文件并停滞，检查其退出和句柄关闭均早于目录清理与下一次尝试。未复跑上述服务器任务。

## 2026-12-26 相关回归验证（离线）

- `pull` 按传输 ID、清单摘要和目标路径隔离暂存目录，保留 `.active.lock`。同一目录并发拉取退出 8。目标含无关文件或目录时需要 `--merge` 或明确授权的 `--overwrite`。合并会保留无关文件，跳过相同内容，拒绝同名冲突（8）。仅含本清单内容和暂存目录时可以直接重拉。
- `push --consume` 在列表缺少 SHA-256 时回读并校验分卷。同大小篡改、无法回读或清单变更均保留尚未消费的源文件。
- `clean` 预演和实删使用同一套完整预检。发现被替换的分卷或当前 data/ 范围内的外来载荷时，连 `--files-only` 也会在首次删除前停止。检查 deleted_count、partial_deletion 和 deletion_unconfirmed 以区分已确认删除与远端状态未知。
- `recipe ms-to-drive` 和 `recipe colab-to-remote` 可向拉取步骤传递 `--workers`、`--stall-timeout`、`--merge`。包装脚本保留子命令退出码，已覆盖 6 和 8。归档排除暂存目录。
- 清单读取和列表查询遇瞬时故障时遵循重试次数。外部 zstd 每进程限时 3600 秒，超时终止并回收，返回 6。

---

## AutoDL 阶段实盘记录（2026-12-25～，待记录）


