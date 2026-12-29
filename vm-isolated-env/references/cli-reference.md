# `iso.ps1` CLI 真值矩阵（按源码核对）

> 单一事实源：`<VM_ISO_REPO>\iso.ps1`（`param` 块与 `switch ($Group)`）及 `lib\*.ps1`。本表只做索引，**以原仓源码为准**；工具升级后若行为不符，先读原仓 `iso.ps1` 再执行，不要凭本表猜参数。
>
> 调用形式：`powershell -NoProfile -ExecutionPolicy Bypass -File <VM_ISO_REPO>\iso.ps1 <Group> [<Action>] [-Param value ...]`

## 1. 命令总览

| Group | Action | 预演 | 内联 Preflight Intent | 部署锁 | 退出码 / 结果 |
|---|---|---|---|---|---|
| `preflight` | — | 本身只读 | `-Intent`（默认 `Deploy`） | 否 | `0` PASS / `1` FAIL / `2` INCONCLUSIVE；摘要写 `local\last-preflight.json` |
| `deploy` | — | **无 `-Apply` 即预览**；`-WhatIf`/`-DryRun` 强制预览 | `Deploy`（及各阶段子 Intent） | `-Apply` 时持有 | 成功输出 `VERIFIED` 或 `APPLIED_UNVERIFIED`；验收失败抛 `DEPLOY_VERIFY_FAILED` |
| `base` | `init` | ✅ | `BaseInit` | ✅ | `-Force` 被禁止（直接抛 `BLOCKED`） |
| `base` | `adopt` | ❌（传了即报错） | — | 否 | 只读纳管现有 `Clean-Base` |
| `exit` | `init` | ✅ | `ExitInit` | ✅ | 远端加固 + 实机验证（公网转发通、Metadata/回环阻断、Shell 拒绝） |
| `exit` | `provision-gcp` | ✅（`-WhatIf`/`-DryRun`，0 云端变更） | `ExitProvision` | ✅ | 新建资源须 `-ConfirmBillable`，否则抛 `BILLABLE_CONFIRMATION_REQUIRED` |
| `gw` | `create` | ✅ | `GatewayCreate` | ✅ | 产出 `Clean-GW` 快照，初始 `SEALED` |
| `gw` | `switch` | ✅ | `GatewaySwitch` | ✅ | 国家不符自动回滚 `SEALED` |
| `gw` | `seal` | ❌ | —（漂移时也允许） | 否 | 紧急 Fail-Closed |
| `gw` | `refresh` | ✅ | 变化时内部过门禁 | ✅ | 无变化 `noop` |
| `ws` | `create` | ✅ | `WorkstationCreate` | ✅ | 网关须 `ACTIVE` |
| `ws` | `migrate` | ✅ | `WorkstationMigrate` | ✅ | 冷快照 `Pre-Iso-Migrate-<txn>` |
| `ws` | `harden` | ✅ | 无 | ✅ | 幂等重加固 |
| `verify` | — | ❌ | — | 否 | `0` / `1` / `2`；报告 `local\last-verify-<Ws>.json` |
| `ops` | — | ❌ | — | 否 | 远端非零退出码 → 抛错（进程非零） |
| `status` | — | 只读 | — | 否 | 打印 Bases / Exits / Gateways / Workstations / Last Preflight |

通用规则：
- `-Gw` 与 `-Tag` 互为别名（任一缺省时取另一个）。
- `-WhatIf` 与 `-DryRun` 在 `iso.ps1` 中等价（`$isPreview`）。
- 部署锁文件 `local\.deploy.lock`：并发变更被拒绝（“Another vm-isolated-env deployment or switch holds the lock”）。
- 无 `-Profile` 时，`iso.ps1` 用 CLI 参数合成等效临时 Profile，同样过完整门禁。

## 2. 参数表（`param` 块）

