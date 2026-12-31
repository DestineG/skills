#requires -Version 5.1
<#
.SYNOPSIS
Export an SSH fragment and a standalone Mihomo YAML profile (Socks5), or a
standalone Mihomo YAML profile with a pinned SSH proxy (MihomoSsh).
.DESCRIPTION
Use a verified public IPv4 address or a read-only instance lookup. Socks5
previews by default. MihomoSsh requires known_hosts, an unencrypted tunnel
identity, and a private output directory. DryRun never reads that identity.
Only the published MihomoSsh YAML profile contains the key. Keep all copies
private. Import gcp-iso-tunnel.yaml as a local subscription profile.
#>
[CmdletBinding(PositionalBinding=$false)]
param(
    [object]$Mode = 'Socks5',
    [object]$HostAddress,
    [object]$NetworkTier = 'UNKNOWN',
    [object]$Project,
    [object]$Zone,
    [object]$Instance,
    [object]$GcloudPath,
    [object]$TunnelUser = 'iso-tunnel',
    [object]$SshPort = '22',
    [object]$SocksPort = '10808',
    [object]$SshHostAlias = 'gcp-iso-tunnel',
    [object]$ProxyName = 'gcp-iso-tunnel',
    [object]$Domains = @(),
    [object]$DomainRuleType = 'DOMAIN-SUFFIX',
    [object]$TunnelKeyPath,
    [object]$HostKey,
    [object]$KnownHostsPath,
    [object]$ExpectedHostKeyFingerprint,
    [object]$OutputDirectory,
    [switch]$Force,
    [switch]$DryRun,
    [switch]$Json
)

$ErrorActionPreference = 'Stop'
$bound = $PSBoundParameters
$utf8 = [Text.UTF8Encoding]::new($false)
$groupName = 'GCP-Tunnel'
$handles = New-Object 'System.Collections.Generic.List[IDisposable]'

# Never serialize bound arguments, native diagnostics, exceptions or a live
# write buffer. Only validated public fields enter this object.
$result = [ordered]@{
    Status = 'ERROR'; Code = 1; Mode = $null; DryRun = [bool]$DryRun
    Source = $null; HostAddress = $null; NetworkTier = $null
    SshPort = $null; TunnelUser = $null; ProxyName = $null; GroupName = $groupName
    SocksPort = $null; SshHostAlias = $null; Domains = @(); DomainRuleType = $null
    AntiLoopbackRule = $null; HostKeyFingerprint = $null
    Files = @(); Warnings = @(); Preview = $null
    ErrorId = $null; ErrorMessage = $null
}

function Stop-Export([int]$Code, [string]$Id, [string]$Message) {
    $result.Code = $Code
    $result.ErrorId = $Id
    $result.ErrorMessage = $Message
    throw $Id
}

# Do not ask the PS 5.1 parameter binder to stringify an array or object.
# Only explicitly bound values are passed here, so null is never a default.
function Convert-ScalarString([object]$Value, [switch]$StringOnly, [switch]$Port) {
    if ($null -eq $Value) { Stop-Export 2 InvalidInput 'Expected a non-null scalar value.' }
    # An if-expression would enumerate a one-element array in Windows PowerShell.
    $base = $Value
    if ($Value -is [psobject]) { $base = $Value.PSObject.BaseObject }
    if ($base -isnot [string] -and ($StringOnly -or $null -eq $base -or
        $base -is [System.Collections.IEnumerable] -or $base -is [System.Management.Automation.PSCustomObject] -or
        (-not $base.GetType().IsPrimitive -and $base -isnot [decimal]))) {
        Stop-Export 2 InvalidInput 'Expected a non-null scalar value.'
    }
    if ($Port -and $base -isnot [string] -and
        $base.GetType() -notin [sbyte],[byte],[int16],[uint16],[int32],[uint32],[int64],[uint64]) {
        Stop-Export 2 InvalidPort 'Supply a port as a decimal string or an integer.'
    }
    # Strip Get-Content note properties before serializing public data.
    return [string]::Copy([string]$base)
}

function Test-OrdinalString([object]$Value, [object]$Expected) {
    return ($Value -is [string] -and $Expected -is [string] -and
        [string]::Equals($Value, $Expected, [StringComparison]::Ordinal))
}

function Test-PublicIPv4([object]$Address) {
    $ip = $null
    if ($Address -isnot [string] -or $Address -cnotmatch '\A[0-9.]+\z' -or
        -not [Net.IPAddress]::TryParse($Address, [ref]$ip) -or
        $ip.AddressFamily -ne [Net.Sockets.AddressFamily]::InterNetwork -or
        -not (Test-OrdinalString $ip.ToString() $Address)) { return $false }
    $b = $ip.GetAddressBytes()
    # Keep RFC 5737 documentation ranges available for offline examples.
    return -not ($b[0] -in 0,10,127 -or $b[0] -ge 224 -or
        ($b[0] -eq 100 -and $b[1] -ge 64 -and $b[1] -le 127) -or
        ($b[0] -eq 169 -and $b[1] -eq 254) -or
        ($b[0] -eq 172 -and $b[1] -ge 16 -and $b[1] -le 31) -or
        ($b[0] -eq 192 -and $b[1] -eq 168) -or
        ($b[0] -eq 192 -and $b[1] -eq 0 -and $b[2] -eq 0 -and $b[3] -notin 9,10) -or
        ($b[0] -eq 192 -and $b[1] -eq 88 -and $b[2] -eq 99) -or
        ($b[0] -eq 198 -and $b[1] -in 18,19))
}

function Get-PortNumber([string]$Value, [int]$Minimum) {
    $number = 0
    if ($Value -cnotmatch '\A[1-9][0-9]{0,4}\z' -or -not [int]::TryParse($Value, [ref]$number) -or
        $number -lt $Minimum -or $number -gt 65535) {
        Stop-Export 2 InvalidPort 'Use a decimal SSH port (1-65535) or SOCKS port (1024-65535) without leading zeros.'
    }
    return $number
}

function Test-Parameters {
    if ($Mode -isnot [string] -or $Mode -cnotmatch '\A(Socks5|MihomoSsh)\z') {
        Stop-Export 2 InvalidMode 'Use Socks5 or MihomoSsh.'
    }
    $result.Mode = $Mode
    if ($NetworkTier -isnot [string] -or $NetworkTier -cnotmatch '\A(PREMIUM|STANDARD|UNKNOWN)\z' -or
        $DomainRuleType -isnot [string] -or $DomainRuleType -cnotmatch '\A(DOMAIN-SUFFIX|DOMAIN)\z') {
        Stop-Export 2 InvalidPolicy 'Check NetworkTier and DomainRuleType.'
    }
    if ($bound.ContainsKey('OutputDirectory') -and [string]::IsNullOrWhiteSpace($OutputDirectory)) {
        Stop-Export 2 EmptyDirectory 'Specify a nonempty OutputDirectory.'
    }
    if ($nativeSsh) {
        if ($bound.ContainsKey('SocksPort') -or $bound.ContainsKey('SshHostAlias') -or
            -not $TunnelKeyPath -or (-not $DryRun -and -not $OutputDirectory)) {
            Stop-Export 2 InvalidSshOptions 'MihomoSsh requires TunnelKeyPath and, unless DryRun, OutputDirectory. Omit SocksPort and SshHostAlias.'
        }
    } elseif ($bound.ContainsKey('KnownHostsPath') -or $bound.ContainsKey('HostKey') -or
              $bound.ContainsKey('ExpectedHostKeyFingerprint')) {
        Stop-Export 2 InvalidSocksOptions 'Host key options apply only to MihomoSsh.'
    }
    if ($bound.ContainsKey('TunnelKeyPath') -and [string]::IsNullOrWhiteSpace($TunnelKeyPath)) {
        Stop-Export 2 EmptyKeyPath 'Specify a nonempty TunnelKeyPath.'
    }
    if (-not $nativeSsh -and $TunnelKeyPath -match '[\x00-\x1f\x7f"%]|\$\{') {
        Stop-Export 2 InvalidIdentity 'IdentityFile must be a literal single-line path without SSH expansion tokens.'
    }
    $namePattern = '\A[A-Za-z][A-Za-z0-9_-]{0,62}\z'
    if ($TunnelUser -cnotmatch '\A[A-Za-z_][A-Za-z0-9_.-]{0,31}\z' -or
        [string]::Equals($TunnelUser, 'root', [StringComparison]::OrdinalIgnoreCase)) {
        Stop-Export 2 InvalidUser 'Use a valid non-root tunnel account.'
    }
    if ($ProxyName -cnotmatch $namePattern -or
        $ProxyName.ToUpperInvariant() -cmatch '\A(DIRECT|REJECT|REJECT-DROP|PASS|COMPATIBLE|GLOBAL)\z') {
        Stop-Export 2 InvalidProxy 'Use a valid non-reserved proxy name.'
    }
    if ([string]::Equals($ProxyName, $groupName, [StringComparison]::OrdinalIgnoreCase)) {
        Stop-Export 2 NameConflict 'ProxyName must differ from the GCP-Tunnel group.'
    }
    $result.ProxyName = $ProxyName
    $result.TunnelUser = $TunnelUser
    $result.SshPort = Get-PortNumber $SshPort 1
    if (-not $nativeSsh) {
        if ($SshHostAlias -cnotmatch $namePattern) { Stop-Export 2 InvalidAlias 'Invalid SSH host alias.' }
        $result.SshHostAlias = $SshHostAlias
        $result.SocksPort = Get-PortNumber $SocksPort 1024
    }

    $result.DomainRuleType = $DomainRuleType
    $label = '[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?'
    $seen = @{}
    foreach ($domain in $Domains) {
        $ip = $null
        if (-not $domain -or $domain.Length -gt 253 -or
            $domain -cnotmatch ('\A(' + $label + '\.)+' + $label + '\z') -or
            $domain -cmatch '\.[0-9]+\z' -or [Net.IPAddress]::TryParse($domain, [ref]$ip)) {
            Stop-Export 2 InvalidDomain 'Use separate multi-label ASCII DNS names without wildcards, IPs or commas.'
        }
        $lower = $domain.ToLowerInvariant()
        if (-not $seen.ContainsKey($lower)) {
            $seen[$lower] = $true
            $result.Domains += $lower
        }
    }
    if ($bound.ContainsKey('HostAddress')) {
        if ($bound.ContainsKey('Project') -or $bound.ContainsKey('Zone') -or $bound.ContainsKey('Instance') -or
            -not (Test-PublicIPv4 $HostAddress)) {
            Stop-Export 2 InvalidAddress 'Supply one canonical public IPv4 address without Project, Zone or Instance.'
        }
        $result.Source = 'Direct'
        $result.HostAddress = $HostAddress
        $result.NetworkTier = $NetworkTier
    } else {
        if ($Project -cnotmatch '\A[a-zA-Z0-9][a-zA-Z0-9.:-]*\z' -or
            $Zone -cnotmatch '\A[a-zA-Z0-9][a-zA-Z0-9-]*\z' -or
            $Instance -cnotmatch '\A[a-zA-Z0-9][a-zA-Z0-9-]*\z') {
            Stop-Export 2 InvalidInstance 'Supply HostAddress or the complete Project, Zone and Instance tuple.'
        }
        $result.Source = 'Gcloud'
    }
}

