---
name: vm-isolated-env
description: >-
  Locate (or privately clone) and drive the local `vm-isolated-env` toolkit (`iso.ps1`) for a
  Whonix-style dual-VM isolated Ubuntu desktop on Windows + VMware Workstation: profile preflight
  gate, one-shot deploy, offline Clean-Base init/adopt, Iso-Gateway create/switch (RemoteSsh exit
  <-> subscription SubProxy)/seal/refresh, LAN-Segment workstation create/migrate/harden, zero-leak
  `verify`, host-side `ops`/`status`, and registering an existing VPS as the gateway exit
  (`exit init`). Use when the user mentions iso.ps1, Iso-Gateway, isolated workstation VM, LAN
  Segment/PVN, gateway exit switch, or zero-leak verification. For GCP VPS build, blue-green
  migration, network-tier switch, cost audit, Clash export or teardown use `gcp-iso-tunnel`
  instead, and return here only to re-point the gateway and verify. 适用于 Windows + VMware
  本地双机隔离环境的定位获取、预检、部署、出口切换与封锁、工作机新建和迁移、四档权限、
  Rootless Docker、剪贴板专项修复、AUTO/FULL 验收与宿主机运维。GCP 建机、迁移、费用和清理归
  `gcp-iso-tunnel`。
---

# VM Isolated Environment (`vm-isolated-env`)

**轻封装 Skill**：只负责“找到/获取工具仓库 → 按意图路由到正确的 `iso.ps1` 子命令 → 守住预演、门禁与验收红线 → 与 `gcp-iso-tunnel` 闭环联动”。全部实现与单一事实源留在原仓库 `<VM_ISO_REPO>`（`iso.ps1` + `lib\*.ps1`），本 Skill 不包含、也不复制任何实现代码。

> **占位符约定**：`<VM_ISO_REPO>`（工具仓库根目录）、`<SKILL_DIR>`（本文件所在目录）、`<PROFILE_PATH>`、`<GW_TAG>`、`<WS_NAME>`、`<EXIT_NAME>`、`<ADMIN_USER>`、`<EXIT_IP>`（文档示例用 `203.0.113.10`）、`<ADMIN_KEY>`、`<CC>`（ISO 国家码）、`<TZ>`（IANA 时区）、`<NODE_NAME>`、`<OLD_VMX_PATH>`、`<OLD_NAT_IP>`、`<DESKTOP_USER>`（工作机日常桌面账号）。

