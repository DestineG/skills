# `iso.ps1` CLI 真值矩阵（按源码核对）

> 单一事实源：`<VM_ISO_REPO>\iso.ps1`（`param` 块与 `switch ($Group)`）及 `lib\*.ps1`。本表只做索引，**以原仓源码为准**；工具升级后若行为不符，先读原仓 `iso.ps1` 再执行，不要凭本表猜参数。
>
> 调用形式：`powershell -NoProfile -ExecutionPolicy Bypass -File <VM_ISO_REPO>\iso.ps1 <Group> [<Action> [<SubAction>]] [-Param value ...]`

## 1. 命令总览

| Group | Action | 预演 | 内联 Preflight Intent | 部署锁 | 退出码 / 结果 |
|---|---|---|---|---|---|
| `preflight` | — | `-WhatIf` / `-DryRun` 禁写报告 | `-Intent`（默认 `Deploy`） | 否 | 0 / 1 / 2，普通调用写 `local\last-preflight.json` |
| `deploy` | — | 无 `-Apply` 即预演，`-WhatIf` / `-DryRun` 强制预演 | `Deploy` 及各阶段 | 实际执行时持有 | 逐机汇总，见第 6 节 |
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
| `ws` | `harden` | ✅ | `WorkstationHarden` | ✅ | 全量加固或剪贴板专项，实际变更后需验收 |
| `verify` | — | ❌ | 独立验收 | ✅ | 0 / 1 / 2，写 `local\last-verify-<Ws>.json` |
| `ops` | — | ❌ | — | 否 | 远端非零退出码 → 抛错（进程非零） |
| `status` | — | 只读 | — | 否 | 打印 Bases / Exits / Gateways / Workstations / Last Preflight |
| `backup` | `secret init` / `create` / `verify` / `restore` | 初始化、创建、恢复和 `-Recover` 默认预演，校验只读 | 独立离线检查 | 创建执行时持部署锁，恢复执行时互斥 | 见第 7 节，公开校验通过仍返回 2 |

以下通用规则适用于原有命令组。`backup` 单独按第 7 节处理。
- `-Gw/-Tag` 和 `-Ws/-Name` 各自不能矛盾。单机操作从多机 Profile 中显式选机，`deploy` 禁止指定单台目标。
- `ws`、`verify`、`deploy`、`preflight` 的 `-Profile` 与显式工作机配置、时区、国家和出口等覆盖参数冲突。即使显式值与默认相同也会被拒绝。`verify -Profile` 仅增加一致性断言，`status` 和 `verify` 均禁止改权。
- `-WhatIf` 与 `-DryRun` 在 `iso.ps1` 中等价（`$isPreview`）。
- 部署锁文件 `local\.deploy.lock`：并发变更被拒绝（“Another vm-isolated-env deployment or switch holds the lock”）。
- 无 `-Profile` 时，`iso.ps1` 用 CLI 参数合成等效临时 Profile，同样过完整门禁。

## 2. 参数表（`param` 块）

