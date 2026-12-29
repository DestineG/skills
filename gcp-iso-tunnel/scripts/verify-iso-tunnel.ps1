#requires -Version 5.1
<#
.SYNOPSIS
Verify a forwarding-only account and/or estimate current project resources.
.DESCRIPTION
Native SSH requires trusted host keys and a noninteractive admin with sudo -n.
Without a native admin key pair, Verify can use gcloud compute ssh (which can
provision SSH keys). SkipGcpChecks disables all gcloud calls. CostAudit only
lists resources. Missing coverage is reported separately from a zero cost.
Verify requires active swap and BBR/fq even if bootstrap skipped their setup.
Use Status for acceptance. WARN returns exit code 0 but is not a full pass.
#>
[CmdletBinding()]
param(
    [ValidatePattern('\A[a-zA-Z0-9][a-zA-Z0-9.:-]*\z')][string]$Project,
    [ValidatePattern('\A[a-zA-Z0-9][a-zA-Z0-9-]*\z')][string]$Zone,
    [ValidatePattern('\A[a-zA-Z0-9][a-zA-Z0-9-]*\z')][string]$Instance,
    [ValidatePattern('\A[a-zA-Z0-9:][a-zA-Z0-9.:-]*\z')][string]$HostAddress,
    [ValidatePattern('\A[a-zA-Z_][a-zA-Z0-9_.-]{0,31}\z')][string]$AdminUser,
    [string]$AdminKeyPath,
    [ValidatePattern('\A[a-zA-Z_][a-zA-Z0-9_.-]{0,31}\z')][string]$TunnelUser = 'iso-tunnel',
    [string]$TunnelKeyPath,
    [string]$GcloudPath,
    [ValidateSet('Verify','CostAudit','All')][string]$Mode = 'All',
    [switch]$SkipGcpChecks,
    [switch]$Json
)

$ErrorActionPreference = 'Stop'
$checks = New-Object 'System.Collections.Generic.List[object]'
$costs = New-Object 'System.Collections.Generic.List[object]'
$notes = New-Object 'System.Collections.Generic.List[string]'
$inventory = @{}
$resources = 'instances','disks','addresses','snapshots','resource-policies','repositories'
$canUseVm = $Project -and $Zone -and $Instance -and (-not $SkipGcpChecks)

function Add-Check([string]$Name, [string]$Status, [string]$Detail) {
    $checks.Add([pscustomobject]@{ Check = $Name; Status = $Status; Detail = $Detail })
}

function Get-CheckStatus([object[]]$Results, [string[]]$Required) {
    if ($Results.Status -contains 'FAIL') { return 'FAIL' }
    foreach ($result in $Results) {
        if ($result.Status -eq 'PASS') { continue }
        # Disabled Artifact Registry is the only known-zero exception.
        if ($result.Check -eq 'repositories' -and $result.Status -eq 'SKIP' -and
            $inventory.ContainsKey('repositories') -and !$inventory.repositories.Count) { continue }
        return 'WARN'
    }
    foreach ($name in $Required) {
        if ($Results.Check -notcontains $name) { return 'WARN' }
    }
    return 'PASS'
}

function Find-Gcloud {
    if ($GcloudPath) { return (Get-Item -LiteralPath $GcloudPath -ErrorAction Stop).FullName }
    $found = Get-Command gcloud.cmd,gcloud.exe,gcloud -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($found) { return $found.Source }
    $fallback = 'D:\Program Files\google-cloud-sdk\bin\gcloud.cmd'
    if (Test-Path -LiteralPath $fallback -PathType Leaf) { return $fallback }
    throw 'gcloud was not found. Set -GcloudPath.'
}

function Invoke-Gcloud([string[]]$Arguments) {
    if ($SkipGcpChecks -or -not $Project) { throw 'gcloud disabled or missing -Project.' }
    $exe = Find-Gcloud
    $previous = $env:CLOUDSDK_METRICS_REQUEST_ATTRIBUTION
    try {
        $env:CLOUDSDK_METRICS_REQUEST_ATTRIBUTION = 'gcp-iso-tunnel'
        # Windows PowerShell wraps redirected native stderr in ErrorRecord.
        # Keep diagnostics out of the JSON stream, even on a successful call.
        $ErrorActionPreference = 'Continue'
        $lines = & $exe @Arguments "--project=$Project" --quiet 2>&1
        $code = $LASTEXITCODE
        $ErrorActionPreference = 'Stop'
        if ($code -ne 0) {
            $diagnostics = @($lines | Where-Object { $_ -is [System.Management.Automation.ErrorRecord] } |
                ForEach-Object { $_.ToString() -split '\r?\n' } | ForEach-Object { $_.Trim() } | Where-Object { $_ })
            # Lead with ERROR and preserve structured reasons on separate lines.
            $primary = $diagnostics -match 'ERROR:'
            if ($primary) { $diagnostics = $primary + ($diagnostics -notmatch 'ERROR:|^WARNING:') }
            $reason = $diagnostics -join ' '
            throw "gcloud exited $code. $reason"
        }
        return (($lines | Where-Object { $_ -is [string] }) -join "`n")
    } finally {
        $env:CLOUDSDK_METRICS_REQUEST_ATTRIBUTION = $previous
    }
}

