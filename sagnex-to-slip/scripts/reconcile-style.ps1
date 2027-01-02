[CmdletBinding()]
param(
    [string]$BridgePath,
    [string]$TargetPath,
    [string]$Mode,
    [hashtable]$PageIdMap = @{},
    [switch]$CheckOnly
)
$ErrorActionPreference = 'Stop'
if (!$BridgePath) { $BridgePath = "$PSScriptRoot\..\templates\bridge.json" }
$utf8 = [System.Text.UTF8Encoding]::new($false)
$strict = [System.Text.UTF8Encoding]::new($false, $true)
$receipt = [ordered]@{
    mode = $Mode; targetPath = $TargetPath; overallAction = 'aborted_invalid_bridge'
    mutated = $false; bytesWritten = 0; pages = [ordered]@{}
    preservedGlobalSections = @(); preservedUnmanagedPages = @(); error = $null
    checkOnly = [bool]$CheckOnly
}

# Both hosts accept non-JSON syntax in ConvertFrom-Json and can silently collapse
# duplicate names. Tokenize strictly and decode strings only after validation.
$token = [regex]'\G[ \t\r\n]*("(?>[^"\\\x00-\x1f]+|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*"|-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?|true|false|null|[{}\[\],:]|\z)'
function Read-Value($depth) {
    if ($depth -gt 100) { throw 'JSON depth exceeds 100' }
    $t = $reader.m.Groups[1].Value
    $reader.m = $reader.m.NextMatch()
    if ($t -eq '{' -or $t -eq '[') {
        $obj = $t -eq '{'
        if ($obj) {
            $end = '}'
            $items = [Collections.Specialized.OrderedDictionary]::new([StringComparer]::OrdinalIgnoreCase)
        } else {
            $end = ']'
            $items = [Collections.Generic.List[object]]::new()
        }
        if ($reader.m.Groups[1].Value -ne $end) {
            while ($true) {
                if ($obj) {
                    if (!$reader.m.Groups[1].Value.StartsWith('"')) { throw 'Expected JSON property' }
                    $key = Read-Value $depth
                    if ($items.Contains($key)) { throw 'Duplicate or case-colliding key' }
                    if ($reader.m.Groups[1].Value -ne ':') { throw 'Expected colon' }
                    $reader.m = $reader.m.NextMatch()
                    $items.Add($key, (Read-Value ($depth + 1)))
                } else { $items.Add((Read-Value ($depth + 1))) }
                if ($reader.m.Groups[1].Value -eq $end) { break }
                if ($reader.m.Groups[1].Value -ne ',') { throw 'Expected comma or closing delimiter' }
                $reader.m = $reader.m.NextMatch()
            }
        }
        $reader.m = $reader.m.NextMatch()
        if ($obj) { return $items }
        return ,$items.ToArray()
    }
    if (!$t) { throw 'Invalid JSON value' }
    if ($t.StartsWith('"')) {
        $s = [regex]::Unescape($t.Substring(1, $t.Length - 2))
        $null = $strict.GetByteCount($s)
        return $s
    }
    if ($t -eq 'true') { return $true }
    if ($t -eq 'false') { return $false }
    if ($t -eq 'null') { return $null }
    if ($t -match '^-?[0-9]+$') {
        $ci = [Globalization.CultureInfo]::InvariantCulture
        [int64]$signed = 0; [uint64]$unsigned = 0; [decimal]$exact = 0
        if ([int64]::TryParse($t, [Globalization.NumberStyles]::AllowLeadingSign, $ci, [ref]$signed)) { return $signed }
        if ([uint64]::TryParse($t, [Globalization.NumberStyles]::None, $ci, [ref]$unsigned)) { return $unsigned }
        if ([decimal]::TryParse($t, [Globalization.NumberStyles]::AllowLeadingSign, $ci, [ref]$exact)) { return $exact }
        throw 'Integer out of exact range'
    }
    $n = [double]::Parse($t, [Globalization.CultureInfo]::InvariantCulture)
    if ([double]::IsInfinity($n)) { throw 'Number out of range' }
    return $n
}