### 2.1 Profile / 门禁 / 部署
| 参数 | 类型 / 取值 | 默认 | 说明 |
|---|---|---|---|
| `-Profile` | string | `""` | Profile 路径；相对路径按**仓库根目录**解析，`~\` 展开为用户目录 |
| `-Intent` | `Deploy` `BaseInit` `ExitProvision` `ExitInit` `GatewayCreate` `GatewaySwitch` `WorkstationCreate` `WorkstationMigrate` `WorkstationHarden` `Verify` | `Deploy` | 仅 `preflight` 使用 |
| `-LiveExitProbe` | switch | off | `preflight` 对 RemoteSsh 出口做实时出网/Metadata 阻断探测（D03） |
| `-DryRun` / `-WhatIf` | switch | off | 预览，0 变更 |
| `-Apply` | switch | off | `deploy` 和第 7 节的写操作实际执行 |
| `-ConfirmBillable` | switch | off | 允许新建 GCP 计费资源（`deploy` / `exit provision-gcp`） |
| `-SkipVerify` | switch | off | 仅 Strict 部署可跳验，退出 2。与 `-TestClipboard` 互斥 |
| `-ConfirmPrivilege` | 单个字符串 | 无 | `ws`、`deploy` 及相应预检。与计划的 `requiredPrivilege` 精确匹配 |
| `-TestClipboard` | switch | off | 仅 `verify`、`deploy`。实际验收从 AUTO 扩展为 FULL |

### 2.2 出口（`exit`）
| 参数 | 默认 | 说明 |
|---|---|---|
| `-Name` | `""` | 出口名（`exit init`）；`provision-gcp` 中选择 Profile 内的出口键，缺省取 `gateway.activeExit` |
| `-AdminHost` | `""` | 必须为 `<ADMIN_USER>@<IPv4>`，且为公网 IPv4；管理员需 `sudo -n` |
| `-AdminKeyPath` | `""` | 管理员私钥路径（须存在） |
| `-SshPort` | `22` | `provision-gcp` 仅支持 `22` |
| `-TunnelUser` | `iso-tunnel` | 远端最小权限隧道账号（`/usr/sbin/nologin`、`MaxSessions 0`） |
| `-ExpectedCountry` | `""` | ISO 国家码。`exit init` 无 `-Profile` 时须提供它或 `-Timezone`（该出口已在 `env.json` 时除外） |

`exit init` 远端动作（`lib\ExitServer.ps1`）：建/锁定隧道账号并移出特权组 → 写 `/etc/nftables-iso-tunnel-guard.nft` + `iso-tunnel-guard.service`（按 `skuid` 封 Metadata/私网/回环，仅放行 `<LOCAL_RESOLVER>:53`）→ 写 `/etc/ssh/sshd_config.d/05-iso-tunnel.conf`（含 `AuthorizedKeysCommand none`、`AllowTcpForwarding local`、`Match All`）并 `sshd -t` / `sshd -T -C` 校验 → **覆盖写入** `authorized_keys`（`restrict,port-forwarding <网关隧道公钥>`）→ 本机实测。管理 SSH 为 `StrictHostKeyChecking=accept-new`。隧道私钥位于 `local\keys\iso_tunnel_<Name>`，已存在则复用。

`exit provision-gcp` 阻断条件（`lib\GcpExit.ps1`）：静态 IP 已绑定他机、实例非 `RUNNING`、实例存在但无匹配静态地址（拒绝产生未绑定计费 IP）、实例 natIP 与静态地址不符、取不到 Guest Attributes 主机密钥（`ZERO_TOFU_ABORT`）。Profile 出口须 `mode=RemoteSsh` + `provider=gcp` + 完整 `gcp` 块（`authMode` ∈ `metadata`/`oslogin`，`networkTier` ∈ `PREMIUM`/`STANDARD`）。

### 2.3 网关（`gw`）
| 参数 | 默认 | 说明 |
|---|---|---|
| `-Tag` / `-Gw` | `""` | 网关标签（VM 名 `Iso-Gateway-<Tag>`，PVN `Iso-Seg-<Tag>`） |
| `-OvaPath` | `<ASSET_DIR>\ubuntu-24.04-server-cloudimg-amd64.ova` | 网关 Cloud OVA |
| `-VmRoot` | `<VM_ROOT>` | 虚拟机根目录 |
| `-LanSubnet` | `<LAN_SUBNET>` | 必须 RFC1918 `/24` 且不冲突 |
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
| `-Force` | off | `gw create` 保留旧目录后重建（见下文） / `gw refresh` 强制 |

- `gw switch -Profile` 与 `-Mode/-ExitName/-NodeName/-PinEntryIp/-ExpectedCountry` 混用 → `CONFLICT`。
- `gw refresh -Profile` 时 `-Tag` / `-ExpectedCountry` 与 Profile 矛盾 → `CONFLICT`。

### 2.4 母版 / 工作机 / 验收 / 运维
| 参数 | 默认 | 说明 |
|---|---|---|
| `-Ws` | `""` | 工作机名（`ws` / `verify` / `ops` 中 `-Name` 可替代） |
| `-Timezone` | `""` | IANA 时区；须与国家码匹配（`policy\country-timezones.json`） |
| `-BaseOvaPath` | `<ASSET_DIR>\Ubuntu-26.04-Base.ova` | 桌面母版 OVA |
| `-BaseVmxPath` | `<BASE_VMX>` | 母版 VMX（`base init` 新建时须位于同名专用子目录） |
| `-BaseSnapshot` | `Clean-Base` | 母版快照名（须唯一） |
| `-BootstrapKeyPath` | 按 VMX 解析（见下文） | 引导公钥对应私钥，Profile 键为 `base.bootstrapKeyPath` |
| `-TextScale` | `1.4` | 桌面缩放 |
| `-InputMethod` | `ibus-pinyin` / `none` | 输入法 |
| `-VmxPath` | `""` | `ws migrate` 老机 VMX |
| `-OldNatIp` | `""` | 老机当前 NAT IP |
| `-OldUser` | `<DESKTOP_USER>` | 迁移前核实实际账号，按需显式指定 |
| `-OldKeyPath` | `<PRIVATE_KEY>` | 登录老机的私钥 |
| `-ExpectedExitIp` | `""` | `verify` 期望出口 IP |
| `-ExpectedTimezone` | `""` | `verify` 期望时区 |
| `-Cmd` | `""` | `ops` 远端 shell 命令（`ops` 必填） |
| `-Headless` | off | `ws create` 无界面启动 |
| `-Force` | off | `ws create` 请求受限替换 `Recreate`。可用 `preflight -Intent WorkstationCreate -Force` 预检。`base init` 禁止 |
| `-ResetIdentity` | off | `ws migrate` 重置机器身份（破坏性） |
| `-RotateJackPassword` | off | `ws migrate` 轮换桌面账号密码（会影响 Keyring / 浏览器会话） |
| `-PrivilegeMode` | Create/Migrate 默认 Strict，Harden 继承 | 仅工作机配置及相应预检。显式指定时需要 `-Ws` 或 `-Name`，包括 `preflight -Intent Deploy`，与 `-Profile` 互斥 |
| `-Reboot` | off | Harden 及其预检。升档或专项修复必需 |
| `-ClipboardOnly` | off | 仅 Harden，配合 `-Reboot`，不得同时传权限、轮换、UI、路径等配置 |
| `-SkipFaultInjection` | off | 仅 verify。跳过故障注入无法通过，无其他违规时返回 2 |

**路径默认值。** 表中为解析后的值，显式配置优先。`host.vmRoot` 和 `host.assetDir` 分别检查 `D:\Documents` 和 `D:\Download_Browser\vm-isolated-env`。对应目录存在或 D 盘为就绪固定盘时采用该目录，否则分别用 `%USERPROFILE%\Documents` 和 `%USERPROFILE%\Downloads\vm-isolated-env`。默认母版 VMX 是 `<VM_ROOT>\Ubuntu 64-bit.vmx`，新建仍需设置符合布局要求的目标。恢复的 `-VmRoot` 另见第 7 节。

省略引导密钥时，按 VMX 规范路径查登记，命中则沿用记录。未登记的已有 VMX 或首次 `base adopt` 用 `%USERPROFILE%\.ssh\id_ed25519`，新建 `base init` / `deploy` 用 `local\keys\base_bootstrap`。链接克隆检查读取文本或 KDMV 内嵌描述符，解析 `parentFileNameHint` 后按规范全路径匹配，损坏的内嵌描述符边界会报错。

**网关替换。** `gw create -Tag <GW_TAG> -Force -WhatIf` 仅预检，获准执行时去掉 `-WhatIf`。即使更换 VM 根目录，也按标签登记的 VMX 路径定位旧机。新旧目录不同时，新目录须未被占用，且两者不得相互包含。锁内验证旧机已停，无锁、挂起、重解析点、其他 VMX 或已有 `.vmx.retired`。将 VMX 后缀改成 `.vmx.retired`，再将旧目录移至同级 `<旧目录名>.replaced-<guid>`，随后导入。

新机在 `Clean-GW` 快照前将原登记的 `sealGen` 写入来宾系统的 `/etc/iso-gw.seal.gen`，不允许代次回退。初始化和冷启动时均须读回相同代次。提交 `SEALED` 后保留旧目录。

替换失败时，只有确认新机由本次操作导入并启动、仍在运行，且 `revision` 和 `sealGen` 无并发变化，才会尝试软关机。确认停机、锁已释放后，再次核对新机归属、`revision` 和 `sealGen`，通过后才可移开新机并回滚。原路径可用时，将已停的新机移至同级 `<新目录名>.failed-<guid>`，恢复旧机和登记。回滚未完成时提示 `Gateway rollback incomplete.`，按 `Gateway surviving path <path>` 保留现场。

## 3. Profile 要点（`lib\Profile.ps1`）
- 顶层允许键：`schemaVersion`(=1) `name` `expectedCountry` `timezone` `host` `assets` `base` `gateway` `exits` `workstations`；必填：`schemaVersion` `name` `expectedCountry` `timezone` `gateway` `exits`；未知键报错，JSON 重复键报错。
- 安全阻断：内联私钥、疑似订阅 URL/Token、禁用键（`skipPreflight` `allowDirect` `ignoreDrift` `ignoreCountry` `skipCountryCheck` `trustLastReport` `bypassGate` `subscriptionUrl` `password` `jackPassword`）。
- `gateway.tag`、`gateway.activeExit`（须在 `exits` 中）必填；`lanSubnet` 为 `/24`。
- `exits.<k>.mode` ∈ `RemoteSsh` / `SubProxy`；SubProxy 须 `nodeName` 且不得含 `gcp`；RemoteSsh 不得含 `nodeName`。
- `workstations` 为对象数组，`name` 唯一。`operation` 为 `Create`（默认）、`Migrate` 或 `Harden`。`privilegeMode` 使用下表精确字符串。拒绝未知字段、显式 null、错误类型、空枚举及转义重复键。`headless`、`resetIdentity`、`rotateJackPassword`、`reboot`、`clipboardOnly` 必须为 JSON 布尔。身份和密码轮换只用于迁移。
- `reboot` 和 `clipboardOnly` 仅用于 Harden。专项对象只写 `{"name":"<WS_NAME>","operation":"Harden","reboot":true,"clipboardOnly":true}`。普通 Harden 未显式提供的时区、文字缩放、输入法和权限继承宿主记录。
- `tw-gcp.example.json`、`tw-sub.example.json` 显式 Strict。`profiles\dev-rootless.example.json` 使用专用网关、`<LAN_SUBNET>` 和已登记 RemoteSsh 引用。修改资产路径与出口名，先预演，再按计划新建时加 `-ConfirmPrivilege "<WS_NAME>=RootlessDocker"`。订阅 URL 仅存于 `local\secrets.local.json`。

### 3.1 能力与状态转换

| 当前档位 | 桌面 sudo | 用户 Docker | 合法 Harden 目标 |
|---|---|---|---|
| `Strict` | 拒绝 | 禁止 | 同档，符合升档条件时可增加任意能力 |
| `RootlessDocker` | 拒绝 | 必须 | 同档或 `AdminRootlessDocker` |
| `Admin` | 逐次密码 | 禁止 | 同档或 `AdminRootlessDocker` |
| `AdminRootlessDocker` | 逐次密码 | 必须 | 同档 |

- 迁移和受限旧机仅允许 Strict。非 Strict 须可信克隆并独占网关和 PVN。管理员可取得 Guest root，保留外层隔离。四档均禁止桌面免密、特权组、系统级 Docker 与可访问的 rootful socket。Rootless 服务依赖真实登录，禁止 host 网络、特权容器和非回环端口发布。
- 未登记机不能 Harden。普通 `ws create` 对未登记且目录未占用的目标规划 `Create`。已登记的 Create/Migrate 核对来源、身份、声明、UI 和实时权限，一致时配置 `NOOP` 且仍需验收，漂移时阻断。权限变更必须显式 Harden 与重启。拒绝横跳、降档、矛盾来源和高权历史丢失。
- `ws create -Force` 在规划时拒绝未登记目标。内部动作 `Recreate` 仅用于已登记、可信 `cloned`、未被策略永久限定为 Strict、当前和目标均为 `Strict`、`everNonStrict=false` 且无待重启或未完成事务的工作机。名称、网关、LAN 地址、原身份和配置必须一致，规范路径为 `<VM_ROOT>\<Name>\<Name>.vmx`。必须确认 `STOPPED`，排除挂起、锁、重解析点、共享目录冲突及母版路径重叠，并核对原 MAC、PVN 与隔离状态。
- `-WhatIf` 只预演。实际替换先建事务，锁内复核后将原 VMX 改名为 `<Name>.vmx.retired`，再将原目录移至同级 `<Name>.replaced-<txnId>`。从可信母版克隆新身份并复用原 LAN 地址。不删除旧实例、不覆盖备份、不清除权限历史。中途失败保留已有备份与 pending。`Recreate` 不能用作 Profile `operation` 或 CLI `-Intent`。
- 非 Strict 新建、升档和同档重新授权需要 `-ConfirmPrivilege "<NAME>=<MODE>"`。多项用逗号拼成单一字符串，顺序不限，大小写必须一致，拒绝漏项、重复、额外或错档。专项修复、Verify 和 NOOP 不重新授权。`-Apply`、`-Force`、`-ConfirmBillable` 不能替代。
- 预演执行规划与门禁，展示确认要求。`deploy -Apply` 先验证全体目标再执行第一项变更。预演时不写状态、报告或部署基线。普通 `preflight` 会写报告，需零报告写入时加 `-WhatIf`。

## 4. Preflight 检查分层（失败时按提示修复）
| 层 | ID | 内容 |
|---|---|---|
| Host | A01–A07 | PS 版本/UTF-8、VMware 工具链、`ssh`/`scp`/`ssh-keygen`/`curl`、VMnet8 + DHCP、LAN 网段冲突、`local\` ACL、GCP 出口的 `gcloud` 账号/项目/API/可用区 |
| Assets | B01–B04 | `SHA256SUMS.txt`、内置组件、OVA 校验、母版 VMX 关机/未锁/快照唯一 |
| Semantic & Geo | C01–C11 | 国家↔时区↔GCP Region、LAN IP 冲突、同网关跨国阻断、订阅键/节点/DoH 入口防 FakeIP、RemoteSsh 出口注册与可达 |
| Semantic | C12 | 操作、来源、权限转换、确认集和跳验限制 |
| Semantic | C13 | Profile、各状态域、VMX 与运行清单联合核查网关、网段、MAC、PVN 独占与冲突。同网段第二台高权机也阻断 |
| LiveExit | D01–D03 | 网关 `ACTIVE` 且双源 GeoIP 国家一致、（`-LiveExitProbe`）实时出口探测 |
| Drift | E01 | 网关 VMX/内核/nftables/dnsmasq 三方防漂移；SSH 不可达或 `ssh_config` 缺失 → `gw refresh` |
| Drift | E02 | 单 PVN、MAC、无重复键，copy/paste 显式开启，HGFS/DnD 禁用，零共享目录 |
| Drift | E03–E05 | 迁移源、SSH 配置与已登记 GCP 出口漂移 |
| Drift | E06 | Profile、宿主声明和 Guest 实际身份、sudo 与 Docker 能力 |
| Drift | E07 | proc 视图、Docker 前提、重启、浏览器、Polkit 与当前会话 |

`preflight -Intent WorkstationHarden -Ws <WS_NAME> -ClipboardOnly -Reboot -WhatIf` 可检查专项计划。明确列出的可修复缺项可能显示 WARN，未授权能力或拓扑违规必须阻断。`DEFERRED` 表示后续仍须采证。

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
| `FAILED` / `APPLIED_UNVERIFIED` | 检查逐机结果、报告时间和范围，先处理失败与缺失证据 |
| `Select one declared workstation explicitly` | 核对 Profile 的 `name`、`operation` 和选择器 |
| `REBOOT_PENDING` | 安排带 `-Reboot` 的 Harden 并重新验收，非 Strict 全量修复仍需确认 |
| `PENDING/CONFLICT` 或 `UNKNOWN` | 隔离调查，保留锁、事务、历史和备份。不得手改宿主记录 |

## 6. 报告、退出码与恢复

- `verify` 或 `deploy -Apply` 默认为 AUTO，`clipboardRoundtrip=NOT_RUN` 不计为证据不足。`-TestClipboard` 将范围改为 FULL，并向每台部署目标传递。两种范围均要求完整隔离、真实桌面就绪、故障注入和 WAN 抓包。当前未锁定 seat0、GNOME 单元、X11 两个 target 与握手、唯一代理及本次 dndCP 初始化均须有证据。
- FULL 覆盖 Windows 剪贴板，先保存原内容。在原生 Wayland 窗口点 Paste、Copy，45 秒内切回 Windows。核对临时文本清理。`last-verify-<Ws>.json` v3 包含 `declaredPrivilegeMode`、`privilegeSource`、`effectivePrivilege`、`procPolicy`、`policyDrift`、`rebootPending`、`isolationResult`、`clipboardReadiness`、`clipboardRoundtrip`、`evidenceScope`。`checks.clipboard_roundtrip.directions` 下的 `hostToGuest`、`guestToHost` 须有同会话 `session`、`timestampUtc` 和 `status=PASS`。若 Windows 一直保留原宿主挑战文本，45 秒后 `guestToHost` 记为 `INCONCLUSIVE`，不会因此触发回滚。收到其他错误文本返回 1。回传超时、方向缺失或会话变化且无已知违规时返回 2。
- `local\last-deploy.json` v2 保留 `verifyResults`、`status`、`evidenceScope`、`exitCode`。逐机汇总按 `1 FAIL > 2 INCONCLUSIVE > 0 PASS`。仅非空全绿写入 `VERIFIED` 与 `local\applied\` 基线。失败、跳验、无目标或证据不全不得覆盖成功基线。AUTO 0 仅证明 AUTO 范围，剪贴板终验要求 FULL。
- `env.json` 保持 v3。无策略字段的旧登记只读解释为 `Strict + LegacyHidden`，单独存在的 `rebootPending` 仍有效。宿主用部署锁、`local\pending\` 和 `local\privilege-history\` 绑定实例、档位和 boot ID。配置提交为 `APPLIED_UNVERIFIED`，不等于验收成功。不得删除 `everNonStrict`、改名或回退快照降档，应从可信母版另建实例。
- `Pid1CgroupView` 在桌面 UID 私有命名空间内双挂载，PID 1 只读副本仅含 cgroup，读写参照受 root 0700 父目录保护。保持全局 hidepid。确认兼容性故障时核查是否已从事务备份恢复原单元、重启并复验原隔离。回滚仅处理兼容配置，无 CLI `-Rollback`。回滚失败、证据不足或未完成事务均需停止推广。
- 验收会短暂停服，恢复前与异常清理时都须核对 `sealGen`、ACTIVE 和出口绑定。并发紧急 `gw seal` 后保留 SEALED，不强启 sing-box。受限旧机保持 Strict，仅预演专项修复，生产维护须另行决策。

## 7. 离线备份与恢复

冷备份、归档校验、重装 C 盘、整盘迁移和事务恢复均走 SOP 7。下列为参数语法，方括号表示可选，竖线表示互斥选择。用 Windows PowerShell 5.1 在 `<VM_ISO_REPO>` 调用。使用本地绝对路径。仅 `verify` / `restore` 可从就绪的固定盘或可移动盘只读访问 exFAT 密文归档（`-Archive`，自动识别）。创建归档、`-ScratchRoot`、`-VmRoot`、`-BaseRoot`、`-BaseVmxPath`、`local/`、日志、登记文件和口令文件仍须 NTFS。文件系统不支持时报 `NTFS_REQUIRED`（1）。

```text
iso.ps1 backup secret init -PassphraseFile "<PROTECTED_PASSPHRASE_FILE>"
  [-WhatIf | -DryRun | -Apply]