> [!CAUTION]
> **隐私红线**：原仓库 `README.md` 与 `iso.ps1` 的 `.EXAMPLE` 段含作者本机的真实公网 IP、用户名及私有存储路径。读取原仓文档时**只提取用法，严禁把其中任何具体值复述到对话、日志、Swarm 板或任何新文件**；一律换成上述占位符。`local\` 目录（私钥、订阅 URL、`env.json`、`ssh_config`、缓存、验收报告）永不提交、永不外发、永不贴入对话。

完整参数/默认值/预览支持/退出码真值矩阵见 [references/cli-reference.md](references/cli-reference.md)。

---

## 快速意图路由（中文意图 → 入口）

| 用户说 | 入口（均先预演，见 SOP） |
|---|---|
| “这台机有没有装 / 帮我拉一下隔离环境仓库” | **SOP 0** 定位 → 缺失则私有仓 clone |
| “体检一下 / 能不能部署 / 预检” | `preflight -Profile <PROFILE_PATH> [-Intent <X>] [-LiveExitProbe]` |
| “新电脑一键复现整套环境” | **SOP 1**：`preflight` → `deploy -WhatIf` → `deploy -Apply [-ConfirmBillable]` |
| “初始化母版 / 纳管现有 Clean-Base” | `base init`（离线、禁 `-Force`）/ `base adopt` |
| “把现成 VPS / GCP 机注册成网关出口” | **SOP 2.2** `exit init`（GCP 机由 `gcp-iso-tunnel` 建好后走 **SOP 6**） |
| “按 Profile 声明直接建 GCP 出口机” | `exit provision-gcp -Profile ... -DryRun` → `-ConfirmBillable`（用户明确要求一体化时才用） |
| “建网关” | `gw create -Tag <GW_TAG>` |
| “切到 GCP 出口 / 切到订阅某节点” | **SOP 3** `gw switch`（`RemoteSsh` / `SubProxy`） |
| “紧急断网 / 立刻封出口” | `gw seal -Tag <GW_TAG>`（无预演，立即执行） |
| “家宽换 IP 了 / 节点 DDNS 变了 / 网关连不上” | `gw refresh -Tag <GW_TAG>`（先 `-WhatIf`） |
| “新建一台隔离工作机” | **SOP 4** `ws create` |
| “把老虚拟机无损迁进隔离网段” | **SOP 4** `ws migrate`（先关 VMware 标签页，见红线） |
| “补一遍最新加固” | `preflight -Intent WorkstationHarden` 后跑 `ws harden` 预演 |
| “开发机要用 Docker / 需要管理员权限” | **SOP 4** 先查克隆来源和独占 PVN，再按预演精确确认 |
| “剪贴板失效 / CM 只修复制粘贴” | **SOP 4** 专项预演 `ws harden -Ws <WS_NAME> -ClipboardOnly -Reboot -WhatIf` |
| “验证双向复制粘贴” | **SOP 5** 明确授权后用 `verify -Ws <WS_NAME> -TestClipboard` |
| “验收 / 测一下有没有泄露” | **SOP 5** `verify`（必须 `0` 才算通过） |
| “工作机里装软件 / 关机 / 重启” | 优先通过宿主机 `ops -Ws <WS_NAME> -Cmd "..."` 运维 |
| “现在什么状态” | `status`（只读） |
| “GCP 出口换了 IP / 换机 / 切 `STANDARD` 了” | **SOP 6** 联动闭环 |
| “旧 GCP 机 / 旧静态 IP 怎么清” | 交给 `gcp-iso-tunnel` SOP 4（本工具**没有任何云删除能力**） |

> 旧版单机脚本 `setup-vm.ps1` / `verify-vm.ps1` 仅留作参考，**不路由、不执行**。

---

## SOP 0：定位、获取与宿主机体检

### 0.1 本机自动探测（只读）
探测顺序：`$env:VM_ISOLATED_ENV_DIR` → 与 `skills` 仓库同级的 `<SKILL_DIR>\..\..\vm-isolated-env` → 默认 `D:\Projects\tools\vm-isolated-env`；三件套 `iso.ps1`、`lib\Preflight.ps1`、`SHA256SUMS.txt` 齐全才算命中。

```powershell
$SkillDir = '<SKILL_DIR>'
$VmIso = $null
foreach ($c in @($env:VM_ISOLATED_ENV_DIR, (Join-Path $SkillDir '..\..\vm-isolated-env'), 'D:\Projects\tools\vm-isolated-env')) {
    if (-not $c) { continue }
    $full = [System.IO.Path]::GetFullPath($c)
    if ((Test-Path -LiteralPath (Join-Path $full 'iso.ps1')) -and
        (Test-Path -LiteralPath (Join-Path $full 'lib\Preflight.ps1')) -and
        (Test-Path -LiteralPath (Join-Path $full 'SHA256SUMS.txt'))) { $VmIso = $full; break }
}
if ($VmIso) { "FOUND: $VmIso" } else { 'NOT_FOUND' }
```

### 0.2 缺失时跨机获取（私有仓）
```powershell
gh auth status
if ($LASTEXITCODE -ne 0) { throw 'gh 未登录：请用户先执行 gh auth login 后重试' }
gh repo clone DestineG/vm-isolated-env '<TARGET_DIR>'   # 使用未占用的目标目录
if ($LASTEXITCODE -ne 0) { throw 'clone 失败：确认账号对该私有仓有访问权限；无权限即停止并报告' }
$env:VM_ISOLATED_ENV_DIR = '<TARGET_DIR>'
$VmIso = $env:VM_ISOLATED_ENV_DIR
```
- 无 `gh` 权限时**停止并报告**，不得尝试其他绕过方式。
- **大文件（OVA / 安装包 / ISO）不在 Git 中**：官方镜像从官方渠道获取，并逐个对照仓库 `SHA256SUMS.txt` 校验（`Get-FileHash -Algorithm SHA256`）；如需作者个人离线归档包，clone 后直接查看该仓库自身的 `README.md`（不要把其中的存储地址复述出来）。

### 0.3 调用约定（PowerShell 5.1）
```powershell
Push-Location $VmIso
try {
    powershell -NoProfile -ExecutionPolicy Bypass -File .\iso.ps1 status
    $rc = $LASTEXITCODE
} finally { Pop-Location }
"exit=$rc"
```
- 用子进程 `-File` 调用：`iso.ps1` 内部 `$ErrorActionPreference = "Stop"`，任何 `throw` 均使进程以非零退出；`preflight` / `verify` 额外区分 `0=PASS / 1=FAIL / 2=INCONCLUSIVE`。
- `-Profile` 的相对路径按**仓库根目录**解析（非当前目录），`~\` 展开为用户目录；推荐 Profile 放 `local\<name>.json`（已被 `.gitignore` 排除）。

### 0.4 宿主机前提与体检入口
`preflight` 的 Host 层（A01–A07）即宿主前提清单：Windows PowerShell 5.1；VMware Workstation Pro（`vmrun` / `ovftool` / `mkisofs`，VMnet8 + VMware DHCP 服务）；Windows OpenSSH Client（`ssh` / `scp` / `ssh-keygen`）与 `curl.exe`；`local\` ACL 仅限当前用户/SYSTEM/Administrators；**仅 GCP 出口**需要已登录的 `gcloud`。资产层校验 `SHA256SUMS.txt`、内置 `sing-box` / `YamlDotNet.dll` 与所需 OVA。

首次使用先建本机私有配置（零密钥 Profile；订阅 URL 只放 `local\secrets.local.json`）：
```powershell
Push-Location $VmIso
New-Item -ItemType Directory -Force -Path local | Out-Null
if (-not (Test-Path local\secrets.local.json)) { Copy-Item profiles\secrets.example.json local\secrets.local.json }
# 选择一种模板，保存到未占用的文件名
if (-not (Test-Path local\work.json)) { Copy-Item profiles\tw-gcp.example.json local\work.json }
Pop-Location
```
在 `local\work.json` 核对资产路径、国家、时区、网段、出口和工作机清单。订阅使用 `tw-sub.example.json`，独立开发机使用 `dev-rootless.example.json`。然后在工具仓根目录运行预检。
```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\iso.ps1 preflight -Profile local\work.json -WhatIf
```
`preflight` 失败项会附带修复建议（如 “Run gw refresh / exit init / base adopt”），按建议逐项修复，**不存在跳过门禁的开关**。

---

## SOP 1：新电脑全链路一键部署（声明式）
1. `preflight -Profile <PROFILE_PATH>` 必须 `0`。
2. `deploy -Profile <PROFILE_PATH> -WhatIf`：打印 6 段执行计划（Base / Exit / Gateway Create / Gateway Switch / Workstation / Verify），0 变更。
3. 按已授权计划调用 `deploy -Profile <PROFILE_PATH> -Apply`。新建计费资源另需 `-ConfirmBillable`。非 Strict 授权见 SOP 4。需要 FULL 时加 `-TestClipboard`，预留交互时间。
4. 同时检查退出码、`VERIFIED` 和 `evidenceScope`。零目标或 Strict 跳验只得到 `APPLIED_UNVERIFIED`（2）。非 Strict 禁止 `-SkipVerify`。
- 计划中 Exit 显示 `BLOCKED (manual exit init required)`：活跃出口是非 GCP 的 `RemoteSsh` 且尚未注册 → 先走 SOP 2.2。

## SOP 2：分步建设（每步内联强制 Preflight 门禁）
1. **母版**：新电脑 `base init -Profile <PROFILE_PATH>`（零网卡离线 Helper 注入公钥，母版不开机不联网，产出不可变 `Clean-Base` 快照；**`-Force` 被源码禁止**，要重建请换新目录）；已有母版 `base adopt -BaseVmxPath "<BASE_VMX>"`（只读纳管，无预演）。
2. **出口**（二选一）：
   - 已有 VPS / GCP 机：`exit init -Name <EXIT_NAME> -AdminHost <ADMIN_USER>@<EXIT_IP> -AdminKeyPath "<ADMIN_KEY>" -ExpectedCountry <CC> -Timezone <TZ> -WhatIf`，确认后去掉 `-WhatIf` 执行。前提：`<ADMIN_USER>` 具备非交互 `sudo -n`、远端已装 `nft`、`-AdminHost` 必须是 `user@IPv4`；且须先登记可信主机指纹（见 SOP 6 警告）。
   - Profile 声明式 GCP：`exit provision-gcp -Profile <PROFILE_PATH> [-Name <EXIT_NAME>] -DryRun` → `-ConfirmBillable`（经 GCP Guest Attributes 零 TOFU 取主机密钥并串联 `exit init`）。
3. **网关**：`gw create -Tag <GW_TAG> -WhatIf` → 执行（导入 OVA → 双网卡 `wan0`/`lan0` → 默认 `SEALED` → `Clean-GW` 快照）。
4. **激活出口**：SOP 3。
5. **工作机**：SOP 4，随后 SOP 5 验收。

## SOP 3：出口切换 / 封锁 / 刷新（网关事务状态机 `PREPARED → SEALED → VALIDATING → ACTIVE`）
```powershell
# A：远端独享 IP（已由 exit init 注册的出口）
.\iso.ps1 gw switch -Tag <GW_TAG> -Mode RemoteSsh -ExitName <EXIT_NAME> -ExpectedCountry <CC> -WhatIf
# B：订阅固定单节点（Ordinal 精确唯一匹配；可加 -RefreshSubscription 跳过本地缓存）
.\iso.ps1 gw switch -Tag <GW_TAG> -Mode SubProxy -NodeName "<NODE_NAME>" -ExpectedCountry <CC> -WhatIf
# 或完全按 Profile（不得同时混用 -Mode/-ExitName/-NodeName/-PinEntryIp/-ExpectedCountry）
.\iso.ps1 gw switch -Profile <PROFILE_PATH> -WhatIf
```
- 预演通过后去掉 `-WhatIf` 执行。多源 GeoIP 国家不符会**自动回滚到 `SEALED`**（断网而非泄露）。同地区内 GCP ↔ 订阅可双向热切，工作机免重启；**一个网关只服务一个国家**，跨国请另建网关 Tag。
- `gw seal -Tag <GW_TAG>`：紧急 Fail-Closed，仅保留管理 SSH，即使 Profile 漂移也允许，**无预演**。
- `gw refresh -Tag <GW_TAG> -WhatIf`：刷新网关 WAN IP 与活跃 SubProxy 节点 DDNS 入口 IP；无变化秒级 `noop`，有变化自动过门禁原子热切。`preflight` 报 E01 “SSH unreachable / ssh_config missing” 时首选此命令。

## SOP 4：工作机新建 / 迁移 / 加固
- **新建与复用**。在 ACTIVE 网关上先运行 `ws create -Gw <GW_TAG> -Name <WS_NAME> -Timezone <TZ> -WhatIf`。未登记且目录未占用时规划为 `Create`，默认 Strict，从可信母版链接克隆并生成新 MAC、主机名、machine-id 和主机密钥。已登记且身份、来源、权限和配置一致的 Create/Migrate 规划为 `NOOP`，跳过配置，仍须验收。漂移时阻断。
- **受限替换**。仅在明确要替换旧克隆时，沿用原参数预演 `ws create -Force -WhatIf`，核对内部动作 `Recreate`。未登记目标在规划时拒绝。只允许已登记、可信 `cloned`、非 CM、当前与目标均为 `Strict`、`everNonStrict=false`、无 pending 或待重启的工作机。确认名称、网关、LAN 地址、身份、配置与规范路径 `<VmRoot>\<Name>\<Name>.vmx` 一致。要求 `STOPPED`，无挂起、锁、重解析点、共享目录冲突或母版路径重叠，原 MAC、PVN 与隔离检查通过。
  执行 `ws create -Force` 时先建事务并在锁内复核，原 VMX 改名为 `<Name>.vmx.retired`，原目录移至同级 `<Name>.replaced-<txnId>`，再从可信母版克隆新身份并复用原 LAN 地址。保留旧实例和权限历史，不覆盖备份。替换中途失败时保留已有备份与 pending，禁止自动清理。
- **迁移老机（仅 Strict）**：`ws migrate -Gw <GW_TAG> -Name <WS_NAME> -VmxPath "<OLD_VMX_PATH>" -OldNatIp <OLD_NAT_IP> -Timezone <TZ> [-OldUser <DESKTOP_USER>] [-OldKeyPath "<KEY>"] -WhatIf` → 执行。流程：关机拍 `Pre-Iso-Migrate-<txn>` 冷快照 → 旧 NAT 下保持原防护 → 切入纯 PVN 后清理旧代理并全套加固 → 重启校验。默认保留桌面账号原密码（保护 GNOME Keyring / 浏览器会话）；`-ResetIdentity` / `-RotateJackPassword` 为显式破坏性选项，须用户明确要求。
- **维护**。先 `status` 核实 `priv`、`proc`、来源和待处理事务。`ws harden` 缺省继承宿主档位与桌面设置，升档必须 `-Reboot`。配置成功后单独验收。`-Profile` 不能混入工作机配置覆盖参数，单机命令对多机 Profile 用 `-Ws` 选机。

### 4.1 开发机授权

| 需求 | 最小档位 | 风险与前提 |
|---|---|---|
| 常规桌面、迁移、CM | `Strict` | 无桌面 sudo 或 Docker。CM 永久保持此档 |
| 只需 Docker | `RootlessDocker` | 用户级服务，登录后运行。禁止 docker 组、rootful 服务和非回环发布 |
| 只需管理员 | `Admin` | 每次密码认证，能取得 Guest root |
| 同时需要两项 | `AdminRootlessDocker` | 同时承担上述两项风险 |

1. 非 Strict 只用于可信、非 CM 的母版克隆。每台独占网关、PVN 和网段，同国家也要分开。查登记、运行 VM、实际 VMX 和历史。管理员能改写机内证据，外层隔离依靠宿主拓扑与独立网关。禁止放宽 Polkit、hidepid 或加入特权组。
2. 原地只能保留或增加能力。两个单能力档之间不能互换，降低权限须从可信母版另建实例。禁止通过改名、删历史、恢复快照或重跑 Create 洗掉授权历史。
3. 预演并核对 `requiredPrivilege`。例如下列两条适用于已登记、独占网关的可信 Strict 克隆。

```powershell
.\iso.ps1 preflight -Intent WorkstationHarden -Ws <WS_NAME> -PrivilegeMode RootlessDocker -Reboot -WhatIf
.\iso.ps1 ws harden -Ws <WS_NAME> -PrivilegeMode RootlessDocker -Reboot -WhatIf
```

4. 取得对应授权后，去掉后一个命令的 `-WhatIf`，加 `-ConfirmPrivilege "<WS_NAME>=RootlessDocker"`。非 Strict 新建、升档和同档重新授权都需要精确集合。批量用一个逗号分隔的字符串，不添加 Strict 或 NOOP 目标。`-Apply`、`-Force` 和计费确认都不能替代。
5. 文件部署可用 `profiles\dev-rootless.example.json`，配置独立 dev 网关、`10.77.51.0/24` 和已登记 RemoteSsh 出口引用。替换路径和出口名，按 SOP 1 预演，新建时按原模板的工作机名传 `-ConfirmPrivilege "ws-dev=RootlessDocker"`。实验仅复用获准的出口引用和隧道凭据，管理密钥、状态及 DHCP 独立。

### 4.2 剪贴板专项与 CM

旧记录只读解释为 `Strict + LegacyHidden`，保留 `rebootPending`。先排查 VMX copy/paste、当前未锁定 seat0 和 VMware 用户代理。`Pid1CgroupView` 给实际桌面 UID 的私有挂载命名空间提供只读 PID 1 cgroup 副本和不可达的同策略读写 proc 参照。两项都非递归且必需。保持全局 hidepid、Wayland、Xwayland、HGFS/DnD 禁用和共享目录为零。

CM 唯一候选入口为 `ws harden -Ws <CM_NAME> -ClipboardOnly -Reboot -WhatIf`。仅预演。生产实施另行安排维护窗口、冷快照和恢复准备。专项操作不能附加权限、密码、身份或 UI 选项。发生登录、隔离、浏览器沙箱、容器或剪贴板异常时停止推广，核对兼容单元回滚、重启和原基线。遇到 PENDING/UNKNOWN 保留事务和高权历史，按 [恢复说明](references/cli-reference.md) 调查。

## SOP 5：验收与日常运维
```powershell
.\iso.ps1 verify -Gw <GW_TAG> -Ws <WS_NAME> -ExpectedCountry <CC> -ExpectedTimezone <TZ> [-ExpectedExitIp <EXIT_IP>]
```
- **执行前说明影响**。verify 持部署锁，默认会短暂停止网关 sing-box，影响同网关工作机。紧急封锁优先，恢复时必须检查 ACTIVE、出口身份和 `sealGen`。禁止替旧验收任务解除封锁。生产禁止注入时只能报告证据不足，不能借用实验机的结果。
- **AUTO** 检查宿主拓扑、网关隔离和完整 WAN 抓包、工作机权限与运行时、DNS、IPv6、浏览器、Polkit、proc 及当前桌面会话。全绿可返回 0，`clipboardRoundtrip=NOT_RUN`。不得宣称双向复制已验证。
- **FULL** 在 `verify` 或 `deploy -Apply` 追加 `-TestClipboard`。取得临时覆盖剪贴板授权，先保存需要的内容并解锁本地桌面。在原生 Wayland 测试窗依次点 Paste、Copy，45 秒内切回 Windows。结束检查挑战文本已清理，不回传正文。确认 `checks.clipboard_roundtrip.directions` 两向同会话 PASS。Rootless 验收会运行容器，缺镜像时可能拉取并尝试清理。
- **结果**。读取 `local\last-verify-<WS_NAME>.json` 的 `evidenceScope` 和 `exitCode`。1 表示确认失败，2 表示证据不足，均阻断推广。无当前会话、缺一个方向或跳过故障注入均不能通过。票据终验要求四档实机 FULL 0，另测原生应用复制按钮、旧 PRIMARY、重登、冷启动和资源回收。

- 运维：`ops -Ws <WS_NAME> -Cmd "sudo apt-get update && sudo apt-get install -y <pkg>"`（以运维账号经网关 ProxyJump 执行；远端非零退出码会使命令失败；`-Cmd` 字符串内的 `&&` 由远端 bash 解释，合法）。关机 `ops -Ws <WS_NAME> -Cmd "sudo poweroff"`（连接中断导致的报错属预期，用 `status` 复核）。
- 状态：`status`（Bases / Exits / Gateways / Workstations / 最近一次 Preflight，只读）。
- 回归测试分别运行 `powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\tests\Test-Preflight.ps1` 和 `powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\tests\Test-PrivilegeClipboard.ps1`。后者还需 Git Bash 与 Python 3。

---

## SOP 6：与 `gcp-iso-tunnel` 的端到端联动闭环

**职责边界**：`gcp-iso-tunnel` 拥有 GCP 资源全生命周期（建机、蓝绿迁移、`PREMIUM`/`STANDARD` 换层、费用巡检、Clash 导出、安全下线）；本 Skill 拥有本地 VMware 网关/工作机，以及把出口机**注册进网关**（`exit init`）。`iso.ps1` 没有任何 `gcloud * delete` 能力，所有清理一律回 `gcp-iso-tunnel` SOP 4。

```mermaid
flowchart LR
  A["gcp-iso-tunnel: SOP1 / SOP2 / 2.5C (VerifyStatus == PASS)"] --> B["gcp-iso-tunnel SOP1.5: 串口指纹登记 known_hosts"]
  B --> C["iso.ps1 exit init (-WhatIf, 再执行)"]
  C --> D["iso.ps1 gw switch RemoteSsh (-WhatIf, 再执行)"]
  D --> E["iso.ps1 verify == 0"]
  E --> F["gcp-iso-tunnel SOP4: 盘点 + 用户二次确认后释放旧 IP / 旧机"]