### 2.1 Profile / 门禁 / 部署
| 参数 | 类型 / 取值 | 默认 | 说明 |
|---|---|---|---|
| `-Profile` | string | `""` | Profile 路径；相对路径按**仓库根目录**解析，`~\` 展开为用户目录 |
| `-Intent` | `Deploy` `BaseInit` `ExitProvision` `ExitInit` `GatewayCreate` `GatewaySwitch` `WorkstationCreate` `WorkstationMigrate` `Verify` | `Deploy` | 仅 `preflight` 使用 |
| `-LiveExitProbe` | switch | off | `preflight` 对 RemoteSsh 出口做实时出网/Metadata 阻断探测（D03） |
| `-DryRun` / `-WhatIf` | switch | off | 预览，0 变更 |
| `-Apply` | switch | off | `deploy` 实际执行 |
| `-ConfirmBillable` | switch | off | 允许新建 GCP 计费资源（`deploy` / `exit provision-gcp`） |
| `-SkipVerify` | switch | off | `deploy` 跳过验收 → `APPLIED_UNVERIFIED`（不推荐） |

### 2.2 出口（`exit`）
| 参数 | 默认 | 说明 |
|---|---|---|
| `-Name` | `""` | 出口名（`exit init`）；`provision-gcp` 中选择 Profile 内的出口键，缺省取 `gateway.activeExit` |
| `-AdminHost` | `""` | 必须为 `<ADMIN_USER>@<IPv4>`，且为公网 IPv4；管理员需 `sudo -n` |
| `-AdminKeyPath` | `""` | 管理员私钥路径（须存在） |
| `-SshPort` | `22` | `provision-gcp` 仅支持 `22` |
| `-TunnelUser` | `iso-tunnel` | 远端最小权限隧道账号（`/usr/sbin/nologin`、`MaxSessions 0`） |
| `-ExpectedCountry` | `""` | ISO 国家码。`exit init` 无 `-Profile` 时须提供它或 `-Timezone`（该出口已在 `env.json` 时除外） |

`exit init` 远端动作（`lib\ExitServer.ps1`）：建/锁定隧道账号并移出特权组 → 写 `/etc/nftables-iso-tunnel-guard.nft` + `iso-tunnel-guard.service`（按 `skuid` 封 Metadata/私网/回环，仅放行 `127.0.0.53:53`）→ 写 `/etc/ssh/sshd_config.d/05-iso-tunnel.conf`（含 `AuthorizedKeysCommand none`、`AllowTcpForwarding local`、`Match All`）并 `sshd -t` / `sshd -T -C` 校验 → **覆盖写入** `authorized_keys`（`restrict,port-forwarding <网关隧道公钥>`）→ 本机实测。管理 SSH 为 `StrictHostKeyChecking=accept-new`。隧道私钥位于 `local\keys\iso_tunnel_<Name>`，已存在则复用。

`exit provision-gcp` 阻断条件（`lib\GcpExit.ps1`）：静态 IP 已绑定他机、实例非 `RUNNING`、实例存在但无匹配静态地址（拒绝产生未绑定计费 IP）、实例 natIP 与静态地址不符、取不到 Guest Attributes 主机密钥（`ZERO_TOFU_ABORT`）。Profile 出口须 `mode=RemoteSsh` + `provider=gcp` + 完整 `gcp` 块（`authMode` ∈ `metadata`/`oslogin`，`networkTier` ∈ `PREMIUM`/`STANDARD`）。

### 2.3 网关（`gw`）
| 参数 | 默认 | 说明 |
|---|---|---|
| `-Tag` / `-Gw` | `""` | 网关标签（VM 名 `Iso-Gateway-<Tag>`，PVN `Iso-Seg-<Tag>`） |
| `-OvaPath` | `<ASSET_DIR>\ubuntu-24.04-server-cloudimg-amd64.ova` | 网关 Cloud OVA |
| `-VmRoot` | `<VM_ROOT>` | 虚拟机根目录 |
| `-LanSubnet` | `10.77.50.0/24` | 必须 RFC1918 `/24` 且不冲突 |
| `-LanIp` | `""` | 网关 LAN IP（在 `ws` 命令中表示工作机 LAN IP） |
| `-MemoryMB` / `-Cpus` | `1024` / `2` | 网关规格 |
| `-AptProxy` | `""` | 网关构建期 apt 代理 |
| `-Mode` | `""` / `RemoteSsh` / `SubProxy` | `gw switch` 模式 |
| `-ExitName` | `""` | RemoteSsh 出口名 |
| `-NodeName` | `""` | SubProxy 固定节点名（Ordinal 精确唯一匹配） |
| `-SubKey` | `default` | `local\secrets.local.json` 中的订阅键 |
| `-FetchProxy` | `""` | 拉取订阅用的宿主机代理 |
| `-PinEntryIp` | `""` | 手动钉死 SubProxy 入口 IP |
| `-RefreshSubscription` | off | 跳过本地订阅缓存强制重拉 |
| `-Force` | off | `gw create` 重建 / `gw refresh` 强制 |

- `gw switch -Profile` 与 `-Mode/-ExitName/-NodeName/-PinEntryIp/-ExpectedCountry` 混用 → `CONFLICT`。
- `gw refresh -Profile` 时 `-Tag` / `-ExpectedCountry` 与 Profile 矛盾 → `CONFLICT`。

### 2.4 母版 / 工作机 / 验收 / 运维
| 参数 | 默认 | 说明 |
|---|---|---|
| `-Ws` | `""` | 工作机名（`ws` / `verify` / `ops` 中 `-Name` 可替代） |
| `-Timezone` | `""` | IANA 时区；须与国家码匹配（`policy\country-timezones.json`） |
| `-BaseOvaPath` | `<ASSET_DIR>\Ubuntu-26.04-Base.ova` | 桌面母版 OVA |
| `-BaseVmxPath` | `<VM_ROOT>\Ubuntu 64-bit.vmx` | 母版 VMX（`base init` 新建时须位于同名专用子目录） |
| `-BaseSnapshot` | `Clean-Base` | 母版快照名（须唯一） |
| `-BootstrapKeyPath` | `$env:USERPROFILE\.ssh\id_ed25519` | 注入母版的引导公钥对应私钥 |
| `-TextScale` | `1.4` | 桌面缩放 |
| `-InputMethod` | `ibus-pinyin` / `none` | 输入法 |
| `-VmxPath` | `""` | `ws migrate` 老机 VMX |
| `-OldNatIp` | `""` | 老机当前 NAT IP |
| `-OldUser` | `jack` | 老机桌面账号（正文记作 `<DESKTOP_USER>`） |
| `-OldKeyPath` | `$env:USERPROFILE\.ssh\id_ed25519` | 登录老机的私钥 |
| `-ExpectedExitIp` | `""` | `verify` 期望出口 IP |
| `-ExpectedTimezone` | `""` | `verify` 期望时区 |
| `-Cmd` | `""` | `ops` 远端 shell 命令（`ops` 必填） |
| `-Headless` | off | `ws create` 无界面启动 |
| `-Force` | off | `ws create` 仅可替换已跟踪的规范路径克隆；`base init` 禁止 |
| `-ResetIdentity` | off | `ws migrate` 重置机器身份（破坏性） |
| `-RotateJackPassword` | off | `ws migrate` 轮换桌面账号密码（会影响 Keyring / 浏览器会话） |
| `-Reboot` | off | `ws harden` 后重启验证持久化 |
| `-SkipFaultInjection` | off | `verify` 跳过故障注入 → 结果必为 `2` |

> `<ASSET_DIR>` / `<VM_ROOT>` 为源码 `param` 块中硬编码的作者机器路径。新机器务必通过 Profile（`host.vmRoot`、`base.*`、`gateway.ovaPath`）或显式参数覆盖。

## 3. Profile 要点（`lib\Profile.ps1`）
- 顶层允许键：`schemaVersion`(=1) `name` `expectedCountry` `timezone` `host` `assets` `base` `gateway` `exits` `workstations`；必填：`schemaVersion` `name` `expectedCountry` `timezone` `gateway` `exits`；未知键报错，JSON 重复键报错。
- 安全阻断：内联私钥、疑似订阅 URL/Token、禁用键（`skipPreflight` `allowDirect` `ignoreDrift` `ignoreCountry` `skipCountryCheck` `trustLastReport` `bypassGate` `subscriptionUrl` `password` `jackPassword`）。
- `gateway.tag`、`gateway.activeExit`（须在 `exits` 中）必填；`lanSubnet` 为 `/24`。
- `exits.<k>.mode` ∈ `RemoteSsh` / `SubProxy`；SubProxy 须 `nodeName` 且不得含 `gcp`；RemoteSsh 不得含 `nodeName`。
- `workstations[].operation` ∈ `Create` / `Migrate`，名称唯一；`headless` / `resetIdentity` / `rotateJackPassword` 须为 JSON 布尔。
- 模板：`profiles\tw-gcp.example.json`（RemoteSsh + GCP）、`profiles\tw-sub.example.json`（SubProxy）、`profiles\secrets.example.json`（真实文件放 `local\secrets.local.json`）。

## 4. Preflight 检查分层（失败时按提示修复）
| 层 | ID | 内容 |
|---|---|---|
| Host | A01–A07 | PS 版本/UTF-8、VMware 工具链、`ssh`/`scp`/`ssh-keygen`/`curl`、VMnet8 + DHCP、LAN 网段冲突、`local\` ACL、GCP 出口的 `gcloud` 账号/项目/API/可用区 |
| Assets | B01–B04 | `SHA256SUMS.txt`、内置组件、OVA 校验、母版 VMX 关机/未锁/快照唯一 |
| Semantic & Geo | C01–C11 | 国家↔时区↔GCP Region、LAN IP 冲突、同网关跨国阻断、订阅键/节点/DoH 入口防 FakeIP、RemoteSsh 出口注册与可达 |
| LiveExit | D01–D03 | 网关 `ACTIVE` 且双源 GeoIP 国家一致、（`-LiveExitProbe`）实时出口探测 |
| Drift | E01 | 网关 VMX/内核/nftables/dnsmasq 三方防漂移；SSH 不可达或 `ssh_config` 缺失 → `gw refresh` |

## 5. 常见报错 → 处置
| 报错片段 | 处置 |
|---|---|
| `Preview flags (-WhatIf/-DryRun) are not supported for ...` | 该命令无预演；向用户说明影响后去掉预演开关执行 |
| `BLOCKED: -Force is forbidden for 'base init'` | 换新目录初始化，不得覆盖现有母版 |
| `CONFLICT: Do not mix '-Profile' with CLI exit override flags` | 改 Profile，或去掉 `-Profile` 改纯 CLI |
| `Explicit -ExpectedCountry ... is required for 'exit init'` | 补 `-ExpectedCountry <CC>` / `-Timezone <TZ>` 或 `-Profile` |
| `AdminHost must be in '<user>@<ipv4>' format` | 改为 `<ADMIN_USER>@<EXIT_IP>`（不支持域名） |
| `BILLABLE_CONFIRMATION_REQUIRED` | 征得用户同意后加 `-ConfirmBillable` |
| `ZERO_TOFU_ABORT` | 取不到 Guest Attributes 主机密钥，停止并排查，不得改走未钉死登录 |
| `Another vm-isolated-env deployment or switch holds the lock` | 等待其他会话结束；确认无进程后再处理锁文件 |
| `DEPLOY_VERIFY_FAILED` | 查看 `local\last-verify-<Ws>.json` 的 FAIL 项，修复后单独重跑 `verify` |
| `Create/Migrate workstation '...' not found in profile` | Profile `workstations[]` 中补声明，或去掉 `-Profile` 用 CLI |
