---
name: gcp-iso-tunnel
description: >-
  Provision, blue-green migrate or downgrade, switch PREMIUM/STANDARD on one running VM, export
  standalone Clash Verge Rev / Mihomo YAML local-subscription profiles (OpenSSH SOCKS5 or pinned Mihomo SSH), verify SSH/nftables isolation,
  audit idle resources & self-paid monthly costs, and safely tear down minimal GCP Compute Engine VPS instances
  dedicated to local TCP port forwarding (`iso-tunnel`). Use when the user asks to build a clean GCP
  `iso-tunnel` VPS, blue-green migrate or resize/downgrade (`e2-micro` / Always Free / Taiwan / US
  West) with static IP re-attachment, run security redline verification, detect GCP idle IP / orphan
  disk / snapshot cost traps, or safely decommission old GCP VMs. 适用于 GCP 纯净 `iso-tunnel` VPS
  建机、蓝绿换机/降配/换区、同机原地换网络层级、导出 Clash Verge Rev / Mihomo 独立 YAML 本地订阅、
  端到端安全与隔离验收、闲置资源排查与月费估算、防漏费安全下线清理。
---

# GCP Isolated SSH Tunnel VPS (`gcp-iso-tunnel`)

面向 **纯 GCP 自费单用途 SSH 隧道机（`iso-tunnel`）** 的全生命周期运维 Skill。用 Ubuntu 24.04 Minimal `e2-micro` 构建仅供 SSH 本地端口转发（`AllowTcpForwarding local`）的节点，以动态 UID `nftables` 隔离出站流量，覆盖蓝绿迁移、同机换层、端到端验收、只读费用巡检、安全下线及本地代理配置导出。

> **占位符约定**：本文档与全部脚本严禁硬编码真实私钥、真实 `authorized_keys`、固定公网 IP 或固定 GCP 项目 ID。命令中均使用 `<PROJECT_ID>`、`<REGION>`、`<ZONE>`、`<INSTANCE>`、`<OLD_INSTANCE>`、`<NEW_INSTANCE>`、`<STATIC_IP>`、`<STATIC_IP_NAME>`、`<TEMP_IP>`、`<ADMIN_USER>`、`<TUNNEL_USER>`（默认 `iso-tunnel`）及 `<SKILL_DIR>`（本文件所在目录）。

## Skill 文件结构

```text
<SKILL_DIR>/
├── SKILL.md                       # 编排规范、计费模型、5 套 SOP 与安全红线
├── assets/
│   ├── 05-iso-tunnel.conf         # 冻结的 OpenSSH Match User 最小权限配置片段
│   └── bootstrap-iso-tunnel.sh    # Ubuntu 24.04 幂等加固、Swap/BBR 与动态 UID nftables 守卫脚本
└── scripts/
    ├── verify-iso-tunnel.ps1      # Windows PowerShell 5.1 端到端安全验收与只读费用巡检 CLI
    ├── export-proxy-config.ps1    # Windows PowerShell 5.1 本地导出 OpenSSH 片段 + 独立 Mihomo YAML 本地订阅
    └── test-export-proxy-config.ps1  # 离线回归测试套，依赖 ssh-keygen.exe、ssh.exe
```

## 快速意图路由（中文意图 → SOP）

| 用户说 | 执行入口 |
|---|---|
| “新建一台纯净 GCP 隧道机 / 搭一台 `iso-tunnel` VPS” | **SOP 1: Provision** → 建立主机信任 → 跑 **SOP 3 (`-Mode All`)** |
| “把旧机无感迁到新 `e2-micro` / 降配 / 换美西 Always Free / 换绑静态 IP” | **SOP 2: Blue-Green Migrate**（2.5A 同区换绑 / 2.5B 跨区或跨层级）→ 用户亲测放行后再进 **SOP 4** |
| “不重建 VM，原地把 PREMIUM 切成 STANDARD / 切回精品网络” | **SOP 2.5C**（同项目同区单机，接受新 IP 与断流）→ **SOP 3、5** → 用户放行后按 **SOP 4** 仅处理闲置 IP |
| “导出 SOCKS5 节点 / Clash Verge Rev 本地订阅 YAML / Mihomo 原生 SSH” | **SOP 5**，优先 Mode A，明确需要内嵌密钥才走 Mode B |
| “验一下这台机安不安全 / 测一下 metadata 和 127.0.0.1 隔离 / 查闲置资源和月费” | **SOP 3: Verify & Cost Audit**（`-Mode Verify` / `CostAudit` / `All`） |
| “下线旧机 / 清掉旧盘、快照策略、历史快照和闲置 IP” | **SOP 4: Safe Teardown**（先完整库存盘点 → 人工二次确认 → 按序删） |

---

## 定位边界与 `gcloud` Skill 协同铁律

### 定位边界
- **只做纯净 SSH 本地转发隧道节点**：不部署 Web 业务、不装 Docker、不装 `google-cloud-ops-agent`、不挂 `http-server` / `https-server` 标签，最小化内存占用与攻击面。
- **不替代通用云平台管理**：所有 GCP 云端操作均通过官方 `gcloud` CLI 协同执行，遵守下述 6 条铁律。

### 与 `gcloud` Skill 的协同铁律
1. **每条叶子命令均先做 Help 校验**：执行**每一条**拟运行的 `gcloud` 叶子命令前，必须先运行 `gcloud help <group> <subcommand>`（如 `gcloud help compute instances create`、`gcloud help compute ssh`、`gcloud help compute scp`、`gcloud help compute instances delete-access-config`、`gcloud help compute instances add-access-config` 等）核对准确参数与默认值，禁止凭记忆猜测 flag。
2. **先预演再执行**：凡支持 `--dry-run` 或 `--validate-only` 的 `gcloud` 叶子命令（包括 `gcloud compute ssh`、`gcloud compute scp` 等），均先预演确认构造命令与目标参数；主机端加固必须先跑 `bootstrap-iso-tunnel.sh --dry-run`。
3. **非交互 + 显式作用域**：每次调用必须显式携带 `--quiet` 与 `--project=<PROJECT_ID>`（公共镜像查询显式传 `--project=ubuntu-os-cloud` 除外）；当叶子命令支持且适用区域/可用区作用域时，必须显式携带 `--zone=<ZONE>` 或 `--region=<REGION>`（全项目 `list` 命令如 `compute instances list`、`compute addresses list`、`compute snapshots list` 无需传 `--zone`/`--region`），绝不依赖全局默认 `gcloud config`。
4. **请求归因与结构化输出**：每次调用 `gcloud` 必须注入环境变量 `CLOUDSDK_METRICS_REQUEST_ATTRIBUTION`（PowerShell：`$env:CLOUDSDK_METRICS_REQUEST_ATTRIBUTION = "gcp-iso-tunnel"`；Bash：`CLOUDSDK_METRICS_REQUEST_ATTRIBUTION=gcp-iso-tunnel`）。只读盘点默认使用 `--format=json`（支持时配合 `--limit=<N>`）；仅单字段脚本提取可例外使用 `--format="value(...)"`。
5. **严禁自主删除**：**绝不允许**自主执行任何 `gcloud * delete`（实例、磁盘、快照、快照策略、静态 IP、镜像仓等）。任何删除动作必须按 **SOP 4** 先基于完整未截断库存输出确认清单与费用影响，获用户明确二次确认后方可逐项执行。
6. **严禁调用账单命令与严格只读边界**：
   - **绝不允许**执行 `gcloud billing *`；月费估算一律基于只读 Compute/Artifact 库存与 GCP 公开费率表本地计算。
   - **严格只读声明仅适用于 `CostAudit`**：`verify-iso-tunnel.ps1` 的 `CostAudit` 模式只调用 6 类 `list` 只读接口；而 `Verify` 模式在回退 `gcloud compute ssh` 时，`gcloud` 可能会向项目或实例元数据写入/补齐用户 SSH 公钥。若需要**零元数据写入的严格只读验收**，请使用已建立主机密钥信任且具备非交互 `sudo -n` 权限的原生 SSH（`-AdminUser` + `-AdminKeyPath` + `-HostAddress`）。

> **Windows `gcloud` 路径与 Shell 提示**：两个 PowerShell 脚本均优先使用显式 `-GcloudPath`，随后搜索 `PATH`，最后检测 `D:\Program Files\google-cloud-sdk\bin\gcloud.cmd`。Windows PowerShell 5.1 下勿用 `&&`/`||` 串联命令，逐条检查 `$LASTEXITCODE`。

---

## 三档纯 GCP 自费参考配置与计费模型

### 三档固定月费参考套餐（自费，730 小时公开牌价近似估值，不含出网流量）

| 套餐 | 区域与机型 | 磁盘配置 | 外部 IPv4（在用） | 固定月费估算 | 适用场景 |
|---|---|---|---|---|---|
| **套餐 1：台湾原地瘦身** | `asia-east1` · `e2-micro`（~$7.08/mo） | `30 GiB` `pd-balanced`（$3.00/mo） | 1 × IPv4（$3.65/mo） | **`$13.73/mo`** | 台湾区原地降配/蓝绿换机，保留亚太低延迟与较宽裕磁盘空间 |
| **套餐 2：台湾极简纯净** | `asia-east1` · `e2-micro`（~$7.08/mo） | `15 GiB` `pd-standard`（$0.60/mo） | 1 × IPv4（$3.65/mo） | **`$11.33/mo`** | 台湾低延迟纯净隧道最省组合（Ubuntu 24.04 Minimal + 2G Swap 仅占 ~4.5 GiB） |
| **套餐 3：美西 Always Free** | `us-west1` / `us-central1` / `us-east1` · `e2-micro`（免费额度内 `$0`；额度耗尽 ~$6.11/mo） | `30 GiB` `pd-standard`（免费额度内 `$0`；额度耗尽 $1.20/mo） | 1 × IPv4（$3.65/mo，不免费） | **额度可用 `$3.65/mo`**（耗尽时约 **`$10.96/mo`**） | 预算极致压缩；选型前务必确认计费账号内无其他实例占用 Always Free 份额 |

> **免费额度与估算口径说明**：
> - **Always Free 按整个计费账号（Billing Account）跨项目共享**，且按实际自然月小时数核算，限 `us-west1` / `us-central1` / `us-east1` 合计 1 台非抢占式 `e2-micro` + `30 GiB` `pd-standard`；若账号额度已被其他项目占用，将按美区按需价全额计费（约 `$10.96/mo`）。
> - Artifact Registry 每月 `0.5 GiB` 免费存储同样按计费账号共享。
> - 普通 VM 外部 IPv4 按 `$0.005/hr × 730 h = $3.65/mo` 近似估算（忽略每账号每月 1 小时的微量免费额）。

### 网络服务层级与出网流量计费对比（`PREMIUM` vs `STANDARD`）

| 维度 | `PREMIUM`（GCP 默认） | `STANDARD`（区域级） |
|---|---|---|
| **路由路径** | 优先走 Google 全球骨干网，跨洋抖动更低 | 就近进入公网 ISP，按区域出口路由 |
| **月度免费出网额度** | 无 200 GiB 免费额度（美区 Always Free 仅含 1 GiB/mo 北美出网，不含中国/澳洲） | **每计费账号跨所有区域合计前 `200 GiB/月` 免费**（非每区域独立 200 GiB） |
| **出网首档参考价**（阶梯计价起始档） | 发往中国大陆首档 **`$0.23/GiB`**；亚太/欧美常见区域首档约 **`$0.12/GiB`** | 超出账号 200 GiB 后首档约 **`$0.085/GiB`**（按区域阶梯核算） |
| **静态 IP 约束** | 已有 `PREMIUM` 静态 IP 只能绑定 `PREMIUM` 网卡 | 无法原地修改旧 IP 层级；切换 `STANDARD` 需新申请 `STANDARD` 地址 |

> **选型建议**：若隧道主要回传国内且月流量大于十几 GiB，`STANDARD` 的每账号合计 `200 GiB/月` 免费额度能省下大量流量费；若流量极小且追求 Google 骨干稳定性，或必须无缝复用现有 `PREMIUM` 静态 IP，则保持 `PREMIUM`。

### 常见漏费陷阱（务必排查）
1. **未绑定静态 IPv4 陷阱（`RESERVED` 状态）**：**未绑定到任何实例**的 `RESERVED` 静态外部 IPv4 收费 **`$0.01/hr`（`$7.30/mo`）**，是在用静态 IPv4（`$0.005/hr` / `$3.65/mo`）的 **两倍**！换区/换 IP 后遗忘释放旧静态 IP，或删除实例时未释放已解绑静态 IP，都会触发该漏费。
2. **停机不删盘照收磁盘与在用 IP 费**：普通 VM 处于 `TERMINATED`（关机）状态时只停收 CPU/RAM 费，但挂载的 Boot/Data 盘照常 100% 计费，且**已绑定到停机普通 VM 的静态 IPv4 仍按在用价 `$0.005/hr`（`$3.65/mo`）持续收费**；删机时若盘属性为 `autoDelete=false`，还会留下孤儿盘持续扣费。
3. **快照策略残留（`onSourceDiskDelete: KEEP_AUTO_SNAPSHOTS`）**：旧机若挂过定时快照策略（`resource-policies`），默认 `onSourceDiskDelete: KEEP_AUTO_SNAPSHOTS` 会导致**即使已删实例和磁盘，历史自动快照依然保留并持续计费**。
4. **遗留辅助资源与异常流量**：旧业务残留的 Artifact Registry 镜像仓、未清理的数据盘，以及不必要的 `http-server` / `https-server` 标签（容易被公网扫描触发额外出网流量或安全事件）。

---

## 配套脚本 CLI 契约速查