```

1. **云端就绪**（`gcp-iso-tunnel`）：建机 / 蓝绿迁移 / 同机换层完成，`verify-iso-tunnel.ps1` 的 `VerifyStatus == PASS`，并按其 SOP 1.5 用串口日志独立指纹把 `<EXIT_IP>` 的 ED25519 主机公钥写入 `$env:USERPROFILE\.ssh\known_hosts`。
2. **注册/更新出口**：`exit init -Name <EXIT_NAME> -AdminHost <ADMIN_USER>@<EXIT_IP> -AdminKeyPath "<ADMIN_KEY>" -ExpectedCountry <CC> -Timezone <TZ>`（先 `-WhatIf`）。**换 IP（含 2.5C 同机换层、主机密钥不变）也必须重跑**，因为只有 `exit init` 会更新 `local\env.json` 中该出口的 host 与主机密钥；隧道密钥 `local\keys\iso_tunnel_<EXIT_NAME>` 自动复用。
3. **网关重新钉死单一出口**：`gw switch -Tag <GW_TAG> -Mode RemoteSsh -ExitName <EXIT_NAME> -ExpectedCountry <CC>`（先 `-WhatIf`）；或 Profile 模式 `preflight -Profile <PROFILE_PATH> -Intent GatewaySwitch -LiveExitProbe` 后 `gw switch -Profile <PROFILE_PATH>`。网关 nftables 只放行已批准的唯一 `ExitIP:Port`，不切换则旧 IP 失效后工作机即断网（Fail-Closed）。
4. **验收**：`verify -Gw <GW_TAG> -Ws <WS_NAME> -ExpectedCountry <CC> -ExpectedTimezone <TZ> -ExpectedExitIp <EXIT_IP>` 必须 `0`。
5. **回收旧资源**。仅在第 4 步通过且获得授权后，回 `gcp-iso-tunnel` SOP 4 核对库存、旧地址绑定与费用，再处理旧资源。若必须先下线旧出口，先 `gw seal -Tag <GW_TAG>`。

> [!WARNING]
> **`exit init` 与 `gcp-iso-tunnel` 的远端互操作坑（已对照源码核实）**
> 1. **覆盖而非追加**：`exit init` 用 `tee` **整体覆盖** `iso-tunnel` 的 `authorized_keys`（只剩网关隧道公钥），并重写与 `bootstrap-iso-tunnel.sh` **同名**的 `/etc/ssh/sshd_config.d/05-iso-tunnel.conf`、`/etc/systemd/system/iso-tunnel-guard.service`、`/etc/nftables-iso-tunnel-guard.nft`。若同一台出口机还承载本机/手机的 Clash / SOCKS5（`gcp-iso-tunnel` SOP 5），`exit init` 之后必须用 `gcp-iso-tunnel` 的 `bootstrap-iso-tunnel.sh --tunnel-pubkey-file <客户端公钥>`（按指纹幂等追加，不会删掉网关公钥）合并回客户端公钥，再重跑 `verify-iso-tunnel.ps1 -Mode Verify`（带 `-TunnelKeyPath`）与本 Skill 的 `verify`，确认两端都可用。之后每次重跑 `exit init` 都要重复此合并。
> 2. **管理通道是 TOFU**：`iso.ps1` 未暴露 `-ExpectedAdminHostKey`，`exit init` 的管理 SSH 使用 `StrictHostKeyChecking=accept-new`。对新机/新 IP 首次执行前，必须先按 `gcp-iso-tunnel` SOP 1.5 经串口指纹登记 `known_hosts`；已登记且不一致时 SSH 会拒连，这正是预期保护。（`exit provision-gcp` 路径经 Guest Attributes 零 TOFU，不受此限。）
> 3. **管理员必须有 `sudo -n`**：`bootstrap-iso-tunnel.sh --admin-user` 创建的账号**不授予 sudo**，不能充当 `exit init` 的 `-AdminHost`；请使用具备非交互 `sudo -n` 的管理员（如 `gcloud` 元数据 SSH 登录账号）。

---

## 硬安全红线与踩坑清单
1. **PowerShell 5.1**：禁止 `&&` / `||` 串联，用 `;` 并逐条检查 `$LASTEXITCODE`（`ops -Cmd` 字符串内部除外）。
2. **先预演再执行**：支持预演的命令（`deploy` 默认即预演、`base init`、`exit init`、`exit provision-gcp`、`gw create/switch/refresh`、`ws create/migrate/harden`）一律先 `-WhatIf`/`-DryRun`；`base adopt`、`gw seal`、`verify`、`ops` 不支持预演（传了会直接报错），执行前向用户说明影响。
3. **计费确认**：任何会新建 GCP 资源的操作必须用户明确同意后才加 `-ConfirmBillable`。
4. **门禁不可绕过**：无 `-SkipPreflight`；Profile 禁止 `skipPreflight` / `bypassGate` / 内联私钥 / 订阅 URL 等键；`FAIL` 与 `INCONCLUSIVE` 一律视为阻断。不默认使用 `-SkipVerify` / `-SkipFaultInjection`。
5. **`-Profile` 不混用覆盖参数**：`gw switch` 混用 `-Mode/-ExitName/-NodeName/-PinEntryIp/-ExpectedCountry` 会被拒绝；要改请改 Profile。
6. **`ws migrate` 前释放锁**：若 VMware GUI 正开着该机标签页，关闭标签页并选 **Run in Background**（勿点 Suspend / Power Off），以释放 `.vmx.lck`。
7. **删除虚拟机前查链接克隆父盘**：工作机是 `Clean-Base` 快照的链接克隆。删除/移动任何 VM 前先检查克隆磁盘描述符中的父盘引用（`parentFileNameHint`）；**严禁删除、移动、回滚或修改母版与 `Clean-Base` 快照**，否则所有克隆损坏。`iso.ps1` 本身不提供删 VM 命令，人工删除前必须与用户逐项确认。
8. **工作机权限模型**按 SOP 4 选择。桌面永不授予 NOPASSWD，系统维护优先走宿主机 `ops`。
9. **宿主机 Clash/Mihomo TUN**：如开启 TUN，保持**规则（Rule）模式**并在前置规则加 `PROCESS-NAME,vmnat.exe,DIRECT`，避免劫持 VMware NAT 造成套娃或自环超时。
10. **`local\` 绝对私有**：严禁提交、打包、上传或在对话中展示其内容；不要手动编辑 `env.json`；不要删除正被其他会话持有的 `local\.deploy.lock`（变更命令互斥，报锁冲突就等待或确认无进程后再处理）。
11. **轻封装**：不复制 `iso.ps1` / `lib\*.ps1` 代码到 `skills` 仓库；不修改原仓文件；不代用户 `git commit` / `git push`。
12. **完成标准**按 SOP 5 同时报告目标、范围、退出码和缺失证据。不得用 AUTO 推断 FULL。