iso.ps1 backup create -Archive "<ARCHIVE_DIR>"
  (-Ws "<WS_NAME>[,<WS_NAME>...]" | -All) -Mode (Linked | Full)
  [-IncludeGateway] [-IncludeBase] [-BaseVmxPath "<BASE_VMX>"]
  [-StopVm] [-ScratchRoot "<SCRATCH_ROOT>"] [-CapacityPolicy (Adaptive | Conservative)]
  [-PassphraseFile "<PROTECTED_PASSPHRASE_FILE>" | -UsePassphraseEnv]
  [-WhatIf | -DryRun | -Apply]

iso.ps1 backup verify -Archive "<ARCHIVE_DIR>"
  [-BaseRoot "<BASE_ROOT>"] [-ExpectedManifestSha256 "<MANIFEST_SHA256>"]
  [-PublicOnly | -CheckLocal]
  [-PassphraseFile "<PROTECTED_PASSPHRASE_FILE>" | -UsePassphraseEnv]

iso.ps1 backup restore -Archive "<ARCHIVE_DIR>"
  [-Strategy (Fresh | Reattach | RegisterOnly)]
  [-VmRoot "<VM_ROOT>"] [-BaseRoot "<BASE_ROOT>"] [-ReuseBase]
  [-OmittedGateway (Existing | Detached)]
  [-ExpectedManifestSha256 "<MANIFEST_SHA256>"]
  [-PassphraseFile "<PROTECTED_PASSPHRASE_FILE>" | -UsePassphraseEnv]
  [-WhatIf | -DryRun | -Apply]