# This allowlist is the only entry point used by CostAudit.
function Get-InventoryList {
    param([ValidateSet('instances','disks','addresses','snapshots','resource-policies','repositories')]
          [string]$Resource)
    $limit = 1000
    $cmd = @('compute', $Resource, 'list')
    if ($Resource -eq 'repositories') { $cmd = @('artifacts','repositories','list','--location=all') }
    $raw = Invoke-Gcloud ($cmd + @("--limit=$limit",'--format=json'))
    if ($raw -notmatch '^\s*\[') { throw "Expected a JSON array for $Resource." }
    $data = ConvertFrom-Json -InputObject $raw
    $count = 0
    foreach ($entry in $data) {
        $count++
        $entry
    }
    if ($count -ge $limit) {
        Add-Check $Resource WARN "Reached --limit=$limit. The estimate may be incomplete."
    }
}

function Get-InstanceAddress {
    if ($HostAddress) { return $HostAddress }
    if (-not $canUseVm) { throw 'Supply -HostAddress or enable GCP and supply -Project, -Zone and -Instance.' }
    $raw = Invoke-Gcloud @('compute','instances','describe',$Instance,"--zone=$Zone",'--format=json')
    $vm = ConvertFrom-Json -InputObject $raw
    foreach ($nic in $vm.networkInterfaces) {
        foreach ($access in $nic.accessConfigs) {
            if ($access.natIP -match '^\d{1,3}(\.\d{1,3}){3}$') { return $access.natIP }
        }
    }
    throw 'No external IPv4 address found. Supply -HostAddress.'
}

function Get-SshOptions([string]$KeyPath) {
    $key = Get-Item -LiteralPath $KeyPath -ErrorAction Stop
    if ($key.PSIsContainer) { throw 'The SSH identity must be a file.' }
    @('-F','none','-o','BatchMode=yes','-o','IdentitiesOnly=yes','-o','StrictHostKeyChecking=yes',
      '-o','ConnectTimeout=8','-o','ConnectionAttempts=1','-T','-i',$key.FullName)
}

function Start-SshProcess([string[]]$Arguments) {
    $start = New-Object System.Diagnostics.ProcessStartInfo
    $start.FileName = (Get-Command ssh.exe -CommandType Application -ErrorAction Stop).Source
    # ProcessStartInfo.ArgumentList is unavailable on .NET Framework. All
    # arguments here are single-line values and file paths point to files.
    $quoted = foreach ($arg in $Arguments) {
        if ($arg -match '["\r\n]|\\$') { throw 'Unexpected character in SSH argument.' }
        '"' + $arg + '"'
    }
    $start.Arguments = $quoted -join ' '
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.RedirectStandardInput = $true
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    $process = [System.Diagnostics.Process]::Start($start)
    try {
        $process.StandardInput.Close()
        return $process
    } catch {
        Stop-SshProcess $process
        throw
    }
}

function Stop-SshProcess($Process) {
    if (-not $Process) { return }
    try {
        if (-not $Process.HasExited) {
            try { $Process.Kill() } catch { if (-not $Process.HasExited) { throw } }
            if (-not $Process.WaitForExit(5000)) { throw 'Timed out stopping the SSH process.' }
        }
    } finally {
        $Process.Dispose()
    }
}

function Invoke-SshCommand([string[]]$Arguments) {
    $proc = Start-SshProcess $Arguments
    try {
        $output = $proc.StandardOutput.ReadToEndAsync()
        $errors = $proc.StandardError.ReadToEndAsync()
        if (-not $proc.WaitForExit(20000)) { throw 'SSH command timed out.' }
        [pscustomobject]@{ Code = $proc.ExitCode; Output = $output.Result; Diagnostic = $errors.Result }
    } finally {
        Stop-SshProcess $proc
    }
}