### 1. `assets/bootstrap-iso-tunnel.sh`（主机端 Bash 幂等加固）
需 `root` 权限运行（`--help` 与 `--dry-run` 除外），**必须将 `assets/05-iso-tunnel.conf` 与本脚本放在同一目录**，可重复执行；自动适配 Ubuntu 24.04 `ssh.socket` / `ssh.service` / `sshd.service`，仅在缺少 `nft` 时安装 `nftables`，重载前强制通过 `sshd -t` 与 `sshd -T` 生效配置校验。

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--tunnel-user <name>` | `iso-tunnel` | 隧道专用低权账号（锁定 `/usr/sbin/nologin`） |
| `--tunnel-pubkey-file <path>` | 无 | 幂等注入公钥行至 `/home/<tunnel-user>/.ssh/authorized_keys`；省略时若已有非空有效 `authorized_keys` 则保留，两者皆无则快速失败 |
| `--admin-user <name>` | 无（可选） | 可选运维账号（不存在时创建，最小化配置，**不授予 sudo 权限**） |
| `--admin-pubkey-file <path>` | 无（可选） | 为 `--admin-user` 注入公钥（需与 `--admin-user` 同时提供） |
| `--swap-size-gb <int>` | `2` | 创建 Swap 文件大小（GiB）；传 `0` 跳过 Swap 创建（**偏离默认交付基线，会导致默认 `Verify` 的 `Swap` 检查不通过**） |
| `--enable-bbr` / `--no-bbr` | 默认开启 | 写入 `/etc/sysctl.d/99-iso-tunnel-vps.conf`（`vm.swappiness=10`、`net.core.default_qdisc=fq`、`net.ipv4.tcp_congestion_control=bbr`）；传 `--no-bbr` **偏离默认交付基线，会导致默认 `Verify` 的 `BBR` 检查不通过** |
| `--dry-run` | 关闭 | 仅打印计划执行步骤并以 `0` 退出，不修改主机 |
| `--help` | — | 打印帮助信息 |

执行完毕输出标准摘要行：`TUNNEL_USER`、`TUNNEL_UID`、`SSHD_TEST`、`NFT_ACTIVE`、`BBR`、`SWAP_MB`、`MEM_USED_MB`。

### 2. `scripts/verify-iso-tunnel.ps1`（本机 Windows PowerShell 5.1 验收与巡检）
完全兼容 **Windows PowerShell 5.1**。**`CostAudit` 模式严格只读**（仅 6 类 `list` 接口，绝不调用 `gcloud billing *` 或任何写/删命令）；`Verify` 模式使用原生 `ssh.exe`（强制 `StrictHostKeyChecking=yes` + `BatchMode=yes`），或在不提供 `-AdminUser`/`-AdminKeyPath` 时回退 `gcloud compute ssh`。

| 参数 | 默认值 | 说明 |
|---|---|---|
| `-Project <string>` | — | GCP `<PROJECT_ID>` |
| `-Zone <string>` | — | GCP `<ZONE>`（如 `asia-east1-b`、`us-west1-b`） |
| `-Instance <string>` | — | 目标 VM 实例名 |
| `-HostAddress <string>` | 自动解析 | 可选显式公网 IP/主机覆盖；未传时通过 `gcloud` 解析实例外部 IP |
| `-AdminUser <string>` | — | 可选原生 SSH 运维账号；与 `-AdminKeyPath` 同时提供时走原生 `ssh`（**该账号必须具备非交互 `sudo -n` 权限**，否则请改走 `gcloud compute ssh`） |
| `-AdminKeyPath <string>` | — | 原生 SSH 运维私钥路径 |
| `-TunnelUser <string>` | `iso-tunnel` | 隧道用户名 |
| `-TunnelKeyPath <string>` | — | 可选隧道私钥路径；提供后启用实时端到端隧道隔离探测（交付/切流闸门**必传**） |
| `-GcloudPath <string>` | 自动探测 | 自动搜索 `PATH` 或 `D:\Program Files\google-cloud-sdk\bin\gcloud.cmd` |
| `-Mode <Verify\|CostAudit\|All>` | `All` | `Verify` 仅安全验收；`CostAudit` 仅费用与闲置巡检；`All` 全跑 |
| `-SkipGcpChecks` | `false` | 跳过云端 `gcloud` 查询（适合仅凭 `-HostAddress` + 原生 SSH 做零元数据写入验收） |
| `-Json` | `false` | 输出结构化 JSON（含分离的 `VerifyStatus`、`CostAuditStatus`、`PricingComplete` 与 `Inventory`） |

> **状态汇总与放行闸门**：脚本分别输出 `VerifyStatus` 与 `CostAuditStatus`；当 `Host` 或 `Tunnel` 任一项为 `SKIP` 时，总状态与 `VerifyStatus` **绝不会是 `PASS`**。注意 `WARN` 退出码为 `0` 但**不代表完整通过**，交付与蓝绿切流前必须显式核实 `VerifyStatus == PASS`（零 `SKIP`、零 `FAIL`），切勿仅凭 `$LASTEXITCODE -eq 0` 放行。

### 3. `scripts/export-proxy-config.ps1`（Windows PowerShell 5.1 本地导出）

直输 IP 完全离线。也可只读解析 VM，唯一云端命令为 `gcloud compute instances describe <INSTANCE> --zone=<ZONE> --project=<PROJECT_ID> --quiet --format=json`，先按协同铁律校验该叶子帮助。导出器不发起 SSH 连接，不扫描主机，不改 `known_hosts`、主 SSH 配置或订阅。完整流程见 SOP 5。

| 参数 | 默认值 | 约束与作用 |
|---|---|---|
| `-Mode` | `Socks5` | Mode A 生成 `iso-tunnel.conf`（SSH 片段）与 `gcp-iso-tunnel.yaml`（独立 YAML 本地订阅）。Mode B 选 `MihomoSsh`，仅生成内嵌私钥的 `gcp-iso-tunnel.yaml`。文件名固定，不随 `-ProxyName` 变化 |
| `-HostAddress` | 无 | 规范点分十进制公网 IPv4，与云端三元组互斥。拒绝缩写、前导零、私网、共享地址、回环、链路本地、保留段、IPv6 和域名。RFC 5737 三个文档段仅留作示例与离线测试 |
| `-Project`、`-Zone`、`-Instance` | 无 | 未指定 `-HostAddress` 时三项必齐。要求严格 JSON 对象，最多嵌套 64 层，拒绝同一对象内解码后重复的键名。所读字段名须精确匹配，拒绝大小写或空字符变体。`networkInterfaces` 和存在的 `accessConfigs` 均须为对象数组。全部 NIC 合计仅允许一项 `ONE_TO_ONE_NAT`，其 `type`、`natIP` 和 `networkTier` 须为字符串，且 IP、层级有效 |
| `-GcloudPath` | 自动探测 | 可指定可信 `gcloud.cmd` 或可执行文件路径。直输时忽略 |
| `-NetworkTier` | `UNKNOWN` | 可填 `PREMIUM` 或 `STANDARD`。云端以实际值为准，显式指定的已知层级冲突返回 `2`。直输缺省按未知层级警示 |
| `-TunnelUser` | `iso-tunnel` | `\A[A-Za-z_][A-Za-z0-9_.-]{0,31}\z`，拒绝 `root` |
| `-SshPort` | `22` | 仅接受整数类型或无前导零的十进制字符串，范围 `1..65535`，同时决定 Mode B 主机信任查找名 |
| `-SocksPort` | `10808` | 仅 A，整数类型或无前导零的十进制字符串，范围 `1024..65535`，只监听 `127.0.0.1` |
| `-SshHostAlias` | `gcp-iso-tunnel` | 仅 A，`\A[A-Za-z][A-Za-z0-9_-]{0,62}\z` |
| `-ProxyName` | `gcp-iso-tunnel` | 同别名语法，另拒绝 `DIRECT`、`REJECT`、`REJECT-DROP`、`PASS`、`COMPATIBLE`、`GLOBAL`，不区分大小写。拒绝与固定代理组 `GCP-Tunnel` 同名（不区分大小写，返回 `2`，`ErrorId` 为 `NameConflict`） |
| `-Domains` | `@()` | 单个字符串或一维字符串数组，逐项转小写、按首次出现去重。ASCII 多级 FQDN 总长 ≤253，每段 1–63，拒绝 IP、单标签、逗号、引号、控制符、通配符。规则分两支：传了域名时每个域名一条 `<DomainRuleType>,<域名>,GCP-Tunnel`，末尾 `MATCH,DIRECT`（仅指定域名走 VPS）；未传时为 `GEOIP,CN,DIRECT` + `MATCH,GCP-Tunnel`（全部非中国大陆、非局域网流量走 VPS） |
| `-DomainRuleType` | `DOMAIN-SUFFIX` | 可选 `DOMAIN`，只匹配精确域名 |
| `-TunnelKeyPath` | 无 | A 可选，只校路径，拒绝双引号、换行、`%`、`${`。缺省输出 `<LOCAL_TUNNEL_PRIVKEY>` 和警告。B 必填单把未加密私钥的常规文件，拒绝 `.pub` |
| `-KnownHostsPath` | `$env:USERPROFILE\.ssh\known_hosts` | 仅 B，必须通过 `ssh-keygen.exe -F` 查到唯一有效 ED25519 公钥，支持哈希记录。`USERPROFILE` 为空时须显式指定可信文件，否则返回 `4` |
| `-HostKey` | 无 | 仅 B 可选，`ssh-ed25519 <68字符Base64>`，可带尾注释。核对 51 字节线格式并与信任记录逐字节比对 |
| `-ExpectedHostKeyFingerprint` | 无 | 仅 B 可选，`\ASHA256:[A-Za-z0-9+/]{43}\z`，对上述 51 字节计算 SHA-256，去掉 Base64 填充后精确比对 |
| `-OutputDirectory` | 无 | 专用本地目录，文件名固定。A 省略时预览，B 仅显式 `-DryRun` 可省略，实际写入须用私有 NTFS 目录 |
| `-Force` | `false` | 允许替换已核验的已有目标。路径、链接、输入重合和 ACL 限制始终生效 |
| `-DryRun` | `false` | 预检参数、主机信任、路径、已有目标与 ACL，按需只读查云端。导出器不建目录、不写文件、不改权限、不读私钥字节，B 用 `[REDACTED_PRIVATE_KEY]` |
| `-Json` | `false` | 标准输出仅一个 JSON 对象。`Status` 为 `PREVIEW`、`WRITTEN` 或 `ERROR`，`Code` 与进程退出码一致 |

`-Mode`、`-NetworkTier` 和 `-DomainRuleType` 的取值严格区分大小写。除 `-Domains` 外，值参数只接受非空标量，显式传 `$null`、数组（含单元素数组）或集合会返回 `2`。`-Domains` 中混入非字符串或嵌套数组同样返回 `2`。`-HostKey` 与 `-ExpectedHostKeyFingerprint` 的标量格式或内容不符返回 `4`。未知参数名、漏传参数值或开关绑定错误由 PowerShell 宿主在进入脚本前处理，可能返回 `1` 且没有 JSON。

`-Json` 还返回 `Mode`、`DryRun`、`Source`（`Direct` / `Gcloud`）、`HostAddress`、`NetworkTier`、`SshPort`、`TunnelUser`、`ProxyName`、`GroupName`（固定为 `GCP-Tunnel`）、`SocksPort`、`SshHostAlias`、`Domains`、`DomainRuleType`、`AntiLoopbackRule`、`HostKeyFingerprint`、`Files`（已发布路径）、`Warnings`、`Preview`（预览时按文件名索引：A 为 `iso-tunnel.conf` 与 `gcp-iso-tunnel.yaml`，B 仅 `gcp-iso-tunnel.yaml` 且私钥显示为 `[REDACTED_PRIVATE_KEY]`）、`ErrorId` 和 `ErrorMessage`。错误时停止，检查 `Files`，尤其注意 A 的两个文件分别原子发布。

| 退出码 | 含义 |
|---|---|
| `0` | 预览或写入成功，仍须看 `Warnings` 并自行验收 |
| `1` | 未分类或宿主异常 |
| `2` | 输入参数、模式组合或层级冲突 |
| `3` | `gcloud` 查找、调用或解析失败，或 NAT/层级缺失、歧义 |
| `4` | 密钥文件、格式、主机信任或指纹校验失败 |
| `5` | 路径、链接、文件身份或 NTFS ACL 不安全 |
| `6` | 目标已存在且未传 `-Force` |
| `7` | 暂存、写入、原子发布或清理失败。`CleanupFailed` 会在 `ErrorMessage` 列出可能残留的路径，立即隔离并逐项检查暂存、目标文件和目录 |

---

## SOP 1: Provision（新建纯净 `iso-tunnel` VPS）

### 1.1 确认建机输入
开工前与用户确认：
1. 目标套餐（套餐 1 / 套餐 2 / 套餐 3）与 `<PROJECT_ID>`、`<REGION>`、`<ZONE>`、`<INSTANCE>`；
2. 网络层级（`PREMIUM` 或 `STANDARD`）与 IP 方案（临时 IP 或新申请区域静态 IP）；
3. 本机隧道**公钥**路径（例如 `<LOCAL_TUNNEL_PUBKEY>`，`.pub` 文件，**严禁上传私钥**）。

### 1.2 叶子级 Help 校验、OS Login 前置核查与环境归因（PowerShell 5.1）
```powershell
$env:CLOUDSDK_METRICS_REQUEST_ATTRIBUTION = "gcp-iso-tunnel"

# 1) 对每条拟执行的叶子命令先做帮助校验
gcloud help compute project-info describe
gcloud help compute images list
gcloud help compute addresses create
gcloud help compute addresses describe
gcloud help compute instances create
gcloud help compute ssh
gcloud help compute scp

# 2) OS Login 前置检查（重要！）
# 若项目级 commonInstanceMetadata 启用了 enable-oslogin=TRUE，Compute Engine 可能覆盖或移除本地 authorized_keys。
# 如检测到项目级开启了 OS Login，建机时务必为该隧道 VM 显式设置 --metadata=enable-oslogin=FALSE。
gcloud compute project-info describe `
  --project=<PROJECT_ID> `
  --quiet --format="json(commonInstanceMetadata)"

# 3) 可选：确认 Ubuntu 24.04 Minimal 最新镜像族
gcloud compute images list `
  --project=ubuntu-os-cloud `
  --filter="family~ubuntu-minimal-2404-lts-amd64" `
  --limit=5 --quiet --format=json
```

### 1.3 创建纯净最小化 VM（按需先申请静态 IP）
> 若需要静态 IP，先申请并**立即绑定**到新建 VM，避免长期处于 `RESERVED`（`$7.30/mo`）状态。

```powershell
# [可选] 申请区域静态 IPv4（network-tier 必须与 VM 网卡一致）
gcloud compute addresses create <STATIC_IP_NAME> `
  --project=<PROJECT_ID> `
  --region=<REGION> `
  --network-tier=<PREMIUM|STANDARD> `
  --quiet
if ($LASTEXITCODE -ne 0) { throw "Failed to reserve static address." }

# 读取已分配地址用于建机（单字段提取例外使用 value）
$StaticIp = gcloud compute addresses describe <STATIC_IP_NAME> `
  --project=<PROJECT_ID> `
  --region=<REGION> `
  --quiet --format="value(address)"
if ($LASTEXITCODE -ne 0 -or -not $StaticIp) { throw "Failed to read static address." }
```

创建最小化 VM（以下示例为**套餐 2**：台湾 `e2-micro` + `15GB pd-standard`；套餐 1 改 `30GB` / `pd-balanced`，套餐 3 改 `us-west1-b` + `30GB` / `pd-standard`）：

```powershell
# 不挂 http-server / https-server 标签；不挂 Service Account 消除 Metadata 凭证泄露面；
# 显式开启 boot-disk-auto-delete；显式禁用该实例 OS Login 以保护本地 authorized_keys
gcloud compute instances create <INSTANCE> `
  --project=<PROJECT_ID> `
  --zone=<ZONE> `
  --machine-type=e2-micro `
  --image-family=ubuntu-minimal-2404-lts-amd64 `
  --image-project=ubuntu-os-cloud `
  --boot-disk-size=15GB `
  --boot-disk-type=pd-standard `
  --boot-disk-auto-delete `
  --network-interface="network-tier=<PREMIUM|STANDARD>,subnet=default,address=$StaticIp" `
  --metadata=enable-oslogin=FALSE `
  --no-service-account `
  --no-scopes `
  --quiet
if ($LASTEXITCODE -ne 0) { throw "Failed to create VM." }
```
> 若先用临时 IP，去掉 `--network-interface` 中的 `,address=$StaticIp` 即可。不挂载 Service Account 不影响 `gcloud compute ssh`（SSH 公钥通过 Compute Engine 元数据同步）。

### 1.4 预演并上传脚本与公钥，执行幂等加固
将 `assets/bootstrap-iso-tunnel.sh`、`assets/05-iso-tunnel.conf`（**必须与脚本同目录**）与隧道 `.pub` 公钥上传到 VM 临时目录；`gcloud compute ssh` 与 `gcloud compute scp` 均支持 `--dry-run`，先预演再执行：

```powershell
# 1) 预演 SSH 建目录命令
gcloud compute ssh <INSTANCE> `
  --project=<PROJECT_ID> --zone=<ZONE> --quiet --dry-run `
  --command="mkdir -p /tmp/iso-tunnel-bootstrap && chmod 700 /tmp/iso-tunnel-bootstrap"

# 2) 实际创建临时目录
gcloud compute ssh <INSTANCE> `
  --project=<PROJECT_ID> --zone=<ZONE> --quiet `
  --command="mkdir -p /tmp/iso-tunnel-bootstrap && chmod 700 /tmp/iso-tunnel-bootstrap"
if ($LASTEXITCODE -ne 0) { throw "Remote mkdir failed." }

# 3) 预演 SCP 上传
gcloud compute scp --dry-run `
  "<SKILL_DIR>\assets\bootstrap-iso-tunnel.sh" `
  "<SKILL_DIR>\assets\05-iso-tunnel.conf" `
  "<LOCAL_TUNNEL_PUBKEY>" `
  "<INSTANCE>:/tmp/iso-tunnel-bootstrap/" `
  --project=<PROJECT_ID> --zone=<ZONE> --quiet

# 4) 实际上传
gcloud compute scp `
  "<SKILL_DIR>\assets\bootstrap-iso-tunnel.sh" `
  "<SKILL_DIR>\assets\05-iso-tunnel.conf" `
  "<LOCAL_TUNNEL_PUBKEY>" `
  "<INSTANCE>:/tmp/iso-tunnel-bootstrap/" `
  --project=<PROJECT_ID> --zone=<ZONE> --quiet
if ($LASTEXITCODE -ne 0) { throw "SCP upload failed." }
```

在 VM 内先执行 `--dry-run` 预演，确认无误再正式运行，并在完成后清理临时目录：

```bash
# 1) 先 dry-run 预演（不修改主机）
sudo bash /tmp/iso-tunnel-bootstrap/bootstrap-iso-tunnel.sh \
  --tunnel-user iso-tunnel \
  --tunnel-pubkey-file /tmp/iso-tunnel-bootstrap/<TUNNEL_PUBKEY_FILENAME> \
  --swap-size-gb 2 \
  --enable-bbr \
  --dry-run

# 2) 正式执行幂等加固（如需建独立运维账号可追加 --admin-user <ADMIN_USER> --admin-pubkey-file <PATH>；注意该选项不授予 sudo）
sudo bash /tmp/iso-tunnel-bootstrap/bootstrap-iso-tunnel.sh \
  --tunnel-user iso-tunnel \
  --tunnel-pubkey-file /tmp/iso-tunnel-bootstrap/<TUNNEL_PUBKEY_FILENAME> \
  --swap-size-gb 2 \
  --enable-bbr

# 3) 清理临时文件
rm -rf /tmp/iso-tunnel-bootstrap
```

核对末尾摘要输出确认：`TUNNEL_USER=iso-tunnel`、`TUNNEL_UID=<非空动态UID>`、`SSHD_TEST=OK`、`NFT_ACTIVE=yes`、`BBR=bbr (qdisc=fq)`、`SWAP_MB` 与 `MEM_USED_MB`（应明显 `< 450 MiB`）均正常。

### 1.5 建立原生 SSH 主机密钥信任并完成端到端交付验收
> **重要（StrictHostKeyChecking 与独立可信指纹源）**：`verify-iso-tunnel.ps1` 的原生 `ssh.exe`（含 `-TunnelKeyPath` 探测与原生管理员通道）强制启用 `StrictHostKeyChecking=yes` + `BatchMode=yes`。注意：
> 1. `gcloud compute ssh` 使用独立的 `google_compute_known_hosts`（按实例 ID 索引），**不会**自动写入原生 `~/.ssh/known_hosts`；
> 2. **`gcloud compute ssh` 首次连接默认关闭严格主机密钥校验，不得将未校验的首次 SSH 连接本身当作权威指纹来源**。应优先经由 **GCP 控制面串口日志**（`get-serial-port-output`，Ubuntu 首次启动会打印 `SSH HOST KEY FINGERPRINTS`）独立获取权威指纹，再与 `ssh-keyscan` 比对后写入 `known_hosts`：

```powershell
# 1) 先校验叶子级帮助，再通过独立 GCP 控制面通道读取开机打印的权威 SSH Host Key 指纹
gcloud help compute instances get-serial-port-output
gcloud compute instances get-serial-port-output <INSTANCE> `
  --project=<PROJECT_ID> --zone=<ZONE> --quiet | Select-String -Pattern "ED25519|SSH HOST KEY" -Context 0,4

# （若串口日志不可用或已被轮转，仅在已通过独立控制台/已建信任会话核实后，先 --dry-run 再读取公钥指纹）
gcloud compute ssh <INSTANCE> `
  --project=<PROJECT_ID> --zone=<ZONE> --quiet --dry-run `
  --command="ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub"

# 2) 用 ssh-keyscan 探测目标公网 IP 并人工/脚本比对指纹与第 1 步独立权威指纹完全一致后再写入 known_hosts
#    严禁未经指纹比对直接追加 ssh-keyscan 输出！
$TargetIp = "<STATIC_IP>"
$Scanned = ssh-keyscan -t ed25519 $TargetIp 2>$null
$Scanned | ssh-keygen -lf -
# 确认指纹与第 1 步完全一致后写入（并先清除可能存在的旧记录）：
ssh-keygen -R $TargetIp 2>$null
Add-Content -Path "$env:USERPROFILE\.ssh\known_hosts" -Value $Scanned -Encoding ascii
```

完成信任登记后，**必须执行一次优雅重启复验**（经 SSH 执行 `sudo sync && sudo systemctl reboot`，**勿用拔电源式硬重启 `instances reset`**，避免 ext4 延迟分配截断刚写入的配置；重启后确认 `iso-tunnel-guard.service`、`nftables`、`/swapfile` 与 `BBR` 跨重启持久生效），随后运行 **SOP 3** 的 `verify-iso-tunnel.ps1 -Mode All -TunnelKeyPath "<LOCAL_TUNNEL_PRIVKEY>"`，确认 **`VerifyStatus == PASS`**（零 `SKIP`、零 `FAIL`）且费用巡检无异常后交付用户。

---

## SOP 2: Blue-Green Migrate（蓝绿换机 / 降配 / 换区迁移）与同机换层

**先选分支**。双机迁移走 2.1–2.4，先在临时 IP 验通绿机，再按 2.5A 或 2.5B 切流，进入 2.6。**用户亲测放行前保留蓝机**。只给现有 VM 换层且能接受断流时，直接走 2.5C 的独立预检与回滚流程。

| 分支 | 边界 | 地址与回退 |
|---|---|---|
| 2.5A 双机换绑 | 同 Region、同层，换机且保留区域静态 IP | 换绑时断流，失败挂回蓝机 |
| 2.5B 双机并行 | 跨 Region、换机同时换层，或要求零中断窗口、保留旧链路并行服务 | 绿机用新 IP，客户端可回切仍在线的蓝机，既有 TCP 连接需自行排空 |
| 2.5C 同机快切 | 同项目、同 Region、同一台 `RUNNING` VM，唯一外部 IPv4 已是区域静态地址 | 接受新 IP 与短暂断流，Host Key 不变，可回挂原 IP |

### 2.1 只读导出旧机网络绑定、OS Login 状态与公钥
```powershell
$env:CLOUDSDK_METRICS_REQUEST_ATTRIBUTION = "gcp-iso-tunnel"

gcloud help compute project-info describe
gcloud help compute instances describe
gcloud help compute addresses list

# 1) 核查项目与旧机 OS Login 状态
gcloud compute project-info describe --project=<PROJECT_ID> --quiet --format="json(commonInstanceMetadata)"

# 2) 完整记录旧机的 NIC 名称、accessConfig 名称、natIP、networkTier、挂载盘 autoDelete 与标签
$OldVmJson = gcloud compute instances describe <OLD_INSTANCE> `
  --project=<PROJECT_ID> --zone=<OLD_ZONE> --quiet --format=json
if ($LASTEXITCODE -ne 0) { throw "Failed to describe old VM." }
$OldVm = $OldVmJson | ConvertFrom-Json
$OldNic          = $OldVm.networkInterfaces[0].name                    # 常见 nic0
$OldAccessConfig = $OldVm.networkInterfaces[0].accessConfigs[0].name   # 旧机常见 "External NAT"
$StaticIp        = $OldVm.networkInterfaces[0].accessConfigs[0].natIP
$OldTier         = $OldVm.networkInterfaces[0].accessConfigs[0].networkTier

gcloud compute addresses list --project=<PROJECT_ID> --quiet --format=json
```
- 从旧机导出 `/home/<TUNNEL_USER>/.ssh/authorized_keys`（**仅公钥**）到本机独立临时文件（如 `$env:TEMP\iso-tunnel-migrated.pub`，严禁落入任何 git 仓库），迁移/取消/回滚结束后立即删除并验证无残留。
- 同时记录旧机当前的 ED25519 主机公钥及指纹（供方案 B 回滚时恢复客户端 `known_hosts` 可信记录，或供方案 A 迁移后交叉核对）。
- **选择迁移分支**：
  - **分支 A（同 Region 且同 `network-tier`，走 2.5A）**：如台湾 `asia-east1` 原地降配，可将 `<STATIC_IP>` 直接换绑至绿机，客户端 IP 零改动。
  - **分支 B（跨 Region、双机跨层级或要求并行在线，走 2.5B）**：GCP 静态 IP 不可跨区/跨层级移动，绿机使用新地址，待客户端切通并放行后在 SOP 4 释放旧静态 IP。

### 2.2 用临时 IP 建绿机并加固
按 **SOP 1.3–1.4** 创建 `<NEW_INSTANCE>`，网卡先使用**临时外部 IP（`<TEMP_IP>`）**（同区换绑时确保 `--network-tier` 与 `$OldTier` 一致），显式设置 `--metadata=enable-oslogin=FALSE`，上传导出的公钥并执行 `bootstrap-iso-tunnel.sh`（先 `--dry-run` 再正式执行）。此时 `<OLD_INSTANCE>` 继续正常承载 `<STATIC_IP>`，线上零中断。

创建并加固绿机后，**单独查询绿机自身的 NIC 与 accessConfig 名称**（严禁假设与旧机相同！旧机常为 `"External NAT"`，而新 `gcloud` 实例默认为 `"external-nat"`）：

```powershell
$NewVmJson = gcloud compute instances describe <NEW_INSTANCE> `
  --project=<PROJECT_ID> --zone=<NEW_ZONE> --quiet --format=json
if ($LASTEXITCODE -ne 0) { throw "Failed to describe new VM." }
$NewVm = $NewVmJson | ConvertFrom-Json
$NewNic          = $NewVm.networkInterfaces[0].name                    # 常见 nic0
$NewAccessConfig = $NewVm.networkInterfaces[0].accessConfigs[0].name   # 新机常见 "external-nat"
$TempIp          = $NewVm.networkInterfaces[0].accessConfigs[0].natIP
$NewTier         = $NewVm.networkInterfaces[0].accessConfigs[0].networkTier
```

### 2.3 SSH Host Key 策略二选一（同 IP 换绑时必选）
在切 IP 前与用户确认采用以下哪一种方案：

- **方案 A：保留旧机 SSH Host Key（零客户端指纹告警，同 IP 无感切换推荐）**
  - **优先不落盘加密直传**：在可行环境下优先通过加密 SSH 管道直接从旧机流式传输 `/etc/ssh/ssh_host_*` 到绿机，避免主机私钥在本机磁盘落盘。
  - **若必须经 Windows 本机临时中转，必须严格闭环权限与异常清理**：
    ```powershell
    $StageDir = Join-Path $env:TEMP ("iso-hostkey-" + [Guid]::NewGuid().ToString("N"))
    try {
        # 1) 创建独立随机临时目录，写入任何私钥前先禁用 NTFS 继承并仅授权当前用户
        New-Item -ItemType Directory -Path $StageDir -Force | Out-Null
        $Owner = "${env:USERDOMAIN}\${env:USERNAME}"
        icacls $StageDir /inheritance:r /grant:r "${Owner}:(OI)(CI)F" | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "Failed to lock down NTFS ACL on $StageDir" }

        # 2) 通过加密通道从旧机拉取 /etc/ssh/ssh_host_* 至 $StageDir，再传至绿机 /etc/ssh/
        #    绿机侧严格保持私钥 0600、公钥 0644、属主 root:root，执行 sudo sshd -t 后重载 SSH
        #    并比对 ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub 与旧机完全一致
        # ...（此处执行中转与绿机应用）...
    } finally {
        # 3) 无论成功、失败、用户取消还是回滚，均无条件清理并验证零残留；任何残留直接 throw 阻断流程
        if (Test-Path -LiteralPath $StageDir) {
            Remove-Item -LiteralPath $StageDir -Recurse -Force -ErrorAction SilentlyContinue
        }
        $Residual = Get-ChildItem -Path $StageDir -Force -ErrorAction SilentlyContinue
        if ((Test-Path -LiteralPath $StageDir) -or ($Residual.Count -gt 0)) {
            throw "BLOCKED: Residual temporary host key files remain in '$StageDir'. Manually shred/remove before continuing."
        }
    }
    ```
  - **进程异常中止/强杀后的独立残留自查**：若执行中途遭遇终端崩溃、进程被强杀或强制取消导致 `finally` 未运行，必须立即独立执行以下自查（结果必须为空；如发现残留立即删除并排查）：
    ```powershell
    Get-ChildItem -Path $env:TEMP -Filter "iso-hostkey-*" -Force -ErrorAction SilentlyContinue
    Get-ChildItem -Path $env:TEMP -Filter "iso-tunnel-*.pub" -Force -ErrorAction SilentlyContinue
    ```
  - **换钥后清理旧临时信任记录**：若此前已对 `<TEMP_IP>` 建立过信任，替换 Host Key 后立即执行 `ssh-keygen -R $TempIp`；若 `gcloud compute ssh` 提示主机密钥变化，同步清理/刷新 gcloud 维护的 `google_compute_known_hosts` 中 `<NEW_INSTANCE>` 对应条目。
- **方案 B：启用绿机全新 Host Key + 客户端刷新 `known_hosts`（更彻底的密钥轮换）**
  - 保留绿机自动生成的新 `/etc/ssh/ssh_host_*`，经由独立 GCP 控制面通道（如 `get-serial-port-output`）核验并记录绿机新 ED25519 指纹。
  - 切 IP 后通知用户在所有客户端执行 `ssh-keygen -R <STATIC_IP>`，核对新指纹并登记。
  - **回滚客户端信任恢复**：若采用方案 B 且客户端已写入绿机新指纹后发生回滚切回旧机，必须在已更新的客户端执行 `ssh-keygen -R <STATIC_IP>` 移除新机指纹，并恢复步骤 2.1 记录的**旧机权威主机公钥记录**到 `~/.ssh/known_hosts`（否则 `StrictHostKeyChecking=yes` 会持续阻断重连）。

### 2.4 切流前在 `<TEMP_IP>` 全量验收与强制重启复验
1. **建立 `<TEMP_IP>` 信任记录**：按 **SOP 1.5** 的独立控制面指纹核对流程（优先经 `get-serial-port-output` 核对绿机开机指纹；方案 A 替换后比对旧机已知权威指纹），将绿机最终生效的 ED25519 公钥写入 `$env:USERPROFILE\.ssh\known_hosts` 对应 `$TempIp` 条目。
2. **强制优雅重启复验**：对 `<NEW_INSTANCE>` 经 SSH 执行优雅重启（`sudo sync && sudo systemctl reboot`，勿用硬断电 `instances reset`），等待 20–30 秒恢复连通后验证 `iso-tunnel-guard.service`、`nftables`、`/swapfile` 与 BBR（含 `/etc/modules-load.d/99-iso-tunnel-bbr.conf`）开机自动恢复。
3. **运行全量安全验收（必须提供 `-TunnelKeyPath`）**：
```powershell
powershell -ExecutionPolicy Bypass -File "<SKILL_DIR>\scripts\verify-iso-tunnel.ps1" `
  -Mode Verify `
  -Project <PROJECT_ID> `
  -Zone <NEW_ZONE> `
  -Instance <NEW_INSTANCE> `
  -HostAddress $TempIp `
  -TunnelUser iso-tunnel `
  -TunnelKeyPath "<LOCAL_TUNNEL_PRIVKEY>"
```
**硬门槛**：必须确认 `VerifyStatus == PASS`（`Host` 与 `Tunnel` 全项实测 PASS，零 `SKIP`、零 `FAIL`），才允许进入切换步骤。