function Read-Object([string]$json) {
    $reader = @{ m = $token.Match($json) }
    $value = Read-Value 0
    if (!$reader.m.Success -or $reader.m.Groups[1].Value -or $value -isnot [Collections.IDictionary]) {
        throw 'Expected a single JSON object'
    }
    return $value
}

function Read-Document($path, $bytes = [IO.File]::ReadAllBytes($path)) {
    $s = $strict.GetString($bytes)
    if ($s.Length -and $s[0] -eq [char]0xfeff) { $s = $s.Substring(1) }
    return Read-Object $s
}

function Has-ExactKey($dict, $key) {
    foreach ($k in $dict.get_Keys()) { if ([string]::Equals($k, $key, [StringComparison]::Ordinal)) { return $true } }
    return $false
}

function Test-Same($a, $b) {
    if ($a -is [Collections.IDictionary]) {
        if ($b -isnot [Collections.IDictionary] -or $a.get_Count() -ne $b.get_Count()) { return $false }
        foreach ($k in $a.get_Keys()) {
            if (!(Has-ExactKey $b $k) -or !(Test-Same $a[$k] $b[$k])) { return $false }
        }
        return $true
    }
    if ($a -is [array]) {
        if ($b -isnot [array] -or $a.Length -ne $b.Length) { return $false }
        for ($i = 0; $i -lt $a.Length; $i++) {
            if (!(Test-Same $a[$i] $b[$i])) { return $false }
        }
        return $true
    }
    if (($a -is [long] -or $a -is [double]) -and ($b -is [long] -or $b -is [double])) {
        return [double]$a -eq [double]$b
    }
    return [object]::Equals($a, $b)
}