# One read-only admin command. The encoded payload avoids cmd.exe quoting
# problems with metacharacters and keeps the remote script LF-only.
$hostProbe = @'
set -euo pipefail
export LC_ALL=C PATH=/usr/sbin:/usr/bin:/sbin:/bin
user=$1
report() { printf 'ISO|%s|%s|%s\n' "$1" "$2" "$3"; }
test_check() {
    local name=$1 detail=$2
    shift 2
    if "$@"; then report "$name" PASS "$detail"; else report "$name" FAIL "$detail"; fi
}
uid=$(id -u "$user")
shell=$(getent passwd "$user" | cut -d: -f7)
test_check LoginShell "$user $shell" test "$shell" = /usr/sbin/nologin
test_check DropIn 05-iso-tunnel.conf test -s /etc/ssh/sshd_config.d/05-iso-tunnel.conf
test_check SshdSyntax 'sshd -t' sshd -t
policy() {
    local effective setting
    if ! effective=$(sshd -T -C "user=$user,host=localhost,addr=127.0.0.1"); then return 1; fi
    for setting in 'authenticationmethods publickey' 'maxsessions 0' 'allowtcpforwarding local' \
        'allowstreamlocalforwarding no' 'allowagentforwarding no' 'permittty no' 'permittunnel no' \
        'x11forwarding no' 'permituserrc no' 'gatewayports no' 'passwordauthentication no' \
        'kbdinteractiveauthentication no' 'clientaliveinterval 30' 'clientalivecountmax 3'; do
        if ! grep -Fxiq "$setting" <<< "$effective"; then return 1; fi
    done
}
test_check SshdPolicy 'Effective Match User settings' policy
test_check Guard 'iso-tunnel-guard.service active' systemctl is-active --quiet iso-tunnel-guard.service
guard_enabled() {
    local state
    state=$(systemctl is-enabled iso-tunnel-guard.service) && [[ $state == enabled ]]
}
test_check GuardEnabled 'iso-tunnel-guard.service enabled' guard_enabled
guard_order() {
    local before after
    before=$(systemctl show --value -p Before iso-tunnel-guard.service) || return 1
    after=$(systemctl show --value -p After iso-tunnel-guard.service) || return 1
    [[ " $before " == *" ssh.socket "* && ( " $before " == *" ssh.service "* || " $before " == *" sshd.service "* ) &&
       " $after " == *" nftables.service "* && " $after " == *" network-pre.target "* ]]
}
test_check GuardOrder 'After nftables and network-pre, before SSH service and socket' guard_order
guard_uid() {
    local live
    if ! live=$(nft -n list table inet iso_tunnel_guard); then return 1; fi
    if ((uid <= 0)); then return 1; fi
    # Count only destination prefixes rejected for this UID. nft can render
    # the IPv4-mapped prefix with either a hexadecimal or dotted suffix.
    awk -v uid="$uid" '
        { sub(/[[:space:]]+comment[[:space:]].*/, "") }
        $0 ~ ("skuid[[:space:]]+" uid "[[:space:]]+ip6? daddr ") && /[[:space:]]reject([[:space:]]|$)/ {
            gsub(/[{},]/, " ")
            for (i=1; i<=NF; i++) seen[$i]=1
        }
        END {
            exit !(seen["169.254.0.0/16"] && seen["127.0.0.0/8"] && seen["10.0.0.0/8"] &&
                   seen["fc00::/7"] && (seen["::ffff:0:0/96"] || seen["::ffff:0.0.0.0/96"]))
        }
    ' <<< "$live"
}
test_check GuardUid "Protected IPv4 and IPv6 ranges rejected for skuid $uid" guard_uid
cc=$(sysctl -n net.ipv4.tcp_congestion_control)
qdisc=$(sysctl -n net.core.default_qdisc)
test_check BBR "$cc + $qdisc" test "$cc/$qdisc" = bbr/fq
read -r swap used < <(awk '/^SwapTotal:/{s=$2} /^MemTotal:/{m=$2} /^MemAvailable:/{a=$2}
    END{print int(s/1024),int((m-a+1023)/1024)}' /proc/meminfo)
test_check Swap "$swap MiB active" test "$swap" -gt 0
if ((used>450)); then level=WARN; else level=PASS; fi
report MemUsed "$level" "$used MiB (threshold 450)"
# A GCE external address can be NATed to a private NIC. Inspect all non-loopback bindings.
listeners=$(ss -H -lntu)
extra=$(awk '$5 ~ /^127[.]|^\[::1\](%[^:]*)?:/ { next }
{
    port=$5; sub(/^.*:/,"",port)
    if ($1=="tcp") { if (port==22) next }
    if ($1=="udp") { if (port ~ /^(68|546)$/) next }
    print $1 "/" port
}' <<< "$listeners" | sort -u | paste -sd, -)
if [[ -n $extra ]]; then report Listeners WARN "$extra"; else report Listeners PASS 'No extra ports'; fi
agents=
if command -v docker >/dev/null; then agents=Docker
elif systemctl is-active --quiet docker.service; then agents=Docker; fi
if [[ -d /opt/google-cloud-ops-agent ]] || systemctl is-active --quiet google-cloud-ops-agent.service; then
    agents="${agents:+$agents }Ops Agent"
fi
if [[ -n $agents ]]; then report Agents WARN "$agents"; else report Agents PASS 'No Docker or Ops Agent'; fi
echo ISO_DONE
'@

function Invoke-HostProbe([string]$Address) {
    $encoded = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($hostProbe.Replace("`r",'')))
    $remote = "echo $encoded | base64 -d | sudo -n /bin/bash -s -- $TunnelUser"
    if ($AdminUser -and $AdminKeyPath) {
        if (-not $Address) { throw 'Native admin SSH requires a host address.' }
        $options = Get-SshOptions $AdminKeyPath
        $response = Invoke-SshCommand ($options + @("$AdminUser@$Address",$remote))
        if ($response.Code -ne 0) { throw "Admin SSH failed ($($response.Code)). $($response.Diagnostic.Trim())" }
        $result = $response.Output
    } elseif ($canUseVm) {
        $target = $Instance
        if ($AdminUser) { $target = "$AdminUser@$Instance" }
        $result = Invoke-Gcloud @('compute','ssh',$target,"--zone=$Zone","--command=$remote")
    } else {
        Add-Check Host SKIP 'Supply an admin user and key, or GCP project, zone and instance.'
        return
    }
    if ($result -notmatch '(?m)^ISO_DONE\r?$') { throw 'Incomplete host probe. Check the account and sudo -n.' }
    $start = $checks.Count
    foreach ($line in ($result -split '\r?\n')) {
        if ($line -match '^ISO\|(\w+)\|(PASS|WARN|FAIL)\|(.*)$') {
            Add-Check $Matches[1] $Matches[2] $Matches[3]
        }
    }
    $required = 'LoginShell','DropIn','SshdSyntax','SshdPolicy','Guard','GuardEnabled','GuardOrder',
                'GuardUid','BBR','Swap','MemUsed','Listeners','Agents'
    $group = $checks.GetRange($start, $checks.Count - $start)
    $missing = @($required | Where-Object { $group.Check -notcontains $_ })
    $detail = 'Host hardening and resource checks.'
    if ($missing.Count) { $detail = 'Missing host checks for ' + ($missing -join ', ') }
    Add-Check Host (Get-CheckStatus $group $required) $detail
}

function Get-ForwardPorts {
    # Hold all three reservations simultaneously to avoid reusing a port.
    $listeners = @()
    try {
        foreach ($n in 1..3) {
            $listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
            $listeners += $listener
            $listener.Start()
            $listener.LocalEndpoint.Port
        }
    } finally {
        foreach ($listener in $listeners) { $listener.Stop() }
    }
}

function Read-SshLine($Reader, $Clock, [int]$TimeoutMs) {
    $left = $TimeoutMs - [int]$Clock.ElapsedMilliseconds
    if ($left -le 0) { throw 'Timed out waiting for an SSH channel result.' }
    $read = $Reader.ReadLineAsync()
    if (-not $read.Wait($left)) { throw 'Timed out waiting for an SSH channel result.' }
    $line = $read.Result
    if ($null -eq $line) { throw 'SSH exited before the forwarding check completed.' }
    if ($line -match 'Host key verification failed|Permission denied \(|Address already in use|Could not resolve hostname') {
        throw $line
    }
    return $line
}

function Test-Forward($Reader, [int]$Port) {
    $tcp = [Net.Sockets.TcpClient]::new()
    try {
        $connect = $tcp.ConnectAsync([Net.IPAddress]::Loopback, $Port)
        if (-not $connect.Wait(5000)) { throw "Local TCP connect to $Port timed out." }

        # ssh accepts locally before the server connects. Correlate the port
        # and direct-tcpip channel, and require a remote open confirmation or
        # explicit refusal. No application data is sent to any destination.
        $clock = [Diagnostics.Stopwatch]::StartNew()
        $requested = $false
        $channel = $null
        while ($true) {
            $line = Read-SshLine $Reader $clock 5000
            if ($line -match "^debug1: Connection to port $Port forwarding to ") {
                $requested = $true
            } elseif ($requested -and $line -match '^debug1: channel (\d+): new \[?direct-tcpip\b') {
                $channel = $Matches[1]
            } elseif ($null -ne $channel) {
                if ($line -match "^debug2: channel ${channel}: open confirm ") { return 'OPEN' }
                if ($line -match "^channel ${channel}: open failed: (connect failed|administratively prohibited)") {
                    return 'REJECTED'
                }
            }
        }
    } finally {
        $tcp.Close()
    }
}

function Test-Tunnel([string]$Address) {
    if (-not $Address) { throw 'No SSH target for the tunnel tests.' }
    $start = $checks.Count
    $options = Get-SshOptions $TunnelKeyPath
    $target = "$TunnelUser@$Address"
    foreach ($kind in 'Command','Shell') {
        $cmd = $options + @('-v',$target)
        if ($kind -eq 'Command') { $cmd += 'true' }
        $session = Invoke-SshCommand $cmd
        $authenticated = $session.Diagnostic -match 'Authenticated to |Authentication succeeded'
        $refused = $session.Diagnostic -match 'open failed: administratively prohibited|(shell|exec) request failed'
        if ($session.Code -ne 0 -and $authenticated -and $refused) {
            Add-Check $kind PASS 'Session rejected after authentication.'
        } else {
            Add-Check $kind FAIL "No authenticated session rejection (exit $($session.Code)). Check host trust and key."
        }
    }

    $ports = @(Get-ForwardPorts)
    $tests = @(
        @{ Name = 'Public'; Destination = '1.1.1.1:443'; Expected = 'OPEN' }
        @{ Name = 'Metadata'; Destination = '169.254.169.254:80'; Expected = 'REJECTED' }
        @{ Name = 'Loopback'; Destination = '127.0.0.1:22'; Expected = 'REJECTED' }
    )
    $cmd = $options + @('-vv','-N','-o','ExitOnForwardFailure=yes')
    for ($i = 0; $i -lt $tests.Count; $i++) {
        $cmd += @('-L',"127.0.0.1:$($ports[$i]):$($tests[$i].Destination)")
    }
    $proc = $null
    try {
        $proc = Start-SshProcess ($cmd + @($target))
        $reader = $proc.StandardError
        $clock = [Diagnostics.Stopwatch]::StartNew()
        do { $line = Read-SshLine $reader $clock 15000 } until ($line -match '^debug1: Entering interactive session')
        for ($i = 0; $i -lt $tests.Count; $i++) {
            $test = $tests[$i]
            $state = Test-Forward $reader $ports[$i]
            $status = 'FAIL'
            if ($state -eq $test.Expected) { $status = 'PASS' }
            Add-Check $test.Name $status "$($test.Destination) $state (expected $($test.Expected))"
        }
    } finally {
        Stop-SshProcess $proc
    }
    $group = $checks.GetRange($start, $checks.Count - $start)
    Add-Check Tunnel (Get-CheckStatus $group @('Command','Shell','Public','Metadata','Loopback')) 'Session and forwarding checks.'
}

function Invoke-Verification {
    $address = $HostAddress
    if (-not $address -and ($TunnelKeyPath -or ($AdminUser -and $AdminKeyPath))) {
        try { $address = Get-InstanceAddress } catch { Add-Check Address FAIL $_.Exception.Message }
    }
    try { Invoke-HostProbe $address } catch { Add-Check Host FAIL $_.Exception.Message }
    if ($TunnelKeyPath) {
        try { Test-Tunnel $address } catch { Add-Check Tunnel FAIL $_.Exception.Message }
    } else {
        Add-Check Tunnel SKIP 'Supply -TunnelKeyPath for live forwarding checks.'
    }
}

function Add-Cost([string]$Item, [string]$Basis, $Amount, [double]$FreeTierCredit = 0) {
    if ($null -eq $Amount) {
        Add-Check Pricing WARN "Excluded from subtotal: $Item $Basis"
    } else {
        $Amount = [Math]::Round([double]$Amount, 6)
    }
    $costs.Add([pscustomobject]@{
        Item = $Item
        Basis = $Basis
        MonthlyUSD = $Amount
        FreeTierCreditUSD = [Math]::Round($FreeTierCredit, 6)
    })
}

function Get-Region($Resource) {
    if ($Resource.region) { return ($Resource.region -split '/')[-1] }
    return (($Resource.zone -split '/')[-1] -replace '-[a-z]$','')
}

# Linux, on-demand, 730 hours. Reference price tables:
# https://cloud.google.com/products/compute/pricing/general-purpose
# https://cloud.google.com/compute/disks-image-pricing
# https://cloud.google.com/vpc/network-pricing
# https://cloud.google.com/artifact-registry/pricing
# https://cloud.google.com/free/docs/free-cloud-features
function Measure-ComputeCost {
    $hours = 730
    $freeRegions = @('us-west1','us-central1','us-east1')
    $e2Scale = @{ 'e2-micro' = 1; 'e2-small' = 2; 'e2-medium' = 4 }
    $freeVm = 1
    $freeDisk = 30.0
    $vmAddresses = @{}
    $idle = 0
    foreach ($vm in $inventory.instances) {
        $region = Get-Region $vm
        $type = ($vm.machineType -split '/')[-1]
        $spot = $vm.scheduling.preemptible -or $vm.scheduling.provisioningModel -eq 'SPOT'
        $basis = "$($vm.name) $region $type $($vm.status)"
        $amount = $null
        $credit = 0
        if ($vm.status -in 'TERMINATED','STOPPED','SUSPENDED') {
            Add-Check StoppedVM WARN "$basis. Check retained disks and static IPs."
            $amount = 0
        } elseif ($vm.status -eq 'RUNNING' -and $e2Scale.ContainsKey($type) -and -not $spot) {
            $scale = $e2Scale[$type]
            if ($region -eq 'asia-east1') { $amount = 0.009698985 * $scale * $hours }
            if ($region -in $freeRegions) {
                $amount = 0.008376428 * $scale * $hours
                if ($type -eq 'e2-micro' -and $freeVm -gt 0) {
                    $credit = $amount
                    $amount = 0
                    $freeVm--
                    $basis += ' (Always Free)'
                }
            }
        }
        Add-Cost VM $basis $amount $credit
        foreach ($tag in $vm.tags.items) {
            if ($tag -in 'http-server','https-server') {
                Add-Check WebTag WARN "$($vm.name) has $tag. Check unnecessary web firewall exposure."
            }
        }
        foreach ($nic in $vm.networkInterfaces) {
            foreach ($access in $nic.accessConfigs) {
                if ($access.natIP) { $vmAddresses[$access.natIP] = $spot }
            }
        }
    }
    if ($inventory.ContainsKey('instances') -and !$inventory.instances) { Add-Cost VM 'No instances' 0 }

    foreach ($disk in $inventory.disks) {
        $region = Get-Region $disk
        $type = ($disk.type -split '/')[-1]
        $size = [double]$disk.sizeGb
        $basis = "$($disk.name) $region $size GiB $type"
        if (-not $disk.users) { Add-Check UnattachedDisk WARN $basis }
        $amount = $null
        $credit = 0
        if (($region -eq 'asia-east1' -or $region -in $freeRegions) -and $size -gt 0) {
            $rates = @{ 'pd-standard' = 0.04; 'pd-balanced' = 0.10; 'pd-ssd' = 0.17 }
            if ($rates.ContainsKey($type)) {
                if ($type -eq 'pd-standard' -and $region -in $freeRegions -and -not $disk.region) {
                    $freeSize = [Math]::Min($freeDisk, $size)
                    $freeDisk -= $freeSize
                    $size -= $freeSize
                    $credit = $freeSize * $rates[$type]
                    if ($freeSize -gt 0) { $basis += " ($freeSize GiB Always Free)" }
                }
                $amount = $size * $rates[$type]
                if ($disk.region) { $amount *= 2; $basis += ' regional' }
            }
        }
        Add-Cost Disk $basis $amount $credit
    }
    if ($inventory.ContainsKey('disks') -and !$inventory.disks) { Add-Cost Disk 'No disks' 0 }

    foreach ($ip in $inventory.addresses) {
        if ($ip.addressType -eq 'INTERNAL' -or $ip.ipVersion -eq 'IPV6' -or $ip.address -match ':') { continue }
        if ($ip.status -eq 'RESERVED') {
            $idle++
            Add-Check IdleIPv4 WARN ($ip.name + ' RESERVED external IPv4 ($7.30/mo)')
        } elseif ($ip.status -eq 'IN_USE' -and ($ip.users -match '/instances/')) {
            # Static addresses of stopped VMs can remain billable. Deduplicate
            # against the NAT addresses already collected from instance NICs.
            if ($ip.address -and -not $vmAddresses.ContainsKey($ip.address)) {
                $vmAddresses[$ip.address] = $false
            }
        }
    }
    $standard = @($vmAddresses.Values | Where-Object { -not $_ }).Count
    $spotCount = $vmAddresses.Count - $standard
    if ($inventory.ContainsKey('instances') -or $vmAddresses.Count) {
        Add-Cost IPv4 "$standard VM + $spotCount Spot in use" (($standard * 0.005 + $spotCount * 0.0025) * $hours)
    }
    if ($inventory.ContainsKey('addresses')) { Add-Cost IPv4 "$idle RESERVED unused" ($idle * 0.01 * $hours) }
}

function Measure-StorageCost {
    foreach ($policy in $inventory.'resource-policies') {
        if ($null -ne $policy.snapshotSchedulePolicy) {
            Add-Check SnapshotSchedule WARN "$($policy.name) can create recurring snapshots."
        }
    }
    $standardRates = @{ 'asia-east1'=0.05; 'us-west1'=0.05; 'us-central1'=0.05; 'us-east1'=0.05
                        asia=0.083; us=0.065; eu=0.075 }
    $archiveRates = @{ 'asia-east1'=0.022; 'us-west1'=0.019; 'us-central1'=0.019; 'us-east1'=0.0215
                       asia=0.031; us=0.024; eu=0.028 }
    foreach ($snap in $inventory.snapshots) {
        $place = [string]($snap.storageLocations | Select-Object -First 1)
        $rate = $standardRates[$place]
        if ($snap.snapshotType -eq 'ARCHIVE') { $rate = $archiveRates[$place] }
        $basis = "$($snap.name) $place $($snap.snapshotType)"
        $amount = $null
        if ($null -ne $snap.storageBytes -and $null -ne $rate) {
            $size = [double]$snap.storageBytes / 1GB
            $amount = $size * $rate
            $basis += (' {0:N3} GiB' -f $size)
        }
        Add-Check Snapshot WARN "Review retention of $basis"
        Add-Cost Snapshots $basis $amount
    }
    if ($inventory.ContainsKey('snapshots') -and !$inventory.snapshots) { Add-Cost Snapshots 'No snapshots' 0 }
    if ($inventory.ContainsKey('repositories')) {
        $size = 0.0
        foreach ($repo in $inventory.repositories) {
            # Protobuf JSON omits the zero value for empty repositories.
            $size += [double]$repo.sizeBytes / 1GB
        }
        $billable = [Math]::Max(0.0, ($size - 0.5))
        Add-Cost 'Artifact Registry' ('{0:N3} GiB reported, first 0.5 GiB free' -f $size) ($billable * 0.10) (($size - $billable) * 0.10)
    }
}

function Invoke-CostAudit {
    if ($SkipGcpChecks) { Add-Check CostAudit SKIP 'Disabled by -SkipGcpChecks.'; return }
    if (-not $Project) { Add-Check CostAudit FAIL 'Supply -Project to audit project resources.'; return }
    foreach ($resource in $resources) {
        try {
            $rows = @(Get-InventoryList $resource)
            $inventory[$resource] = $rows
            Add-Check $resource PASS "$($rows.Count) listed"
        } catch {
            $reason = $_.Exception.Message
            if ($resource -eq 'repositories' -and $reason -match '\bSERVICE_DISABLED\b|has not been used in project .* or it is disabled') {
                $inventory[$resource] = @()
                Add-Check $resource SKIP 'Artifact Registry API is disabled ($0).'
            } else {
                Add-Check $resource FAIL $reason
            }
        }
    }
    Measure-ComputeCost
    Measure-StorageCost
    $notes.Add('Project inventory at 730 h/month, USD list rates. Unknown items and failed queries are excluded. No tax, licenses, network usage or discounts included.')
    $notes.Add('Linux on-demand e2-micro, e2-small and e2-medium use 1x, 2x and 4x the hourly base of $0.009698985 in asia-east1 or $0.008376428 in us-west1, us-central1 and us-east1.')
    $notes.Add('Zonal pd-standard $0.04 and pd-balanced $0.10/GiB-month. VM IPv4 $0.005/h, idle static $0.01/h.')
    $notes.Add('Always Free covers one non-preemptible e2-micro month and 30 GiB-month zonal pd-standard across us-west1, us-central1 and us-east1. Actual VM hours depend on the calendar month.')
    $notes.Add('The two subtotals assume the shared billing account allowances, including 0.5 GiB Artifact Registry, are fully available or exhausted, respectively.')
    $notes.Add('With one e2-micro and one IPv4, asia-east1 costs $13.73/mo for 30 GiB balanced or $11.33/mo for 15 GiB standard. Eligible US 30 GiB standard costs $3.65/mo with free quota.')
    $notes.Add('Egress excluded. PREMIUM to mainland China starts at $0.23/GiB. STANDARD includes 200 GiB/month across regions per account, then regional rates.')
}

# Keep resource links intact for teardown. An absent collection means its
# query did not succeed, while an empty array means the query found no rows.
function Get-CompactInventory {
    $summary = [ordered]@{}
    if ($inventory.ContainsKey('instances')) {
        $summary.instances = @(foreach ($vm in $inventory.instances) {
            [pscustomobject]@{
                name = $vm.name
                zone = $vm.zone
                status = $vm.status
                disks = @($vm.disks | Select-Object source,autoDelete)
                tags = @($vm.tags.items | Where-Object { $_ })
            }
        })
    }
    if ($inventory.ContainsKey('disks')) {
        $summary.disks = @($inventory.disks | Select-Object name,zone,sizeGb,type,users,resourcePolicies)
    }
    if ($inventory.ContainsKey('addresses')) {
        $summary.addresses = @($inventory.addresses | Select-Object name,region,address,networkTier,status,users)
    }
    if ($inventory.ContainsKey('snapshots')) {
        $summary.snapshots = @($inventory.snapshots | Select-Object name,sourceDisk,storageBytes,storageLocations)
    }
    if ($inventory.ContainsKey('resource-policies')) {
        $summary.resourcePolicies = @($inventory.'resource-policies' | Select-Object name,region,@{
            Name = 'onSourceDiskDelete'
            Expression = { $_.snapshotSchedulePolicy.retentionPolicy.onSourceDiskDelete }
        })
    }
    return [pscustomobject]$summary
}

$verifyStatus = 'SKIP'
$costAuditStatus = 'SKIP'
$auditChecks = @()
if ($Mode -in 'Verify','All') {
    Invoke-Verification
    $verifyStatus = Get-CheckStatus $checks @('Host','Tunnel')
}
if ($Mode -in 'CostAudit','All') {
    $start = $checks.Count
    try { Invoke-CostAudit } catch { Add-Check CostAudit FAIL $_.Exception.Message }
    $auditChecks = $checks.GetRange($start, $checks.Count - $start)
    if (-not $SkipGcpChecks) { $costAuditStatus = Get-CheckStatus $auditChecks $resources }
}

$status = switch ($Mode) {
    'Verify' { $verifyStatus }
    'CostAudit' { $costAuditStatus }
    'All' {
        if ('FAIL' -in $verifyStatus,$costAuditStatus) { 'FAIL' }
        elseif ($verifyStatus -eq 'PASS' -and $costAuditStatus -eq 'PASS') { 'PASS' }
        else { 'WARN' }
    }
}
$subtotal = $null
$subtotalWithoutFreeTier = $null
$priced = @($costs | Where-Object { $null -ne $_.MonthlyUSD })
if ($priced.Count) {
    $sum = ($priced | Measure-Object MonthlyUSD -Sum).Sum
    $credits = ($priced | Measure-Object FreeTierCreditUSD -Sum).Sum
    $subtotal = [Math]::Round($sum, 2)
    $subtotalWithoutFreeTier = [Math]::Round($sum + $credits, 2)
}
if ($Json) {
    $unpriced = @($costs | Where-Object { $null -eq $_.MonthlyUSD } | Select-Object Item,Basis)
    $truncated = @($auditChecks | Where-Object { $_.Check -in $resources -and $_.Status -eq 'WARN' })
    $summary = $null
    if ($Mode -in 'CostAudit','All') { $summary = Get-CompactInventory }
    [pscustomobject]@{
        Mode = $Mode
        Status = $status
        VerifyStatus = $verifyStatus
        CostAuditStatus = $costAuditStatus
        Checks = $checks.ToArray()
        Inventory = $summary
        Costs = $costs.ToArray()
        PricingComplete = $costAuditStatus -in 'PASS','WARN' -and !$unpriced.Count -and !$truncated.Count
        UnpricedItems = $unpriced
        MonthlySubtotalUSD = $subtotal
        MonthlySubtotalWithoutFreeTierUSD = $subtotalWithoutFreeTier
        Notes = $notes.ToArray()
    } | ConvertTo-Json -Depth 8
} else {
    $checks | Format-Table Status,Check,Detail -AutoSize -Wrap | Out-String -Width 120
    if ($costs.Count) {
        'Monthly estimate (USD)'
        $costs | Format-Table Item,Basis,@{ Label='USD/mo'; Expression={
            if ($null -eq $_.MonthlyUSD) { 'unknown' } else { '{0:N2}' -f $_.MonthlyUSD }
        }; Alignment='Right' } -AutoSize -Wrap | Out-String -Width 120
        if ($null -ne $subtotal) {
            'Priced subtotal  ${0:N2}/mo' -f $subtotal
            'With shared free quotas exhausted  ${0:N2}/mo' -f $subtotalWithoutFreeTier
        }
    }
    $notes.ToArray()
    if ($Mode -in 'Verify','All') { "Verify  $verifyStatus" }
    if ($Mode -in 'CostAudit','All') { "CostAudit  $costAuditStatus" }
    "Overall  $status"
}
if ($status -eq 'FAIL') { exit 1 }
exit 0