### 2.5A 同区域蓝绿换绑静态 IP（仅分支 A）
先对每条叶子命令跑 `gcloud help`，并向用户确认短暂停顿窗口（换绑期间旧机现有活跃 TCP 隧道会断开重连，实际时长取决于 GCP API 生效速度；`delete-access-config` 仅解绑网卡外部 IP 映射，不会删除 VM、磁盘或静态 IP 对象）：

```powershell
gcloud help compute instances delete-access-config
gcloud help compute instances add-access-config
gcloud help compute addresses describe

# --- Step 0: 切流前显式校验静态地址对象身份、状态、绑定实例与层级一致性 ---
$PreAddrJson = gcloud compute addresses describe <STATIC_IP_NAME> `
  --project=<PROJECT_ID> --region=<REGION> --quiet --format=json
if ($LASTEXITCODE -ne 0) { throw "STOP: Failed to describe static address <STATIC_IP_NAME>." }
$PreAddr = $PreAddrJson | ConvertFrom-Json
if ($PreAddr.status -ne "IN_USE" -or
    $PreAddr.address -ne $StaticIp -or
    $PreAddr.networkTier -ne $OldTier -or
    (($PreAddr.users -join ",") -notmatch "/instances/<OLD_INSTANCE>(\b|$)")) {
    throw "STOP: Static address identity/binding/tier mismatch. Expected IN_USE $StaticIp ($OldTier) on <OLD_INSTANCE>."
}