iso.ps1 backup (create | restore) -Archive "<ARCHIVE_DIR>"
  -Recover "<TXN_ID>" [-WhatIf | -DryRun | -Apply]

iso.ps1 backup create -Archive "<ORIGINAL_ARCHIVE_DIR>"
  -Recover "<TXN_ID>" -AbandonUnpublished [-WhatIf | -DryRun | -Apply]
```

### 7.1 操作和退出码

| 入口 | 执行条件 | 结果解读 |
|---|---|---|
| `backup secret init` | 仅此命令有第三级动作 `init`。目标为新文件，父目录已存在，位于仓库、状态树、日志和用户临时目录之外 | 预演不提示输入、不写入，报 `WOULD_INITIALIZE_BACKUP_SECRET protection=DPAPI-CurrentUser`。执行成功报 `BACKUP_SECRET_INITIALIZED protection=DPAPI-CurrentUser`，均为 0。 |
| `backup create` | 新归档目录的父目录已存在。`-Ws` 传一个不含空项、重复项的 CSV 字符串，或用 `-All` | 预演不要求口令。Full 预演可能显示 `archiveBytesExact=null`。执行后另存 `MANIFEST.sha256` 的 SHA-256。 |
| `backup verify -PublicOnly` | 始终只读，不能传口令选项或 `-CheckLocal` | 公开结构及散列通过仍报 `NOT_AUTHENTICATED`，退出 **2**。 |
| `backup verify` | 始终只读，使用口令，建议显式加 `-CheckLocal` | 验证清单 HMAC、每个加密对象、VM 和完整磁盘链。当前实现也检查本地绑定。只有带口令校验返回 **0** 才可依赖归档。 |
| `backup restore` | 预演同样要求口令，完整检查归档、状态、冲突及依赖 | 离线恢复或仅登记，不能据此报告实机验收成功。 |
| `-Recover` | 原操作、原归档绝对路径和 `transactionId`，32 位小写十六进制。不得混用普通创建或恢复选项 | 未提交则回滚归属可证的变更，已提交仅清理。使用原用户及原环境，保留日志、暂存和竞争文件。 |

`secret init`、创建、恢复与 `-Recover` 默认预演。先用 `-WhatIf` 或 `-DryRun` 核对计划，经明确执行授权后以 `-Apply` 替换预演开关。三者互斥，`backup verify` 都不接受。无 `-Force`、明文口令、跳验、计费或特权选项。`backup` 独立于部署 Profile 和 `-Intent`。同名参数以本节为准，禁止跨组传递。 在非备份命令上传入 `-CapacityPolicy` 或 `-AbandonUnpublished` 会报 `Unexpected -CapacityPolicy` 或 `Unexpected -AbandonUnpublished`。

**0** 表示声明范围通过，**1** 表示确认失败（如认证失败、冲突或不兼容），**2** 表示证据不足、仅公开校验或回滚未决。逐次核对退出码和最终状态，汇总优先级 `1 > 2 > 0`。出现错误或未完成事务时停止后续操作。可选的 `-ExpectedManifestSha256` 为独立留存的 64 位十六进制摘要，不能用它替代认证。

### 7.2 冷态、口令与内容

1. 确认相关 VM 和母版已停止、无锁、挂起、脏盘和活动写入者。选中 VM 在运行时不加 `-StopVm` 报 `VM_RUNNING`（1）。`-StopVm -WhatIf` 报 `WOULD_STOP`、`CAPACITY_DEFERRED_RUNNING_VM`、`sizing=DEFERRED_UNTIL_STOP`（2）。`archiveBytesBudget=deferred`，`scratchBytesBudget` 在 Full 为 `deferred`、Linked 为 `0`。`-StopVm -Apply` 先软关选中工作机再关纳入的网关，每台最多等 180 秒，冷态重新规划并显示后才克隆。母版预先停机，不强停、不自动重启。
2. `Linked` 按原规范路径保留支持的快照链。`-IncludeBase` 纳入并去重关联母版，平铺仅收归属文件，专用目录核对完整清单。旧登记可用 `-BaseVmxPath` 定位。省略母版时校验和恢复都须用 `-BaseRoot` 授权读取原位母版，逐文件核对，不可仅凭 CID 复用。
3. `Full` 从源 VMX 直接克隆当前工作机，复查源稳定性、独立磁盘和暂存 VMX 隔离，不继承原工作机快照。Fresh 恢复克隆无需原母版。仅 Full 创建可指定已有的 `-ScratchRoot`，默认使用归档同卷私有暂存目录，禁用用户临时目录。克隆 VMDK 独占句柄复用登记散列，崩溃恢复重新验哈希。流式处理优先用 `AesCng` / `SHA256Cng`，ZIP 校验用 IEEE CRC-32，`ISOBKP01` 格式不变。
4. 两种模式用 `-IncludeGateway` 收录冷网关和内部快照。只允许 `backup create` 将受管的持久 `local/` 内容纳入认证加密的 `local.enc`。VM 对象和 `catalog.enc` 也加密认证。禁止手工打包、提交或上传状态。排除缓存、旧报告和外部密钥，另行保护外部依赖。历史不完整、未知持久文件或 pending 阻断。
5. 交互输入 16–1,024 个 UTF-8 字节，禁 NUL。创建和初始化执行时重复确认。自动化创建、认证校验或恢复时二选一使用 `-PassphraseFile` 或 `-UsePassphraseEnv`。`ISO_BACKUP_PASSPHRASE_FILE` 只存路径，文件为 CurrentUser DPAPI 保护的口令字节，1–16,384 字节，禁继承且严格限权，无宽泛授权、链接或重解析点。新建时建议由当前 SID 所有。已有文件的所有者仅限当前 SID、SYSTEM 或 Administrators。存放在仓库、源、目标、暂存树之外。原口令另行保管，旧 DPAPI 文件不能保证重装后可用。

`.\iso.ps1 backup secret init -PassphraseFile "<PROTECTED_PASSPHRASE_FILE>" -Apply` 在同目录写受限临时文件，回读后无覆盖发布并再校验。目标已存在报 `PATH_CONFLICT`（1）。

**容量与运行同伴。** `-CapacityPolicy Adaptive|Conservative` 和 `-ScratchRoot` 仅限无 `-Recover` 的 Full 创建。在 Linked 上指定 `-CapacityPolicy` 会报 `BACKUP_FAILED`（1）。Linked 冷态显示 `capacityPolicy=Exact sizing=EXACT`。Full 克隆前 `archiveBytesExact=null`。以每个工作机磁盘头的虚拟字节数 V、该头可达的描述符、区段和父链文件按 ID 去重后的总字节数 P 计算。

| 策略 | 预演输出 | 每个磁盘头的暂存预算 | 每个磁盘头的归档基数 |
|---|---|---|---|
| 默认 `Adaptive` | `sizing=ESTIMATED` | `min(2V, ceil(1.15P))` | `min(V, P)` |
| `Conservative` | `sizing=VIRTUAL_BOUND` | `2V` | `V` |

暂存与归档预算各加每台工作机 1 GiB。工作机归档基数合计另加 2%（向上取整），并计入其他对象和固定开销。同卷合计后另留 `max(1 GiB, ceil(5% × 预算))`。克隆后输出 `archiveBytesExact=<bytes> sizing=POST_CLONE`，仅按精确归档大小和余量复查归档卷。`CAPACITY_ESTIMATE_EXCEEDED exact=<bytes> budget=<bytes>` 仅提示。容量不足报 `INSUFFICIENT_CAPACITY volume=<X:> required=<bytes> available=<bytes>`（1）。

有母版依赖时，检查其他运行 VM 的当前盘、快照、父链和区段。与母版 VMDK 规范路径或专用母版目录相交报 `SHARED_PARENT_PEER`（1），平铺母版不扩大到整个父目录。无交集放行。不可读或不透明时内部为 `UNKNOWN:PEER_DEPENDENCY`，CLI 报 `BACKUP_INCONCLUSIVE` 和 `DIAGNOSTIC reason=PEER_DEPENDENCY`（2）。

**源网络。** `-IncludeGateway` 要求源 VMnet8 唯一可用，宿主 IPv4 与登记匹配且前缀为 `/24`。停机、克隆前检查，发布前复查。缺失或歧义报 `BACKUP_INCONCLUSIVE` 和 `DIAGNOSTIC reason=VMNET8_EVIDENCE`（2）。未纳入网关时允许缺证，已有证据仍检查。带口令校验输出 `VMNET8_SOURCE_EVIDENCE=COMPLETE|MISSING|NOT_REQUIRED`。旧归档缺证仍可认证成功（`MISSING`，0），未纳入网关为 `NOT_REQUIRED`。`-PublicOnly` 不输出此项。

### 7.3 恢复决策表

| 现场 | 参数 | 写入边界 |
|---|---|---|
| C 盘重装，VM 原位完好，状态丢失 | `-Strategy Reattach` | 完整核验原始源图，重建缺失的 `local/`，按需登记。零 VM 写入。 |
| VM 和安全状态均保留 | `-Strategy RegisterOnly` | 核验后仅更新 LAN Segment。相同名称和 ID 不写，双向冲突均拒绝。写入前关闭 VMware GUI 和托盘。 |
| 整盘恢复或迁机 | `-Strategy Fresh`（默认） | 禁止覆盖或合并。VM 目标、平铺文件及 `local/` 必须不存在，空目标目录也拒绝。仅 Full 的 Fresh 可指定已有父目录 `-VmRoot`。 |
| 现有母版与归档包含的母版完全一致 | `-Strategy Fresh -ReuseBase` | 逐文件验明后原位复用。不指定则按冲突处理。 |
| 归档未含网关，原网关尚在，所选工作机的 `gatewayTag` 均不在源端 `detachedGateways` 中 | `-OmittedGateway Existing` | 报 `OMITTED_GATEWAY_DISKS_NOT_AUTHENTICATED` 并检查现存网关。省略的网关磁盘未受归档认证。 |
| 脱离网关，含网关的归档也可用 | `-Strategy Fresh -OmittedGateway Detached` | 先认证全部对象（含网关密文），再跳过网关 VM 和 VMnet8 匹配，可跨子网。成功报 `RESTORED_DETACHED`，禁止据此上线。 |

未含网关时必须指定 `-OmittedGateway`。含网关时默认恢复网关。`Detached` 不适用于 Reattach / RegisterOnly，`-OmittedGateway Existing` 仅适用于上表所列条件，违规报 `RESTORE_OPTIONS`（1）。

脱离后 `detachedGateways` 记录保留工作机引用但缺失的网关标签。仅当任一所选工作机的 `gatewayTag` 位于源端 `detachedGateways` 中时，`backup create` 禁止 `-IncludeGateway`（否则 `DETACHED_GATEWAY_UNAVAILABLE`，1），归档记录 `LiveVerify` 外部依赖。此时禁止 `-OmittedGateway Existing`，带口令校验后必须用 `-Strategy Fresh -OmittedGateway Detached` 恢复。无关的脱离标签不限制所选工作机。`gw create` 成功登记同标签网关后移除对应标记。

不要提前初始化 `local/`。恢复状态时版本保持 v3，修订号加一。按当前 SID 限权，保留 SSH 主机钉扎，重建 `ssh_config`。保持 `applied/` 字节、旧来源、`everNonStrict`、权限历史、`rebootPending` 和 `sealGen`。Full 改路径时同步重绑定匹配的历史。不得推断重启、降低权限或撤销较新的紧急封锁。

保留网关时，同子网 WAN 租约变化可报告 `LEASE_RECONCILIATION_PENDING`。VMnet8 宿主管理地址变化为 `VMNET8_HOST_IP_DRIFT`，子网变化或与 LAN 冲突为 `VMNET8_SUBNET_DRIFT`，非 `/24` 为 `VMNET8_PREFIX_UNSUPPORTED`，均阻断（1）。诊断字段 `expected` / `actual` 仅显示掩去主机位的 `/24` 子网、宿主 IPv4 或前缀长度。RFC 1918 和 TEST-NET 以外的地址显示 `REDACTED`。`AUTHENTICATION_FAILED` 不附加网络或容量诊断。缺证也须暂停。不会自动改 NAT、防火墙、出口或执行 `gw refresh`。

恢复时仅缺 VMnet8 证据且无其他明确冲突，返回 `2`（`BACKUP_INCONCLUSIVE`）。已提交但清理未完成时保留事务日志，返回单一退出码 `2`；已确认的安全违规仍返回 `1`。恢复成功提示仅在事务清理完成后输出。发现残留事务（`RECOVERY_REQUIRED`，2）时，先按原操作、原归档路径和事务 ID 预演 `-Recover`，禁止重复普通恢复。

`RESTORED_OFFLINE` 仅表示离线完成。另获实机授权后查 `status`，核对网关租约、SSH 和封锁代次，必要时预演 `gw refresh -Tag <GW_TAG>`。保留 `SEALED` 至明确授权激活。复核 PVN 后按 SOP 5 做 `preflight -Intent Verify` 和独立 `verify`，记录实际范围与退出码。

### 7.4 中断恢复与日志

若在输出 `transactionId=` 前崩溃，请查看原用户的 `%LOCALAPPDATA%\IsoBackupRecovery`（生产环境）或与 `ISO_TEST_LOCAL` 所指目录同级的 `.iso-recovery`（隔离环境）。从 `<id>.txn` 或 `<id>.txn.new` 文件名中取 `<id>` 作为 `<TXN_ID>`，不带后缀。首次写入 `Planned` 时可能只有 `.txn.new`。切勿手动编辑或删除日志文件。

常规 `-Recover` 会核对暂存卷的序列号，即使暂存目录已不存在也会检查。卷未就绪、序列号无法核实或不匹配时，内部错误为 `UNKNOWN:VOLUME_MISMATCH`，CLI 输出 `BACKUP_INCONCLUSIVE` 和 `DIAGNOSTIC reason=VOLUME_MISMATCH`（退出码 2）。日志目录同级的 `.iso-recovery-evidence` 专用于保存证据，归档和暂存路径都不得与其重叠。

载荷写入前先将文件身份以 `InProgress` 写入当前用户 DPAPI 日志，落盘校验后记为 `Complete`。前者禁止发布，仅在未提交、原受保护暂存目录、路径和文件身份均可验证时清理。后者恢复时还须核对 SHA-256。保留未知或变更的内容（`DIAGNOSTIC reason=UNOWNED_CONTENT` 或 `DIAGNOSTIC reason=OWNERSHIP_CHANGED`，2）。

`-Recover` 校验 `.txn` 与 `.txn.new` 的事务绑定、代际关系及变更是否合法。预演只报告，`-Apply` 才执行。仅有有效主日志时直接使用。

| 条件 | 输出与处理 |
|---|---|
| 仅有有效、空的首代 `Planned` 日志 | `JOURNAL_REPLACEMENT_INITIAL_ADOPT`，接纳为主日志 |
| 后继日志与主日志衔接且变更合法，或符合旧版日志首次升级规则 | `JOURNAL_REPLACEMENT_PROMOTE`，原子替换 |
| 主日志有效，副本重复或写残 | `JOURNAL_REPLACEMENT_DUPLICATE` 或 `JOURNAL_REPLACEMENT_RETIRE_TORN`，副本移入日志目录同级的 `.iso-recovery-evidence` |
| 仅剩经验证的终态 `Cleaning` 副本，各暂存目录均已清除且无需回滚 | `JOURNAL_REPLACEMENT_FINALIZE_CLEANING`，仅将副本移入证据目录 |
| 分叉、冲突或仅有损坏副本 | `BACKUP_INCONCLUSIVE` 和 `DIAGNOSTIC reason=JOURNAL_REPLACEMENT`（2），保留现场。主日志损坏则为 `BACKUP_FAILED`（1） |

`-AbandonUnpublished` 仅供 `backup create -Archive "<ORIGINAL_ARCHIVE_DIR>" -Recover "<TXN_ID>"` 使用。须未提交、从未开始发布、无移动记录且未发布状态，并能证实至少一个暂存卷未就绪或卷序列号已变。使用原路径，卷可离线。预演报 `WOULD_ABANDON_UNPUBLISHED transactionId=<id> artifacts=UNTOUCHED`。`-Apply` 仅将日志移入受保护的证据目录，报 `ABANDONED_UNPUBLISHED transactionId=<id> artifacts=UNTOUCHED`，均为 0。归档、暂存和 VM 不动。条件不符报 `ABANDON_FORBIDDEN`（1），证据不足返回 2。

### 7.5 离线回归

Windows PowerShell 5.1 下分别运行 `tests\Test-Preflight.ps1`（20 项）、`tests\Test-PrivilegeClipboard.ps1`（89 项）、`tests\Test-BackupRestore.ps1`（196 项，含 84 个故障场景）和 `tests\Test-Opt6.ps1`（72 项），四套共 377 项。预期均 `FAIL=0`、退出 0，后两套还须 `TEMP_RESIDUALS=0`。
