#requires -Version 5.1
# Run with powershell.exe -NoProfile -File .\test-export-proxy-config.ps1
# Offline integration tests. The only SSH client operation is config expansion (-G).
[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
if ($PSVersionTable.PSEdition -ne 'Desktop' -or $PSVersionTable.PSVersion.Major -ne 5) {
    throw 'Run this suite under Windows PowerShell 5.1 (powershell.exe).'
}

$utf8 = [Text.UTF8Encoding]::new($false, $true)
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User
$powerShellExe = Join-Path $PSHOME 'powershell.exe'
$sshExe = (Get-Command ssh.exe -CommandType Application | Select-Object -First 1).Source
$keygenExe = (Get-Command ssh-keygen.exe -CommandType Application | Select-Object -First 1).Source
$tempBase = [IO.Path]::GetFullPath($env:TEMP)
$root = Join-Path $tempBase ('iso-test-' + [guid]::NewGuid().ToString('N'))
$profileDir = "$root\profile"
$sshDir = "$profileDir\.ssh"
$skill = "$root\gcp-iso-tunnel"
$stub = "$root\gcloud.cmd"
$log = "$root\calls.log"
$junction = "$root\link"
$redirect = "$root\redirect"
$redirectLink = "$redirect\.ssh"
$profileLink = "$root\profile-link"
$jsonFields = @(
    'Status','Code','Mode','DryRun','Source','HostAddress','NetworkTier','SshPort',
    'TunnelUser','ProxyName','GroupName','SocksPort','SshHostAlias','Domains','DomainRuleType',
    'AntiLoopbackRule','HostKeyFingerprint','Files','Warnings','Preview','ErrorId','ErrorMessage'
)
$ip = '203.0.113.42'
$marker = '[REDACTED_PRIVATE_KEY]'
$profileName = 'gcp-iso-tunnel.yaml'
$group = 'GCP-Tunnel'
# The decorated fixture proxy name, split so the trace scan stays meaningful.
$decoratedName = 'offline-n' + 'ode'
$lanRules = @('IP-CIDR,127.0.0.0/8,DIRECT,no-resolve', 'IP-CIDR,10.0.0.0/8,DIRECT,no-resolve',
    'IP-CIDR,172.16.0.0/12,DIRECT,no-resolve', 'IP-CIDR,192.168.0.0/16,DIRECT,no-resolve',
    'IP-CIDR6,::1/128,DIRECT,no-resolve', 'IP-CIDR6,fc00::/7,DIRECT,no-resolve', 'IP-CIDR6,fe80::/10,DIRECT,no-resolve')
# Traces of the removed client-side program format. Built from fragments so
# that this suite does not match its own pattern.
$tracePattern = '(?i)\.j' + 's|n' + 'ode|\u5168\u5c40\u6269\u5c55|\u6269\u5c55\u811a\u672c|ma' + 'in\(|exclude-' + 'filter|include-' + 'all'
$secrets = @()
$cases = 0
$checks = 0

function Assert-Test([bool]$Condition, [string]$Message) {
    if (-not $Condition) { throw $Message }
    $script:checks++
}

function Test-Source([string]$File) {
    $tokens = $errors = $null
    $tree = [Management.Automation.Language.Parser]::ParseFile($File, [ref]$tokens, [ref]$errors)
    Assert-Test ($errors.Count -eq 0) "PowerShell 5.1 syntax error in $File"
    Assert-Test ([IO.File]::ReadAllText($File, $utf8) -cnotmatch '[^\x00-\x7f]') "Non-ASCII source in $File"
    Assert-Test ([IO.File]::ReadAllBytes($File)[0] -ne 0xef) "UTF-8 BOM in $File"
    # Inspect PowerShell tokens only. The verifier embeds a shell program in a here-string.
    $operators = @('&' + '&'; '|' + '|'; '?' + '?'; '?' + ':'; '?')
    foreach ($token in $tokens) {
        if ($token.Kind -notmatch 'String|Comment' -and $token.Text -in $operators) {
            throw "Unsupported operator in $File at line $($token.Extent.StartLineNumber)"
        }
    }
    $writers = $tree.FindAll({
        param($ast)
        if ($ast -is [Management.Automation.Language.FileRedirectionAst]) { return $true }
        if ($ast -is [Management.Automation.Language.CommandAst]) {
            return ($ast.GetCommandName() -split '\\')[-1] -in 'Set-Content','Add-Content','Out-File','sc','ac'
        }
    }, $true)
    Assert-Test ($writers.Count -eq 0) "Encoding-dependent file writer in $File"
}

function Assert-TierReject([scriptblock]$Action, [string]$Expected) {
    $message = $null
    try { $null = & $Action } catch { $message = $_.Exception.Message }
    Assert-Test ($message -ceq $Expected) "Expected SOP rejection: $Expected"
}

function Test-TierStates {
    Set-StrictMode -Version Latest
    $Instance = 'fixture'
    $Zone = 'test-a'
    $Region = 'test'
    $RegionLink = "offline/regions/$Region"
    $OldName = 'old'
    $NewName = 'new'
    $OldId = '123'
    $NewId = '456'
    $OldIp = '192.0.2.5'
    $NewIp = '192.0.2.6'
    $OldTier = 'PREMIUM'
    $TargetTier = 'STANDARD'
    $OldNic = 'test'
    $OldAccess = 'external'
    $addresses = @{}
    # The document's state checker can only read these local objects.
    function Get-TierData([string[]]$Query) {
        if (($Query -join ' ') -ceq "instances describe $Instance --zone=$Zone") { return $fixtureMachine }
        if ($Query.Count -eq 4 -and $Query[0] -ceq 'addresses' -and $Query[1] -ceq 'describe' -and
            $addresses.ContainsKey($Query[2]) -and $Query[3] -ceq "--region=$Region") {
            return $addresses[$Query[2]]
        }
        throw 'Unexpected offline query'
    }
    foreach ($state in 'O','D','N') {
        $nic = [pscustomobject]@{ name = $OldNic; accessConfigs = @() }
        $fixtureMachine = [pscustomobject]@{
            id = $VmId; selfLink = $VmLink; status = 'RUNNING'; networkInterfaces = @($nic)
        }
        foreach ($name in $OldName,$NewName) {
            $address = [ordered]@{
                id = $OldId; selfLink = "$RegionLink/addresses/$name"; region = $RegionLink
                addressType = 'EXTERNAL'; address = $OldIp; networkTier = $OldTier; status = 'RESERVED'
            }
            if ($name -eq $NewName) {
                $address.id = $NewId
                $address.address = $NewIp
                $address.networkTier = $TargetTier
                $address.users = @()
            }
            if (($state -eq 'O' -and $name -eq $OldName) -or ($state -eq 'N' -and $name -eq $NewName)) {
                $address.status = 'IN_USE'
                $address.users = @($VmLink)
                $nic.accessConfigs = @([pscustomobject]@{
                    name = $OldAccess; type = 'ONE_TO_ONE_NAT'
                    natIP = $address.address; networkTier = $address.networkTier
                })
            }
            $addresses[$name] = [pscustomobject]$address
        }
        Assert-TierState $state
        if ($state -eq 'D') {
            # Old users is omitted and new users is an empty array.
            $addresses.new.users = @($VmLink)
            Assert-TierReject { Assert-TierState D } 'Address is not free'
        } else {
            Assert-TierReject { Assert-TierState D } 'Still attached'
            # Mutate the expected values and all corresponding observed values together.
            # A simple equality check alone must not reject these fixtures.
            $addressError = 'Unexpected address identity, type, region, IP or tier'
            $originalIp = $NewIp
            foreach ($invalid in '999.0.0.9','10.2.1.5','192.0.2.05') {
                $NewIp = $addresses.new.address = $invalid
                if ($state -eq 'N') {
                    $nic.accessConfigs[0].natIP = $invalid
                    Assert-TierReject { Assert-TierState $state } 'Unexpected or non-restorable NAT configuration'
                } else {
                    Assert-TierReject { Assert-TierState $state } $addressError
                }
            }
            $NewIp = $addresses.new.address = $originalIp
            if ($state -eq 'N') { $nic.accessConfigs[0].natIP = $NewIp }
            $NewId = $addresses.new.id = '1234x'
            Assert-TierReject { Assert-TierState $state } $addressError
            $NewId = $addresses.new.id = '456'
            $OldId = $addresses.old.id = '123x'
            Assert-TierReject { Assert-TierState $state } $addressError
            $OldId = $addresses.old.id = '123'
            $VmId = $fixtureMachine.id = '1234x'
            Assert-TierReject { Assert-TierState $state } 'Unexpected VM identity, status or NIC count'
            $VmId = $fixtureMachine.id = '1234'
            Assert-TierState $state
        }
    }
    # Change property names without changing values. Include optional keys that
    # would otherwise disappear when a reader treats a near match as absent.
    foreach ($change in @(
        @($nic.accessConfigs[0], 'networkTier', 'NETWORKTIER'),
        @($fixtureMachine, 'status', 'STATUS'),
        @($fixtureMachine, 'id', 'ID'),
        @($addresses.new, 'address', 'ADDRESS'),
        @($addresses.new, 'networkTier', 'NETWORKTIER'),
        @($addresses.new, 'status', 'STATUS'),
        @($addresses.new, 'id', 'ID'),
        @($addresses.new, 'users', 'USERS'),
        @($addresses.old, 'users', 'USERS'),
        @($nic.accessConfigs[0], 'setPublicPtr', 'SETpublicPtr')
    )) {
        $obj, $correct, $wrong = $change
        $original = $obj.PSObject.Properties[$correct]
        $value = $false
        if ($null -ne $original) {
            $value = $original.Value
            $obj.PSObject.Properties.Remove($correct)
        } elseif ($correct -eq 'users') { $value = @($VmLink) }
        $obj.PSObject.Properties.Add([Management.Automation.PSNoteProperty]::new($wrong, $value))
        Assert-TierReject { Assert-TierState N } "Unexpected JSON property casing or control character: $correct"
        $obj.PSObject.Properties.Remove($wrong)
        if ($null -ne $original) { $obj.PSObject.Properties.Add($original) }
    }
    Assert-TierState N
    # A valid property appearing first must not hide a later near match.
    $driftName = 'access' + [char]0 + 'Configs'
    $nic.PSObject.Properties.Add([Management.Automation.PSNoteProperty]::new($driftName, @()))
    Assert-TierReject { Assert-TierState N } 'Unexpected JSON property casing or control character: accessConfigs'
    $nic.PSObject.Properties.Remove($driftName)
    Assert-TierState N
    $attached = $addresses.new
    Assert-TierAddress $attached $NewName $NewId $NewIp $TargetTier $true
    $attached.users = @('offline/instances/other')
    Assert-TierReject { Assert-TierState N } 'Unexpected address user'
    $attached.users = @()
    Assert-TierReject { Assert-TierState N } 'Unexpected address user'
    $attached.users = @($VmLink)
    $badTier = 'STAND' + [char]0 + 'ARD'
    $attached.networkTier = $badTier
    Assert-TierReject { Assert-TierState N } 'Unexpected address identity, type, region, IP or tier'
    $attached.networkTier = $TargetTier
    $nic.accessConfigs[0].networkTier = $badTier
    Assert-TierReject { Assert-TierState N } 'Unexpected or non-restorable NAT configuration'
    $nic.accessConfigs[0].networkTier = $TargetTier
    $nic.accessConfigs[0].type = 'ONE_TO_ONE_' + [char]0 + 'NAT'
    Assert-TierReject { Assert-TierState N } 'Expected exactly one external IPv4 access config'
}

function Test-ScanCapture($Statements) {
    # Run only S5's capture, filter and count check with a local native stub.
    foreach ($part in $Statements[0..2]) {
        $unexpected = $part.Find({
            param($element)
            if ($element -is [Management.Automation.Language.CommandAst]) {
                return $element.GetCommandName() -cnotin 'ssh-keyscan.exe','Where-Object'
            }
            return $element -is [Management.Automation.Language.InvokeMemberExpressionAst]
        }, $true)
        Assert-Test ($null -eq $unexpected) 'S5 capture has an unexpected command'
    }
    $capture = ($Statements[0..2] | ForEach-Object { $_.Extent.Text }) -join "`n"
    Assert-Test ($capture.Contains('ssh-keyscan.exe') -and $capture.Contains('$scanRc') -and
        $capture.Contains('$scan.Count')) 'S5 capture missing'
    $capture = $capture.Replace('ssh-keyscan.exe', '& "$PSScriptRoot\scan.cmd"')
    Write-Fixture "$root\scan.cmd" "@echo off`r`necho # fake banner 1>&2`r`necho %5 ssh-ed25519 fixture`r`nexit /b 0`r`n"
    $setup = @'
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$NewIp = '192.0.2.6'
'@
    $check = @'
if ($ErrorActionPreference -ne 'Stop' -or $scanRc -ne 0 -or $scan.Count -ne 1 -or
    $scan[0] -cne "$NewIp ssh-ed25519 fixture") { exit 92 }
exit 0
'@
    Write-Fixture "$root\capture.ps1" ($setup + "`n" + $capture + "`n" + $check)
    $outcome = Invoke-Offline $powerShellExe '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File .\capture.ps1'
    Assert-Test ($outcome.Code -eq 0 -and -not $outcome.Err) 'S5 stderr banner interrupted capture or error policy was lost'
}

function Test-VerifyGate($Statements, [string]$Helpers) {
    # Paste S5's verification gate statement by statement into one session, as
    # an interactive console continues after an error. A failed or missing
    # verifier must never reuse the previous PASS report.
    $first = -1
    for ($i = 0; $i -lt $Statements.Count; $i++) {
        if ($Statements[$i].Extent.Text -ceq '$report = $null') { $first = $i; break }
    }
    Assert-Test ($first -gt 2) 'S5 verification gate must reset its report'
    $gate = ($Statements[$first..($Statements.Count - 1)] | ForEach-Object { $_.Extent.Text }) -join "`n"
    Assert-Test ($gate.Contains('$global:LASTEXITCODE = -1') -and $gate.Contains('& $Verify -Mode Verify') -and
        $gate.Contains("'Mode') 'Verify'") -and $gate.Contains("'VerifyStatus') 'PASS'")) 'S5 verification gate incomplete'
    Write-Fixture "$root\gate.txt" $gate
    $fake = @'
[CmdletBinding()]
param([string]$Mode, [string]$HostAddress, [string]$AdminUser, [string]$AdminKeyPath,
      [string]$TunnelUser, [string]$TunnelKeyPath, [switch]$SkipGcpChecks, [switch]$Json)
if ($Mode -cne 'Verify' -or $HostAddress -cne '192.0.2.6' -or -not $SkipGcpChecks -or -not $Json) { exit 3 }
'@
    Write-Fixture "$root\verify-pass.ps1" ($fake + "`n'{`"Mode`":`"Verify`",`"VerifyStatus`":`"PASS`"}'`nexit 0`n")
    Write-Fixture "$root\verify-mode.ps1" ($fake + "`n'{`"Mode`":`"All`",`"VerifyStatus`":`"PASS`"}'`nexit 0`n")
    Write-Fixture "$root\verify-throw.ps1" ($fake + "`nthrow 'synthetic abort'`n")
    $session = @'
$CheckIp = '192.0.2.6'; $AdminUser = 'admin'; $AdminKey = 'admin-key'
$TunnelUser = 'iso-tunnel'; $TunnelKey = 'tunnel-key'
$pasted = [Management.Automation.Language.Parser]::ParseInput(
    [IO.File]::ReadAllText("$PSScriptRoot\gate.txt"), [ref]$null, [ref]$null).EndBlock.Statements
$runs = @(
    @('verify-pass.ps1', ''), @('verify-missing.ps1', 'Verification did not start or aborted'),
    @('verify-pass.ps1', ''), @('verify-throw.ps1', 'Verification did not start or aborted'),
    @('verify-pass.ps1', ''), @('verify-mode.ps1', 'Host and Tunnel must both pass'))
$step = 0
foreach ($run in $runs) {
    $step++
    $Verify = "$PSScriptRoot\" + $run[0]
    # The interactive scope is global; ssh-keygen -F just left 0 behind.
    $global:LASTEXITCODE = 0
    $seen = @()
    $lastFailed = $false
    foreach ($statement in $pasted) {
        $lastFailed = $false
        try { . ([scriptblock]::Create($statement.Extent.Text)) }
        catch { $seen += $_.Exception.Message; $lastFailed = $true }
    }
    if (-not $run[1]) {
        if ($seen.Count -ne 0 -or $verifyRc -ne 0 -or $check.VerifyStatus -cne 'PASS') { exit (90 + $step) }
    } elseif ($seen.Count -eq 0 -or $seen[0] -cne $run[1] -or -not $lastFailed -or
        ($run[0] -cne 'verify-mode.ps1' -and ($null -ne $report -or $null -ne $check))) {
        exit (90 + $step)
    }
}
exit 0
'@
    Write-Fixture "$root\gate.ps1" ($Helpers + "`n" + $session)
    $outcome = Invoke-Offline $powerShellExe '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File .\gate.ps1'
    Assert-Test ($outcome.Code -eq 0 -and -not $outcome.Err) "S5 verification gate reused a stale PASS or rejected a valid one ($($outcome.Code))"
}

function Test-TierDocumentation {
    Set-StrictMode -Version Latest
    $doc = [IO.File]::ReadAllText("$PSScriptRoot\..\SKILL.md", $utf8)
    $section = [regex]::Match($doc, '(?ms)^### 2\.5C\s.*?(?=^### 2\.6\s)').Value
    $blocks = [regex]::Matches($section, '(?ms)^```powershell[ \t]*\r?\n(.*?)^```[ \t]*\r?$')
    Assert-Test ($blocks.Count -ge 7) 'SOP 2.5C missing steps'
    $helpers = @{}
    $localNames = @('Test-TierText','Get-TierList','Get-TierNic','Get-TierNat','Get-TierAddress','Assert-TierAddress','Assert-TierState')
    $localNames += 'Get-TierProperty','Get-TierString','Test-TierDecimalId','Test-TierPublicIPv4'
    $readOnlyCalls = @('$ip.ToString()', '$ip.GetAddressBytes()', '[Net.IPAddress]::TryParse($Address, [ref]$ip)',
        '$prop.Name.Replace([string][char]0, '''')')
    $scanBlock = $null
    foreach ($block in $blocks) {
        $tokens = $errors = $null
        $ast = [Management.Automation.Language.Parser]::ParseInput($block.Groups[1].Value, [ref]$tokens, [ref]$errors)
        Assert-Test ($errors.Count -eq 0) 'SOP 2.5C syntax error'
        if ($block.Groups[1].Value.Contains('ssh-keyscan.exe')) { $scanBlock = $ast.EndBlock.Statements }
        foreach ($statement in $ast.EndBlock.Statements) {
            if ($statement -is [Management.Automation.Language.FunctionDefinitionAst] -and
                $statement.Name -cin $localNames) {
                $helpers[$statement.Name] = $statement
            }
        }
    }
    Assert-Test ($helpers.Count -eq $localNames.Count) 'SOP 2.5C helper missing'
    foreach ($definition in $helpers.Values) {
        $unexpected = $definition.Find({
            param($element)
            if ($element -is [Management.Automation.Language.CommandAst]) {
                return $element.GetCommandName() -cnotin ($localNames + 'Get-TierData')
            }
            return $element -is [Management.Automation.Language.InvokeMemberExpressionAst] -and
                $element.Extent.Text -cnotin $readOnlyCalls -and
                -not $element.Extent.Text.StartsWith('[string]::Equals(')
        }, $true)
        Assert-Test ($null -eq $unexpected) 'SOP helper contains a nonlocal operation'
        . ([scriptblock]::Create($definition.Extent.Text))
    }
    $VmId = '1234'
    $VmLink = 'offline/instances/fixture'
    foreach ($json in '{"name":"test"}','{"name":"test","accessConfigs":[]}') {
        $machine = [pscustomobject]@{
            id = $VmId; selfLink = $VmLink; status = 'RUNNING'
            networkInterfaces = @((ConvertFrom-Json -InputObject $json))
        }
        $nic = Get-TierNic $machine
        Assert-Test ($nic.name -ceq 'test' -and @(Get-TierNat $nic).Count -eq 0) 'SOP detached NIC failed'
    }
    $bound = ConvertFrom-Json '{"accessConfigs":[{"name":"test","type":"ONE_TO_ONE_NAT","natIP":"203.0.113.42","networkTier":"STANDARD"}]}'
    Assert-Test ((Get-TierNat $bound).natIP -ceq $ip) 'SOP attached NIC failed'
    Test-TierStates
    Assert-Test ($null -ne $scanBlock) 'SOP S5 keyscan block missing'
    Test-ScanCapture $scanBlock
    # Only ASCII helpers: powershell.exe -File reads a BOM-less script as ANSI.
    Test-VerifyGate $scanBlock (@('Test-TierText','Get-TierProperty','Get-TierString' |
        ForEach-Object { $helpers[$_].Extent.Text }) -join "`n")

    # Evidence must be tied to the VM, reboot and config in the introduction, S0, S1 and S6.
    $steps = [regex]::Split($section, '(?m)^\*\*S[0-6]\s')
    Assert-Test ($steps.Count -eq 8) 'Missing SOP 2.5C stage'
    $detach = [regex]::Match($steps[4], '(?ms)^```powershell\s+(.*?)^```').Groups[1].Value
    $guard = '^\s*if\s*\(-not \(Test-TierPublicIPv4 \$NewIp\) -or -not \(Test-TierDecimalId \$NewId\) -or\s+' +
        '\(Test-TierText \$NewIp \$OldIp\) -or \(Test-TierText \$NewId \$OldId\)\)\s*\{\s*throw [^}]+\}\s+' +
        'Assert-TierState O\s+gcloud compute instances delete-access-config\s'
    Assert-Test ($detach -cmatch $guard) 'S3 must validate the new IP and ID and confirm O before detachment'
    foreach ($index in 0,1,2,7) {
        foreach ($anchor in 'VerifyStatus == PASS','\u4f18\u96c5\u91cd\u542f\u8bb0\u5f55','\u914d\u7f6e\u7248\u672c','\u6388\u6743') {
            Assert-Test ($steps[$index] -cmatch $anchor) "SOP reboot evidence missing in part $index"
        }
    }
    foreach ($anchor in '\u4e25\u7981\u81ea\u4e3b\u91cd\u542f','\u4e25\u7981\u4ec5\u51ed\u6587\u4ef6 .mtime. \u63a8\u5bfc','\u91cd\u542f\u987b\u665a\u4e8e\u6700\u8fd1\u4e00\u6b21','iso-tunnel-guard\.service',
        'nftables','/swapfile','BBR','sudo sync &{2} sudo systemctl reboot','\u7981\u6b62 .instances reset.') {
        Assert-Test ($steps[1] -cmatch $anchor) 'SOP S0 persistence or authorization evidence missing'
    }
    Assert-Test ([regex]::Matches($doc, '(?m)MemUsed > 450 MiB.*WARN').Count -ge 2 -and
        $doc -cmatch 'MemUsed.*< 450 MiB') 'Memory target or WARN threshold missing'
}

function Write-Fixture([string]$Path, [string]$Value) {
    [IO.File]::WriteAllText($Path, $Value, $utf8)
}

function Read-Artifact([string]$Path) {
    $value = $utf8.GetString([IO.File]::ReadAllBytes($Path))
    Assert-Test ($value.Length -gt 0 -and $value[0] -ne [char]0xfeff -and
        -not $value.Contains("`r") -and $value.EndsWith("`n")) "Expected LF and no BOM in $Path"
    return $value
}

function Invoke-Offline([string]$Program, [string]$Arguments, [hashtable]$Variables = @{}) {
    $start = [Diagnostics.ProcessStartInfo]::new()
    $start.FileName = $Program
    $start.Arguments = $Arguments
    $start.WorkingDirectory = $root
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.RedirectStandardInput = $true
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    $vars = $start.EnvironmentVariables
    $vars['PATH'] = "$root;$PSHOME;$env:SystemRoot\System32;$([IO.Path]::GetDirectoryName($keygenExe))"
    $vars['PSModulePath'] = "$PSHOME\Modules"
    $vars['HOME'] = $vars['USERPROFILE'] = $profileDir
    $vars['ISO_FOLDER_PROFILE'] = $profileDir
    $vars.Remove('ISO_EMPTY_PROFILE')
    $vars.Remove('ISO_FIXTURE')
    $vars.Remove('DIRCMD')
    $vars['HOMEDRIVE'] = $profileDir.Substring(0,2)
    $vars['HOMEPATH'] = $profileDir.Substring(2)
    $vars['TEMP'] = $vars['TMP'] = "$root\tmp"
    $vars['APPDATA'] = $vars['LOCALAPPDATA'] = "$root\appdata"
    $vars['CLOUDSDK_CONFIG'] = "$root\cloud"
    $vars['CLOUDSDK_METRICS_REQUEST_ATTRIBUTION'] = 'before-test'
    foreach ($name in 'SSH_AUTH_SOCK','SSH_ASKPASS','GOOGLE_APPLICATION_CREDENTIALS') {
        $vars.Remove($name)
    }
    foreach ($name in $Variables.Keys) { $vars[$name] = $Variables[$name] }
    $process = [Diagnostics.Process]::Start($start)
    try {
        $process.StandardInput.Close()
        $stdout = $process.StandardOutput.ReadToEndAsync()
        $stderr = $process.StandardError.ReadToEndAsync()
        if (-not $process.WaitForExit(30000)) {
            $process.Kill()
            $process.WaitForExit()
            throw "Timeout running $Program"
        }
        return [pscustomobject]@{ Code = $process.ExitCode; Out = $stdout.Result; Err = $stderr.Result }
    } finally { $process.Dispose() }
}

function Invoke-KeyTool([string]$Arguments) {
    $response = Invoke-Offline $keygenExe $Arguments
    Assert-Test ($response.Code -eq 0) "ssh-keygen fixture failed ($Arguments)"
    return $response.Out
}

function Assert-Redaction([string]$Value, [string]$Label) {
    foreach ($fragment in $secrets) {
        if ($Value.Contains($fragment)) { throw "$Label leaked synthetic private key material" }
    }
}

function Invoke-Case([string]$Label, [hashtable]$Options, [int]$Expected = 0,
                     [switch]$Cloud, [switch]$TextOnly, [hashtable]$Environment = @{}) {
    $parameters = $Options.Clone()
    if (-not $TextOnly) { $parameters['Json'] = $true }
    $parameters.GcloudPath = $stub
    if ([IO.File]::Exists($log)) { [IO.File]::Delete($log) }
    $payload = ConvertTo-Json -InputObject $parameters -Depth 5 -Compress
    $variables = $Environment + @{ ISO_TEST_PARAMS = $payload }
    $response = Invoke-Offline $powerShellExe '-NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File .\run.ps1' $variables
    Assert-Redaction $response.Out $Label
    Assert-Redaction $response.Err $Label
    Assert-Test (-not ($response.Out + $response.Err).Contains('-----BEGIN')) "$Label printed a PEM boundary"
    Assert-Test ($response.Code -eq $Expected) "$Label expected exit $Expected, got $($response.Code)"
    Assert-Test ([string]::IsNullOrWhiteSpace($response.Err)) "$Label unexpected stderr"
    $text = $response.Out.Trim()
    $status = 'ERROR'
    if ($Expected -eq 0) {
        $status = 'WRITTEN'
        if ($parameters['DryRun'] -or -not $parameters.ContainsKey('OutputDirectory')) { $status = 'PREVIEW' }
    }
    if ($TextOnly) {
        Assert-Test ($text -cmatch "(?m)^$status  (Socks5|MihomoSsh)  ") "$Label missing text status"
        $result = $text
    } else {
        Assert-Test ($text -cmatch '\A\{.*\}\z') "$Label expected a single JSON object"
        Assert-Test (-not $text.Contains('PSPath')) "$Label leaked PowerShell metadata"
        try { $result = ConvertFrom-Json -InputObject $text }
        catch { throw "$Label malformed JSON" }
        Assert-Redaction (ConvertTo-Json -InputObject $result -Depth 10 -Compress) $Label
        $names = @($result.PSObject.Properties.Name)
        Assert-Test ($names.Count -eq 22 -and $jsonFields.Count -eq 22 -and
            @($jsonFields | Where-Object { $_ -cnotin $names }).Count -eq 0) "$Label incorrect JSON fields"
        foreach ($field in 'Domains','Files','Warnings') {
            Assert-Test ($result.$field -is [array]) "$Label JSON $field must be an array"
        }
        Assert-Test ($result.DryRun -is [bool] -and $result.DryRun -eq [bool]$parameters['DryRun']) "$Label incorrect DryRun"
        Assert-Test ($result.Code -is [int] -and $result.Code -eq $Expected) "$Label incorrect JSON Code"
        Assert-Test ($result.Status -ceq $status) "$Label incorrect JSON Status"
        Assert-Test ($result.GroupName -ceq $group) "$Label incorrect JSON GroupName"
    }
    if ($Cloud) {
        $calls = [IO.File]::ReadAllLines($log)
        Assert-Test ($calls.Count -eq 1 -and $calls[0] -ceq 'gcp-iso-tunnel compute instances describe mock-vm --zone=test-zone --project=test-project --quiet --format=json') "$Label bad gcloud invocation or attribution"
    } else {
        Assert-Test (-not [IO.File]::Exists($log)) "$Label unexpectedly called gcloud"
    }
    $script:cases++
    return $result
}

function Assert-Private([string]$Path) {
    $acl = Get-Acl -LiteralPath $Path
    $type = [Security.Principal.SecurityIdentifier]
    $rules = $acl.GetAccessRules($true, $true, $type)
    $inheritance = [Security.AccessControl.InheritanceFlags]::None
    if ([IO.Directory]::Exists($Path)) {
        $inheritance = [Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit'
    }
    Assert-Test ($acl.AreAccessRulesProtected -and $acl.GetOwner($type).Equals($sid) -and
        $rules.Count -eq 1 -and $rules[0].IdentityReference.Equals($sid) -and
        -not $rules[0].IsInherited -and $rules[0].AccessControlType -eq 'Allow' -and
        $rules[0].InheritanceFlags -eq $inheritance -and $rules[0].PropagationFlags -eq 'None' -and
        $rules[0].FileSystemRights -eq 'FullControl') "Invalid private ACL on $Path"
}

function Test-DeniedBoundary([hashtable]$Options) {
    $denied = "$root\denied-profile"
    $boundary = "$denied\.ssh"
    [void][IO.Directory]::CreateDirectory($boundary)
    $tool = "$env:SystemRoot\System32\icacls.exe"
    # Establish the auto-inheritance flags before snapshotting both DACLs.
    $baseline = Invoke-Offline $tool ('"{0}" /inheritance:e /t' -f $denied)
    Assert-Test ($baseline.Code -eq 0) 'Cannot initialize ACL fixture'
    $before = [IO.Directory]::GetAccessControl($denied)
    $sections = [Security.AccessControl.AccessControlSections]::Access
    $saved = $before.GetSecurityDescriptorSddlForm($sections)
    $childSaved = [IO.Directory]::GetAccessControl($boundary).GetSecurityDescriptorSddlForm($sections)
    try {
        # Deny directory enumeration and attribute reads on both parent and child.
        $deny = Invoke-Offline $tool ('"{0}" /deny "*{1}:(OI)(CI)(RD,RA)"' -f $denied, $sid.Value)
        Assert-Test ($deny.Code -eq 0) 'Cannot set temporary deny ACL'
        $blocked = $false
        try { $null = [IO.File]::GetAttributes($boundary) }
        catch [UnauthorizedAccessException] { $blocked = $true }
        Assert-Test $blocked 'Fixture did not raise UnauthorizedAccessException'
        $result = Invoke-Case 'unreadable SSH boundary' $Options 5 -Environment @{ HOME = $denied }
        Assert-Test ($result.ErrorId -ceq 'UnsafePath' -and
            -not (Test-Path -LiteralPath $Options.OutputDirectory)) 'Unreadable boundary failed open'
    } finally {
        $restore = Invoke-Offline $tool ('"{0}" /remove:d "*{1}"' -f $denied, $sid.Value)
        if ($restore.Code -ne 0 -or [IO.Directory]::GetAccessControl($denied).GetSecurityDescriptorSddlForm($sections) -cne $saved) {
            $before.SetSecurityDescriptorSddlForm($saved, $sections)
            [IO.Directory]::SetAccessControl($denied, $before)
        }
        Assert-Test ([IO.Directory]::GetAccessControl($denied).GetSecurityDescriptorSddlForm($sections) -ceq $saved -and
            [IO.Directory]::GetAccessControl($boundary).GetSecurityDescriptorSddlForm($sections) -ceq $childSaved -and
            [bool]([IO.File]::GetAttributes($boundary) -band [IO.FileAttributes]::Directory)) 'Deny ACL not restored'
        [IO.Directory]::Delete($boundary)
        [IO.Directory]::Delete($denied)
    }
    Assert-Test (-not (Test-Path -LiteralPath $denied)) 'Deny fixture survived cleanup'
}

function ConvertFrom-YamlQuoted([string]$Raw) {
    # Decode each escape exactly once, left to right.
    return [regex]::Replace($Raw, '\\([\\"n])', {
        param($escape)
        if ($escape.Groups[1].Value -ceq 'n') { return "`n" }
        return $escape.Groups[1].Value
    })
}

# Strict line whitelist for the exporter's YAML subset. Anything else fails.
function ConvertFrom-IsoProfileYaml([string]$Text) {
    if ($Text -cnotmatch '\A[\x0a\x20-\x7e]+\z' -or -not $Text.EndsWith("`n") -or $Text.EndsWith("`n`n")) {
        throw 'Profile YAML has a BOM, CR, tab, non-ASCII byte or missing final LF'
    }
    $q = '"((?:[\x20\x21\x23-\x5b\x5d-\x7e]|\\[\\"n])*)"'
    $sections = [ordered]@{}
    $section = $null
    $current = $null
    $listKey = $null
    foreach ($line in $Text.Substring(0, $Text.Length - 1).Split([char]10)) {
        if ($line -cmatch '\A# [\x20-\x7e]*\z') {
            if ($null -ne $section) { throw 'Comment after the first section' }
            continue
        }
        if ($line -cmatch '\A(proxies|proxy-groups|rules):\z') {
            $section = $Matches[1]
            if ($sections.Contains($section)) { throw "Duplicate section $section" }
            $sections[$section] = [Collections.Generic.List[object]]::new()
            $current = $listKey = $null
            continue
        }
        if ($line -cmatch ('\A  - name: ' + $q + '\z')) {
            if ($section -cnotin 'proxies','proxy-groups') { throw 'Mapping item outside proxies or groups' }
            $current = [ordered]@{ name = ConvertFrom-YamlQuoted $Matches[1] }
            $sections[$section].Add($current)
            $listKey = $null
            continue
        }
        if ($line -cmatch ('\A    ([a-z][a-z-]*): (' + $q + '|[1-9][0-9]{0,4}|false)\z')) {
            $key = $Matches[1]
            $raw = $Matches[2]
            if ($null -eq $current -or $current.Contains($key)) { throw "Unexpected or duplicate key $key" }
            if ($raw.StartsWith('"')) { $current[$key] = ConvertFrom-YamlQuoted $Matches[3] }
            elseif ($raw -ceq 'false') { $current[$key] = $false }
            else { $current[$key] = [int]$raw }
            $listKey = $null
            continue
        }
        if ($line -cmatch '\A    (proxies|host-key|host-key-algorithms):\z') {
            $key = $Matches[1]
            if ($null -eq $current -or $current.Contains($key)) { throw "Unexpected or duplicate list $key" }
            $current[$key] = [Collections.Generic.List[string]]::new()
            $listKey = $key
            continue
        }
        if ($line -cmatch ('\A      - ' + $q + '\z')) {
            if ($null -eq $listKey) { throw 'Sequence item without a list' }
            $current[$listKey].Add((ConvertFrom-YamlQuoted $Matches[1]))
            continue
        }
        if ($line -cmatch ('\A  - ' + $q + '\z')) {
            if ($section -cne 'rules') { throw 'Scalar item outside rules' }
            $sections[$section].Add((ConvertFrom-YamlQuoted $Matches[1]))
            continue
        }
        throw 'Unknown YAML line'
    }
    if ((@($sections.Keys) -join ',') -cne 'proxies,proxy-groups,rules') { throw 'Missing or misordered sections' }
    return [pscustomobject]@{
        Proxies = $sections['proxies'].ToArray()
        Groups = $sections['proxy-groups'].ToArray()
        Rules = [string[]]$sections['rules'].ToArray()
    }
}

function Test-YamlParser {
    $valid = "# c`nproxies:`n  - name: `"n`"`n    port: 1`n    udp: false`nproxy-groups:`n  - name: `"g`"`n    proxies:`n      - `"a\\b\`"c\n`"`nrules:`n  - `"MATCH,DIRECT`"`n"
    $parsed = ConvertFrom-IsoProfileYaml $valid
    Assert-Test ($parsed.Groups[0]['proxies'][0] -ceq ('a\b"c' + "`n") -and $parsed.Proxies[0]['port'] -eq 1 -and
        $parsed.Proxies[0]['udp'] -is [bool] -and $parsed.Rules.Count -eq 1) 'YAML parser rejected or misread a valid profile'
    $invalid = @(
        $valid.TrimEnd([char]10), ([string][char]0xfeff + $valid), $valid.Replace("`n", "`r`n"),
        $valid.Replace('    port', "`tport"), ($valid + "`n"), $valid.Replace('udp: false', 'udp: no'),
        $valid.Replace('    port: 1', "    port: 1`n    port: 2"), $valid.Replace('# c', 'foo: bar'),
        $valid.Replace('"n"', '"n\t"'), $valid.Replace('"n"', '"n" # x'), $valid.Replace('"n"', 'n'),
        $valid.Replace('rules:', "rules:`nrules:"), $valid.Replace("    port: 1`n", "    port: 01`n"),
        $valid.Replace('  - "MATCH', '    - "MATCH'), $valid.Replace('"n"', ('"' + [char]0xe9 + '"'))
    )
    foreach ($text in $invalid) {
        $rejected = $false
        try { $null = ConvertFrom-IsoProfileYaml $text } catch { $rejected = $true }
        Assert-Test $rejected 'YAML parser accepted a malformed profile'
    }
}

function Test-ProfileText([string]$Text, [string]$Kind, [switch]$Redacted) {
    if ($Kind -cne 'ssh' -or $Redacted) {
        # Only a published MihomoSsh profile may carry the synthetic key.
        Assert-Redaction $Text "Profile $Kind"
        Assert-Test (-not $Text.Contains('-----BEGIN')) "Profile $Kind contains a PEM"
    }
    $parsed = ConvertFrom-IsoProfileYaml $Text
    $name = 'gcp-iso-tunnel'
    $ruleType = 'DOMAIN-SUFFIX'
    $domains = @()
    switch -CaseSensitive ($Kind) {
        'decorated' { $name = $decoratedName; $domains = @('example.org') }
        'DOMAIN-SUFFIX' { $domains = @('example.org', 'api.example.net') }
        'DOMAIN' { $ruleType = 'DOMAIN'; $domains = @('example.org', 'api.example.net') }
    }
    Assert-Test ($parsed.Proxies.Count -eq 1 -and $parsed.Groups.Count -eq 1) "Profile $Kind must have one proxy and one group"
    $proxy = $parsed.Proxies[0]
    Assert-Test ($proxy['name'] -ceq $name -and $proxy['udp'] -is [bool] -and -not $proxy['udp']) "Profile $Kind proxy name or udp"
    if ($Kind -ceq 'ssh') {
        Assert-Test ((@($proxy.Keys) -join ',') -ceq 'name,type,server,port,username,private-key,host-key,host-key-algorithms,udp' -and
            $proxy['type'] -ceq 'ssh' -and $proxy['server'] -ceq $ip -and $proxy['port'] -is [int] -and
            $proxy['port'] -eq 2222 -and $proxy['username'] -ceq 'iso-tunnel') "Profile $Kind SSH fields"
        $expectedKey = $marker
        if (-not $Redacted) { $expectedKey = [IO.File]::ReadAllText($key).Replace("`r`n", "`n").TrimEnd() + "`n" }
        Assert-Test ($proxy['private-key'] -ceq $expectedKey) "Profile $Kind private key"
        $pin = ($serverKey -split '\s+')[0..1] -join ' '
        Assert-Test ($proxy['host-key'].Count -eq 1 -and $proxy['host-key'][0] -ceq $pin -and
            $proxy['host-key-algorithms'].Count -eq 1 -and $proxy['host-key-algorithms'][0] -ceq 'ssh-ed25519') "Profile $Kind host pin"
    } else {
        Assert-Test ((@($proxy.Keys) -join ',') -ceq 'name,type,server,port,udp' -and $proxy['type'] -ceq 'socks5' -and
            $proxy['server'] -ceq '127.0.0.1' -and $proxy['port'] -is [int] -and $proxy['port'] -eq 10808) "Profile $Kind SOCKS fields"
    }
    $selector = $parsed.Groups[0]
    Assert-Test ((@($selector.Keys) -join ',') -ceq 'name,type,proxies' -and $selector['name'] -ceq $group -and
        $selector['type'] -ceq 'select' -and $selector['proxies'].Count -eq 2 -and
        $selector['proxies'][0] -ceq $name -and $selector['proxies'][1] -ceq 'DIRECT') "Profile $Kind group"
    $rules = $parsed.Rules
    Assert-Test ($rules[0] -ceq "IP-CIDR,$ip/32,DIRECT,no-resolve") "Profile $Kind must start with the anti-loopback rule"
    Assert-Test ((@($rules[1..7]) -join ';') -ceq ($lanRules -join ';')) "Profile $Kind LAN rules"
    Assert-Test (@($rules | Where-Object { $_.StartsWith('MATCH,') }).Count -eq 1 -and
        $rules[-1].StartsWith('MATCH,')) "Profile $Kind must end with exactly one MATCH"
    $expected = @("IP-CIDR,$ip/32,DIRECT,no-resolve") + $lanRules
    if ($domains.Count) {
        foreach ($domain in $domains) { $expected += "$ruleType,$domain,$group" }
        $expected += 'MATCH,DIRECT'
        Assert-Test (@($rules | Where-Object { $_.StartsWith('GEOIP,') }).Count -eq 0) "Profile $Kind GEOIP with domains"
    } else {
        $expected += 'GEOIP,CN,DIRECT', "MATCH,$group"
    }
    Assert-Test ((@($rules) -join ';') -ceq ($expected -join ';')) "Profile $Kind rule list"
}

function Test-ProfileYaml([string]$File, [string]$Kind) {
    Test-ProfileText (Read-Artifact $File) $Kind
}

try {
    [void][IO.Directory]::CreateDirectory($root)
    foreach ($path in "$skill\scripts", $sshDir, "$root\tmp", "$root\appdata", "$root\cloud") {
        [void][IO.Directory]::CreateDirectory($path)
    }
    # Running the exact bytes under a fake skill root exercises PSScriptRoot safely.
    foreach ($name in 'export-proxy-config.ps1','verify-iso-tunnel.ps1') {
        [IO.File]::Copy("$PSScriptRoot\$name", "$skill\scripts\$name")
        Test-Source "$skill\scripts\$name"
    }
    Test-Source $PSCommandPath
    foreach ($file in "$skill\scripts\export-proxy-config.ps1", $PSCommandPath) {
        Assert-Test (-not [IO.File]::ReadAllText($file, $utf8).Contains("`r")) "CR line ending in $file"
    }
    foreach ($file in "$skill\scripts\export-proxy-config.ps1", $PSCommandPath, "$PSScriptRoot\..\SKILL.md") {
        Assert-Test ([IO.File]::ReadAllText($file, $utf8) -cnotmatch $tracePattern) "Removed profile format trace in $file"
    }
    Test-YamlParser
    Write-Output 'PASS  Windows PowerShell 5.1 static checks, trace scan and strict YAML parser'
    Test-TierDocumentation
    Write-Output 'PASS  SOP 2.5C StrictMode O/D/N and address helpers, S5 capture and stale-PASS gate, reboot and memory thresholds'

    # Pass arguments as data, preserving arrays, quote characters and embedded newlines.
    Write-Fixture "$root\run.ps1" @'
# Windows can resolve the registered profile independently of USERPROFILE.
# Shadow only its lookup in this disposable process, leaving the exporter intact.
class Environment {
    static [string] GetFolderPath([string]$folder) {
        if ($folder -eq 'UserProfile') { return $env:ISO_FOLDER_PROFILE }
        return [System.Environment]::GetFolderPath($folder)
    }
}
$ErrorActionPreference = 'Stop'
Set-Variable -Name HOME -Scope Global -Force -Value $env:HOME
if ($env:ISO_EMPTY_PROFILE) { $env:USERPROFILE = $null }
if ([Environment]::GetFolderPath('UserProfile') -ne $env:ISO_FOLDER_PROFILE) { exit 91 }
Set-Location -LiteralPath $PSScriptRoot
$options = @{}
$data = ConvertFrom-Json -InputObject $env:ISO_TEST_PARAMS
foreach ($field in $data.PSObject.Properties) { $options[$field.Name] = $field.Value }
# Create inputs here when a JSON round trip would erase PowerShell-specific types.
switch ($env:ISO_FIXTURE) {
    'decorated' {
        $options.ProxyName = (Get-Content -LiteralPath "$PSScriptRoot\values.txt")[0]
        $options.Domains = @((Get-Content -LiteralPath "$PSScriptRoot\values.txt")[1])
        foreach ($value in $options.ProxyName, $options.Domains[0]) {
            if (-not $value.PSObject.Properties['PSPath'] -or -not $value.PSObject.Properties['ReadCount']) { exit 93 }
        }
    }
    'singlePort' { $options.SshPort = @(22) }
    'singlePin' { $options.HostKey = @('bad') }
    'doublePort' { $options.SshPort = [double]22.0 }
    'exponentPort' { $options.SshPort = [double]2.2e1 }
    'decimalPort' { $options.SocksPort = [decimal]10808.0 }
}
# Child-only aliases intercept selected calls. Invoke the original FunctionInfo
# directly to bypass the alias. Persist only counters and booleans, never data.
$global:probeStats = @{
    reads = 0; stageBytes = -1; hasKey = $false; cleanups = 0; pins = 0
    created = $false; winner = $false; injected = $false
}
$global:probePath = $options.OutputDirectory
if ($env:ISO_FIXTURE -in 'lateRepo','postReadLateRepo') {
    function Invoke-StageProbe($Target) {
        if ($env:ISO_FIXTURE -eq 'lateRepo') {
            [IO.File]::WriteAllText("$env:HOME\lateRepo\.git", 'gitdir: fixture')
            $global:probeStats.injected = $true
        }
        & (Get-Command New-StageFile -CommandType Function) $Target
    }
    function Invoke-ReadProbe {
        $global:probeStats.reads++
        & (Get-Command Read-TunnelIdentity -CommandType Function)
    }
    function Invoke-AfterWriteProbe($Target, [switch]$Published) {
        if ($env:ISO_FIXTURE -eq 'postReadLateRepo' -and -not $Published -and
            -not $global:probeStats.injected -and [IO.FileInfo]::new($Target.Stage).Length -gt 0) {
            [IO.File]::WriteAllText("$env:HOME\postReadLateRepo\.git", 'gitdir: fixture')
            $global:probeStats.injected = $true
        }
        & (Get-Command Assert-StagedFile -CommandType Function) @PSBoundParameters
    }
    function Invoke-CleanupProbe([string]$Path, [string]$Id) {
        if ($Path.EndsWith('.tmp')) {
            $global:probeStats.cleanups++
            $global:probeStats.stageBytes = [IO.FileInfo]::new($Path).Length
            $global:probeStats.hasKey = [IO.File]::ReadAllText($Path).Contains('BEGIN OPENSSH PRIVATE KEY')
        }
        & (Get-Command Remove-OwnedFile -CommandType Function) @PSBoundParameters
    }
    Set-Alias New-StageFile Invoke-StageProbe
    Set-Alias Read-TunnelIdentity Invoke-ReadProbe
    Set-Alias Assert-StagedFile Invoke-AfterWriteProbe
    Set-Alias Remove-OwnedFile Invoke-CleanupProbe
}
if ($env:ISO_FIXTURE -in 'pinOnce','pinAlways','pinRace') {
    function Invoke-CreateProbe([string]$Path, [string]$ExpectedPath, $CreatedDirectories) {
        $leaf = $Path -eq $global:probePath
        if ($leaf -and $env:ISO_FIXTURE -eq 'pinRace') {
            # A second creator won between the missing-name probe and CreateDirectoryW.
            [void][IO.Directory]::CreateDirectory($Path, (New-PrivateAcl -Directory))
        }
        $count = $CreatedDirectories.Count
        $entry = & (Get-Command New-PrivateDirectory -CommandType Function) @PSBoundParameters
        if ($leaf) {
            $global:probeStats.winner = $null -eq $entry -and $CreatedDirectories.Count -eq $count
            $global:probeStats.created = $null -ne $entry -and -not $entry.Pinned -and
                $CreatedDirectories.Count -eq ($count + 1) -and [IO.Directory]::Exists($Path)
        }
        return $entry
    }
    function Invoke-PinProbe([string]$Path, [switch]$Pin, [switch]$Ancestor, [switch]$ResolveBoundary) {
        if ($Pin -and $Path -eq $global:probePath -and [IO.Directory]::Exists($Path)) {
            $global:probeStats.pins++
            if ($global:probeStats.pins -eq 1 -or $env:ISO_FIXTURE -eq 'pinAlways') {
                throw [IO.IOException]::new('Synthetic initial pin failure')
            }
        }
        & (Get-Command Get-FileEntry -CommandType Function) @PSBoundParameters
    }
    Set-Alias New-PrivateDirectory Invoke-CreateProbe
    Set-Alias Get-FileEntry Invoke-PinProbe
}
if ($env:ISO_FIXTURE -eq 'pinMove') {
    # The key, its leaf directory and the output leaf are pinned while the key
    # is read. Record only Win32 codes; restore anything that did move.
    $global:probeStats.moves = @()
    $global:probeTargets = @($options.TunnelKeyPath, [IO.Path]::GetDirectoryName($options.TunnelKeyPath),
        $options.OutputDirectory)
    function Invoke-MoveProbe {
        foreach ($source in $global:probeTargets) {
            $folder = [IO.Directory]::Exists($source)
            try {
                if ($folder) { [IO.Directory]::Move($source, "$source-moved") }
                else { [IO.File]::Move($source, "$source-moved") }
                $code = -1
                if ($folder) { [IO.Directory]::Move("$source-moved", $source) }
                else { [IO.File]::Move("$source-moved", $source) }
            } catch {
                $cause = $_.Exception.GetBaseException()
                $code = -2
                if ($cause -is [UnauthorizedAccessException]) { $code = 5 }
                elseif ($cause -is [IO.IOException]) { $code = $cause.HResult -band 65535 }
            }
            $global:probeStats.moves += $code
        }
        & (Get-Command Read-TunnelIdentity -CommandType Function)
    }
    Set-Alias Read-TunnelIdentity Invoke-MoveProbe
}
& "$PSScriptRoot\gcp-iso-tunnel\scripts\export-proxy-config.ps1" @options
$rc = $LASTEXITCODE
if ($env:ISO_FIXTURE) {
    [IO.File]::WriteAllText("$PSScriptRoot\$env:ISO_FIXTURE.stats", (ConvertTo-Json $global:probeStats -Compress))
}
if ($env:CLOUDSDK_METRICS_REQUEST_ATTRIBUTION -cne 'before-test') { exit 90 }
exit $rc
'@
    Write-Fixture $stub (@'
@echo off
>>"%~dp0calls.log" echo %CLOUDSDK_METRICS_REQUEST_ATTRIBUTION% %*
echo simulated diagnostic 1>&2
type "%~dp0describe.out"
if exist "%~dp0fail" exit /b 17
exit /b 0
'@).Replace("`r`n","`n").Replace("`n","`r`n")

    $key = "$root\tunnel key"
    $encrypted = "$root\encrypted"
    foreach ($file in $key, "$root\server", $encrypted) {
        $passphrase = ''
        if ($file -eq $encrypted) { $passphrase = 'synthetic-passphrase' }
        $null = Invoke-KeyTool ('-q -t ed25519 -N "{0}" -C offline -f "{1}"' -f $passphrase, $file)
        if ($file -eq "$root\server") { continue }
        # Check short substrings as well as PEM boundaries, even if output is escaped.
        $lines = [IO.File]::ReadAllLines($file)
        $secrets += $lines[0], $lines[-1]
        foreach ($line in $lines[1..($lines.Count-2)]) {
            for ($i = 0; $i + 16 -le $line.Length; $i += 8) {
                $secrets += $line.Substring($i,16)
            }
        }
    }
    $serverKey = [IO.File]::ReadAllText("$root\server.pub").Trim()
    $otherKey = [IO.File]::ReadAllText("$key.pub").Trim()
    # The ED25519 wire-format prefix also occurs in public host pins.
    $secrets = @($secrets | Where-Object { -not $serverKey.Contains($_) })
    $fingerprint = ((Invoke-KeyTool '-l -E sha256 -f server.pub') -split '\s+')[1]
    $known = "$sshDir\known_hosts"
    Write-Fixture $known "$ip $serverKey`n"
    Write-Fixture "$sshDir\config" "Host fake-profile-only`n"
    $direct = @{ HostAddress = $ip }
    $aDir = "$root\socks"
    $a = $direct + @{ Mode = 'Socks5'; OutputDirectory = $aDir; TunnelKeyPath = $key }
    $unknown = Invoke-Case 'unknown preview' ($a + @{ DryRun = $true; Domains = @() })
    $premium = Invoke-Case 'premium preview' ($a + @{ DryRun = $true; NetworkTier = 'PREMIUM' })
    foreach ($preview in $unknown, $premium) {
        Assert-Test ($preview.DryRun -and $preview.Files.Count -eq 0 -and
            ($preview.Warnings -join ' ').Contains('$0.23/GiB') -and
            ($preview.Warnings -join ' ').Contains('Without Domains')) 'Missing empty-domain price or routing warning, or preview writes'
        Assert-Test ($preview.Domains.Count -eq 0 -and (@($preview.Preview.PSObject.Properties.Name) -join ',') -ceq
            "iso-tunnel.conf,$profileName") 'Unexpected SOCKS preview names'
        Test-ProfileText $preview.Preview.$profileName 'empty'
    }
    Assert-Test ($unknown.NetworkTier -ceq 'UNKNOWN' -and $premium.NetworkTier -ceq 'PREMIUM') 'Tier resolution'
    Assert-Test (-not (Test-Path -LiteralPath $aDir)) 'DryRun created output'
    $empty = Invoke-Case 'implicit preview' $direct
    $plain = Invoke-Case 'socks text preview' $direct -TextOnly
    Assert-Test ($plain.Contains('=== iso-tunnel.conf ===') -and $plain.Contains("=== $profileName ===")) 'Missing SOCKS text preview'
    Assert-Test ($empty.Preview.'iso-tunnel.conf'.Contains('<LOCAL_TUNNEL_PRIVKEY>')) 'Missing identity placeholder'
    Test-ProfileText $empty.Preview.$profileName 'empty'
    Write-Fixture "$root\values.txt" ($decoratedName + "`nexample.org`n")
    $decorated = Invoke-Case 'Get-Content strings' $direct -Environment @{ ISO_FIXTURE = 'decorated' }
    Assert-Test ($decorated.ProxyName -is [string] -and $decorated.ProxyName -ceq $decoratedName -and
        $decorated.Domains.Count -eq 1 -and $decorated.Domains[0] -is [string] -and
        $decorated.Domains[0] -ceq 'example.org') 'Get-Content values were not serialized as strings'
    Test-ProfileText $decorated.Preview.$profileName 'decorated'
    Assert-Test ($decorated.Preview.$profileName.Contains("`"DOMAIN-SUFFIX,example.org,$group`"") -and
        $decorated.Preview.$profileName.Contains('"MATCH,DIRECT"')) 'Decorated domain rule or MATCH,DIRECT missing'

    $domains = @{ Domains = @('Example.ORG','example.org','api.example.net') }
    $published = Invoke-Case 'socks publish with DryRun false' ($a + $domains + @{ DryRun = $false })
    Assert-Test ($published.Status -ceq 'WRITTEN' -and -not $published.DryRun) 'DryRun false suppressed publication'
    $conf = "$aDir\iso-tunnel.conf"
    $socks = "$aDir\$profileName"
    Assert-Test ($published.Files.Count -eq 2 -and [IO.Directory]::GetFileSystemEntries($aDir).Count -eq 2 -and
        $published.Files[0] -eq $conf -and $published.Files[1] -eq $socks) 'Socks output count'
    $fragment = Read-Artifact $conf
    $socksProfile = Read-Artifact $socks
    Assert-Redaction ($fragment + $socksProfile) 'Socks artifacts'
    Test-ProfileYaml $socks 'DOMAIN-SUFFIX'
    $effective = Invoke-Offline $sshExe ('-G -F "{0}" gcp-iso-tunnel' -f $conf)
    Assert-Test ($effective.Code -eq 0) 'ssh -G failed'
    $settings = $effective.Out.Replace('\','/').Replace('"','') -split '\r?\n'
    foreach ($item in "hostname $ip",'port 22','user iso-tunnel','identitiesonly yes',
        'exitonforwardfailure yes','dynamicforward [127.0.0.1]:10808',('identityfile ' + $key.Replace('\','/'))) {
        Assert-Test ($item -in $settings) "ssh -G missing $item"
    }
    Assert-Test ($effective.Out -match '(?m)^stricthostkeychecking (yes|true)\r?$') 'SSH strict checking disabled'
    $null = Invoke-Case 'no overwrite' $a 6
    Assert-Test ((Read-Artifact $conf) -ceq $fragment -and (Read-Artifact $socks) -ceq $socksProfile) 'Existing files changed'
    $exact = $a + $domains + @{ Force = $true; DomainRuleType = 'DOMAIN' }
    $null = Invoke-Case 'forced overwrite' $exact
    Test-ProfileYaml $socks 'DOMAIN'
    $firstBytes = [IO.File]::ReadAllBytes($socks)
    $null = Invoke-Case 'forced identical overwrite' $exact
    $againBytes = [IO.File]::ReadAllBytes($socks)
    Assert-Test ([Convert]::ToBase64String($firstBytes) -ceq [Convert]::ToBase64String($againBytes)) 'Forced SOCKS re-export is not byte-identical'
    $exactPreview = Invoke-Case 'forced overwrite preview' ($exact + @{ DryRun = $true })
    Assert-Test ($exactPreview.Preview.$profileName -ceq $utf8.GetString($againBytes)) 'SOCKS preview differs from the published profile'
    $future = "$root\future"
    foreach ($pair in @(
        @($future, $future),
        @($future, "$future\sub"),
        @("$future\iso-tunnel.conf", $future),
        @("$future\iso-tunnel.conf\key", $future),
        @("$future\GCP-ISO-TUNNEL.YAML\key", $future)
    )) {
        $clash = Invoke-Case 'future identity conflict' ($direct + @{ TunnelKeyPath = $pair[0]; OutputDirectory = $pair[1] }) 5
        Assert-Test ($clash.ErrorId -ceq 'UnsafePath' -and -not (Test-Path -LiteralPath $future)) 'Identity path became an output'
    }
    $sibling = Invoke-Case 'future sibling' ($direct + @{ TunnelKeyPath = $future; OutputDirectory = "$future-out" })
    Assert-Test ($sibling.Files.Count -eq 2 -and -not (Test-Path -LiteralPath $future) -and
        [IO.File]::Exists("$future-out\iso-tunnel.conf")) 'Unrelated future identity rejected'
    Write-Output 'PASS  Socks5, ssh -G and Clash rules'

    $bDir = "$root\private"
    $b = $direct + @{ Mode = 'MihomoSsh'; TunnelKeyPath = $key }
    $null = Invoke-Case 'missing private destination' $b 2
    $pin = @{ HostKey = $serverKey; ExpectedHostKeyFingerprint = $fingerprint }
    $dry = $b + @{ DryRun = $true }
    $plain = Invoke-Case 'ssh text preview' $dry -TextOnly
    Assert-Test ($plain.Contains("=== $profileName ===") -and $plain.Contains("private-key: `"$marker`"") -and
        -not $plain.Contains('iso-tunnel.conf')) 'Missing SSH preview redaction'
    $preview = Invoke-Case 'default known_hosts' ($dry + $pin)
    Assert-Test ((@($preview.Preview.PSObject.Properties.Name) -join ',') -ceq $profileName -and
        $preview.Preview.$profileName.Contains("private-key: `"$marker`"") -and
        ($preview.Warnings -join ' ').Contains('The published YAML profile embeds a private key') -and
        $preview.HostKeyFingerprint -ceq $fingerprint) 'Invalid SSH preview or fingerprint'
    $null = Invoke-Case 'wrong public pin' ($dry + @{ HostKey = $otherKey }) 4
    foreach ($invalidTrust in @(@{ HostKey = 'bad-key' }, @{ HostKey = 'ssh-rsa AAA...' },
        @{ ExpectedHostKeyFingerprint = 'SHA256:bad' })) {
        $badTrust = Invoke-Case 'malformed scalar host trust' ($dry + $invalidTrust) 4
        Assert-Test ($badTrust.ErrorId -ceq 'HostTrust') 'Malformed scalar trust must fail host validation'
    }
    $null = Invoke-Case 'wrong fingerprint' ($dry + @{ ExpectedHostKeyFingerprint = 'SHA256:' + ('A' * 43) }) 4

    $trust = "$root\known_hosts"
    $trustCheck = $dry + @{ KnownHostsPath = $trust }
    $invalidEntries = [ordered]@{
        revoked = "$ip $serverKey`n@revoked $ip $serverKey"
        authority = "$ip $serverKey`n@cert-authority $ip $serverKey"
        wildcard = "$ip $serverKey`n203.0.113.* $serverKey"
        conflict = "$ip $serverKey`n$ip $otherKey"
        unrelated = "192.0.2.1 $serverKey"
    }
    foreach ($label in $invalidEntries.Keys) {
        Write-Fixture $trust ($invalidEntries[$label] + "`n")
        $failure = Invoke-Case $label ($trustCheck + $pin) 4
        Assert-Test ($failure.ErrorId -ceq 'HostTrust') "$label wrong rejection"
    }
    Write-Fixture $trust "$ip $serverKey`n"
    $null = Invoke-KeyTool '-q -H -f known_hosts'
    Assert-Test ([IO.File]::ReadAllText($trust).StartsWith('|1|')) 'Failed to hash known_hosts'
    $null = Invoke-Case 'hashed address' ($trustCheck + $pin)
    Write-Fixture $trust "[$ip]:2222 $serverKey`n"
    $null = Invoke-Case 'not default port' $trustCheck 4
    $port = @{ SshPort = 2222; KnownHostsPath = $trust }
    $null = Invoke-Case 'nondefault port' ($dry + $port + $pin)
    $null = Invoke-KeyTool '-q -H -f known_hosts'
    Assert-Test ([IO.File]::ReadAllText($trust).StartsWith('|1|')) 'Failed to hash nondefault host'
    $write = $b + $port + $pin + @{ OutputDirectory = $bDir }
    $preview = Invoke-Case 'hashed port preview' ($write + @{ DryRun = $true })
    Assert-Test ($preview.Files.Count -eq 0 -and -not (Test-Path -LiteralPath $bDir)) 'DryRun wrote output'
    Test-ProfileText $preview.Preview.$profileName 'ssh' -Redacted
    $bad = $write.Clone()
    $bad.TunnelKeyPath = $encrypted
    $null = Invoke-Case 'skip encrypted bytes on preview' ($bad + @{ DryRun = $true })
    Assert-Test (-not (Test-Path -LiteralPath $bDir)) 'Encrypted preview created output'
    foreach ($invalid in $encrypted, "$key.pub") {
        $bad.TunnelKeyPath = $invalid
        $null = Invoke-Case "invalid identity $invalid" $bad 4
        Assert-Test (-not (Test-Path -LiteralPath $bDir)) 'Failed key left an output directory'
    }
    $written = Invoke-Case 'private publish' $write
    Assert-Test ($null -eq $written.Preview) 'MihomoSsh WRITTEN JSON must omit preview content'
    $sshProfile = "$bDir\$profileName"
    Assert-Test ($written.Files.Count -eq 1 -and $written.Files[0] -eq $sshProfile -and
        [IO.Directory]::GetFileSystemEntries($bDir).Count -eq 1) 'Unexpected private output'
    Assert-Private $bDir
    Assert-Private $sshProfile
    Test-ProfileYaml $sshProfile 'ssh'
    $sshBytes = [Convert]::ToBase64String([IO.File]::ReadAllBytes($sshProfile))
    $null = Invoke-Case 'existing private output' $write 6
    $forceWrite = $write + @{ Force = $true }
    # A different file body proves that Force actually replaced the published file.
    Write-Fixture $sshProfile 'replace me'
    $null = Invoke-Case 'private replace' $forceWrite
    Assert-Private $bDir
    Assert-Private $sshProfile
    Test-ProfileYaml $sshProfile 'ssh'
    Assert-Test ([Convert]::ToBase64String([IO.File]::ReadAllBytes($sshProfile)) -ceq $sshBytes) 'Forced SSH re-export is not byte-identical'
    $plain = Invoke-Case 'ssh text publish' $forceWrite -TextOnly
    Assert-Test ($plain.Contains("WRITTEN  $sshProfile") -and -not $plain.Contains('private-key') -and
        -not $plain.Contains('-----BEGIN')) 'Unexpected SSH text publish'
    Assert-Private $sshProfile
    # Allow metadata checks, but withhold delete sharing so File.Replace fails.
    $lock = [IO.File]::Open($sshProfile, 'Open', 'Read', 'ReadWrite')
    try {
        $locked = Invoke-Case 'locked private publish' $forceWrite 7
        Assert-Test ($locked.ErrorId -ceq 'PublishFailed' -and $locked.Files.Count -eq 0) 'Wrong publication failure'
    } finally { $lock.Dispose() }
    Assert-Test ([IO.Directory]::GetFileSystemEntries($bDir).Count -eq 1) 'Locked publish left staging files'
    Assert-Private $sshProfile
    Test-ProfileYaml $sshProfile 'ssh'
    foreach ($fixture in 'lateRepo','postReadLateRepo') {
        $late = "$profileDir\$fixture"
        [void][IO.Directory]::CreateDirectory($late)
        $lateOptions = $b + @{ OutputDirectory = "$late\new\private" }
        $failed = Invoke-Case $fixture $lateOptions 5 -Environment @{ ISO_FIXTURE = $fixture }
        $stats = ConvertFrom-Json ([IO.File]::ReadAllText("$root\$fixture.stats"))
        Assert-Test ($failed.ErrorId -ceq 'UnsafeDestination' -and $failed.Files.Count -eq 0 -and
            $stats.injected -and $stats.cleanups -eq 1 -and [IO.File]::Exists("$late\.git") -and
            [IO.Directory]::GetFileSystemEntries($late).Count -eq 1) "$fixture cleanup or rejection failed"
        if ($fixture -eq 'lateRepo') {
            Assert-Test ($stats.reads -eq 0 -and $stats.stageBytes -eq 0 -and -not $stats.hasKey) 'Key read before repository check'
        } else {
            Assert-Test ($stats.reads -eq 1 -and $stats.stageBytes -gt 0 -and $stats.hasKey) 'Missing post-write check'
        }
    }
    foreach ($fixture in 'pinOnce','pinAlways','pinRace') {
        $parent = "$root\$fixture"
        $leaf = "$parent\private"
        $expected = 5
        if ($fixture -eq 'pinAlways') { $expected = 7 }
        if ($fixture -eq 'pinRace') { [void][IO.Directory]::CreateDirectory($parent) }
        $failed = Invoke-Case $fixture ($b + @{ OutputDirectory = $leaf }) $expected -Environment @{ ISO_FIXTURE = $fixture }
        $stats = ConvertFrom-Json ([IO.File]::ReadAllText("$root\$fixture.stats"))
        if ($fixture -eq 'pinOnce') {
            Assert-Test ($stats.created -and $stats.pins -eq 2 -and $failed.ErrorId -ceq 'UnsafeDestination' -and
                -not [IO.Directory]::Exists($parent)) 'Transient pin failure did not clean the whole new tree'
        } elseif ($fixture -eq 'pinAlways') {
            Assert-Test ($stats.created -and $stats.pins -eq 4 -and $failed.ErrorId -ceq 'CleanupFailed' -and
                $failed.ErrorMessage.Contains($leaf) -and $failed.ErrorMessage.Replace($leaf,'').Contains($parent) -and
                [IO.Directory]::Exists($leaf)) 'Persistent pin failure lost a directory or its residue report'
            Assert-Private $parent
            Assert-Private $leaf
        } else {
            Assert-Test ($stats.winner -and $stats.pins -eq 1 -and $failed.ErrorId -ceq 'UnsafeDestination' -and
                [IO.Directory]::GetFileSystemEntries($leaf).Count -eq 0) 'Removed or claimed another creator directory'
            Assert-Private $leaf
        }
    }
    # Data-access pins must block renaming the pinned input and leaf directories.
    $moveDir = "$root\pin-input"
    [void][IO.Directory]::CreateDirectory($moveDir)
    $null = Invoke-KeyTool ('-q -t ed25519 -N "" -C offline -f "{0}\id"' -f $moveDir)
    $moveOptions = $b + @{ OutputDirectory = "$root\pin-output" }
    $moveOptions.TunnelKeyPath = "$moveDir\id"
    $moved = Invoke-Case 'pinned rename' $moveOptions -Environment @{ ISO_FIXTURE = 'pinMove' }
    $stats = ConvertFrom-Json ([IO.File]::ReadAllText("$root\pinMove.stats"))
    Assert-Test ($moved.Files.Count -eq 1 -and @($stats.moves).Count -eq 3 -and
        @($stats.moves | Where-Object { $_ -ne 32 }).Count -eq 0 -and [IO.File]::Exists("$moveDir\id") -and
        -not (Test-Path -LiteralPath "$moveDir-moved") -and -not (Test-Path -LiteralPath "$root\pin-output-moved")) "Pinned input or leaf directory could be renamed ($(@($stats.moves) -join ','))"
    Write-Output 'PASS  Pre-read and pre-publish checks, first-pin failures, pinned renames and concurrent creation'
    Write-Output 'PASS  MihomoSsh trust, secret scans, protected ACLs and proxy contents'

    # Use a protected directory with an explicit extra SID to avoid depending on TEMP inheritance.
    $wide = "$root\wide"
    $privateAcl = [IO.Directory]::GetAccessControl($bDir)
    $wideAcl = [IO.Directory]::GetAccessControl($bDir)
    $systemSid = [Security.Principal.SecurityIdentifier]::new('S-1-5-18')
    $wideAcl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($systemSid, 'Read', 'Allow'))
    [void][IO.Directory]::CreateDirectory($wide, $wideAcl)
    $null = Invoke-Case 'wide directory' ($b + @{ OutputDirectory = $wide; Force = $true }) 5
    Assert-Test ([IO.Directory]::GetFileSystemEntries($wide).Count -eq 0) 'Wide directory received files'
    $fileDir = "$root\wide-file"
    [void][IO.Directory]::CreateDirectory($fileDir, $privateAcl)
    $wideFile = "$fileDir\$profileName"
    Write-Fixture $wideFile 'existing'
    $fileAcl = [IO.File]::GetAccessControl($sshProfile)
    $fileAcl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($systemSid, 'Read', 'Allow'))
    [IO.File]::SetAccessControl($wideFile, $fileAcl)
    Assert-Private $fileDir
    $null = Invoke-Case 'wide file' ($b + @{ OutputDirectory = $fileDir; Force = $true }) 5
    Assert-Test ([IO.File]::ReadAllText($wideFile) -ceq 'existing' -and
        [IO.Directory]::GetFileSystemEntries($fileDir).Count -eq 1) 'Wide file changed or stage left behind'

    foreach ($file in $key, $sshProfile) {
        $hardLink = "$root\second-name"
        $null = New-Item -ItemType HardLink -Path $hardLink -Target $file
        try {
            $null = Invoke-Case "hard link $file" $forceWrite 5
        } finally { [IO.File]::Delete($hardLink) }
    }
    Test-ProfileYaml $sshProfile 'ssh'
    $null = Invoke-Case 'trust aliases key' ($b + @{ KnownHostsPath = $key; OutputDirectory = "$root\collision" }) 5
    Assert-Test (-not (Test-Path -LiteralPath "$root\collision")) 'Trust/key collision created output'
    $aliasDir = "$root\alias"
    [void][IO.Directory]::CreateDirectory($aliasDir, $privateAcl)
    $aliasKey = "$aliasDir\$profileName"
    $stream = [IO.FileStream]::new($aliasKey, 'CreateNew', [Security.AccessControl.FileSystemRights]::Write,
        'None', 4096, 'None', [IO.File]::GetAccessControl($sshProfile))
    $stream.Dispose()
    [IO.File]::WriteAllBytes($aliasKey, [IO.File]::ReadAllBytes($key))
    Assert-Private $aliasDir
    Assert-Private $aliasKey
    $aliasOptions = $b + @{ OutputDirectory = $aliasDir; Force = $true }
    $aliasOptions.TunnelKeyPath = "$aliasDir\.\GCP-ISO-TUNNEL.YAML"
    $null = Invoke-Case 'output aliases input' $aliasOptions 5
    Assert-Test ([IO.Directory]::GetFileSystemEntries($aliasDir).Count -eq 1 -and
        [IO.File]::ReadAllText($aliasKey) -ceq [IO.File]::ReadAllText($key)) 'Aliased key was modified'

    foreach ($folder in 'repo\.git','tree','bare\objects','bare\refs') {
        [void][IO.Directory]::CreateDirectory("$root\$folder")
    }
    Write-Fixture "$root\tree\.git" "gitdir: ../repo/.git/worktrees/test`n"
    Write-Fixture "$root\bare\HEAD" "ref: refs/heads/main`n"
    $null = New-Item -ItemType Junction -Path $junction -Target "$root\repo"
    Assert-Test ([bool]([IO.File]::GetAttributes($junction) -band [IO.FileAttributes]::ReparsePoint)) 'Junction fixture missing'
    foreach ($parent in $skill, "$root\repo", "$root\tree", "$root\bare", $junction, $sshDir) {
        $target = "$parent\subdir\output"
        foreach ($mode in $direct, $b) {
            $null = Invoke-Case "blocked $parent" ($mode + @{ OutputDirectory = $target; Force = $true }) 5
            Assert-Test (-not (Test-Path -LiteralPath "$parent\subdir")) "Unexpected output in $parent"
        }
    }
    Assert-Test ([IO.File]::ReadAllText("$sshDir\config") -ceq "Host fake-profile-only`n") 'Fake SSH config changed'
    $redirectedRoot = "$root\physical"
    foreach ($folder in $redirect, $redirectedRoot, "$root\public") {
        [void][IO.Directory]::CreateDirectory($folder)
    }
    $null = New-Item -ItemType Junction -Path $redirectLink -Target $redirectedRoot
    Assert-Test ([bool]([IO.File]::GetAttributes($redirectLink) -band [IO.FileAttributes]::ReparsePoint)) 'Missing SSH junction'
    $destination = $b + @{ KnownHostsPath = $known; OutputDirectory = "$redirectedRoot\out" }
    foreach ($source in 'HOME','USERPROFILE','ISO_FOLDER_PROFILE') {
        $vars = @{}
        $vars[$source] = $redirect
        $null = Invoke-Case "physical SSH boundary from $source" $destination 5 -Environment $vars
        Assert-Test (-not (Test-Path -LiteralPath $destination.OutputDirectory)) 'SSH junction bypass'
    }
    $null = Invoke-Case 'reparse point in input' ($dry + @{ KnownHostsPath = "$redirectLink\known_hosts" }) 5
    $tilde = $destination.Clone()
    $tilde.TunnelKeyPath = '~\id_ed25519'
    $tilde.OutputDirectory = "$root\tilde-out"
    [IO.File]::Copy($key, "$root\id_ed25519")
    $null = Invoke-Case 'empty profile with tilde' $tilde 5 -Environment @{ ISO_EMPTY_PROFILE = '1' }
    Assert-Test (-not (Test-Path -LiteralPath $tilde.OutputDirectory)) 'Tilde resolved against working directory'
    foreach ($publicRoot in "$root\public", "$root\public\") {
        $null = Invoke-Case "public root $publicRoot" ($b + @{ OutputDirectory = "$root\public\out" }) 5 -Environment @{ PUBLIC = $publicRoot }
        Assert-Test (-not (Test-Path -LiteralPath "$root\public\out")) 'Public root bypass'
    }
    $unrelated = "$root\unrelated"
    $null = Invoke-Case 'unrelated private output' ($b + @{ OutputDirectory = $unrelated }) -Environment @{
        HOME = $redirect; PUBLIC = "$root\public\"
    }
    Assert-Private $unrelated
    Assert-Private "$unrelated\$profileName"
    Test-DeniedBoundary ($b + @{ OutputDirectory = "$root\deny-out" })
    foreach ($charCode in 0xfeff,0x00ad) {
        $spoofed = [string][char]$charCode + '~\id'
        foreach ($mode in $direct, $b) {
            foreach ($option in 'TunnelKeyPath','OutputDirectory') {
                $badPath = $mode.Clone()
                $badPath.OutputDirectory = "$root\spoof"
                $badPath[$option] = $spoofed
                $failure = Invoke-Case "tilde prefix $charCode $option" $badPath 5
                Assert-Test ($failure.ErrorId -ceq 'UnsafePath' -and -not (Test-Path -LiteralPath "$root\spoof")) 'Spoofed tilde path accepted'
            }
        }
    }
    $physicalProfile = "$root\future-profile"
    [void][IO.Directory]::CreateDirectory("$physicalProfile\child")
    $null = New-Item -ItemType Junction -Path $profileLink -Target $physicalProfile
    $profileAliases = @($profileLink, "$physicalProfile\child\..")
    $listing = Invoke-Offline "$env:SystemRoot\System32\cmd.exe" ('/d /c dir /a:d /x "{0}"' -f $root)
    Assert-Test ($listing.Code -eq 0 -and $listing.Out -match '(?m)\s+future-profile\s*$') 'Profile alias probe failed'
    if ($listing.Out -match '(?m)\s([a-z0-9_~-]+~[0-9]+[.a-z0-9_]*)\s+future-profile\s*$') {
        $profileAliases += "$root\$($Matches[1])"
    } else { Write-Output 'INFO  No 8.3 alias assigned to future-profile' }
    foreach ($alias in $profileAliases) {
        Assert-Test ([IO.Directory]::Exists($alias)) 'Profile alias missing'
        foreach ($out in "$physicalProfile\.ssh","$physicalProfile\.ssh\sub") {
            foreach ($previewOnly in $true,$false) {
                $options = $b + @{ OutputDirectory = $out; KnownHostsPath = $known; DryRun = $previewOnly }
                $blocked = Invoke-Case "future SSH under $alias" $options 5 -Environment @{ HOME = $alias }
                Assert-Test ($blocked.ErrorId -ceq 'UnsafePath' -and -not [IO.Directory]::Exists("$physicalProfile\.ssh")) 'Created missing SSH through alias'
            }
        }
    }
    # Supply raw names to the exporter. Never resolve, enumerate or probe a UNC name here.
    foreach ($path in '\\server\share\out', "$root\NUL", "$root\CON", "\\?\$root\device",
        "$root\dir:stream", "$root\trailing.", "$root\space ") {
        $null = Invoke-Case "unsafe path $path" ($b + @{ OutputDirectory = $path }) 5
    }
    # A volume may have short-name generation disabled. Only use actual DIR /X aliases.
    foreach ($probe in @(@("$root\repo",'.git'), @($profileDir,'.ssh'))) {
        $listing = Invoke-Offline "$env:SystemRoot\System32\cmd.exe" ('/d /c dir /a:d /x "{0}"' -f $probe[0])
        $leaf = [regex]::Escape($probe[1])
        Assert-Test ($listing.Code -eq 0 -and $listing.Out -match "(?m)\s$leaf\s*$") 'Cannot probe short names'
        if ($listing.Out -match "(?m)\s([a-z0-9_~-]+~[0-9]+[.a-z0-9_]*)\s+$leaf\s*$") {
            $shortPath = "$($probe[0])\$($Matches[1])"
            Assert-Test ([IO.Directory]::Exists($shortPath)) 'Invalid short name fixture'
            $null = Invoke-Case "short alias $shortPath" ($b + @{ OutputDirectory = "$shortPath\out" }) 5
            Assert-Test (-not (Test-Path -LiteralPath "$shortPath\out")) '8.3 alias bypass'
        } else {
            Write-Output "INFO  No 8.3 alias assigned to $($probe[1])"
        }
    }
    Write-Output 'PASS  ACL, input alias and protected path refusals'

    $unsafe = [ordered]@{
        ProxyName = @('bad,name','bad"name',"bad`nname",'bad name','bad#name','bad: name','DIRECT','GLOBAL','reject','pass','Compatible','reject-drop')
        Domains = @('test.org,GLOBAL','evil".org',"example.org`nMATCH",'evil#.org','example.org: x','a.org,b.org',
            '*.example.org','localhost','192.0.2.7')
        SshHostAlias = @("bad`r`nHost *")
        TunnelUser = @('root',"user`nHost")
        HostAddress = @('10.0.0.1','127.0.0.1','999.999.999.999','host.example.org','2001:db8::1',
            '169.254.1.1','172.16.0.1','192.168.1.1','100.64.0.1','224.0.0.1','203.0.113.042')
        TunnelKeyPath = @("$root\%h",($root + '\${HOME}\id'),"$root\bad`"key","$root\bad`nkey")
        SshPort = @('0','65536','0022')
        SocksPort = @('1023','65536')
    }
    # Every rejection must leave no output at all.
    $rejectDir = "$root\reject-out"
    foreach ($field in $unsafe.Keys) {
        $index = 0
        foreach ($value in $unsafe[$field]) {
            $options = $direct + @{ OutputDirectory = $rejectDir }
            $options[$field] = $value
            $null = Invoke-Case "invalid $field $index" $options 2
            Assert-Test (-not (Test-Path -LiteralPath $rejectDir)) "invalid $field $index created output"
            $index++
        }
    }
    foreach ($mode in $direct, $b) {
        foreach ($conflict in 'GCP-Tunnel', 'gcp-tunnel', 'GCP-TUNNEL') {
            $clash = Invoke-Case "group name conflict $conflict" ($mode + @{ ProxyName = $conflict; OutputDirectory = $rejectDir }) 2
            Assert-Test ($clash.ErrorId -ceq 'NameConflict' -and $clash.Files.Count -eq 0 -and $null -eq $clash.Preview -and
                -not (Test-Path -LiteralPath $rejectDir)) "Group name conflict $conflict accepted or wrote output"
        }
    }
    $null = Invoke-Case 'array port' ($direct + @{ SshPort = @(22,23) }) 2
    $null = Invoke-Case 'single array port' $direct 2 -Environment @{ ISO_FIXTURE = 'singlePort' }
    foreach ($fixture in 'doublePort','exponentPort','decimalPort') {
        $null = Invoke-Case $fixture $direct 2 -Environment @{ ISO_FIXTURE = $fixture }
    }
    $null = Invoke-Case 'single array host key' $dry 2 -Environment @{ ISO_FIXTURE = 'singlePin' }
    $null = Invoke-Case 'null output' ($direct + @{ OutputDirectory = $null }) 2
    $null = Invoke-Case 'null name' ($direct + @{ ProxyName = $null }) 2
    $null = Invoke-Case 'array proxy name' ($direct + @{ ProxyName = @('a','b') }) 2
    $null = Invoke-Case 'nested domains' ($direct + @{ Domains = ,@('a.test','b.test') }) 2
    $null = Invoke-Case 'nonstring domain' ($direct + @{ Domains = @('a.test',42) }) 2
    $null = Invoke-Case 'SSH with SOCKS port' ($dry + @{ SocksPort = 10808 }) 2
    $null = Invoke-Case 'SSH with alias' ($dry + @{ SshHostAlias = 'alias' }) 2
    $null = Invoke-Case 'SOCKS with host pin' ($direct + @{ HostKey = $serverKey }) 2
    $null = Invoke-Case 'SOCKS with trust file' ($direct + @{ KnownHostsPath = $known }) 2
    $cloudOptions = @{ Project = 'test-project'; Zone = 'test-zone'; Instance = 'mock-vm'; DryRun = $true }
    foreach ($field in 'Project','Zone','Instance') {
        $partial = $cloudOptions.Clone()
        $partial.Remove($field)
        $null = Invoke-Case "missing $field" $partial 2
    }
    $null = Invoke-Case 'address and instance' ($cloudOptions + $direct) 2
    Write-Output 'PASS  Input validation and JSON error responses'

    $nat = '{"type":"ONE_TO_ONE_NAT","natIP":"198.51.100.8","networkTier":"STANDARD"}'
    $vm = '{"networkInterfaces":[{"accessConfigs":[' + $nat + ']}]}'
    $reply = "$root\describe.out"
    Write-Fixture $reply $vm
    $resolvedVm = Invoke-Case 'one NAT' $cloudOptions 0 -Cloud
    Assert-Test ($resolvedVm.Source -ceq 'Gcloud' -and $resolvedVm.HostAddress -ceq '198.51.100.8' -and
        $resolvedVm.NetworkTier -ceq 'STANDARD' -and
        $resolvedVm.AntiLoopbackRule -ceq 'IP-CIDR,198.51.100.8/32,DIRECT,no-resolve') 'Invalid mock NAT resolution'
    $null = Invoke-Case 'tier conflict' ($cloudOptions + @{ NetworkTier = 'PREMIUM' }) 2 -Cloud
    Write-Fixture "$root\fail" '1'
    $null = Invoke-Case 'nonzero with valid JSON' $cloudOptions 3 -Cloud
    [IO.File]::Delete("$root\fail")
    Write-Fixture $reply '{broken'
    $null = Invoke-Case 'malformed describe' $cloudOptions 3 -Cloud
    # Count the VM object itself as level one. Keep its NAT identical across the boundary.
    $depth64 = $vm.Insert(1, '"extra":' + ('[' * 63) + '0' + (']' * 63) + ',')
    Write-Fixture $reply $depth64
    $deep = Invoke-Case 'depth64' $cloudOptions 0 -Cloud
    Assert-Test ($deep.HostAddress -ceq '198.51.100.8' -and $deep.NetworkTier -ceq 'STANDARD') 'Valid depth64 NAT lost'
    # Empty, correctly spelled accessConfigs on the second NIC is valid.
    # The matching negative fixtures change only the property spelling.
    Write-Fixture $reply $vm.Replace(']}]}',']},{"accessConfigs":[]}]}')
    $null = Invoke-Case 'valid second NIC' $cloudOptions 0 -Cloud
    $malformed = [ordered]@{
        singleQuotes = $vm.Replace('"',"'")
        bareName = $vm.Replace('"networkInterfaces"', 'networkInterfaces')
        trailingComma = $vm.Replace('"STANDARD"}', '"STANDARD",}')
        lineComment = $vm.Insert(1, "// test`n")
        trailingGarbage = $vm + 'invalid'
        duplicateName = $vm.Replace('"networkTier":"STANDARD"', '"networkTier":"PREMIUM","\u006eetworkTier":"STANDARD"')
        blockComment = $vm.Insert(1, '/* test */')
        leadingZero = $vm.Insert(1, '"extra":007,')
        plusSign = $vm.Insert(1, '"extra":+1,')
        hex = $vm.Insert(1, '"extra":0x1,')
        nan = $vm.Insert(1, '"extra":NaN,')
        infinity = $vm.Insert(1, '"extra":Infinity,')
        rawControl = $vm.Insert(1, '"extra":"a' + [char]1 + 'b",')
        rawNewline = $vm.Insert(1, '"extra":"a' + [char]10 + 'b",')
        topArray = '[]'
        depth65 = $vm.Insert(1, '"extra":' + ('[' * 64) + '0' + (']' * 64) + ',')
        nulTier = $vm.Replace('STANDARD', 'STAND\u0000ARD')
        lowerTier = $vm.Replace('STANDARD', 'standard')
        nulType = $vm.Replace('ONE_TO_ONE_NAT', 'ONE_TO_ONE_\u0000NAT')
        bareInterface = '{"networkInterfaces":{"accessConfigs":[' + $nat + ']}}'
        bareAccess = '{"networkInterfaces":[{"accessConfigs":' + $nat + '}]}'
        nestedAccess = $vm.Replace($nat, ('[' + $nat + ']'))
        nullAccess = $vm.Replace($nat, ($nat + ',null'))
        upperInterfaces = $vm.Replace('networkInterfaces','NETWORKINTERFACES')
        upperAccess = $vm.Replace('accessConfigs','ACCESSCONFIGS')
        upperType = $vm.Replace('"type"','"TYPE"')
        upperIp = $vm.Replace('natIP','NATIP')
        upperTier = $vm.Replace('networkTier','NETWORKTIER')
        secondUpper = $vm.Replace(']}]}',']},{"ACCESSCONFIGS":[]}]}')
        secondNul = $vm.Replace(']}]}',']},{"access\u0000Configs":[]}]}')
        hiddenUpperNat = $vm.Replace(']}]}', (']},{"ACCESSCONFIGS":[' + $nat + ']}]}'))
        hiddenNulNat = $vm.Replace(']}]}', (']},{"access\u0000Configs":[' + $nat + ']}]}'))
        afterExact = $vm.Replace(']}]}','],"access\u0000Configs":[]}]}')
    }
    foreach ($label in $malformed.Keys) {
        Assert-Test (-not [string]::Equals($malformed[$label], $vm, [StringComparison]::Ordinal)) "Unchanged input for $label"
        Write-Fixture $reply $malformed[$label]
        $failure = Invoke-Case "invalid JSON $label" $cloudOptions 3 -Cloud
        Assert-Test ($failure.ErrorId -ceq 'DescribeFailed') "Incorrect error for $label"
    }
    Write-Fixture $reply $vm.Replace(',"networkTier":"STANDARD"','')
    $null = Invoke-Case 'missing tier' $cloudOptions 3 -Cloud
    Write-Fixture $reply $vm.Replace($nat, ($nat + ',' + $nat.Replace('.8"', '.9"')))
    $null = Invoke-Case 'multiple NATs' $cloudOptions 3 -Cloud
    $null = Invoke-Case 'direct bypass' $direct
    Write-Output 'PASS  Offline gcloud invocation, attribution, restoration and direct bypass'
} finally {
    # Unlink each junction itself before deleting the verified test tree.
    foreach ($link in $junction, $redirectLink, $profileLink) {
        if ([IO.Directory]::Exists($link)) { [IO.Directory]::Delete($link, $false) }
    }
    $resolved = [IO.Path]::GetFullPath($root)
    if ([IO.Path]::GetDirectoryName($resolved) -ne $tempBase.TrimEnd('\') -or
        [IO.Path]::GetFileName($resolved) -cnotmatch '^iso-test-[0-9a-f]{32}$') {
        throw 'Unexpected cleanup path'
    }
    if ([IO.Directory]::Exists($resolved)) { [IO.Directory]::Delete($resolved, $true) }
    if (Test-Path -LiteralPath $resolved) { throw "Sandbox cleanup failed at $resolved" }
}
Write-Output "PASS  $cases export runs, $checks checks, sandbox removed"
exit 0