# --- Step 1: 解绑绿机临时外部 IP（使用绿机自己的 $NewNic 与 $NewAccessConfig！）---
gcloud compute instances delete-access-config <NEW_INSTANCE> `
  --network-interface=$NewNic `
  --access-config-name="$NewAccessConfig" `
  --project=<PROJECT_ID> --zone=<NEW_ZONE> --quiet
if ($LASTEXITCODE -ne 0) { throw "STOP: Green VM detach failed. Old VM was NOT touched." }

# 强制 describe 核实绿机已无外部 accessConfig，未确认前严禁动旧机！
$NewCheck = (gcloud compute instances describe <NEW_INSTANCE> --project=<PROJECT_ID> --zone=<NEW_ZONE> --quiet --format=json) | ConvertFrom-Json
if ($LASTEXITCODE -ne 0 -or ($NewCheck.networkInterfaces[0].accessConfigs.Count -gt 0)) {
    throw "STOP: Green VM still has an active accessConfig. Aborting before touching Old VM."
}

# --- Step 2: 仅在绿机确认干净解绑且 Step 0 校验通过后，再解绑旧机静态 IP（使用旧机自己的 $OldNic 与 $OldAccessConfig）---
gcloud compute instances delete-access-config <OLD_INSTANCE> `
  --network-interface=$OldNic `
  --access-config-name="$OldAccessConfig" `
  --project=<PROJECT_ID> --zone=<OLD_ZONE> --quiet
if ($LASTEXITCODE -ne 0) { throw "Old VM detach failed. Inspect both VMs and address status before retrying." }

# 核实静态 IP 已进入 RESERVED 状态
$AddrCheck = (gcloud compute addresses describe <STATIC_IP_NAME> --project=<PROJECT_ID> --region=<REGION> --quiet --format=json) | ConvertFrom-Json
if ($LASTEXITCODE -ne 0 -or $AddrCheck.status -ne "RESERVED") {
    throw "Expected static address RESERVED after old VM detach; got '$($AddrCheck.status)'. Inspect state before proceeding."
}

# --- Step 3: 将目标静态 IP 挂载到绿机（显式传入匹配的 $OldTier）---
gcloud compute instances add-access-config <NEW_INSTANCE> `
  --network-interface=$NewNic `
  --access-config-name="$NewAccessConfig" `
  --address=$StaticIp `
  --network-tier=$OldTier `
  --project=<PROJECT_ID> --zone=<NEW_ZONE> --quiet
if ($LASTEXITCODE -ne 0) { throw "Green VM attach failed. Follow Rollback Matrix row 2 to re-attach to Old VM with --network-tier=$OldTier." }

# 强制 describe 校验退出码、绿机最终 natIP 与 networkTier 均精确匹配目标静态 IP
$FinalJson = gcloud compute instances describe <NEW_INSTANCE> `
  --project=<PROJECT_ID> --zone=<NEW_ZONE> --quiet --format="json(networkInterfaces)"