function Find-Gcloud {
    if ($bound.ContainsKey('GcloudPath')) {
        $file = Get-Item -LiteralPath $GcloudPath -ErrorAction Stop
        if ($file.PSIsContainer -or $file.Extension.ToLowerInvariant() -cnotmatch '\A\.(cmd|exe|bat)\z') {
            throw 'Invalid gcloud application.'
        }
        return $file.FullName
    }
    $found = Get-Command gcloud.cmd,gcloud.exe,gcloud -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($found) { return $found.Source }
    $fallback = 'D:\Program Files\google-cloud-sdk\bin\gcloud.cmd'
    if (Test-Path -LiteralPath $fallback -PathType Leaf) { return $fallback }
    throw 'Missing gcloud.'
}

# PS 5.1 ConvertFrom-Json accepts extensions and silently overwrites
# duplicate names. Check the original tokens before it builds the object.
function Assert-StrictRfc8259Object([string]$Text) {
    # \G anchors each token to the cursor. Only the four JSON whitespace
    # characters may separate tokens. The empty token is end of input.
    $stringToken = '"(?>[^"\\\x00-\x1f]+|\\(["\\/bfnrt]|u[0-9A-Fa-f]{4}))*"'
    $numberToken = '-?(0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?'
    $lexer = [regex]::new('\G[ \t\r\n]*([{}\[\],:]|true|false|null|' + $stringToken + '|' + $numberToken + '|\z)')
    $cursor = @{ Offset = 0; Token = '' }

    function Read-JsonToken {
        $tokenMatch = $lexer.Match($Text, $cursor.Offset)
        if (-not $tokenMatch.Success) { throw 'Invalid JSON token.' }
        $cursor.Offset += $tokenMatch.Length
        $cursor.Token = $tokenMatch.Groups[1].Value
    }

    function Get-JsonMemberName([string]$Token) {
        if (-not $Token.StartsWith('"', [StringComparison]::Ordinal)) { throw 'Expected a quoted name.' }
        $name = $Token.Substring(1, $Token.Length - 2)
        if (-not $name.Contains('\')) { return $name }
        # Decode exactly once. A literal escaped backslash followed by
        # uXXXX must not be reinterpreted as a Unicode escape.
        return [regex]::Replace($name, '\\(u[0-9A-Fa-f]{4}|.)', {
            param($escape)
            $code = $escape.Groups[1].Value
            if ($code.Length -eq 5) { return [char][Convert]::ToInt32($code.Substring(1), 16) }
            switch -CaseSensitive ($code) {
                'b' { return [char]8 }
                'f' { return [char]12 }
                'n' { return [char]10 }
                'r' { return [char]13 }
                't' { return [char]9 }
                default { return $code }
            }
        })
    }

    # Enter on the first token of a value, leave on its following delimiter.
    function Read-JsonValue([int]$Depth) {
        $object = $cursor.Token -ceq '{'
        if ($object -or $cursor.Token -ceq '[') {
            if ($Depth -ge 64) { throw 'JSON exceeds 64 levels.' }
            $closing = ']'
            if ($object) {
                $closing = '}'
                $keys = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
            }
            Read-JsonToken
            if ($cursor.Token -cne $closing) {
                while ($true) {
                    if ($object) {
                        $key = Get-JsonMemberName $cursor.Token
                        if (-not $keys.Add($key)) { throw 'Duplicate JSON member.' }
                        Read-JsonToken
                        if ($cursor.Token -cne ':') { throw 'Missing member separator.' }
                        Read-JsonToken
                    }
                    Read-JsonValue ($Depth + 1)
                    if ($cursor.Token -ceq $closing) { break }
                    if ($cursor.Token -cne ',') { throw 'Missing JSON delimiter.' }
                    Read-JsonToken
                }
            }
        } elseif ($cursor.Token -cin '',']','}',',',':') {
            throw 'Expected a JSON value.'
        }
        Read-JsonToken
    }

    Read-JsonToken
    if ($cursor.Token -cne '{') { throw 'Expected the instance object.' }
    Read-JsonValue 0
    if ($cursor.Token.Length) { throw 'Trailing JSON input.' }
}

function Get-ExactJsonProperty([object]$Obj, [string]$Name) {
    if ($Obj -isnot [System.Management.Automation.PSCustomObject]) { throw 'Expected a JSON object.' }
    # Check all names even after finding the exact spelling. Return the
    # property itself so that the pipeline cannot flatten an array value.
    $match = $null
    foreach ($prop in $Obj.PSObject.Properties) {
        if ([string]::Equals($prop.Name, $Name, [StringComparison]::Ordinal)) {
            $match = $prop
        } elseif ([string]::Equals($prop.Name.Replace([string][char]0, ''), $Name, [StringComparison]::OrdinalIgnoreCase)) {
            throw "Unexpected JSON property casing or control character: $Name"
        }
    }
    return $match
}

function Get-InstanceAccess {
    $previous = $env:CLOUDSDK_METRICS_REQUEST_ATTRIBUTION
    try {
        $exe = Find-Gcloud
        $env:CLOUDSDK_METRICS_REQUEST_ATTRIBUTION = 'gcp-iso-tunnel'
        $arguments = @('compute','instances','describe',$Instance,"--zone=$Zone","--project=$Project",'--quiet','--format=json')
        # Windows PowerShell wraps redirected native stderr in ErrorRecord.
        $ErrorActionPreference = 'Continue'
        $lines = & $exe @arguments 2>&1
        $code = $LASTEXITCODE
        $ErrorActionPreference = 'Stop'
        $raw = ($lines | Where-Object { $_ -is [string] }) -join "`n"
        if ($code -ne 0) { throw 'Describe failed.' }
        Assert-StrictRfc8259Object $raw
        $vm = ConvertFrom-Json -InputObject $raw
        # Validate the raw arrays before iteration. A pipeline would flatten
        # nested arrays and could silently discard null or malformed elements.
        $interfaces = Get-ExactJsonProperty $vm 'networkInterfaces'
        if ($null -eq $interfaces -or $interfaces.Value -isnot [System.Array]) { throw 'Invalid network interfaces.' }
        $access = $null
        foreach ($nic in $interfaces.Value) {
            if ($nic -isnot [System.Management.Automation.PSCustomObject] -or
                -not @($nic.PSObject.Properties).Count) { throw 'Invalid network interface.' }
            $configs = Get-ExactJsonProperty $nic 'accessConfigs'
            if ($null -eq $configs) { continue }
            if ($configs.Value -isnot [System.Array]) { throw 'Invalid access configs.' }
            foreach ($entry in $configs.Value) {
                $type = Get-ExactJsonProperty $entry 'type'
                $address = Get-ExactJsonProperty $entry 'natIP'
                $tier = Get-ExactJsonProperty $entry 'networkTier'
                if ($null -eq $type -or -not (Test-OrdinalString $type.Value 'ONE_TO_ONE_NAT') -or
                    $null -eq $address -or -not (Test-PublicIPv4 $address.Value) -or
                    $null -eq $tier -or $tier.Value -isnot [string] -or $tier.Value -cnotmatch '\A(PREMIUM|STANDARD)\z') {
                    throw 'Invalid access config.'
                }
                if ($null -ne $access) { throw 'Ambiguous NAT.' }
                $access = [pscustomobject]@{ natIP = $address.Value; networkTier = $tier.Value }
            }
        }
        if ($null -eq $access) { throw 'Missing NAT.' }
        return $access
    } catch {
        Stop-Export 3 DescribeFailed 'Cannot resolve exactly one public ONE_TO_ONE_NAT IPv4 and network tier from gcloud.'
    } finally {
        $env:CLOUDSDK_METRICS_REQUEST_ATTRIBUTION = $previous
    }
}

function Resolve-Endpoint {
    if (Test-OrdinalString $result.Source 'Gcloud') {
        $access = Get-InstanceAccess
        if (-not (Test-OrdinalString $NetworkTier 'UNKNOWN') -and
            -not (Test-OrdinalString $NetworkTier $access.networkTier)) {
            Stop-Export 2 TierConflict 'NetworkTier disagrees with the instance.'
        }
        $result.HostAddress = $access.natIP
        $result.NetworkTier = $access.networkTier
    }
    $result.AntiLoopbackRule = 'IP-CIDR,' + $result.HostAddress + '/32,DIRECT,no-resolve'
    if (-not (Test-OrdinalString $result.NetworkTier 'STANDARD')) {
        $result.Warnings += 'PREMIUM egress to mainland China starts at $0.23/GiB. Check the tier and rules before use.'
    }
    if (-not $result.Domains.Count) {
        $result.Warnings += 'Without Domains, all non-CN, non-LAN traffic uses the VPS (MATCH,GCP-Tunnel). GEOIP needs the client MMDB.'
    }
    if ($nativeSsh) {
        $result.Warnings += 'The published YAML profile embeds a private key. Protect client copies and disable cloud sync.'
    } elseif (-not $TunnelKeyPath) {
        $result.Warnings += 'Replace <LOCAL_TUNNEL_PRIVKEY> with a literal local identity path before starting SSH.'
    }
}

# Bind the kernel32 calls in memory. Add-Type on Windows PowerShell
# uses an on-disk compiler, including during an otherwise read-only DryRun.
function Initialize-NativeFiles {
    if ('IsoTunnel.NativeFilesV3' -as [type]) { return }
    $assemblyName = [Reflection.AssemblyName]::new('IsoTunnel.FileApi')
    $assembly = [Reflection.Emit.AssemblyBuilder]::DefineDynamicAssembly($assemblyName, 'Run')
    $module = $assembly.DefineDynamicModule('Files')
    $builder = $module.DefineType('IsoTunnel.NativeFilesV3', 'Public, Sealed, Abstract')
    $handleType = [Microsoft.Win32.SafeHandles.SafeFileHandle]
    # Preserve the native error so an inaccessible boundary cannot be
    # mistaken for a dangling link. DefinePInvokeMethod omits SetLastError.
    $import = [Runtime.InteropServices.DllImportAttribute]
    $attribute = [Reflection.Emit.CustomAttributeBuilder]::new(
        $import.GetConstructor([type[]]@([string])), [object[]]@('kernel32.dll'),
        [Reflection.FieldInfo[]]@($import.GetField('SetLastError'), $import.GetField('CharSet'), $import.GetField('ExactSpelling')),
        [object[]]@($true, [Runtime.InteropServices.CharSet]::Unicode, $true))
    foreach ($api in @(
        @{ Name = 'CreateDirectoryW'; Return = [bool]; Args = [type[]]@([string],[IntPtr]) },
        @{ Name = 'CreateFileW'; Return = $handleType
           Args = [type[]]@([string],[uint32],[uint32],[IntPtr],[uint32],[uint32],[IntPtr]) },
        @{ Name = 'GetFileInformationByHandle'; Return = [int]; Args = [type[]]@($handleType,[IntPtr]) },
        @{ Name = 'GetFinalPathNameByHandleW'; Return = [uint32]
           Args = [type[]]@($handleType,[Text.StringBuilder],[uint32],[uint32]) }
    )) {
        $method = $builder.DefineMethod($api.Name, 'Public, Static, PinvokeImpl', $api.Return, $api.Args)
        $method.SetCustomAttribute($attribute)
        $method.SetImplementationFlags('PreserveSig')
    }
    [void]$builder.CreateType()
}

function Get-LocalPath([string]$Value, [switch]$ResolveBoundary) {
    # Check raw components before Win32 or GetFullPath can erase trailing
    # dots/spaces, change drives, or interpret a stream or device name.
    $path = $Value.Replace('/', '\')
    if ($path -cmatch '\A[\u00AD\uFEFF\u034F\uFE00-\uFE0F\p{Cf}]+~\\') { throw 'Ambiguous home prefix.' }
    if ($path.StartsWith('~\', [StringComparison]::Ordinal)) {
        if ([string]::IsNullOrWhiteSpace($env:USERPROFILE) -or $env:USERPROFILE -cnotmatch '\A[A-Za-z]:[\\/]') {
            throw 'A local user profile is required to expand the home directory.'
        }
        $path = [IO.Path]::Combine($env:USERPROFILE.Replace('/', '\'), $path.Substring(2))
    }
    if (-not [IO.Path]::IsPathRooted($path)) {
        $path = [IO.Path]::Combine($ExecutionContext.SessionState.Path.CurrentFileSystemLocation.Path, $path)
    }
    if ($path -cnotmatch '\A[A-Za-z]:\\' -or $path.Substring(3) -match '[:<>"|?*\x00-\x1f\x7f]') {
        throw 'Not a local filesystem path.'
    }
    foreach ($part in $path.Substring(3).Split('\')) {
        if ($part -cmatch '\A\.{1,2}\z') { continue }
        if ($part -match '[. ]\z|\A(CON|CONIN\$|CONOUT\$|AUX|NUL|PRN|COM[0-9\u00b9\u00b2\u00b3]|LPT[0-9\u00b9\u00b2\u00b3]) *(\.|\z)') {
            throw 'Ambiguous path component.'
        }
    }
    $full = [IO.Path]::GetFullPath($path)
    $drive = [IO.DriveInfo]::new([IO.Path]::GetPathRoot($full))
    $driveType = $drive.DriveType
    if ($ResolveBoundary -and $driveType -in [IO.DriveType]::Network, [IO.DriveType]::NoRootDirectory) { return $null }
    if ($driveType -notin [IO.DriveType]::Fixed, [IO.DriveType]::Removable) { throw 'Non-local drive.' }
    if ($full.Length -gt 3) { $full = $full.TrimEnd('\') }
    return $full
}

function Get-EntryAttributes([string]$Path) {
    # File.Exists also returns false on access errors. Only a missing name
    # may be treated as absent here (including repository markers).
    try { return [IO.File]::GetAttributes($Path) }
    catch [IO.FileNotFoundException] { return $null }
    catch [IO.DirectoryNotFoundException] { return $null }
}

function Get-HandleInfo([Microsoft.Win32.SafeHandles.SafeFileHandle]$Handle) {
    # BY_HANDLE_FILE_INFORMATION: attributes, volume serial, nNumberOfLinks,
    # and file index (high, low) are DWORDs at offsets 0, 28, 40, 44, 48.
    $info = [Runtime.InteropServices.Marshal]::AllocHGlobal(52)
    try {
        $identified = [IsoTunnel.NativeFilesV3]::GetFileInformationByHandle($Handle, $info)
        $infoError = [Runtime.InteropServices.Marshal]::GetLastWin32Error()
        if (-not $identified) { throw [ComponentModel.Win32Exception]::new($infoError) }
        $flags = [Runtime.InteropServices.Marshal]::ReadInt32($info, 0)
        $id = foreach ($offset in 28,44,48) { [Runtime.InteropServices.Marshal]::ReadInt32($info, $offset) }
        return [pscustomobject]@{
            Flags = $flags
            Directory = [bool]($flags -band [IO.FileAttributes]::Directory)
            Links = [Runtime.InteropServices.Marshal]::ReadInt32($info, 40)
            Id = $id -join ':'
        }
    } finally {
        [Runtime.InteropServices.Marshal]::FreeHGlobal($info)
    }
}

function Get-FileEntry([string]$Path, [switch]$Pin, [switch]$Ancestor, [switch]$ResolveBoundary) {
    $attributes = Get-EntryAttributes $Path
    if ($null -eq $attributes) { return $null }
    if (-not $ResolveBoundary -and ($attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'Reparse point.'
    }

    # Open the entry itself. OPEN_EXISTING, BACKUP_SEMANTICS, OPEN_REPARSE_POINT.
    # A pin requests FILE_READ_DATA/FILE_LIST_DIRECTORY and withholds
    # FILE_SHARE_DELETE: only a handle with data access takes part in sharing
    # checks, so the pinned leaf directory or input file cannot be renamed or
    # replaced. An ancestor that denies this access falls back to no data
    # access; NTFS still refuses to rename it while a child handle is open.
    # Unpinned identity probes keep no data access.
    $share = [uint32]7
    $access = [uint32]0
    if ($Pin) {
        $share = 3
        $access = 1
    }
    $openFlags = 0x02200000
    # Follow only protected directory roots, never an input or output path.
    # A redirected .ssh directory must also block its physical destination.
    if ($ResolveBoundary) { $openFlags = 0x02000000 }
    $handle = [IsoTunnel.NativeFilesV3]::CreateFileW($Path, $access, $share, [IntPtr]::Zero, 3, $openFlags, [IntPtr]::Zero)
    $openError = [Runtime.InteropServices.Marshal]::GetLastWin32Error()
    if ($handle.IsInvalid -and $Pin -and $Ancestor -and $openError -in 5,32) {
        $handle.Dispose()
        $handle = [IsoTunnel.NativeFilesV3]::CreateFileW($Path, 0, $share, [IntPtr]::Zero, 3, $openFlags, [IntPtr]::Zero)
        $openError = [Runtime.InteropServices.Marshal]::GetLastWin32Error()
    }
    try {
        if ($handle.IsInvalid) { throw [ComponentModel.Win32Exception]::new($openError) }
        $info = Get-HandleInfo $handle
        $directory = $info.Directory
        if ((-not $ResolveBoundary) -and ($info.Flags -band [IO.FileAttributes]::ReparsePoint)) {
            throw 'Unsafe reparse point.'
        }
        if (-not $ResolveBoundary -and -not $directory -and $info.Links -ne 1) { throw 'Unsafe link.' }
        $buffer = [Text.StringBuilder]::new(32768)
        $count = [IsoTunnel.NativeFilesV3]::GetFinalPathNameByHandleW($handle, $buffer, $buffer.Capacity, 0)
        $finalError = [Runtime.InteropServices.Marshal]::GetLastWin32Error()
        if (-not $count) { throw [ComponentModel.Win32Exception]::new($finalError) }
        if ($count -ge $buffer.Capacity -or
            -not $buffer.ToString().StartsWith('\\?\', [StringComparison]::Ordinal)) { throw 'Cannot resolve final path.' }
        $finalPath = $buffer.ToString().Substring(4)
        if ($finalPath.StartsWith('UNC\', [StringComparison]::OrdinalIgnoreCase) -or
            $finalPath -cnotmatch '\A[A-Za-z]:\\') {
            if ($ResolveBoundary) { return $null }
            throw 'Non-local final path.'
        }
        $canonical = Get-LocalPath $finalPath -ResolveBoundary:$ResolveBoundary
        if (-not $canonical) { return $null }
        $lease = $null
        if ($Pin) {
            $lease = $handle
            $handles.Add($handle)
            $handle = $null
        }
        return [pscustomobject]@{ Path = $canonical; Directory = $directory; Id = $info.Id; Lease = $lease }
    } finally {
        if ($handle) { $handle.Dispose() }
    }
}

function Get-BlockedRoots {
    $boundaries = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    [void]$boundaries.Add([IO.Path]::GetDirectoryName($PSScriptRoot))
    foreach ($profileRoot in @($env:USERPROFILE, $HOME, [Environment]::GetFolderPath('UserProfile'))) {
        if ([string]::IsNullOrWhiteSpace($profileRoot)) { continue }
        [void]$boundaries.Add($profileRoot.Replace('/', '\').TrimEnd('\') + '\.ssh')
    }
    if ($nativeSsh) {
        foreach ($root in @($env:PUBLIC, $env:SystemRoot, $env:ProgramData, $env:ProgramFiles,
                            ${env:ProgramFiles(x86)}, $env:ProgramW6432, [Environment]::GetFolderPath('Windows'),
                            [Environment]::GetFolderPath('CommonApplicationData'), [Environment]::GetFolderPath('CommonDocuments'))) {
            if (-not [string]::IsNullOrWhiteSpace($root)) { [void]$boundaries.Add($root.Replace('/', '\')) }
        }
    }
    foreach ($boundary in $boundaries) {
        # Always block the logical name. A dangling or non-local protected
        # root has no usable local alias. Never relax input/output checks.
        $boundary
        if ($boundary -cnotmatch '\A[A-Za-z]:\\') { continue }
        try {
            $local = Get-LocalPath $boundary -ResolveBoundary
            if (-not $local) { continue }
            $local
            # Protect a future leaf too: an existing profile or public root
            # may be redirected even when the protected subtree is absent.
            $tail = [Collections.Generic.Stack[string]]::new()
            $ancestor = $local
            while ($ancestor) {
                $physical = Get-FileEntry $ancestor -ResolveBoundary
                if ($physical) {
                    if ($physical.Directory) {
                        $resolved = $physical.Path
                        foreach ($part in $tail) { $resolved = [IO.Path]::Combine($resolved, $part) }
                        $resolved
                    }
                    break
                }
                $tail.Push([IO.Path]::GetFileName($ancestor))
                $ancestor = [IO.Path]::GetDirectoryName($ancestor)
            }
        } catch {
            $cause = $_.Exception.GetBaseException()
            if ($cause -is [ComponentModel.Win32Exception]) {
                $code = $cause.NativeErrorCode
            } elseif ($cause -is [IO.IOException] -and (($cause.HResult -shr 16) -band 65535) -eq 0x8007) {
                $code = $cause.HResult -band 65535
            } else {
                throw
            }
            if ($code -notin 2,3,21,53,67,123,1921) { throw }
            continue
        }
    }
}

function Test-AtOrBelow([string]$Path, [string]$Root) {
    return ($Path.Equals($Root, [StringComparison]::OrdinalIgnoreCase) -or
        $Path.StartsWith($Root + '\', [StringComparison]::OrdinalIgnoreCase))
}

function Assert-OutputLocation([string]$Path) {
    foreach ($root in $blockedRoots) {
        $norm = $root.Replace('/', '\').TrimEnd('\')
        if (-not $norm) { continue }
        if (Test-AtOrBelow $Path $norm) { throw 'Protected location.' }
    }
    if ($Path -match '(^|\\)\.git(\\|$)' -or
        ($nativeSsh -and $Path -match '\A[A-Za-z]:\\(Windows|Program Files( \(x86\))?|ProgramData|Users\\(Public|Default)|System Volume Information|\$Recycle\.Bin)(\\|$)')) {
        throw 'Protected directory.'
    }
}

function Assert-OutsideRepository([string]$Path) {
    if ($null -ne (Get-EntryAttributes ([IO.Path]::Combine($Path,'.git'))) -or
        ($null -ne (Get-EntryAttributes ([IO.Path]::Combine($Path,'HEAD'))) -and
         $null -ne (Get-EntryAttributes ([IO.Path]::Combine($Path,'objects'))) -and
         $null -ne (Get-EntryAttributes ([IO.Path]::Combine($Path,'refs'))))) {
        throw 'Repository or worktree.'
    }
}

function Get-DirectoryChain([string]$Path) {
    $stack = New-Object 'System.Collections.Generic.Stack[string]'
    while ($Path) {
        $stack.Push($Path)
        $Path = [IO.Path]::GetDirectoryName($Path)
    }
    return $stack.ToArray()
}

function New-PrivateDirectory([string]$Path, [string]$ExpectedPath, $CreatedDirectories) {
    $record = [pscustomobject]@{
        Path = $Path; ExpectedPath = $ExpectedPath; Id = $null; Lease = $null; Pinned = $false
    }
    $acl = New-PrivateAcl -Directory
    $descriptor = $acl.GetSecurityDescriptorBinaryForm()
    # SECURITY_ATTRIBUTES: DWORD length, aligned pointer, BOOL inherit.
    # Store the self-relative descriptor after the structure in one buffer.
    $width = [IntPtr]::Size
    $size = 3 * $width
    $attributes = [Runtime.InteropServices.Marshal]::AllocHGlobal($size + $descriptor.Length)
    try {
        $security = [IntPtr]::Add($attributes, $size)
        [Runtime.InteropServices.Marshal]::Copy($descriptor, 0, $security, $descriptor.Length)
        [Runtime.InteropServices.Marshal]::WriteInt32($attributes, 0, $size)
        [Runtime.InteropServices.Marshal]::WriteIntPtr($attributes, $width, $security)
        [Runtime.InteropServices.Marshal]::WriteInt32($attributes, (2 * $width), 0)
        $created = [IsoTunnel.NativeFilesV3]::CreateDirectoryW($Path, $attributes)
        $code = [Runtime.InteropServices.Marshal]::GetLastWin32Error()
        if ($created) {
            $CreatedDirectories.Push($record)
            return $record
        }
        # ERROR_ALREADY_EXISTS: validate the winner, never claim ownership.
        if ($code -eq 183) { return $null }
        throw [ComponentModel.Win32Exception]::new($code)
    } finally {
        [Runtime.InteropServices.Marshal]::FreeHGlobal($attributes)
    }
}

function Get-CheckedDirectory([string]$Path, [switch]$OutputPath, [switch]$Create, $CreatedDirectories) {
    if ($OutputPath) {
        Assert-OutputLocation $Path
        if ($Path.Length -le 3 -or ($nativeSsh -and $Path -match '\A[A-Za-z]:\\Users\z')) {
            throw 'Use a dedicated output directory.'
        }
        if ($nativeSsh -and -not (Test-OrdinalString ([IO.DriveInfo]::new([IO.Path]::GetPathRoot($Path)).DriveFormat) 'NTFS')) {
            throw 'NTFS required.'
        }
    }
    $physical = $null
    $pinnedPaths = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($current in (Get-DirectoryChain $Path)) {
        # Only the requested leaf may not fall back to a pin without data access.
        $isAncestor = -not (Test-OrdinalString $current $Path)
        $fsEntry = Get-FileEntry $current -Pin -Ancestor:$isAncestor
        if (-not $fsEntry -and $Create) {
            if (-not $physical) { throw 'Missing root.' }
            if ($nativeSsh) {
                $expectedPath = [IO.Path]::Combine($physical, [IO.Path]::GetFileName($current))
                $record = New-PrivateDirectory $current $expectedPath $CreatedDirectories
            } else {
                [void][IO.Directory]::CreateDirectory($current)
            }
            $fsEntry = Get-FileEntry $current -Pin -Ancestor:$isAncestor
            if (-not $fsEntry -or -not $fsEntry.Directory) { throw 'Missing output directory.' }
            if ($nativeSsh) {
                if (-not [string]::Equals($fsEntry.Path, $expectedPath, [StringComparison]::OrdinalIgnoreCase)) {
                    throw 'Unexpected directory path.'
                }
                if ($null -ne $record) {
                    $record.Path = $fsEntry.Path
                    $record.Id = $fsEntry.Id
                    $record.Lease = $fsEntry.Lease
                    $record.Pinned = $true
                }
                Assert-PrivateAcl $fsEntry.Path -Directory
            }
        }
        if ($fsEntry) {
            if (-not $fsEntry.Directory) { throw 'Expected directory.' }
            $physical = $fsEntry.Path
            [void]$pinnedPaths.Add($physical)
            if ($OutputPath) { Assert-OutsideRepository $current }
        } else {
            if (-not $physical) { throw 'Missing root.' }
            $physical = [IO.Path]::Combine($physical, [IO.Path]::GetFileName($current))
        }
    }
    # SUBST and short names can conceal ancestors outside the logical tree.
    if (-not [string]::Equals($physical, $Path, [StringComparison]::OrdinalIgnoreCase)) {
        if ($OutputPath) { Assert-OutputLocation $physical }
        foreach ($ancestor in (Get-DirectoryChain $physical)) {
            # Do not add a second delete-blocking lease to a new directory.
            $resolved = Get-FileEntry $ancestor -Pin:(-not $pinnedPaths.Contains($ancestor)) `
                -Ancestor:(-not (Test-OrdinalString $ancestor $physical))
            if (-not $resolved) { break }
            if (-not $resolved.Directory) { throw 'Invalid physical ancestor.' }
            if ($OutputPath) { Assert-OutsideRepository $ancestor }
        }
    }
    if ($OutputPath -and $nativeSsh -and $fsEntry) { Assert-PrivateAcl $physical -Directory }
    return $physical
}

function New-PrivateAcl([switch]$Directory) {
    # The .NET equivalents of icacls /inheritance:r /grant:r
    # "*${sid}:(OI)(CI)F" and "*${sid}:F", applied in the create call itself.
    if ($Directory) {
        $acl = [Security.AccessControl.DirectorySecurity]::new()
        $inherit = [Security.AccessControl.InheritanceFlags]'ObjectInherit, ContainerInherit'
    } else {
        $acl = [Security.AccessControl.FileSecurity]::new()
        $inherit = [Security.AccessControl.InheritanceFlags]::None
    }
    $acl.SetOwner($sid)
    $acl.SetAccessRuleProtection($true, $false)
    $rule = [Security.AccessControl.FileSystemAccessRule]::new($sid, 'FullControl', $inherit, 'None', 'Allow')
    $acl.AddAccessRule($rule)
    return $acl
}

function Assert-PrivateAcl([string]$Path, [switch]$Directory) {
    $sidType = [Security.Principal.SecurityIdentifier]
    if ($Directory) {
        if (Test-OrdinalString $PSVersionTable.PSEdition 'Desktop') { $acl = [IO.Directory]::GetAccessControl($Path) }
        else { $acl = [IO.FileSystemAclExtensions]::GetAccessControl([IO.DirectoryInfo]::new($Path)) }
        $inherit = [Security.AccessControl.InheritanceFlags]'ObjectInherit, ContainerInherit'
    } else {
        if (Test-OrdinalString $PSVersionTable.PSEdition 'Desktop') { $acl = [IO.File]::GetAccessControl($Path) }
        else { $acl = [IO.FileSystemAclExtensions]::GetAccessControl([IO.FileInfo]::new($Path)) }
        $inherit = [Security.AccessControl.InheritanceFlags]::None
    }
    $rules = $acl.GetAccessRules($true, $true, $sidType)
    if (-not $acl.GetOwner($sidType).Equals($sid) -or -not $acl.AreAccessRulesProtected -or
        $rules.Count -ne 1 -or $rules[0].IsInherited -or -not $rules[0].IdentityReference.Equals($sid) -or
        $rules[0].AccessControlType -ne [Security.AccessControl.AccessControlType]::Allow -or
        $rules[0].FileSystemRights -ne [Security.AccessControl.FileSystemRights]::FullControl -or
        $rules[0].InheritanceFlags -ne $inherit -or
        $rules[0].PropagationFlags -ne [Security.AccessControl.PropagationFlags]::None) {
        throw 'Expected protected owner-only full control.'
    }
}

function Get-InputFile([string]$Name, [switch]$Required) {
    if ([string]::IsNullOrWhiteSpace($Name)) { Stop-Export 4 MissingInput 'Missing key or known_hosts path.' }
    $path = Get-LocalPath $Name
    $parent = Get-CheckedDirectory ([IO.Path]::GetDirectoryName($path))
    $path = [IO.Path]::Combine($parent, [IO.Path]::GetFileName($path))
    $entry = Get-FileEntry $path -Pin
    if ($entry -and -not $entry.Directory) { return $entry }
    if ($Required -or $entry) { Stop-Export 4 InvalidInputFile 'A required SSH input is missing or not a regular file.' }
    # Mode A also supports a future identity path.
    return [pscustomobject]@{ Path = $path; Id = $null }
}

function Get-CheckedTargetId([string]$Path) {
    $target = Get-FileEntry $Path
    if ($target) {
        if ($target.Directory -or -not [string]::Equals($target.Path, $Path, [StringComparison]::OrdinalIgnoreCase)) {
            throw 'Unexpected target.'
        }
        if ($nativeSsh) { Assert-PrivateAcl $Path }
    }
    foreach ($source in $identity, $trustFile) {
        if ($source -and ([string]::Equals($source.Path, $Path, [StringComparison]::OrdinalIgnoreCase) -or
            ($target -and (Test-OrdinalString $target.Id $source.Id)))) {
            throw 'Output aliases an input.'
        }
    }
    if ($target) { return $target.Id }
}

function Get-PublicationPlan {
    if (-not $OutputDirectory) { return }
    $logicalDirectory = Get-LocalPath $OutputDirectory
    $directory = Get-CheckedDirectory $logicalDirectory -OutputPath
    $names = @('iso-tunnel.conf', 'gcp-iso-tunnel.yaml')
    if ($nativeSsh) { $names = @('gcp-iso-tunnel.yaml') }
    # Even a future IdentityFile is a file, never an output directory or
    # one of its ancestors. Neither input nor output file can contain the other.
    foreach ($source in $identity, $trustFile) {
        if ($null -eq $source) { continue }
        if (Test-AtOrBelow $directory $source.Path) { throw 'Directory conflicts with an input file.' }
        foreach ($name in $names) {
            $path = [IO.Path]::Combine($directory, $name)
            if ((Test-AtOrBelow $source.Path $path) -or (Test-AtOrBelow $path $source.Path)) {
                throw 'Conflicting input and output files.'
            }
        }
    }
    $targets = foreach ($name in $names) {
        $path = [IO.Path]::Combine($directory, $name)
        $targetId = Get-CheckedTargetId $path
        [pscustomobject]@{
            Name = $name; Path = $path; Id = $targetId
            Stage = $null; StageId = $null; Published = $false
        }
    }
    if (-not $Force -and ($targets | Where-Object { $_.Id })) {
        Stop-Export 6 AlreadyExists 'An output already exists. Review the destination before using Force.'
    }
    return [pscustomobject]@{ LogicalDirectory = $logicalDirectory; Destination = $directory; Targets = @($targets) }
}

function Invoke-Keygen([string]$Arguments) {
    $start = [Diagnostics.ProcessStartInfo]::new()
    $start.FileName = (Get-Command ssh-keygen.exe -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
    $start.Arguments = $Arguments
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.RedirectStandardInput = $true
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    $proc = [Diagnostics.Process]::Start($start)
    try {
        $proc.StandardInput.Close()
        $output = $proc.StandardOutput.ReadToEndAsync()
        $diagnostics = $proc.StandardError.ReadToEndAsync()
        if (-not $proc.WaitForExit(15000)) {
            $proc.Kill()
            if (-not $proc.WaitForExit(5000)) { throw 'Timed out stopping key validation.' }
            throw 'Key validation timed out.'
        }
        if ($proc.ExitCode -ne 0 -or $diagnostics.Result.Trim()) { throw 'Key validation failed.' }
        return $output.Result
    } finally {
        $proc.Dispose()
    }
}

function ConvertTo-HostPin([string]$Line) {
    $match = [regex]::Match($Line, '\Assh-ed25519[ \t]+([A-Za-z0-9+/]{68})([ \t]+[^\r\n\x00]*)?\z')
    if (-not $match.Success) { throw 'Invalid host public key.' }
    $base64 = $match.Groups[1].Value
    $wire = [Convert]::FromBase64String($base64)
    # uint32(11), "ssh-ed25519", uint32(32), 32 public key bytes.
    $prefix = '00-00-00-0B-73-73-68-2D-65-64-32-35-35-31-39-00-00-00-20'
    if ($wire.Length -ne 51 -or -not (Test-OrdinalString ([BitConverter]::ToString($wire, 0, 19)) $prefix)) {
        throw 'Invalid ED25519 wire format.'
    }
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $fingerprint = 'SHA256:' + [Convert]::ToBase64String($sha.ComputeHash($wire)).TrimEnd('=')
    } finally { $sha.Dispose() }
    return [pscustomobject]@{ Key = "ssh-ed25519 $base64"; Fingerprint = $fingerprint }
}

function Get-TrustedHostPin {
    try {
        $query = $result.HostAddress
        if ($result.SshPort -ne 22) { $query = '[{0}]:{1}' -f $query, $result.SshPort }
        $records = Invoke-Keygen ('-F "{0}" -f "{1}"' -f $query, $trustFile.Path)
        $pin = $null
        foreach ($line in ($records -split '\r?\n')) {
            if (-not $line.Trim() -or $line -match '^\s*#') { continue }
            $fields = $line.Trim() -split '[ \t]+', 3
            if ($fields.Count -lt 3 -or $fields[0] -match '^@|[*!?]') { throw 'Unsafe trust marker or pattern.' }
            # -F validates the salted hash against the exact IP/port query.
            if ($fields[0] -cnotmatch '\A\|1\|[A-Za-z0-9+/]{27}=\|[A-Za-z0-9+/]{27}=\z' -and
                [array]::IndexOf($fields[0].Split(','), $query) -lt 0) { throw 'Non-exact host match.' }
            if (-not (Test-OrdinalString $fields[1] 'ssh-ed25519')) { continue }
            $candidate = ConvertTo-HostPin ($fields[1] + ' ' + $fields[2])
            if ($pin -and -not (Test-OrdinalString $pin.Key $candidate.Key)) { throw 'Conflicting host keys.' }
            $pin = $candidate
        }
        if (-not $pin) { throw 'Missing ED25519 host key.' }
        # Canonical base64 of exactly 51 bytes is a one-to-one encoding.
        if ($bound.ContainsKey('HostKey') -and -not (Test-OrdinalString (ConvertTo-HostPin $HostKey).Key $pin.Key)) {
            throw 'Host pin mismatch.'
        }
        if ($bound.ContainsKey('ExpectedHostKeyFingerprint') -and
            ($ExpectedHostKeyFingerprint -cnotmatch '\ASHA256:[A-Za-z0-9+/]{43}\z' -or
             -not (Test-OrdinalString $ExpectedHostKeyFingerprint $pin.Fingerprint))) { throw 'Host fingerprint mismatch.' }
        $result.HostKeyFingerprint = $pin.Fingerprint
        return $pin.Key
    } catch {
        Stop-Export 4 HostTrust 'Check the exact known_hosts ED25519 entry, host key and fingerprint. Conflicts, markers and wildcards are refused.'
    }
}

function Read-SshLength([byte[]]$Data, [ref]$Offset) {
    if ($Offset.Value + 4 -gt $Data.Length) { throw 'Truncated SSH field.' }
    $length = [Net.IPAddress]::NetworkToHostOrder([BitConverter]::ToInt32($Data, $Offset.Value))
    $Offset.Value += 4
    if ($length -lt 0 -or $length -gt ($Data.Length - $Offset.Value)) { throw 'Invalid SSH field.' }
    return $length
}

function Assert-OpenSshHeader([byte[]]$Data) {
    if ($Data.Length -lt 15 -or
        -not (Test-OrdinalString ([Text.Encoding]::ASCII.GetString($Data,0,15)) ("openssh-key-v1" + [char]0))) {
        throw 'Invalid OpenSSH header.'
    }
    $offset = 15
    # Both ciphername and kdfname must be "none", kdfoptions empty, nkeys 1.
    foreach ($field in 'ciphername','kdfname') {
        $size = Read-SshLength $Data ([ref]$offset)
        if ($size -ne 4 -or -not (Test-OrdinalString ([Text.Encoding]::ASCII.GetString($Data, $offset, $size)) 'none')) {
            throw "Unsupported OpenSSH $field."
        }
        $offset += $size
    }
    if ((Read-SshLength $Data ([ref]$offset)) -ne 0 -or (Read-SshLength $Data ([ref]$offset)) -ne 1) {
        throw 'Expected a single unencrypted identity.'
    }
    $publicLength = Read-SshLength $Data ([ref]$offset)
    $offset += $publicLength
    $privateLength = Read-SshLength $Data ([ref]$offset)
    if ($publicLength -le 0 -or $privateLength -le 8 -or $offset + $privateLength -ne $Data.Length) {
        throw 'Invalid OpenSSH payload.'
    }
}

function Read-TunnelIdentity {
    $payload = $null
    $bytes = $null
    $reader = $null
    try {
        $reader = [IO.File]::Open($identity.Path, 'Open', 'Read', 'Read')
        # The name may have been rebound before this open. Accept only the
        # pinned regular file with a single link.
        $opened = Get-HandleInfo $reader.SafeFileHandle
        if ($opened.Directory -or $opened.Links -ne 1 -or [string]::IsNullOrEmpty($identity.Id) -or
            -not (Test-OrdinalString $opened.Id $identity.Id)) {
            throw 'Identity changed.'
        }
        if (-not $reader.Length -or $reader.Length -gt 1MB) { throw 'Unexpected key size.' }
        $bytes = [byte[]]::new($reader.Length)
        $offset = 0
        while ($offset -lt $bytes.Length) {
            $size = $reader.Read($bytes, $offset, $bytes.Length - $offset)
            if ($size -le 0) { throw 'Incomplete identity.' }
            $offset += $size
        }
        $pem = [Text.Encoding]::ASCII.GetString($bytes).Replace("`r`n","`n")
        $pattern = '\A-----BEGIN ((OPENSSH |RSA |EC |DSA )?PRIVATE KEY)-----\n(?<body>[A-Za-z0-9+/=\n]+)\n-----END \1-----\n?\z'
        $block = [regex]::Match($pem, $pattern)
        if (-not $block.Success) { throw 'Expected one unencrypted PEM.' }
        $payload = [Convert]::FromBase64String($block.Groups['body'].Value)
        if (Test-OrdinalString $block.Groups[1].Value 'OPENSSH PRIVATE KEY') { Assert-OpenSshHeader $payload }
        # Require OpenSSH to parse the complete key too, without any prompt.
        # The FILE_READ_DATA pin (no delete sharing) blocks rename/replacement
        # and this reader (read sharing only) blocks writes until it exits.
        [void](Invoke-Keygen ('-y -P "" -f "{0}"' -f $identity.Path))
        return $pem.TrimEnd([char]10) + "`n"
    } catch {
        Stop-Export 4 InvalidIdentity 'Use one complete, unencrypted SSH private key readable by ssh-keygen.'
    } finally {
        if ($reader) { $reader.Dispose() }
        if ($null -ne $bytes) { [Array]::Clear($bytes, 0, $bytes.Length) }
        if ($null -ne $payload) { [Array]::Clear($payload, 0, $payload.Length) }
        $block = $pem = $bytes = $payload = $null
    }
}

function New-SshFragment {
    $keyName = '<LOCAL_TUNNEL_PRIVKEY>'
    if ($identity) {
        $keyName = $identity.Path.Replace('\','/')
        if ($keyName -match '[\x00-\x1f\x7f"%]|\$\{') {
            Stop-Export 2 InvalidIdentity 'The resolved IdentityFile path contains an SSH expansion token.'
        }
    }
    $lines = @(
        "Host $SshHostAlias"
        "    HostName $($result.HostAddress)"
        "    Port $($result.SshPort)"
        "    User $TunnelUser"
        ('    IdentityFile "{0}"' -f $keyName)
        '    IdentitiesOnly yes'
        '    StrictHostKeyChecking yes'
        '    ForwardAgent no'
        '    RequestTTY no'
        '    ExitOnForwardFailure yes'
        '    ServerAliveInterval 30'
        '    ServerAliveCountMax 3'
        "    DynamicForward 127.0.0.1:$($result.SocksPort)"
    )
    return ($lines -join "`n") + "`n"
}

# Every YAML string is double quoted. Keys are fixed literals, so a value
# can never introduce a newline, comment, mapping or YAML 1.1 boolean.
function ConvertTo-YamlString([string]$Value, [switch]$AllowNewline) {
    $allowed = '\A[\x20-\x7e]*\z'
    if ($AllowNewline) { $allowed = '\A[\x20-\x7e\n]*\z' }
    if ($null -eq $Value -or $Value -cnotmatch $allowed) {
        Stop-Export 2 InvalidInput 'A profile value contains an unsupported character.'
    }
    return '"' + $Value.Replace('\', '\\').Replace('"', '\"').Replace("`n", '\n') + '"'
}

# A standalone Mihomo profile: one proxy, one select group and a complete
# rule list ending in exactly one MATCH. Output is deterministic.
function New-ClashProfileYaml([string]$PrivateKey) {
    $lines = [Collections.Generic.List[string]]::new()
    try {
        $lines.Add('# gcp-iso-tunnel standalone Mihomo profile (' + $result.Mode + '). Import as a local subscription.')
        $lines.Add('proxies:')
        $lines.Add('  - name: ' + (ConvertTo-YamlString $ProxyName))
        if ($nativeSsh) {
            if (-not (Test-OrdinalString $PrivateKey '[REDACTED_PRIVATE_KEY]') -and
                $PrivateKey -cnotmatch '\A-----BEGIN [A-Z ]+-----\n([A-Za-z0-9+/=]+\n)+-----END [A-Z ]+-----\n\z') {
                Stop-Export 4 InvalidIdentity 'Use one complete, unencrypted SSH private key readable by ssh-keygen.'
            }
            $lines.Add('    type: "ssh"')
            $lines.Add('    server: ' + (ConvertTo-YamlString $result.HostAddress))
            $lines.Add('    port: ' + [string]$result.SshPort)
            $lines.Add('    username: ' + (ConvertTo-YamlString $TunnelUser))
            $lines.Add('    private-key: ' + (ConvertTo-YamlString $PrivateKey -AllowNewline))
            $lines.Add('    host-key:')
            $lines.Add('      - ' + (ConvertTo-YamlString $trustedKey))
            $lines.Add('    host-key-algorithms:')
            $lines.Add('      - "ssh-ed25519"')
        } else {
            $lines.Add('    type: "socks5"')
            $lines.Add('    server: "127.0.0.1"')
            $lines.Add('    port: ' + [string]$result.SocksPort)
        }
        $lines.Add('    udp: false')
        $lines.Add('proxy-groups:')
        $lines.Add('  - name: ' + (ConvertTo-YamlString $groupName))
        $lines.Add('    type: "select"')
        $lines.Add('    proxies:')
        $lines.Add('      - ' + (ConvertTo-YamlString $ProxyName))
        $lines.Add('      - "DIRECT"')
        $lines.Add('rules:')
        # The tunnel endpoint itself must never be captured by its own proxy.
        $rules = @($result.AntiLoopbackRule,
            'IP-CIDR,127.0.0.0/8,DIRECT,no-resolve', 'IP-CIDR,10.0.0.0/8,DIRECT,no-resolve',
            'IP-CIDR,172.16.0.0/12,DIRECT,no-resolve', 'IP-CIDR,192.168.0.0/16,DIRECT,no-resolve',
            'IP-CIDR6,::1/128,DIRECT,no-resolve', 'IP-CIDR6,fc00::/7,DIRECT,no-resolve',
            'IP-CIDR6,fe80::/10,DIRECT,no-resolve')
        if ($result.Domains.Count) {
            foreach ($domain in $result.Domains) {
                $rules += '{0},{1},{2}' -f $result.DomainRuleType, $domain, $groupName
            }
            $rules += 'MATCH,DIRECT'
        } else {
            $rules += 'GEOIP,CN,DIRECT'
            $rules += 'MATCH,' + $groupName
        }
        foreach ($rule in $rules) { $lines.Add('  - ' + (ConvertTo-YamlString $rule)) }
        return ($lines -join "`n") + "`n"
    } finally {
        $lines.Clear()
        $PrivateKey = $null
    }
}

function Get-SafePreview {
    if ($nativeSsh) {
        return [ordered]@{ 'gcp-iso-tunnel.yaml' = New-ClashProfileYaml '[REDACTED_PRIVATE_KEY]' }
    }
    return [ordered]@{ 'iso-tunnel.conf' = New-SshFragment; 'gcp-iso-tunnel.yaml' = New-ClashProfileYaml }
}

function New-StageFile($Target) {
    $folder = [IO.Path]::GetDirectoryName($Target.Path)
    $path = [IO.Path]::Combine($folder, ('.iso-tunnel-' + [Guid]::NewGuid().ToString('N') + '.tmp'))
    if ($nativeSsh) {
        $acl = New-PrivateAcl
        $rights = [Security.AccessControl.FileSystemRights]::Write
        if (Test-OrdinalString $PSVersionTable.PSEdition 'Desktop') {
            $stream = [IO.FileStream]::new($path, 'CreateNew', $rights, 'None', 4096, 'None', $acl)
        } else {
            $stream = [IO.FileSystemAclExtensions]::Create([IO.FileInfo]::new($path), 'CreateNew',
                $rights, 'None', 4096, 'None', $acl)
        }
    } else {
        $stream = [IO.File]::Open($path, 'CreateNew', 'Write', 'None')
    }
    $Target.Stage = $path
    $stream.Dispose()
}

function Assert-StagedFile($Target, [switch]$Published) {
    $path = $Target.Stage
    if ($Published) { $path = $Target.Path }
    $fsEntry = Get-FileEntry $path
    if (-not $fsEntry -or $fsEntry.Directory -or -not [string]::Equals($fsEntry.Path, $path, [StringComparison]::OrdinalIgnoreCase) -or
        -not (Test-OrdinalString $fsEntry.Id $Target.StageId)) {
        throw 'File identity changed.'
    }
    if ($nativeSsh) {
        Assert-PrivateAcl ([IO.Path]::GetDirectoryName($path)) -Directory
        Assert-PrivateAcl $path
    }
}

function Remove-OwnedFile([string]$Path, [string]$Id) {
    $fsEntry = Get-FileEntry $Path
    if (-not $fsEntry) { return }
    if ($fsEntry.Directory -or -not [string]::Equals($fsEntry.Path, $Path, [StringComparison]::OrdinalIgnoreCase) -or
        ($Id -and -not (Test-OrdinalString $fsEntry.Id $Id))) {
        throw 'Cannot safely remove changed file.'
    }
    [IO.File]::Delete($Path)
    if ($null -ne (Get-EntryAttributes $Path)) { throw 'Cleanup incomplete.' }
}

function Test-TransientDirectoryError([Exception]$Cause) {
    # Unwrap PowerShell invocation errors without losing an access denial.
    while ($null -ne $Cause.InnerException) {
        if ($Cause -is [UnauthorizedAccessException] -or
            ($Cause -is [ComponentModel.Win32Exception] -and $Cause.NativeErrorCode -eq 5) -or
            ($Cause.HResult -band 65535) -eq 5) { return $false }
        $Cause = $Cause.InnerException
    }
    if ($Cause -is [ComponentModel.Win32Exception]) { return $Cause.NativeErrorCode -in 32,33 }
    if ($Cause -isnot [IO.IOException]) { return $false }
    # HRESULT_FROM_WIN32: only sharing and lock violations are transient.
    if ((($Cause.HResult -shr 16) -band 65535) -eq 0x8007) {
        return ($Cause.HResult -band 65535) -in 32,33
    }
    return ($Cause.GetType() -eq [IO.IOException] -and $Cause.HResult -eq [IO.IOException]::new().HResult)
}

function Remove-UnpinnedDirectory($Created) {
    # CreateDirectoryW succeeded but the first pin failed. Re-establish
    # every available invariant before releasing this one empty directory.
    for ($attempt = 1; $attempt -le 3; $attempt++) {
        $probe = $null
        $enum = $null
        try {
            $probe = Get-FileEntry $Created.Path -Pin
            if (-not $probe -or -not $probe.Directory -or -not $probe.Lease -or
                -not [string]::Equals($probe.Path, $Created.ExpectedPath, [StringComparison]::OrdinalIgnoreCase)) {
                throw 'Cannot confirm new directory.'
            }
            Assert-PrivateAcl $probe.Path -Directory
            $enum = [IO.Directory]::EnumerateFileSystemEntries($probe.Path).GetEnumerator()
            if ($enum.MoveNext()) { throw 'Directory is not empty.' }
            $enum.Dispose()
            $enum = $null
            $probe.Lease.Dispose()
            [IO.Directory]::Delete($probe.Path, $false)
            break
        } catch {
            if ($attempt -eq 3 -or -not (Test-TransientDirectoryError $_.Exception)) { throw }
        } finally {
            if ($null -ne $enum) { $enum.Dispose() }
            if ($null -ne $probe -and $null -ne $probe.Lease) { $probe.Lease.Dispose() }
        }
        Start-Sleep -Milliseconds (25 * $attempt)
    }
    # Never repeat deletion after success, even if the final probe fails.
    if ($null -ne (Get-EntryAttributes $probe.Path)) { throw 'Directory cleanup incomplete.' }
}

function Remove-EmptyPrivateDirectories($CreatedDirectories, $ResiduePaths, [bool]$RetryUnpinned) {
    # Check each leaf while pinned. Drop only its lease immediately before
    # deletion, while its parent is still pinned. Never recurse.
    while ($CreatedDirectories.Count) {
        $created = $CreatedDirectories.Pop()
        try {
            if (-not $created.Pinned) {
                if (-not $RetryUnpinned) { throw 'Cannot safely retry the initial pin.' }
                Remove-UnpinnedDirectory $created
                continue
            }
            $fsEntry = Get-FileEntry $created.Path
            if (-not $fsEntry -or -not $fsEntry.Directory -or -not (Test-OrdinalString $fsEntry.Id $created.Id) -or
                -not (Test-OrdinalString $fsEntry.Path $created.Path)) {
                throw 'Cannot safely remove changed directory.'
            }
            Assert-PrivateAcl $created.Path -Directory
            $created.Lease.Dispose()
            [IO.Directory]::Delete($created.Path, $false)
            if ($null -ne (Get-EntryAttributes $created.Path)) { throw 'Directory cleanup incomplete.' }
        } catch {
            $ResiduePaths.Add($created.Path)
            foreach ($parent in $CreatedDirectories) { $ResiduePaths.Add($parent.Path) }
            return
        }
    }
}

function Assert-PublicationDestination($Plan, [string]$Destination, $Target) {
    # Both gates start from the original logical name. A newly protected
    # root, repository marker or remapped ancestor must stop publication.
    $blockedRoots = @(Get-BlockedRoots)
    $current = Get-CheckedDirectory $Plan.LogicalDirectory -OutputPath
    if (-not (Test-OrdinalString $current $Destination) -or
        -not [string]::Equals((Get-CheckedTargetId $Target.Path), $Target.Id, [StringComparison]::Ordinal)) {
        throw 'Destination changed.'
    }
}

function Publish-Configuration($Plan) {
    $targets = $Plan.Targets
    $createdDirectories = [Collections.Generic.Stack[object]]::new()
    $residuePaths = [Collections.Generic.List[string]]::new()
    $retryUnpinned = $false
    $extraPinStart = $null
    $phase = 5
    try {
        $destination = Get-CheckedDirectory $Plan.LogicalDirectory -OutputPath -Create -CreatedDirectories $createdDirectories
        $extraPinStart = $handles.Count
        if (-not (Test-OrdinalString $destination $Plan.Destination)) { throw 'Destination changed.' }
        # Stage all artifacts before publishing either part of the SOCKS pair.
        foreach ($target in $targets) {
            $phase = 5
            if (-not [string]::Equals((Get-CheckedTargetId $target.Path), $target.Id, [StringComparison]::Ordinal)) {
                throw 'Output changed.'
            }
            $phase = 7
            New-StageFile $target
            $phase = 5
            $stage = Get-FileEntry $target.Stage -Pin
            $target.StageId = $stage.Id
            try {
                Assert-StagedFile $target
                if ($nativeSsh) {
                    if ([IO.FileInfo]::new($target.Stage).Length -ne 0) { throw 'Expected empty stage.' }
                    Assert-PublicationDestination $Plan $destination $target
                    $phase = 7
                    $identity = Read-TunnelIdentity
                    $body = New-ClashProfileYaml $identity
                } else {
                    $body = $result.Preview[$target.Name]
                }
                $phase = 7
                [IO.File]::WriteAllText($target.Stage, $body, $utf8)
                $phase = 5
                Assert-StagedFile $target
            } finally {
                $secret = $body = $null
                if ($stage) { $stage.Lease.Dispose() }
            }
        }
        foreach ($target in $targets) {
            $phase = 5
            Assert-StagedFile $target
            Assert-PublicationDestination $Plan $destination $target
            $phase = 7
            if ($target.Id) {
                [IO.File]::Replace($target.Stage, $target.Path, [NullString]::Value)
            } else {
                [IO.File]::Move($target.Stage, $target.Path)
            }
            $target.Stage = $null
            $target.Published = $true
            $phase = 5
            Assert-StagedFile $target -Published
            $result.Files += $target.Path
        }
    } catch {
        if ($result.ErrorId) { throw }
        $cause = $_.Exception.GetBaseException()
        $retryUnpinned = Test-TransientDirectoryError $_.Exception
        if ($phase -eq 5 -or $cause -is [UnauthorizedAccessException]) {
            Stop-Export 5 UnsafeDestination 'Path, file identity or protected owner-only NTFS ACL verification failed.'
        }
        Stop-Export 7 PublishFailed 'Cannot stage or publish the configuration. Check permissions, space and file locks.'
    } finally {
        $secret = $body = $null
        if ($null -ne $extraPinStart) {
            for ($i = $handles.Count - 1; $i -ge $extraPinStart; $i--) {
                $handles[$i].Dispose()
                $handles.RemoveAt($i)
            }
        }
        foreach ($target in $targets) {
            if ($target.Stage) {
                try { Remove-OwnedFile $target.Stage $target.StageId }
                catch { $residuePaths.Add($target.Stage) }
            }
            if ($nativeSsh -and $target.Published -and -not $result.Files.Count) {
                try { Remove-OwnedFile $target.Path $target.StageId }
                catch { $residuePaths.Add($target.Path) }
            }
        }
        if ($nativeSsh -and -not $result.Files.Count -and $createdDirectories.Count) {
            Remove-EmptyPrivateDirectories $createdDirectories $residuePaths $retryUnpinned
        }
        if ($residuePaths.Count -gt 0) {
            Stop-Export 7 CleanupFailed ('Possible sensitive or directory residue at: {0}. Inspect and clean up manually.' -f
                (($residuePaths | Select-Object -Unique) -join '; '))
        }
    }
}

try {
    foreach ($name in 'Mode','HostAddress','NetworkTier','Project','Zone','Instance','GcloudPath',
             'TunnelUser','SshPort','SocksPort','SshHostAlias','ProxyName','DomainRuleType',
             'TunnelKeyPath','HostKey','KnownHostsPath','ExpectedHostKeyFingerprint','OutputDirectory') {
        if ($bound.ContainsKey($name)) {
            Set-Variable -Name $name -Value (Convert-ScalarString $bound[$name] -Port:($name -cin 'SshPort','SocksPort'))
        }
    }
    if ($Domains -is [string]) { $Domains = @($Domains) }
    if ($Domains -isnot [array] -or $Domains.Rank -ne 1) {
        Stop-Export 2 InvalidInput 'Domains must be one string or a flat array of strings.'
    }
    $domainStrings = [Collections.Generic.List[string]]::new()
    foreach ($item in $Domains) {
        $domainStrings.Add((Convert-ScalarString $item -StringOnly))
    }
    $Domains = $domainStrings.ToArray()
    $nativeSsh = Test-OrdinalString $Mode 'MihomoSsh'
    $previewOnly = $DryRun -or (-not $nativeSsh -and -not $bound.ContainsKey('OutputDirectory'))
    Test-Parameters
    if ($nativeSsh -and -not $bound.ContainsKey('KnownHostsPath')) {
        if ([string]::IsNullOrWhiteSpace($env:USERPROFILE)) {
            Stop-Export 4 HostTrust 'USERPROFILE is empty. Specify a trusted known_hosts file with -KnownHostsPath.'
        }
        $KnownHostsPath = "$env:USERPROFILE\.ssh\known_hosts"
    }
    Resolve-Endpoint
    $identity = $trustFile = $trustedKey = $null
    $plan = $null
    if ($OutputDirectory -or $TunnelKeyPath) {
        try {
            Initialize-NativeFiles
            if ($TunnelKeyPath) {
                $identity = Get-InputFile $TunnelKeyPath -Required:$nativeSsh
                if ($nativeSsh -and $identity.Path -match '\.pub\z') {
                    Stop-Export 4 PublicIdentity 'TunnelKeyPath must be a private identity, not a public key.'
                }
            }
            if ($nativeSsh) {
                $trustFile = Get-InputFile $KnownHostsPath -Required
                if (Test-OrdinalString $identity.Id $trustFile.Id) { throw 'Trust file aliases identity.' }
                $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User
            }
            if ($OutputDirectory) {
                $blockedRoots = @(Get-BlockedRoots)
                $plan = Get-PublicationPlan
            }
        } catch {
            if ($result.ErrorId) { throw }
            Stop-Export 5 UnsafePath 'Check local paths, repository boundaries, links, file identities and protected NTFS permissions.'
        }
    }
    if ($nativeSsh) { $trustedKey = Get-TrustedHostPin }
    $result.Preview = Get-SafePreview
    if ($previewOnly) {
        $result.Status = 'PREVIEW'
    } else {
        Publish-Configuration $plan
        $result.Status = 'WRITTEN'
        $result.Preview = $null
    }
    $result.Code = 0
} catch {
    $result.Preview = $null
    if (-not $result.ErrorId) {
        $result.ErrorId = 'UnexpectedFailure'
        $result.ErrorMessage = 'Unexpected host error. Check Windows PowerShell and OpenSSH availability.'
    }
} finally {
    foreach ($handle in $handles) { $handle.Dispose() }
    $handles.Clear()
}

if ($Json) {
    # ASCII escapes also survive a Windows PowerShell 5.1 console code page.
    $serialized = ConvertTo-Json -InputObject $result -Depth 6 -Compress
    [regex]::Replace($serialized, '[^\x00-\x7f]', { param($m) '\u{0:x4}' -f [int][char]$m.Value })
} else {
    foreach ($message in $result.Warnings) { "WARN  $message" }
    if ($result.Preview) {
        foreach ($name in $result.Preview.Keys) {
            "=== $name ==="
            $result.Preview[$name]
        }
    }
    foreach ($path in $result.Files) { "WRITTEN  $path" }
    if ($result.ErrorId) { 'ERROR {0}  {1}' -f $result.ErrorId, $result.ErrorMessage }
    else { '{0}  {1}  {2}  {3}' -f $result.Status, $result.Mode, $result.HostAddress, $result.NetworkTier }
}
exit $result.Code