function Assert-TargetName($path) {
    if ($path -match '(^|[\\/])(notes|\.snapshots|archive)[. ]*([\\/]|$)' -or
        ![string]::Equals([IO.Path]::GetFileName($path), 'style.json', [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Forbidden target'
    }
}

function Assert-SafePath($path, $stopAt = $null) {
    while ($path -and (!$stopAt -or ![string]::Equals($path, $stopAt, [StringComparison]::OrdinalIgnoreCase))) {
        try {
            if ([IO.File]::GetAttributes($path) -band [IO.FileAttributes]::ReparsePoint) { throw 'Reparse point' }
        } catch [IO.FileNotFoundException] {
        } catch [IO.DirectoryNotFoundException] {}
        $path = [IO.Path]::GetDirectoryName($path)
    }
}

function Write-Atomic($path, $bytes, $original) {
    $tmp = [IO.Path]::Combine([IO.Path]::GetDirectoryName($path), ".style.json.reconcile.$PID.$([guid]::NewGuid()).tmp")
    try {
        [IO.File]::WriteAllBytes($tmp, $bytes)
        if ($null -eq $original) { [IO.File]::Move($tmp, $path); return }
        for ($attempt = 0; $attempt -lt 2; $attempt++) {
            try {
                # Recheck the revision after staging and after any sharing delay.
                Assert-SafePath $path
                if ([IO.FileInfo]::new($path).Length -ne $original.Length -or
                    ![Linq.Enumerable]::SequenceEqual($original, [IO.File]::ReadAllBytes($path))) {
                    throw 'Style changed during reconciliation'
                }
                # The store may allow Modify but deny merging file metadata.
                [System.IO.File]::Replace($tmp, $path, [NullString]::Value, $true)
                return
            } catch [IO.IOException] {
                if ($attempt -or ($_.Exception.GetBaseException().HResult -band 65535) -ne 32) { throw }
                Start-Sleep -Milliseconds 60
            }
        }
    } finally { if ([IO.File]::Exists($tmp)) { [IO.File]::Delete($tmp) } }
}

function Invoke-Reconcile {
    $bridge = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($BridgePath)
    $skillDir = [IO.Path]::GetDirectoryName([IO.Path]::GetDirectoryName($bridge))
    if (!$skillDir) { throw 'Invalid bridge path' }
    $root = $skillDir.TrimEnd('\') + '\'
    $style = (Read-Document $bridge).style
    if ($style -isnot [Collections.IDictionary]) { throw 'Missing or invalid style object' }
    if (!$Mode) { $receipt.mode = $style.sync }
    if ($receipt.mode -isnot [string]) { throw 'Missing or invalid sync mode' }
    if ($receipt.mode -eq 'off') { $receipt.overallAction = 'off'; return }
    if ($receipt.mode -ne 'enforce') { throw 'Expected enforce or off' }

    $path = $TargetPath
    if (!$path -and $env:SLIP_DATA_DIR) { $path = [IO.Path]::Combine($env:SLIP_DATA_DIR, 'style.json') }
    if (!$path) {
        if ($style.targetPath -isnot [string] -or !$style.targetPath) { throw 'Missing or invalid style.targetPath' }
        $path = [Environment]::ExpandEnvironmentVariables($style.targetPath)
    }
    # Reject literal UNC paths before provider resolution, then check the resolved drive too.
    $localDrive = '^(?:\\\\\?\\)?[A-Za-z]:\\'
    if ($path -match '^[\\/]{2}' -and $path -notmatch $localDrive) {
        $receipt.overallAction = 'aborted_unsafe_target'
        throw 'Expected local drive path'
    }
    $receipt.overallAction = 'refused_invalid_target'
    Assert-TargetName $path
    $provider = $drive = $null
    $path = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($path, [ref]$provider, [ref]$drive)
    if ($provider.Name -ne 'FileSystem') { throw 'Expected FileSystem provider' }
    $receipt.targetPath = $path
    Assert-TargetName $path
    $receipt.overallAction = 'aborted_unsafe_target'
    if ($path -notmatch $localDrive) { throw 'Expected local drive path' }
    $dir = [IO.Path]::GetDirectoryName($path)
    Assert-SafePath $path
    if ([IO.Directory]::Exists($path)) { throw 'Target is a directory' }
    $receipt.overallAction = 'aborted_uninitialized_store'
    if (![IO.Directory]::Exists($dir) -or ![IO.File]::Exists([IO.Path]::Combine($dir, 'meta.json'))) {
        throw 'Missing Slip store or meta.json'
    }
    $original = $null
    $doc = [ordered]@{version = [long]1}
    if ([IO.File]::Exists($path)) {
        $receipt.overallAction = 'aborted_size_exceeded'
        if ([IO.FileInfo]::new($path).Length -gt 65536) { throw 'Input exceeds 65536 bytes' }
        $receipt.overallAction = 'aborted_read'
        try { $original = [IO.File]::ReadAllBytes($path) }
        catch [IO.IOException] {
            if (($_.Exception.GetBaseException().HResult -band 65535) -ne 32) { throw }
            Start-Sleep -Milliseconds 60
            $original = [IO.File]::ReadAllBytes($path)
        }
        $receipt.overallAction = 'aborted_size_exceeded'
        if ($original.Length -gt 65536) { throw 'Input exceeds 65536 bytes' }
        $receipt.overallAction = 'aborted_invalid_json'
        $doc = Read-Document $path $original
        if ((Has-ExactKey $doc 'version') -and ($doc.version -isnot [long] -or $doc.version -ne 1)) {
            $receipt.overallAction = 'aborted_unsupported_version'
            throw 'Expected version 1'
        }
    }
    $receipt.overallAction = 'aborted_invalid_notes'
    if (!$doc.Contains('notes')) { $doc.Add('notes', [ordered]@{}) }
    if (!(Has-ExactKey $doc 'notes') -or $doc.notes -isnot [Collections.IDictionary]) {
        throw 'Expected notes object'
    }
    $notes = $doc.notes
    if ($null -ne $original) {
        $receipt.preservedGlobalSections = @($doc.get_Keys() | Where-Object { ![string]::Equals($_, 'notes', [StringComparison]::Ordinal) })
    }
    $receipt.overallAction = 'aborted_invalid_template'
    $managed = @{}
    $forbidden = [Collections.Generic.HashSet[string]]::new([string[]]@(
        'temp','constructor','prototype','toString','valueOf','hasOwnProperty','isPrototypeOf','propertyIsEnumerable','toLocaleString'
    ), [StringComparer]::Ordinal)
    $action = 'matched_noop'
    foreach ($page in 'today','scratch') {
        $id = $page
        if ($PageIdMap.ContainsKey($page)) { $id = $PageIdMap[$page] }
        if ($id -isnot [string] -or $id -cnotmatch '^(?!__)[a-zA-Z0-9_-]{1,64}\z' -or
            $forbidden.Contains($id) -or
            $managed.ContainsKey($id) -or ($notes.Contains($id) -and !(Has-ExactKey $notes $id))) {
            throw 'Invalid or colliding page ID'
        }
        $managed[$id] = $true
        $rel = $style.templates[$page]
        if ($rel -isnot [string] -or [IO.Path]::IsPathRooted($rel) -or $rel.Contains(':')) { throw 'Expected relative template' }
        $file = [IO.Path]::GetFullPath([IO.Path]::Combine($root, $rel))
        if (!$file.StartsWith($root, [StringComparison]::OrdinalIgnoreCase)) { throw 'Template escapes skill root' }
        Assert-SafePath $file $skillDir
        $template = Read-Document $file
        if (Has-ExactKey $template '$comment') { $template.Remove('$comment') }
        if ($template.get_Count() -ne 3) { throw 'Invalid template sections' }
        foreach ($section in 'common','paper','charcoal') {
            if (!(Has-ExactKey $template $section) -or $template[$section] -isnot [Collections.IDictionary]) {
                throw 'Invalid template section'
            }
        }
        $state = 'matched_noop'
        if (!$notes.Contains($id)) {
            $state = 'missing_created'
            if ($action -eq 'matched_noop') { $action = $state }
        } elseif (!(Test-Same $notes[$id] $template)) {
            $state = $action = 'drifted_patched'
        }
        $receipt.pages[$page] = [ordered]@{ noteId = $id; action = $state }
        if ($state -ne 'matched_noop') { $notes[$id] = $template }
    }
    $ids = @($notes.get_Keys() | Where-Object { ![string]::Equals($_, '$comment', [StringComparison]::Ordinal) })
    $receipt.preservedUnmanagedPages = @($ids | Where-Object { !$managed.ContainsKey($_) })
    $receipt.overallAction = 'aborted_note_limit_exceeded'
    if ($ids.Count -gt 32) { throw 'More than 32 note overrides' }
    if ($action -eq 'matched_noop') { $receipt.overallAction = $action; return }

    $receipt.overallAction = 'aborted_serialization'
    $json = ConvertTo-Json -InputObject $doc -Depth 100 -Compress -WarningAction Stop
    $bytes = $utf8.GetBytes($json)
    if ($bytes.Length -gt 65536) {
        $receipt.overallAction = 'aborted_size_exceeded'
        throw 'Output exceeds 65536 bytes'
    }
    if (!(Test-Same $doc (Read-Object $json))) { throw 'Lossy JSON serialization' }
    if (!$CheckOnly) {
        $receipt.overallAction = 'aborted_write'
        Write-Atomic $path $bytes $original
        $receipt.mutated = $true
        $receipt.bytesWritten = $bytes.Length
    }
    $receipt.overallAction = $action
}

$code = 0
try { Invoke-Reconcile }
catch {
    $code = 2
    if ($receipt.overallAction -eq 'refused_invalid_target') { $code = 1 }
    $receipt.error = $_.Exception.Message
}
ConvertTo-Json -InputObject $receipt -Depth 100 -Compress
exit $code