if ($LASTEXITCODE -ne 0) { throw "Failed to verify final Green VM networkInterfaces." }
$FinalNic = ($FinalJson | ConvertFrom-Json).networkInterfaces[0]
if ($FinalNic.accessConfigs[0].natIP -ne $StaticIp -or $FinalNic.accessConfigs[0].networkTier -ne $OldTier) {
    throw "Final binding mismatch on Green VM: got '$($FinalNic.accessConfigs[0].natIP)' ($($FinalNic.accessConfigs[0].networkTier)), expected '$StaticIp' ($OldTier)."
}
```

#### 失败状态与回滚决策矩阵（5 种状态闭环）

| 失败状态 | 正确恢复动作 |
|---|---|
| **1. 绿机临时 IP 解绑失败** | **立即中止**，严禁操作旧机；保持旧机与 `<STATIC_IP>` 原状。 |
| **2. 旧机解绑成功，绿机挂载失败** | 先 `addresses describe <STATIC_IP_NAME>` 核实状态为 `RESERVED`，再显式携带原 `--network-interface=$OldNic`、`--access-config-name="$OldAccessConfig"`、`--address=$StaticIp` 与 **原 `--network-tier=$OldTier`**（防止默认 `PREMIUM` 导致 `STANDARD` 回滚失败）挂回旧机。 |
| **3. 绿机挂载成功，但 SSH / 隧道不可达** | 先对绿机执行 `delete-access-config`，`addresses describe` 确认 `<STATIC_IP>` 回到 `RESERVED`，再用原 `--network-tier=$OldTier` 挂回旧机；**若此前按方案 B 已将新机指纹写入客户端 `known_hosts`，回滚后须在客户端执行 `ssh-keygen -R <STATIC_IP>` 并恢复步骤 2.1 记录的旧机可信公钥**。 |
| **4. API 超时，实际状态不确定** | **严禁盲目重复执行变更命令**；立即 `describe` 两台实例网卡及 `addresses describe <STATIC_IP_NAME>` 查清实际归属，再落入上述对应分支处理。 |
| **5. 跨区域或跨层级迁移失败（分支 B）** | 直接把客户端配置切回旧 `<OLD_STATIC_IP>`，保留旧机与旧 IP 不动。 |

> 任何回滚完成后，均需重新核验 `addresses describe` 归属、管理员 SSH 连通与隧道实际连通（方案 B 已刷过客户端信任的须先 `ssh-keygen -R <STATIC_IP>` 并恢复旧机可信记录），并执行独立残留自查命令确认本机 `$env:TEMP` 无任何 `iso-hostkey-*` 与 `iso-tunnel-*.pub` 残留。

### 2.5B 跨区域或跨层级迁移分支（如台湾 → 美西 Always Free，或 `PREMIUM` → `STANDARD`）
1. **固定绿机新地址**：在 `<NEW_REGION>` 为 `<NEW_INSTANCE>` 申请并绑定新的区域静态 IPv4 `<NEW_STATIC_IP>`（或将绿机现有临时 IP 提升为同层级静态地址，确保 `--network-tier` 符合目标方案）。
2. **新地址全量验收**：按 **SOP 1.5** 登记 `<NEW_STATIC_IP>` 的已核验主机公钥指纹，并在 `<NEW_STATIC_IP>` 上完成 **SOP 2.4**（含重启复验与 `-TunnelKeyPath` 实测，`VerifyStatus == PASS`）。
3. **切换客户端**：将本机/业务客户端 SSH 隧道配置指向 `<NEW_STATIC_IP>`，**同时保持 `<OLD_INSTANCE>` 与旧静态 IP 完好不动**作为零风险回滚退路。
4. **回退与下线**：若试运行期间出现异常，客户端切回旧地址即可恢复；待用户明确验收放行后，按 **SOP 4** 清理旧机、旧盘、快照策略、历史快照并**释放旧静态 IP**（避免残留 `RESERVED` 产生 `$7.30/mo` 闲置费）。

### 2.5C 同机原地快切网络层级（`PREMIUM ↔ STANDARD`）

**适用条件**为同项目、同 Region、同一台 `RUNNING` VM，唯一外部 IPv4 已经是区域静态地址。保留 VM、磁盘、SSH Host Key 和旧静态 IP 对象，另申请目标层级的新 IP。解绑将切断现有 TCP 隧道和公网管理员 SSH。要求保留旧链路在线时改走 2.5B。2.5C 跳过 2.2、2.3 和 2.6，**绝不删除唯一 VM**。

**仅当 S0 核实本台 VM 的优雅重启记录、当前生效配置版本与重启后的 `VerifyStatus == PASS` 证据相互对应，且运行现状一致时，才可跳过 2.4 的重复重启。** 证据不足时严禁自主重启，须另获授权并在旧 IP 补做优雅重启复验，通过后才可进入 S2。

#### 七步状态机（Windows PowerShell 5.1，分步执行）

**S0　准备与授权。** 先核实可用的控制面或带外恢复通道、修改权限、地址配额、客户端及白名单更新范围，记录回切所需的旧配置。取得用户对新 IP、短暂断流、双地址费用、解绑与必要时回挂的明确授权。`delete-access-config` 仅移除网卡映射，释放地址对象另走 SOP 4。S0 的只读预检包括下方 S1 取证，遇到临时 IP、多网卡、多外网配置、跨项目/区、同层无变更、无法还原的自定义 PTR 或身份不清，**申请新地址前即停止**。

1. 以实例数字 ID、完整 `selfLink`、优雅重启记录（含启动标识与时间）和配置变更记录核对重启后的 `VerifyStatus == PASS` 报告。重启须晚于最近一次加固、SSH 或守卫配置变更，报告须对应当前生效版本。用配置版本或内容摘要交叉核对，**严禁仅凭文件 `mtime` 推导**。确认 `iso-tunnel-guard.service`、`nftables`、`/swapfile` 和 BBR 在重启后持续生效，当前运行态与关键配置一致。
2. 缺少证据、无法关联当前版本、运行态不符或上次重启后又改过配置时，**停在 S0，严禁自主重启**。换层授权不含重启授权。先排除配置差异，另获用户明确授权后才可在旧 IP 执行 `sudo sync && sudo systemctl reboot`，禁止 `instances reset`。重连后在旧 IP 按 S5 的原生验收段补验 `VerifyStatus == PASS`，记录本次重启与配置版本。未获授权或未通过均不得申请新 IP。

```powershell
$env:CLOUDSDK_METRICS_REQUEST_ATTRIBUTION = 'gcp-iso-tunnel'
$Project = '<PROJECT_ID>'
$Zone = '<ZONE>'
$Region = '<REGION>'
$Instance = '<INSTANCE>'
$NewName = '<NEW_STATIC_IP_NAME>'
$TargetTier = 'STANDARD'   # 反向切换改为 PREMIUM
$Known = "$env:USERPROFILE\.ssh\known_hosts"
$Verify = '<SKILL_DIR>\scripts\verify-iso-tunnel.ps1'
$Export = '<SKILL_DIR>\scripts\export-proxy-config.ps1'
$AdminUser = '<ADMIN_USER>'
$AdminKey = '<LOCAL_ADMIN_PRIVKEY>'
$TunnelUser = '<TUNNEL_USER>'  # 填实际隧道账号，默认 iso-tunnel
$TunnelKey = '<LOCAL_TUNNEL_PRIVKEY>'
$OldPublic = 'ssh-ed25519 <TRUSTED_BASE64>'
$OldFingerprint = 'SHA256:<TRUSTED_FINGERPRINT>'
$NewIp = $null
$NewId = $null
if ($Zone -isnot [string] -or $Region -isnot [string] -or
    -not [string]::Equals(($Zone -creplace '-[a-z]\z',''), $Region, [StringComparison]::Ordinal) -or
    $TargetTier -isnot [string] -or $TargetTier -cnotmatch '\A(STANDARD|PREMIUM)\z') {
    throw 'Check region, zone and target tier'
}
foreach ($leaf in 'project-info describe','instances describe','addresses list','addresses describe',
                  'addresses create','instances delete-access-config','instances add-access-config') {
    $words = $leaf.Split(' ')
    gcloud help compute @words
    if ($LASTEXITCODE -ne 0) { throw 'Check gcloud help before proceeding' }
}
function Get-TierData([string[]]$Query) {
    $raw = gcloud compute @Query --project=$Project --quiet --format=json
    if ($LASTEXITCODE -ne 0 -or -not $raw) { throw 'Read failed. Stop writes.' }
    $parsed = ConvertFrom-Json -InputObject ($raw -join "`n") -ErrorAction Stop
    foreach ($row in $parsed) { $row }
}
# 扫完所有字段才返回属性本身，防止可选字段被错当成缺失，或数组被管道展开。
function Get-TierProperty($Object, [string]$Name) {
    if ($Object -isnot [System.Management.Automation.PSCustomObject]) { throw 'Expected a JSON object' }
    $match = $null
    foreach ($prop in $Object.PSObject.Properties) {
        if ([string]::Equals($prop.Name, $Name, [StringComparison]::Ordinal)) {
            $match = $prop
        } elseif ([string]::Equals($prop.Name.Replace([string][char]0, ''), $Name, [StringComparison]::OrdinalIgnoreCase)) {
            throw "Unexpected JSON property casing or control character: $Name"
        }
    }
    return $match
}
function Get-TierString($Object, [string]$Name) {
    $prop = Get-TierProperty $Object $Name
    if ($null -eq $prop -or $prop.Value -isnot [string]) { throw "Expected a string field: $Name" }
    return $prop.Value
}
function Get-TierList($Property) {
    if ($null -eq $Property) { return }
    if ($Property.Value -isnot [array]) { throw 'Expected a GCP list' }
    foreach ($item in $Property.Value) {
        if ($null -eq $item -or $item -is [array]) { throw 'Unexpected null or nested list item' }
        $item
    }
}
$projectInfo = Get-TierData @('project-info','describe')
$vm = Get-TierData @('instances','describe',$Instance,"--zone=$Zone")
foreach ($metadata in (Get-TierProperty $projectInfo 'commonInstanceMetadata'), (Get-TierProperty $vm 'metadata')) {
    if ($null -eq $metadata) { continue }
    $items = Get-TierProperty $metadata.Value 'items'
    foreach ($item in (Get-TierList $items)) {
        $key = Get-TierString $item 'key'
        if ([string]::Equals($key, 'enable-oslogin', [StringComparison]::Ordinal)) { $item }
    }
}
```

核对项目与实例覆盖后的 OS Login **实际关闭**，组织策略和本地 `authorized_keys` 仍允许两条原生 SSH 通道。状态不明、被强制开启或管理员缺少 `sudo -n` 时先停。切前经已验证的旧机管理员会话或独立控制台读取 `/etc/ssh/ssh_host_ed25519_key.pub` 与 `ssh-keygen -E sha256 -lf /etc/ssh/ssh_host_ed25519_key.pub`，记录去尾注释的 `$OldPublic = 'ssh-ed25519 <BASE64>'` 和 `$OldFingerprint = 'SHA256:<FINGERPRINT>'`，与 SOP 1.5 独立来源及旧 IP 信任核对。没有可信原件就停止，禁止用首次未验证的扫描结果替代。

**S1　锁定原态 O。** 用完整资源 URL 和数字 ID 核对实例、NIC 及地址。检查 [实例 accessConfigs](https://cloud.google.com/compute/docs/reference/rest/v1/instances) 与 [地址 users](https://cloud.google.com/compute/docs/reference/rest/v1/addresses)，禁止按实例名后缀或默认 `nic0` 猜测。

沿用 S0 的字段读取函数。字段名区分大小写，即使正确字段同时存在，遇到大小写或空字符变体也要停写。VM 和地址 ID 必须是纯十进制字符串，公网 IPv4 必须是规范点分十进制。S2 申请后、S3 解绑前都要确认新旧地址和 ID 分别不同。

```powershell
$ProjectLink = "https://www.googleapis.com/compute/v1/projects/$Project"
$RegionLink = "$ProjectLink/regions/$Region"
$VmLink = "$ProjectLink/zones/$Zone/instances/$Instance"
$VmId = Get-TierString $vm 'id'
function Test-TierText($Value, $Expected) {
    return ($Value -is [string] -and $Expected -is [string] -and
        [string]::Equals($Value, $Expected, [StringComparison]::Ordinal))
}
function Test-TierDecimalId($Value) {
    return ($Value -is [string] -and $Value -cmatch '\A[0-9]+\z')
}
function Test-TierPublicIPv4($Address) {
    $ip = $null
    if ($Address -isnot [string] -or $Address -cnotmatch '\A[0-9.]+\z' -or
        -not [Net.IPAddress]::TryParse($Address, [ref]$ip) -or
        $ip.AddressFamily -ne [Net.Sockets.AddressFamily]::InterNetwork -or
        -not (Test-TierText $ip.ToString() $Address)) { return $false }
    $b = $ip.GetAddressBytes()
    # 与导出器同规则，保留 RFC 5737 文档段供离线自测。
    return -not ($b[0] -in 0,10,127 -or $b[0] -ge 224 -or
        ($b[0] -eq 100 -and $b[1] -ge 64 -and $b[1] -le 127) -or
        ($b[0] -eq 169 -and $b[1] -eq 254) -or
        ($b[0] -eq 172 -and $b[1] -ge 16 -and $b[1] -le 31) -or
        ($b[0] -eq 192 -and $b[1] -eq 168) -or
        ($b[0] -eq 192 -and $b[1] -eq 0 -and $b[2] -eq 0 -and $b[3] -notin 9,10) -or
        ($b[0] -eq 192 -and $b[1] -eq 88 -and $b[2] -eq 99) -or
        ($b[0] -eq 198 -and $b[1] -in 18,19))
}
function Get-TierNic($Machine) {
    $interfaces = @(Get-TierList (Get-TierProperty $Machine 'networkInterfaces'))
    if (-not (Test-TierDecimalId $VmId) -or -not (Test-TierText (Get-TierString $Machine 'id') $VmId) -or
        -not (Test-TierText (Get-TierString $Machine 'selfLink') $VmLink) -or
        -not (Test-TierText (Get-TierString $Machine 'status') 'RUNNING') -or $interfaces.Count -ne 1) {
        throw 'Unexpected VM identity, status or NIC count'
    }
    $nic = $interfaces[0]
    $ipv6 = @(Get-TierList (Get-TierProperty $nic 'ipv6AccessConfigs'))
    if (-not (Get-TierString $nic 'name') -or $ipv6.Count) { throw 'Unexpected external interface' }
    return $nic
}
function Get-TierNat($Nic) {
    $configs = @(Get-TierList (Get-TierProperty $Nic 'accessConfigs'))
    if ($configs.Count -eq 0) { return }
    if ($configs.Count -ne 1 -or -not (Test-TierText (Get-TierString $configs[0] 'type') 'ONE_TO_ONE_NAT')) {
        throw 'Expected exactly one external IPv4 access config'
    }
    $cfg = $configs[0]
    $natIp = Get-TierString $cfg 'natIP'
    $tier = Get-TierString $cfg 'networkTier'
    $ptr = Get-TierProperty $cfg 'setPublicPtr'
    $ptrName = Get-TierProperty $cfg 'publicPtrDomainName'
    if (-not (Get-TierString $cfg 'name') -or -not (Test-TierPublicIPv4 $natIp) -or
        $tier -cnotmatch '\A(PREMIUM|STANDARD)\z' -or
        ($null -ne $ptr -and ($ptr.Value -isnot [bool] -or $ptr.Value)) -or
        ($null -ne $ptrName -and ($ptrName.Value -isnot [string] -or $ptrName.Value))) {
        throw 'Unexpected or non-restorable NAT configuration'
    }
    return $cfg
}
$nic = Get-TierNic $vm
$nat = Get-TierNat $nic
if (-not $nat -or $TargetTier -isnot [string] -or $TargetTier -cnotmatch '\A(STANDARD|PREMIUM)\z' -or
    (Test-TierText (Get-TierString $nat 'networkTier') $TargetTier)) { throw 'Expected an existing NAT and a tier change' }
$OldNic = Get-TierString $nic 'name'
$OldAccess = Get-TierString $nat 'name'
$OldIp = Get-TierString $nat 'natIP'
$OldTier = Get-TierString $nat 'networkTier'
$inventory = @(Get-TierData @('addresses','list'))
$existing = @($inventory | Where-Object { Test-TierText (Get-TierString $_ 'address') $OldIp })
if ($existing.Count -ne 1 -or -not (Get-TierProperty $existing[0] 'region') -or
    -not (Test-TierText (Get-TierString $existing[0] 'region') $RegionLink) -or
    ($inventory | Where-Object { (Get-TierProperty $_ 'region') -and
        (Test-TierText (Get-TierString $_ 'region') $RegionLink) -and
        (Test-TierText (Get-TierString $_ 'name') $NewName) })) {
    throw 'Missing or ambiguous regional static IP, or new name already in use'
}
$OldName = Get-TierString $existing[0] 'name'
$OldId = Get-TierString $existing[0] 'id'
function Get-TierAddress($Name) {
    if ($Name -isnot [string] -or -not $Name) { throw 'Invalid address name' }
    return Get-TierData @('addresses','describe',$Name,"--region=$Region")
}
function Assert-TierAddress($Address, $Name, $Id, $Ip, $Tier, [bool]$Attached) {
    $users = @(Get-TierList (Get-TierProperty $Address 'users'))
    $resourceName = Get-TierProperty $Address 'name'
    if (-not (Test-TierDecimalId $Id) -or -not (Test-TierPublicIPv4 $Ip) -or
        ($null -ne $resourceName -and -not (Test-TierText $resourceName.Value $Name)) -or
        -not (Test-TierText (Get-TierString $Address 'id') $Id) -or
        -not (Test-TierText (Get-TierString $Address 'selfLink') "$RegionLink/addresses/$Name") -or
        -not (Test-TierText (Get-TierString $Address 'region') $RegionLink) -or
        -not (Test-TierText (Get-TierString $Address 'addressType') 'EXTERNAL') -or
        -not (Test-TierText (Get-TierString $Address 'address') $Ip) -or
        $Tier -isnot [string] -or $Tier -cnotmatch '\A(STANDARD|PREMIUM)\z' -or
        -not (Test-TierText (Get-TierString $Address 'networkTier') $Tier)) {
        throw 'Unexpected address identity, type, region, IP or tier'
    }
    $status = Get-TierString $Address 'status'
    if ($Attached) {
        if (-not (Test-TierText $status 'IN_USE') -or $users.Count -ne 1 -or
            -not (Test-TierText $users[0] $VmLink)) {
            throw 'Unexpected address user'
        }
    } elseif (-not (Test-TierText $status 'RESERVED') -or $users.Count) { throw 'Address is not free' }
}
function Assert-TierState($State) {
    $current = Get-TierNic (Get-TierData @('instances','describe',$Instance,"--zone=$Zone"))
    if (-not (Test-TierText (Get-TierString $current 'name') $OldNic) -or $State -isnot [string] -or
        $State -cnotmatch '\A[ODN]\z') { throw 'Check NIC and state' }
    $cfg = Get-TierNat $current
    if (Test-TierText $State 'D') {
        if ($cfg) { throw 'Still attached' }
    } else {
        $ip = $OldIp
        $tier = $OldTier
        if (Test-TierText $State 'N') { $ip = $NewIp; $tier = $TargetTier }
        if (-not $cfg -or -not (Test-TierText (Get-TierString $cfg 'name') $OldAccess) -or
            -not (Test-TierText (Get-TierString $cfg 'natIP') $ip) -or
            -not (Test-TierText (Get-TierString $cfg 'networkTier') $tier)) {
            throw 'Unexpected NAT binding'
        }
    }
    Assert-TierAddress (Get-TierAddress $OldName) $OldName $OldId $OldIp $OldTier (Test-TierText $State 'O')
    if ($null -ne $NewIp -or $null -ne $NewId) {
        Assert-TierAddress (Get-TierAddress $NewName) $NewName $NewId $NewIp $TargetTier (Test-TierText $State 'N')
    } elseif (-not (Test-TierText $State 'O')) { throw 'Target IP unknown' }
}
Assert-TierState O
ssh-keygen.exe -F $OldIp -f $Known
if ($LASTEXITCODE -ne 0) { throw 'Check existing trusted host' }
# 复用导出器的离线双检，不读取私钥。原公钥或指纹仍是占位符时会停止
$pinCheck = & $Export -Mode MihomoSsh -HostAddress $OldIp -NetworkTier $OldTier `
  -KnownHostsPath $Known -HostKey $OldPublic -ExpectedHostKeyFingerprint $OldFingerprint `
  -TunnelUser $TunnelUser -TunnelKeyPath $TunnelKey -DryRun -Json
if ($LASTEXITCODE -ne 0 -or -not $pinCheck) { throw 'Verify old host trust before making changes' }
```

核对 `$OldIp` 确为 S0 可信会话对应地址。确认 S0 的重启后 `VerifyStatus == PASS` 证据与 `$VmId`、优雅重启记录、当前配置版本及运行态一致，再在旧 IP 执行 S5 的原生验收段，确认 `VerifyStatus == PASS` 后才可进入 S2。当前在线验收不能替代重启证据。缺失或发生变更时回到 S0，另获用户授权并在旧 IP 完成优雅重启复验。任意查询失败、状态不符或控制面尚未收敛，按 F6 停写定性。以下每段仅在前一步已确认后单独执行。

导出器在 S1 双检或 S6 导出时，若输入密钥或 `known_hosts` 路径的任一祖先是重解析点（含 Junction、符号链接），会拒绝访问并返回 `5`。先核对本地可信路径，禁止绕过校验。

**S2　申请新地址，保留旧绑定。** 核对[区域地址创建参数](https://docs.cloud.google.com/sdk/gcloud/reference/compute/addresses/create)，让新对象在同一区域以目标层级进入 `RESERVED`，`users` 为空。记录两个对象的 ID。新 IP 先登记到必要的外部白名单。

```powershell
gcloud compute addresses create $NewName --region=$Region --network-tier=$TargetTier --project=$Project --quiet
if ($LASTEXITCODE -ne 0) { throw 'Inspect reservation before proceeding' }
$newAddress = Get-TierAddress $NewName
$NewIp = Get-TierString $newAddress 'address'
$NewId = Get-TierString $newAddress 'id'
if (-not (Test-TierPublicIPv4 $NewIp) -or -not (Test-TierDecimalId $NewId) -or
    (Test-TierText $NewIp $OldIp) -or (Test-TierText $NewId $OldId)) { throw 'Check new address' }
Assert-TierAddress $newAddress $NewName $NewId $NewIp $TargetTier $false
Assert-TierState O
```

**S3　解绑旧 IP，强制核实空态 D。** 再次确认维护窗口。按[解绑映射命令](https://docs.cloud.google.com/sdk/gcloud/reference/compute/instances/delete-access-config)传原 NIC 和原配置名。`instances describe` 必须显示零外网映射，两个 `addresses describe` 均须为 `RESERVED` 且无用户。

```powershell
if (-not (Test-TierPublicIPv4 $NewIp) -or -not (Test-TierDecimalId $NewId) -or
    (Test-TierText $NewIp $OldIp) -or (Test-TierText $NewId $OldId)) { throw 'Check new address' }
Assert-TierState O
gcloud compute instances delete-access-config $Instance --network-interface=$OldNic `
  --access-config-name="$OldAccess" --zone=$Zone --project=$Project --quiet
if ($LASTEXITCODE -ne 0) { throw 'Classify detach result before any write' }
Assert-TierState D
```

**S4　挂新 IP，强制核实新态 N。** [挂载映射](https://docs.cloud.google.com/sdk/gcloud/reference/compute/instances/add-access-config) 时显式指定目标层级。`describe` 复核唯一 NAT 的名称、`natIP`、层级及新地址唯一 `users[0] == VM.selfLink`，旧地址保持 `RESERVED`。

```powershell
Assert-TierState D
gcloud compute instances add-access-config $Instance --network-interface=$OldNic `
  --access-config-name="$OldAccess" --address=$NewIp --network-tier=$TargetTier `
  --zone=$Zone --project=$Project --quiet
if ($LASTEXITCODE -ne 0) { throw 'Classify attach result before any write' }
Assert-TierState N
```

**S5　重新建立新地址信任并实测。** `ssh-keyscan` 只提供候选。先比对公钥原文和原权威指纹，再追加新 IP 信任。保留旧 IP 记录。新 IP 已有任何条目时，先核实来源及冲突，拒绝自动覆盖。下例按基线 SSH 端口 22 执行。

```powershell
try {
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'  # PS 5.1 可把正常的 stderr 横幅包装成 NativeCommandError
    $scanLines = @(ssh-keyscan.exe -T 8 -t ed25519 $NewIp 2>$null)
    $scanRc = $LASTEXITCODE
} finally {
    $ErrorActionPreference = $prevEap
}
$scan = @($scanLines | Where-Object { $_ -is [string] -and $_ -cnotmatch '\A\s*(#|\z)' })
if ($scanRc -ne 0 -or $scan.Count -ne 1) { throw 'No unique candidate' }
$fields = $scan[0].Trim() -split '\s+'
if ($fields.Count -ne 3 -or -not (Test-TierText $fields[0] $NewIp) -or
    -not (Test-TierText $fields[1] 'ssh-ed25519') -or
    -not (Test-TierText ($fields[1] + ' ' + $fields[2]) $OldPublic)) { throw 'Host key mismatch' }
$summary = $scan[0] | ssh-keygen.exe -E sha256 -lf -
if ($LASTEXITCODE -ne 0 -or $summary -isnot [string] -or -not $OldFingerprint -or
    -not (Test-TierText ($summary -split '\s+')[1] $OldFingerprint)) {
    throw 'Host fingerprint mismatch'
}
ssh-keygen.exe -F $NewIp -f $Known
if ($LASTEXITCODE -ne 1) { throw 'Inspect existing entries or lookup error before merging' }
Assert-TierState N
[IO.File]::AppendAllText($Known, ("`n" + $scan[0].Trim() + "`n"), [Text.UTF8Encoding]::new($false))
ssh-keygen.exe -F $NewIp -f $Known
if ($LASTEXITCODE -ne 0) { throw 'New entry missing' }

# S0/S1 做切前基线、回滚后复验时，将下一行改为 $CheckIp = $OldIp
$CheckIp = $NewIp
$report = $null; $check = $null; $verifyRc = $null
$global:LASTEXITCODE = -1   # 脚本未执行 exit 时按失败处理
try {
    $report = & $Verify -Mode Verify -HostAddress $CheckIp -AdminUser $AdminUser -AdminKeyPath $AdminKey `
      -TunnelUser $TunnelUser -TunnelKeyPath $TunnelKey -SkipGcpChecks -Json
    $verifyRc = $LASTEXITCODE
} catch { throw 'Verification did not start or aborted' }
if ($verifyRc -ne 0 -or -not $report) { throw 'Verification failed' }
$check = ConvertFrom-Json -InputObject ($report -join "`n") -ErrorAction Stop
if (-not (Test-TierText (Get-TierString $check 'Mode') 'Verify') -or
    -not (Test-TierText (Get-TierString $check 'VerifyStatus') 'PASS')) { throw 'Host and Tunnel must both pass' }
```

也可按 SOP 3 使用 `-Mode All`，同时提供三元组、`-HostAddress $NewIp`、管理员与隧道密钥，核对费用巡检与 **`VerifyStatus == PASS`**。`WARN` 也可能返回 `0`，仅凭退出码绝不放行。旧 IP 此时空闲收费，须持续跟踪。

**S6　重导出、人工放行与收尾。** 放行前复核 S0 的 `VerifyStatus == PASS` 报告仍对应本台 VM 的优雅重启记录与当前生效配置版本，运行态一致，且 S1 旧 IP 与 S5 新 IP 验收均已通过。证据缺失或配置已变，立即停止放行和释放旧地址，按下方矩阵处理。严禁自主重启，重新切换前须回到 S0，另获授权后在旧 IP 做优雅重启并补验 `PASS`。

保持旧客户端配置可回切。按 SOP 5 在新的独立目录整体重导出，显式传 `-HostAddress $NewIp -NetworkTier $TargetTier`，第一条防回环规则、实际域名与 SSH 指向随之更新。随后在 Clash Verge Rev「订阅」页**替换或重新导入本地订阅卡片并重新激活**，逐个更新全部客户端。旧 YAML 保留到放行，便于回切。Mode B 另传 `-HostKey $OldPublic -ExpectedHostKeyFingerprint $OldFingerprint`，并继续核对新 IP 的 `known_hosts` 记录。用户亲测业务、隧道和分流并明确放行后，再 `Assert-TierState N`。按 **SOP 4.1 完整未截断库存、出示保留与拟释放表、另获用户二次确认**，立即复查新态 N 和旧对象 ID，只执行 4.2 第 6 项释放旧 `RESERVED` 地址，跳过删机、删盘等步骤。重新列完整库存证实旧地址已释放且新绑定正常后，逐客户端执行 `ssh-keygen.exe -R $OldIp -f $Known`，检查退出码，核对新信任仍在，清理旧白名单并做 4.3 复查。若暂缓释放，标红 **旧 IP 每月约 $7.30** 并记录责任人与复查时间。

例如，沿用 Mode A 时按原客户端的域名、别名、端口和节点名调整下例。先交付试用，再按上段闸门收尾。

```powershell
Assert-TierState N
$Next = @{
    Mode = 'Socks5'; HostAddress = $NewIp; NetworkTier = $TargetTier
    TunnelUser = $TunnelUser; TunnelKeyPath = $TunnelKey; OutputDirectory = '<NEW_LOCAL_PRIVATE_OUTPUT>'
    Domains = @('app.example.org'); DomainRuleType = 'DOMAIN'
}
& $Export @Next -DryRun -Json
if ($LASTEXITCODE -ne 0) { throw 'Check preview before handoff' }
& $Export @Next -Json
if ($LASTEXITCODE -ne 0) { throw 'Keep old configuration for rollback' }
```

#### 六态回滚矩阵（优先按实测状态归类）

| 失败状态 | 处理与放行条件 |
|---|---|
| **F1　预检或申请失败** | 未变更绑定。保持 O，检查预约是否实际创建。若已创建，标记新闲置 IP，按 SOP 4 处理 |
| **F2　解绑失败，确认仍为 O** | 保持旧绑定和客户端，复核 `IN_USE` 唯一用户及旧机连通。新地址仍 `RESERVED` 时进入下方费用闭环 |
| **F3　已到 D，新地址挂载失败** | 确认操作已终结、无映射且两地址均空闲，直接执行下方 D → O，显式 `--network-tier=$OldTier` |
| **F4　已到 N，主机信任、SSH 或验收失败** | 停止信任写入与切流，指纹异常先调查。确认控制面仍是目标 VM 后按 N → D → O，恢复旧信任与旧配置，复验 `VerifyStatus == PASS` |
| **F5　已到 N，导出失败、业务不通或用户否决** | 旧 IP 尚未释放时按 N → D → O 回挂，恢复所有客户端和第一条防回环规则，再做真实业务验证。已释放则旧 IP 退路失效，停止并另行规划 |
| **F6　超时、操作仍进行、描述不一致或回挂失败** | **停写**。轮询操作终态、`instances describe` 和两个 `addresses describe`，按完整 ID、URL、层级和绑定定性。仅在操作已终结且状态稳定后转入对应行。无法定性时保留两地址，从控制面人工恢复，禁止盲重试或释放 |

仅在回滚已获授权且实际状态匹配时逐段执行。**F4/F5 的 N → D** 使用原映射名，D 已确认时跳过本段。

```powershell
Assert-TierState N
gcloud compute instances delete-access-config $Instance --network-interface=$OldNic `
  --access-config-name="$OldAccess" --zone=$Zone --project=$Project --quiet
if ($LASTEXITCODE -ne 0) { throw 'F6. Stop writes.' }
Assert-TierState D
```

**F3/F4/F5 的 D → O** 必须显式恢复原层级，尤其是旧地址为 `STANDARD` 时。

```powershell
Assert-TierState D
gcloud compute instances add-access-config $Instance --network-interface=$OldNic `
  --access-config-name="$OldAccess" --address=$OldIp --network-tier=$OldTier `
  --zone=$Zone --project=$Project --quiet
if ($LASTEXITCODE -ne 0) { throw 'F6. Stop writes.' }
Assert-TierState O
```

回滚后用 `$OldIp` 重做 S5 原生验收及客户端测试，检查旧信任未变，必要时按 SOP 5 重导出旧地址和旧层级。**标红新 `RESERVED` IP 的 `$7.30/mo` 闲置费**，按 SOP 4 完整盘点、二次确认、仅释放新地址，证实已释放后移除本次新增的新 IP 信任。所有分支均保留唯一 VM、磁盘及在用地址。

### 2.6 切后验收、临时记录清理与人工放行闸门（仅 2.5A / 2.5B）
1. 在最终生效 IP（同区 `$FinalStaticIp = $StaticIp` 或跨区 `$FinalStaticIp = <NEW_STATIC_IP>`）上重跑 **SOP 3 (`-Mode All -TunnelKeyPath "<LOCAL_TUNNEL_PRIVKEY>"`)**，确认 `VerifyStatus == PASS`；方案 B 时先按 2.3 刷新客户端 `known_hosts`。
2. 清理本机临时文件与临时信任记录：删除 `$env:TEMP\iso-tunnel-*.pub`，执行独立残留自查确认无任何 `iso-hostkey-*` 残留；**仅当 `$TempIp -and ($TempIp -ne $FinalStaticIp)` 时**才执行 `ssh-keygen -R $TempIp`（避免跨区原地将临时 IP 提升为静态 IP 时误删正在使用的信任记录）。
3. **人工放行闸门**：将验收报告呈报用户，请用户使用实际客户端测试隧道连通与业务正常。**仅在用户明确确认放行后**，才进入 **SOP 4** 清理旧机及其关联资源。

---

## SOP 3: Verify & Cost Audit（安全红线验收 + 闲置资源与月费巡检）

### 常用执行命令（PowerShell 5.1）
```powershell
$VERIFY = "<SKILL_DIR>\scripts\verify-iso-tunnel.ps1"

# 1) 完整验收 + 闲置资源与月费巡检（默认 -Mode All；未提供原生管理员密钥时回退 gcloud compute ssh）
powershell -ExecutionPolicy Bypass -File $VERIFY `
  -Mode All `
  -Project <PROJECT_ID> `
  -Zone <ZONE> `
  -Instance <INSTANCE> `
  -TunnelUser iso-tunnel `
  -TunnelKeyPath "<LOCAL_TUNNEL_PRIVKEY>"

# 2) 零元数据写入的严格只读安全验收（需已登记 known_hosts 且该 AdminUser 具备非交互 sudo -n）
powershell -ExecutionPolicy Bypass -File $VERIFY `
  -Mode Verify `
  -HostAddress <STATIC_IP> `
  -AdminUser <ADMIN_USER> `
  -AdminKeyPath "<LOCAL_ADMIN_PRIVKEY>" `
  -TunnelUser iso-tunnel `
  -TunnelKeyPath "<LOCAL_TUNNEL_PRIVKEY>" `
  -SkipGcpChecks

# 3) 仅做全项目闲置资源与月费估算（严格只读 gcloud，零 billing CLI）
powershell -ExecutionPolicy Bypass -File $VERIFY `
  -Mode CostAudit `
  -Project <PROJECT_ID>

# 4) 输出结构化 JSON（含 VerifyStatus / CostAuditStatus / PricingComplete / Inventory）
powershell -ExecutionPolicy Bypass -File $VERIFY `
  -Mode All `
  -Project <PROJECT_ID> `
  -Zone <ZONE> `
  -Instance <INSTANCE> `
  -TunnelKeyPath "<LOCAL_TUNNEL_PRIVKEY>" `
  -Json
```

### `Verify` 模式验收项与 5 项安全红线
1. **红线 1 — 隧道账号零 Shell & OpenSSH 最小权限**：
   - `<TUNNEL_USER>` 登录 shell 必须为 `/usr/sbin/nologin`；
   - `/etc/ssh/sshd_config.d/05-iso-tunnel.conf` 存在且 `sshd -t` 及 `sshd -T` 生效配置校验通过（强制 `AuthenticationMethods publickey`、`PasswordAuthentication no`、`AllowTcpForwarding local`、`PermitTTY no`、`MaxSessions 0`、`GatewayPorts no`、禁用 Agent/StreamLocal/X11/Tunnel/UserRC）；
   - 端到端实测（传 `-TunnelKeyPath` 时）：认证通过后的直接命令（`true`）与交互 Shell 均必须**被拒绝**（非零退出、无 shell）。
2. **红线 2 — 动态 UID `nftables` 出站隔离完整生效**：
   - `nft -n list table inet iso_tunnel_guard` 存在，实时 `skuid <UID>` **精确匹配** `id -u <TUNNEL_USER>`，且核验关键 IPv4/IPv6 非公网与 Metadata 阻断网段集合完整在线；
   - 仅放行本机 DNS stub（`127.0.0.53` UDP/TCP 53）与公网地址，拦截本机路由与全部私网/保留/Metadata/IPv4-mapped IPv6 段。
3. **红线 3 — 守卫开机自启与启动顺序**：
   - `Verify` 同时核验 `systemctl is-active iso-tunnel-guard.service`、`systemctl is-enabled iso-tunnel-guard.service` 以及单元启动依赖（`systemctl show` 核实 `After` 含 `nftables.service` 与 `network-pre.target`、`Before` 含 `ssh.socket` 及 `ssh.service`/`sshd.service`）；
   - **切流与交付前必须执行一次重启后复验**，证明重启后规则、Swap 与 BBR 持续生效。
4. **红线 4 — 极简攻击面与默认运行基线**：
   - 核验 BBR（`bbr` + `fq`）与 Swap 激活（注：若建机时传入 `--no-bbr` 或 `--swap-size-gb 0`，将有意偏离默认基线并导致对应项不通过）；
   - 内存占用 `MemUsed > 450 MiB` 触发 **WARN**；
   - 发现非预期公网监听端口（如 80/443）、Docker 或 `google-cloud-ops-agent` 触发 **WARN**。
5. **红线 5 — 端到端三路转发隔离实测**（传入 `-TunnelKeyPath` 时启用，临时 `ssh` 进程在 `finally` 中必然清理）：
   - 开启临时本地转发 `ssh -N -L 127.0.0.1:<p1>:1.1.1.1:443 -L 127.0.0.1:<p2>:169.254.169.254:80 -L 127.0.0.1:<p3>:127.0.0.1:22 ...`（公网连通探测统一使用公共测试地址 `1.1.1.1:443`——明确区别于用户固定公网 IP 占位符 `<STATIC_IP>`，避免引入额外 DNS/地址族变量且与 `verify-iso-tunnel.ps1` 保持 100% 一致）：
     - `<p1>`（`1.1.1.1:443` 公网 TCP）必须 **OPEN / PASS**；
     - `<p2>`（`169.254.169.254:80` GCP Metadata）必须 **REJECTED / PASS**；
     - `<p3>`（`127.0.0.1:22` 回环 SSH）必须 **REJECTED / PASS**。

### `CostAudit` 模式巡检范围、定价覆盖与告警判据
严格只读盘点全项目 6 类资源：**Instances、Disks、Addresses、Snapshots、Resource Policies、Artifact Registry Repositories**（显式携带 `CLOUDSDK_METRICS_REQUEST_ATTRIBUTION`、`--project`、`--quiet`、`--limit=1000`、`--format=json`；若全新纯净项目未启用 Artifact Registry API，视为 `SKIP ($0)` 而非失败）。

- **定价覆盖、双口径小计与 `PricingComplete` 约束**：内置覆盖 `e2-micro` / `e2-small` / `e2-medium` 等常见 E2 共享核心机型（Always Free 仅限 1 台美区非抢占式 `e2-micro`），同时提供**免费额度可用**与**免费额度耗尽**两档参考小计，并输出 `PricingComplete` 与未定价项清单。**当 `PricingComplete` 为 `false`（存在 `unknown` 未定价资源）时，严禁得出“净节省金额”结论**，必须向用户显式说明基线不完整。

| 巡检发现 | 级别 | 原因与处理建议 |
|---|---|---|
| `RESERVED`（未绑定）静态 IPv4 | **WARN（高优漏费）** | 闲置费 `$0.01/hr`（`$7.30/mo`），是在用 IPv4 的两倍 → 核对后按 SOP 4 释放 |
| 未挂载磁盘（Orphan Disk） | **WARN** | 持续按容量与盘型扣费 → 核对备份需求后按 SOP 4 删除 |
| 长期关机 VM（`TERMINATED`） | **WARN** | 挂载磁盘与已绑定的在用静态 IPv4（`$0.005/hr`）仍在扣费 → 确认不再需要后按 SOP 4 清理 |
| 纯隧道机上的快照策略 / 历史快照 | **WARN** | `KEEP_AUTO_SNAPSHOTS` 易造成删机后持续计费 → 按 SOP 4 解绑并清理 |
| `http-server` / `https-server` 网络标签 | **WARN** | 扩大公网暴露面与异常扫描出网风险 → 移除多余标签 |
| 任一列表触达 `--limit=1000` 截断上限 | **WARN（阻断删除）** | 库存不完整，禁止直接用于 SOP 4 清理决策 |

---

## SOP 4: Safe Teardown（防漏费下线清理）

> **强制铁律**：严禁自主执行任何 `gcloud * delete`。必须先取得**完整且未截断**的对象库存，向用户输出清晰确认表并获**明确二次确认**，才可逐项执行删除。

### 4.1 完整库存盘点与截断阻断（实例 + 磁盘 + 快照策略 + 历史快照 + 静态 IP）
运行 `verify-iso-tunnel.ps1 -Mode CostAudit -Project <PROJECT_ID> -Json` 获取包含完整 **`Inventory`** 对象（实例挂载盘与 `autoDelete`、磁盘 `users` 与 `resourcePolicies`、快照 `sourceDisk`、策略 `onSourceDiskDelete`、静态地址绑定对象与状态）的快照，必要时亦可用原始只读 `gcloud` 交叉核对：

```powershell
$env:CLOUDSDK_METRICS_REQUEST_ATTRIBUTION = "gcp-iso-tunnel"

# 1) 推荐：直接导出含完整 Inventory 的 CostAudit JSON
powershell -ExecutionPolicy Bypass -File "<SKILL_DIR>\scripts\verify-iso-tunnel.ps1" `
  -Mode CostAudit -Project <PROJECT_ID> -Json

# 2) 或运行叶子级 help 校验后执行原始只读列表交叉核对
gcloud help compute instances list
gcloud help compute disks list
gcloud help compute resource-policies list
gcloud help compute snapshots list
gcloud help compute addresses list

gcloud compute instances list --project=<PROJECT_ID> --quiet --format=json
gcloud compute disks list --project=<PROJECT_ID> --quiet --format=json
gcloud compute resource-policies list --project=<PROJECT_ID> --quiet --format=json
gcloud compute snapshots list --project=<PROJECT_ID> --quiet --format=json
gcloud compute addresses list --project=<PROJECT_ID> --quiet --format=json
```

- **硬阻断条件**：若任一盘点查询报错（`FAIL`）、触达 `--limit=1000` 截断上限、或对象挂载/绑定关系不明确，**立即禁止进入删除阶段**，必须先排障或缩小过滤范围获取完整库存！
- **向用户输出显式确认表**（明确区分 **【拟删除】** 与 **【保留】** 对象，多业务项目下须单独列出非本次隧道相关的其他保留资源；并配合下方 `instances describe --format="json(disks)"` 补齐每块盘的 `deviceName` 与 `boot` 属性）：
  - **实例**：`<OLD_INSTANCE>`（Zone、状态、逐块挂载磁盘的 `deviceName`/`boot`/`source`/`autoDelete`）
  - **磁盘**：旧机关联盘与未挂载孤儿盘（名称、Zone、类型、GiB、挂载对象 `users`、绑定 `resourcePolicies`）
  - **快照策略**：`<POLICY_NAME>`（Region、`onSourceDiskDelete` 是否为 `KEEP_AUTO_SNAPSHOTS`）
  - **历史快照**：关联 `sourceDisk` 的全部历史快照（名称、总 GiB、估算月费）
  - **静态 IP 状态**：逐条核对 `status`（`IN_USE` vs `RESERVED`）与 `users` 绑定对象，明确标出**保留**的绿机 `<STATIC_IP>` 与**拟释放**的闲置 `<UNUSED_STATIC_IP_NAME>`

**在此暂停，等待用户明确回复确认删除上述清单。**

### 4.2 获确认后的按序安全删除流程（防依赖冲突与防误删保留盘）
> **2.5C 专用范围**：完整库存与二次确认照常执行。保留唯一 VM、所有盘、策略、快照及在用 IP，复查 O 或 N 后仅执行第 6 项，`<OLD_REGION>` 取同一区域，`<UNUSED_STATIC_IP_NAME>` 取已核实闲置的旧地址名（回滚时取新地址名）。

执行前对每条删除/解绑叶子命令先跑 `gcloud help`，并**在删除实例前再次 `describe` 核实挂载磁盘（`deviceName`/`boot`/`autoDelete`）未发生变化**；默认使用显式 **`--keep-disks=data`** 保护所有非启动数据盘（防止已有 `autoDelete=true` 的数据盘被连带误删！），严禁未经逐盘核对就盲目使用 `--delete-disks=all`（该参数会覆盖 `autoDelete=false` 保护设置）：

```powershell
$env:CLOUDSDK_METRICS_REQUEST_ATTRIBUTION = "gcp-iso-tunnel"

gcloud help compute instances describe
gcloud help compute disks remove-resource-policies
gcloud help compute instances delete
gcloud help compute disks delete
gcloud help compute resource-policies delete
gcloud help compute snapshots delete
gcloud help compute addresses delete

# 0) 删实例前二次复核旧机挂载盘（deviceName / boot / source / autoDelete），确认无未批准的数据盘变更
gcloud compute instances describe <OLD_INSTANCE> `
  --project=<PROJECT_ID> --zone=<OLD_ZONE> --quiet --format="json(disks)"
if ($LASTEXITCODE -ne 0) { throw "Failed to re-verify old VM attached disks." }

# 1) 若旧盘挂了快照策略，先解绑（否则后续删除策略会报 resourceInUse）
gcloud compute disks remove-resource-policies <OLD_DISK> `
  --resource-policies=<POLICY_NAME> `
  --zone=<OLD_ZONE> `
  --project=<PROJECT_ID> --quiet
if ($LASTEXITCODE -ne 0) { throw "Failed to detach snapshot policy." }

# 2) 安全删除旧实例：
#    - 默认显式传 --keep-disks=data，确保即使已有 autoDelete=true 的非启动数据盘也不会被连带误删；
#      若启动盘本身 autoDelete=false 且在确认删除清单内，随后在第 3 步显式逐盘删除。
#    - 仅当经第 0 步核实旧机 100% 挂载盘（含所有数据盘）均在用户确认删除清单内时，方可按需放宽。
gcloud compute instances delete <OLD_INSTANCE> `
  --zone=<OLD_ZONE> `
  --keep-disks=data `
  --project=<PROJECT_ID> --quiet
if ($LASTEXITCODE -ne 0) { throw "Failed to delete old instance." }

# 3) 显式逐一删除用户确认清单中残留的未挂载孤儿盘（如有）
gcloud compute disks delete <ORPHAN_DISK> `
  --zone=<OLD_ZONE> `
  --project=<PROJECT_ID> --quiet
if ($LASTEXITCODE -ne 0) { throw "Failed to delete orphan disk." }

# 4) 删除不再使用的快照策略（如有）
gcloud compute resource-policies delete <POLICY_NAME> `
  --region=<OLD_REGION> `
  --project=<PROJECT_ID> --quiet
if ($LASTEXITCODE -ne 0) { throw "Failed to delete snapshot policy." }

# 5) 删除历史快照（应对 onSourceDiskDelete: KEEP_AUTO_SNAPSHOTS 遗留）
gcloud compute snapshots delete <SNAPSHOT_1> <SNAPSHOT_2> `
  --project=<PROJECT_ID> --quiet
if ($LASTEXITCODE -ne 0) { throw "Failed to delete snapshots." }

# 6) 释放确认处于 RESERVED 状态的闲置静态 IPv4（切勿误删绿机正在 IN_USE 的 <STATIC_IP>！）
gcloud compute addresses delete <UNUSED_STATIC_IP_NAME> `
  --region=<OLD_REGION> `
  --project=<PROJECT_ID> --quiet
if ($LASTEXITCODE -ne 0) { throw "Failed to release unused static IP." }
```

### 4.3 下线后闭环复查（兼容多业务共存项目）
重跑 `verify-iso-tunnel.ps1 -Mode CostAudit -Project <PROJECT_ID>`，核实以下两层结果：
1. **本次清理目标与隧道节点核验**：
   - 用户确认删除清单中的全部对象（旧机、旧盘、快照策略、历史快照、闲置静态 IP）已全部清除；
   - 本次目标隧道节点关联的 `RESERVED` 闲置 IP、孤儿盘、多余快照与策略均为 `0`；
   - 目标隧道节点的分项月费估算与所选套餐一致（套餐 1 `$13.73` / 套餐 2 `$11.33` / 套餐 3 免费额度可用 `$3.65` 或耗尽约 `$10.96`），且 `PricingComplete == true` 才汇报净节省估算。
2. **多业务共存项目隔离汇报**：若同一 `<PROJECT_ID>` 下存在其他合法保留业务（其他 VM、数据盘、Artifact Registry 镜像仓等），将其**独立列示汇报**，不把其他保留资源误判为本次隧道下线失败。

---

## SOP 5：导出代理软件配置（Clash Verge Rev / Mihomo）

### 5.1 核验目标并选择模式

先按 SOP 1.5 建立可信主机记录，按 SOP 3 验收隧道。**推荐 Mode A**，私钥留在本机 OpenSSH，客户端只连接回环 SOCKS5。确需由 Mihomo 建立 SSH 连接且能保护客户端所有副本时再选 Mode B。两种模式均只转发 TCP，`udp: false`。以下示例在 Windows PowerShell 5.1 中运行，替换占位符，使用不同的本地非同步目录。

```powershell
$Export = '<SKILL_DIR>\scripts\export-proxy-config.ps1'
$TunnelKey = '<LOCAL_TUNNEL_PRIVKEY>'
$Known = "$env:USERPROFILE\.ssh\known_hosts"
$OutA = '<LOCAL_PRIVATE_OUTPUT_A>'
$OutB = '<LOCAL_PRIVATE_OUTPUT_B>'
$Endpoint = @{ HostAddress = '<STATIC_IP>'; NetworkTier = '<PREMIUM_OR_STANDARD>' }
$Selection = @{ Domains = @('app.example.org','updates.example.org'); DomainRuleType = 'DOMAIN' }

# 直输 IP 的最小预览。无域名时走 GEOIP,CN,DIRECT + MATCH,GCP-Tunnel，省略密钥时生成占位符
& $Export -HostAddress '<STATIC_IP>' -Json
if ($LASTEXITCODE -ne 0) { throw 'Check endpoint' }

# 可选的云端只读解析。使用 $Cloud 替换整组 $Endpoint，禁止混用
$env:CLOUDSDK_METRICS_REQUEST_ATTRIBUTION = 'gcp-iso-tunnel'
gcloud help compute instances describe
if ($LASTEXITCODE -ne 0) { throw 'Check describe help' }
$Cloud = @{ Project = '<PROJECT_ID>'; Zone = '<ZONE>'; Instance = '<INSTANCE>' }
& $Export @Cloud -DryRun -Json
if ($LASTEXITCODE -ne 0) { throw 'Check NAT and network tier' }
```

多域名按上例传 PowerShell 字符串数组。同一会话使用 `& $Export` 调用，避免将多个域名拼成含逗号的单个字符串。只做离线直输时跳过可选的云端段落。使用前核实用户期望的 IP、层级与节点名。

### 5.2 Mode A（`Socks5`，推荐）

即使只生成 SSH 片段，`-TunnelKeyPath` 的任一祖先含重解析点时，导出器也会按安全策略拒绝访问并返回 `5`，请使用经过核实的本地路径。两种模式都禁止把密钥或信任文件当作输出目录或其祖先，也禁止让输入文件和输出文件同名或互为祖先。预留的未来密钥路径同样受检。

```powershell
$A = @{ Mode = 'Socks5'; TunnelKeyPath = $TunnelKey; OutputDirectory = $OutA }
& $Export @Endpoint @Selection @A -DryRun -Json
if ($LASTEXITCODE -ne 0) { throw 'Review the SOCKS preview' }
# 核对预览后执行
& $Export @Endpoint @Selection @A
if ($LASTEXITCODE -ne 0) { throw 'Check SOCKS export' }
$Fragment = Join-Path $OutA 'iso-tunnel.conf'
ssh.exe -G -F $Fragment gcp-iso-tunnel
if ($LASTEXITCODE -ne 0) { throw 'Check the SSH fragment' }
ssh.exe -N -T -F $Fragment gcp-iso-tunnel
```

1. 核对 `ssh -G` 的目标 IP、端口、用户名、身份文件、严格主机检查与 `DynamicForward 127.0.0.1:10808`。`-G` 仅检查配置。含 `<LOCAL_TUNNEL_PRIVKEY>` 占位符的预览不能直接使用，应指定实际密钥路径重新导出。
2. 保持 `ssh -N -T -F <片段> <alias>` 在独立终端运行。若修改 `-SshHostAlias`，两条命令同步改别名。修改 `-SocksPort` 时核对客户端端口一致，避免与本地代理监听冲突。停止时在此终端按 Ctrl+C。
3. 在 Clash Verge Rev 的「订阅」页点「新建」，类型选 `Local`，选择 `gcp-iso-tunnel.yaml`（也可直接拖入订阅页），保存后激活该卡片；再到「代理」页的 `GCP-Tunnel` 组选中本节点，最后核对连接日志，确认分流符合 5.4。**激活这张卡会替换当前机场订阅**，机场节点与规则在此期间全部不生效，切回机场时重新激活原卡。全局 Merge/Script 增强仍作用于激活的订阅，不得改写这里的 `rules`，启用前先在最终配置中核对规则顺序与唯一末尾 `MATCH`。导入的副本会落到 Verge 的 `profiles` 目录，重导后须替换或重新导入卡片才会生效。无需合并到 `~/.ssh/config`。

### 5.3 Mode B（`MihomoSsh`，内嵌私钥）

使用单独的低权隧道私钥，禁止使用管理员私钥。**Mode B 的 `gcp-iso-tunnel.yaml` 含完整明文私钥**（`private-key` 为单行双引号标量，PEM 行以 `\n` 转义连接）。导入前先核对当前内核支持 [Mihomo SSH 的私钥与主机密钥字段](https://wiki.metacubex.one/en/config/proxies/ssh/)，并确认 Verge `profiles` 目录中的导入副本、生成的运行配置、缓存、备份、日志及剪贴板历史均不会扩大访问权限或进入云同步。任何一项无法保证时选 Mode A。

- 必须已有可信 `known_hosts`。默认端口查 `<ip>`，非默认查 `[<ip>]:<port>`。`ssh-keygen.exe -F` 可精确定位哈希记录。拒绝 `@revoked`、`@cert-authority`、通配、冲突公钥、错误线格式。`-HostKey` 和 `-ExpectedHostKeyFingerprint` 是附加约束，均不能替代信任库。下例两项从独立可信来源取得。
- 先用 `-DryRun` 检查路径、主机指纹和脱敏 YAML（`private-key` 字段显示为 `[REDACTED_PRIVATE_KEY]`）。此时未读私钥内容，正式写入还会验证单把完整、未加密的 PEM，含 OpenSSH 二进制头和非交互的 `ssh-keygen.exe -y` 解析。需要口令时保留加密保护，选 Mode A。
- 选择不存在的新目录最简单。既有目录及目标文件必须归当前用户所有、禁用继承且仅有当前用户 SID 一条完全控制 Allow ACE，目录还需对子目录和文件继承。`-Force` 不会修改宽 ACL。导出器受限创建同目录暂存文件，写前、写后、原子发布后均核验权限。输出为 UTF-8 无 BOM、LF 换行。
- 读钥前和发布前，导出器都会从原始路径重新检查保护范围、仓库标记、物理目录和目标文件身份。受保护目录尚不存在时，按最近已有祖先的物理路径推算边界。权限拒绝或未知错误导致无法核实时返回 `5`。
- 发布未成功时，仅清理 `CreateDirectoryW` 确认本次新建的空目录，逐层核对路径、身份和 ACL。若创建后首次固定目录失败，仅针对瞬态 I/O 或锁错误有限重试。无法安全清理时保留现场并返回 `7`，立即检查 `ErrorMessage` 列出的路径。

```powershell
$B = @{
    Mode = 'MihomoSsh'
    TunnelKeyPath = $TunnelKey
    KnownHostsPath = $Known
    HostKey = 'ssh-ed25519 <TRUSTED_BASE64>'
    ExpectedHostKeyFingerprint = 'SHA256:<TRUSTED_FINGERPRINT>'
    OutputDirectory = $OutB
}
& $Export @Endpoint @Selection @B -DryRun -Json
if ($LASTEXITCODE -ne 0) { throw 'Check identity path, known_hosts, pin and destination' }
# 人工检查指纹和客户端副本保护后执行
& $Export @Endpoint @Selection @B -Json
if ($LASTEXITCODE -ne 0) { throw 'Check SSH export status and temporary files' }
```

在受保护的本地环境中按 5.2 第 3 步新建 `Local` 订阅并导入 `gcp-iso-tunnel.yaml`，由 `type: ssh` 节点直接连接，无需再开 `ssh -N`。只核对目标、用户名、`host-key` 与 `host-key-algorithms` 两个单元素序列及 `udp: false`。**严禁打印、上传、提交、同步或在聊天中粘贴整个 YAML、客户端配置或日志**。客户端副本（Verge `profiles` 目录中的导入副本及运行配置）不继承导出目录的 ACL，须单独核对权限。停用后清点并清除所有副本，若怀疑泄露立即轮换隧道密钥并复验。

### 5.4 分流、费用与换层联动

- 使用规则模式。独立 YAML 的规则顺序固定：**防回环** 首条 `IP-CIDR,<ip>/32,DIRECT,no-resolve`，确保 TUN 下 SSH 目标不被自身代理捕获 → **局域网直连** `127.0.0.0/8`、`10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16`、`::1/128`、`fc00::/7`、`fe80::/10`（均 `DIRECT,no-resolve`）→ **域名或 GEOIP**：传了 `-Domains` 时每个域名一条 `DOMAIN-SUFFIX` 或 `DOMAIN` 指向 `GCP-Tunnel`；未传时为 `GEOIP,CN,DIRECT` → **全文唯一的 `MATCH` 放在最后**：有域名为 `MATCH,DIRECT`（仅指定域名走 VPS），无域名为 `MATCH,GCP-Tunnel`（全部非中国大陆、非局域网流量走 VPS）。`GEOIP` 依赖客户端 MMDB，缺失或过期时先更新再启用。
- `GCP-Tunnel` 是 `select` 组，成员仅 `[<ProxyName>, DIRECT]`，异常时可在代理页一键切到 `DIRECT` 止损。`-ProxyName` 与组同名（不区分大小写）固定报 `NameConflict`。这张卡自成一份完整配置，不合并机场节点和规则，激活后经代理页与连接日志核对最终规则。**`PREMIUM` 回传中国大陆首档 [`$0.23/GiB`](https://cloud.google.com/vpc/network-pricing)**，`UNKNOWN` 同样警示。无域名分支下所有海外流量都经 VPS 出网，费用风险最高。`STANDARD` 仍需关注共享额度与超额费用。
- 2.5A 换了主机密钥时先重建信任并更新 B 的固定公钥。2.5B 或 2.5C 换 IP 后，用实际新 IP 和层级整体重导，在订阅页替换或重新导入本地订阅卡片并重新激活，避免旧规则残留。A 先停旧进程再用新片段启动，B 核对新 IP 的信任记录和所有私钥副本。回滚时对旧 IP、旧层级重复此流程，保留两套配置直到业务验收。更新现有目录前先核对路径和 `Files`，确认覆盖意图后在预检与写入命令中均加 `-Force`。

---

## 安全红线与防踩坑速查

| 类别 | 强制红线 / 防踩坑要点 |
|---|---|
| **2.5C 唯一 VM 与费用闭环** | 只接受可回挂的区域静态 IPv4。按 O → D → N 核对完整 `selfLink`，回挂显式传 `--network-tier=$OldTier`。超时停写，旧 IP 信任留到放行。成功后查旧 IP，回滚后查新 IP，`RESERVED` 按 [`$7.30/mo`](https://cloud.google.com/vpc/network-pricing) 标红，走 SOP 4 完整盘点与二次确认，只释放闲置地址 |
| **TUN 防回环与独立订阅** | 首条必须是目标 `/32,DIRECT,no-resolve`，紧接 IPv4/IPv6 回环与局域网直连，全文仅一条 `MATCH` 且在末尾。未传 `-Domains` 时为 `MATCH,GCP-Tunnel`，全部非中国大陆、非局域网流量经 VPS 出网，`PREMIUM` 或 `UNKNOWN` 层级须先确认费用。激活独立订阅会替换当前机场订阅，全局 Merge/Script 增强不得改写其 `rules` |
| **Canonical 禁写与零私钥入库** | 逻辑路径与 `GetFinalPathNameByHandleW` 物理路径逐级拒绝 `.git` 目录/文件、裸仓、`<SKILL_DIR>`、`~/.ssh` 及主配置。拒绝 UNC、设备名、ADS、尾点/空格、重解析点、硬链接及输入输出同文件。B 还拒绝公共、系统目录及宽 ACL。导出目录与客户端副本都不得同步或入库 |
| **Mode B 双检与 ACL** | 必须以 `known_hosts` 锁定唯一合法 ED25519 公钥，再核用户提供的公钥与指纹。绝不自动 `ssh-keyscan`。用 .NET 安全描述符在创建时即限制当前 SID，等价于 `icacls` 数字 SID 形式 `"*${sid}:(OI)(CI)F"` / `"*${sid}:F"`，PowerShell 5.1 的冒号前保留 `${sid}` 花括号。写后复核 Owner、保护位和唯一 ACE，失败检查暂存残留，预览及所有输出流严禁回显私钥。发布的 YAML 配置文件内嵌明文私钥，其 Verge `profiles` 副本须同等保密 |
| **动态 UID `nftables`** | `/etc/nftables-iso-tunnel-guard.nft`（权限 `0600 root:root`）必须在引导时通过 `ISO_UID="$(id -u "$TUNNEL_USER")"` 动态渲染，**严禁硬编码 UID**（如 `1003`）。策略表 `inet iso_tunnel_guard` 仅放行 `127.0.0.53` DNS stub，拦截 `fib daddr type local`、IPv4 非公网/Metadata 段（`0.0.0.0/8`、`127.0.0.0/8`、`10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16`、`169.254.0.0/16`、`100.64.0.0/10`、`198.18.0.0/15`、`224.0.0.0/4`、`240.0.0.0/4`）以及 IPv6 非公网/Metadata/v4-mapped 段（`::1/128`、`::ffff:0:0/96`、`fc00::/7` 覆盖 GCP IPv6 Metadata `fd20:ce::254/128`、`fe80::/10`、`ff00::/8`）。 |
| **Ubuntu 24.04 `Before=ssh.socket` 与重启复验** | Ubuntu 24.04 默认使用 socket 激活 OpenSSH。`/etc/systemd/system/iso-tunnel-guard.service` 声明 `DefaultDependencies=no`（防循环依赖）、`After=network-pre.target` 与 `Before=ssh.service sshd.service ssh.socket`（`Type=oneshot`、`RemainAfterExit=yes`）以确立启动顺序；注意 `Before=` 本身不会在守卫失败时阻断 SSH（保留管理员恢复通道），必须通过 `Verify` 核验 `is-active` + `is-enabled` + 启动依赖 + 完整规则集并在交付/切流前**强制做一次重启后复验**。另：若人工执行 `systemctl restart nftables.service` 触发全局 `flush ruleset`，须立即重载 `iso-tunnel-guard.service` 并复验。 |
| **`sshd -t` 先验再重载与 OS Login** | 修改 `/etc/ssh/sshd_config.d/05-iso-tunnel.conf` 或替换 Host Key 后，必须先通过 `sshd -t`（及 `sshd -T` 生效校验）再重载 SSH，断开旧会话前新开窗口二次验证登录。新建/迁移前必须检查项目级 OS Login，并为隧道 VM 设置 `--metadata=enable-oslogin=FALSE` 防止本地 `authorized_keys` 被覆盖。 |
| **蓝绿两机 NIC / accessConfig 独立查询** | 旧机常见 `"External NAT"` 而新机默认 `"external-nat"`；切 IP 前必须分别 `describe` 两机真实名称，每步检查 `$LASTEXITCODE` 并重新 `describe` 核实，确认绿机解绑成功前禁止动旧机，回滚时务必保留原 `--network-tier`。 |
| **拒绝臃肿组件与 80/443 标签** | 1 GiB 内存的 `e2-micro` 上**不装 Docker、不装 Ops Agent、不跑 Web 服务**，也**不挂 `http-server` / `https-server` 标签**。保持默认 `2 GiB` Swap（`vm.swappiness=10`）+ `bbr`/`fq` 基线，目标为**已用内存（`MemUsed`）`< 450 MiB`**（`MemUsed > 450 MiB` 触发 `WARN`）。 |
| **零密钥入库与 Host Key 中转闭环** | 严禁将任何私钥、主机私钥、原始 `authorized_keys`、真实公网 IP 或真实 `<PROJECT_ID>` 写入 Skill 目录或 git 仓库。方案 A 若经本机临时中转主机私钥，必须使用独立随机目录 + `icacls` 仅授权当前用户 + `try/finally` 无条件删除（残留直接 `throw` 阻断）+ 进程异常中止后的独立 `$env:TEMP` 残留自查；`/tmp/iso-tunnel-bootstrap` 与 `$env:TEMP\iso-tunnel-*.pub` 同样在结束后立即清除。 |
