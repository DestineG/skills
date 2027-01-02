[CmdletBinding()]
param([string]$SlipBin = 'D:\Projects\tools\Slip\bundles\slip\bin\slip.exe')
$ErrorActionPreference = 'Stop'
$utf8 = [Text.UTF8Encoding]::new($false)
$root = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$scriptFile = Join-Path $root 'scripts\reconcile-style.ps1'
$temp = [IO.Path]::GetFullPath($env:TEMP)
$store = Join-Path $temp "slip-e2e-$([guid]::NewGuid())"
$style = Join-Path $store 'style.json'
$passed = 0
$skipped = 0

function Assert-True($condition, $message) {
    if (!$condition) { throw $message }
}
function Confirm-Case($label) {
    $script:passed++
    Write-Host "PASS $label"
}
function Initialize-Store {
    $proc = [Diagnostics.Process]::new()
    $info = $proc.StartInfo
    # File redirection avoids the Windows Store pwsh named pipe requirement.
    # Slip requires an empty store on first open, so keep stdout beside it.
    $reqFile = "$store.in.jsonl"
    $replyFile = "$store.jsonl"
    $requests = @(
        '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"style-e2e","version":"1"}}}'
        '{"jsonrpc":"2.0","method":"notifications/initialized"}'
        '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"notes_list","arguments":{}}}'
        # A fresh notes_list is a read-only probe. Only note_create bootstraps
        # the real store. Include that extra fixture in every content hash check.
        '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"note_create","arguments":{"title":"Style E2E","requestId":"style-e2e-init"}}}'
        '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"notes_list","arguments":{}}}'
    ) -join "`n"
    [IO.File]::WriteAllText($reqFile, "$requests`n", $utf8)
    $info.FileName = $env:ComSpec
    $info.Arguments = '/d /v:off /s /c ""%SLIP_TEST_BIN%" mcp < "%SLIP_TEST_IN%" > "%SLIP_TEST_OUT%""'
    $info.EnvironmentVariables['SLIP_TEST_BIN'] = (Resolve-Path -LiteralPath $SlipBin).ProviderPath
    $info.EnvironmentVariables['SLIP_TEST_IN'] = $reqFile
    $info.EnvironmentVariables['SLIP_TEST_OUT'] = $replyFile
    $info.WorkingDirectory = $store
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.EnvironmentVariables['SLIP_DATA_DIR'] = $store
    try {
        $null = $proc.Start()
        if (!$proc.WaitForExit(15000)) { $proc.Kill(); $proc.WaitForExit(); throw 'Slip MCP timeout' }
        Assert-True ($proc.ExitCode -eq 0) "MCP exit $($proc.ExitCode)"
        $lines = [IO.File]::ReadAllLines($replyFile, $utf8)
        Assert-True ($lines.Count -eq 4) "Unexpected stdio $lines"
        $init = $lines[0] | ConvertFrom-Json
        Assert-True ($init.id -eq 1 -and $init.result.serverInfo.name -ceq 'slip-mcp') $lines[0]
        foreach ($i in 1..3) {
            $reply = $lines[$i] | ConvertFrom-Json
            Assert-True ($reply.id -eq ($i+1) -and $reply.result -and !$reply.error -and !$reply.result.isError) $lines[$i]
        }
        $listed = $reply.result.content[0].text | ConvertFrom-Json
        foreach ($name in 'meta.json','notes\today.json','notes\scratch.json','notes\temp.json') {
            $file = Join-Path $store $name
            Assert-True ([IO.File]::Exists($file) -and [IO.FileInfo]::new($file).Length -gt 0) "Missing $file"
            $null = [IO.File]::ReadAllText($file) | ConvertFrom-Json
        }
        foreach ($id in 'today','scratch','temp') {
            Assert-True ($listed.id -ccontains $id) "notes_list missing $id"
        }
    } finally {
        $proc.Dispose()
        [IO.File]::Delete($reqFile)
        [IO.File]::Delete($replyFile)
    }
    Confirm-Case 'real Slip MCP initialize + notes_list and store files'
}

function Get-Stamp($path) {
    if (![IO.File]::Exists($path)) { return 'absent' }
    $sha = (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash
    return "$sha/$([IO.File]::GetLastWriteTimeUtc($path).Ticks)"
}
function Get-ContentHashes {
    $files = @(Get-ChildItem -LiteralPath "$store\notes" -Filter '*.json' -File) + (Get-Item -LiteralPath "$store\meta.json")
    return ($files | Sort-Object Name | ForEach-Object { "$($_.Name)=$(Get-Stamp $_.FullName)" }) -join ','
}
function Set-Style([string]$json) { [IO.File]::WriteAllText($style, $json, $utf8) }
function Get-Style { return ([IO.File]::ReadAllText($style) | ConvertFrom-Json) }
function Convert-Compact($value) { ConvertTo-Json -InputObject $value -Depth 100 -Compress }
function Invoke-Case($label, $action, $code = 0, [hashtable]$options = @{}, [switch]$WriteExpected, [switch]$ExclusiveLock) {
    $before = Get-Stamp $style
    if ($ExclusiveLock) { $handle = [IO.File]::Open($style, 'Open', 'Read', [IO.FileShare]::None) }
    try {
        $raw = & $scriptFile @options
        $rc = $LASTEXITCODE
    } finally { if ($ExclusiveLock) { $handle.Dispose() } }
    Assert-True ($rc -eq $code -and $raw -is [string]) "$label exit $rc (expected $code) $raw"
    $r = $raw | ConvertFrom-Json
    foreach ($key in 'mode','targetPath','overallAction','mutated','bytesWritten','pages','preservedGlobalSections','preservedUnmanagedPages','error') {
        Assert-True ($r.PSObject.Properties.Name -ccontains $key) "$label missing $key"
    }
    Assert-True ($r.overallAction -ceq $action -and [bool]$r.error -eq ($code -ne 0)) "$label receipt $raw"
    Assert-True ($r.mutated -is [bool] -and $r.mutated -eq $WriteExpected.IsPresent) "$label mutation $raw"
    if ($WriteExpected) {
        $bytes = [IO.File]::ReadAllBytes($style)
        Assert-True ($bytes.Length -eq $r.bytesWritten -and $bytes.Length -le 65536 -and $bytes[0] -eq 123) "$label bytes/BOM"
    } else {
        Assert-True ($r.bytesWritten -eq 0 -and (Get-Stamp $style) -ceq $before) "$label changed SHA256 or mtime"
    }
    Assert-True ((Get-ContentHashes) -ceq $baseline) "$label changed note content or meta"
    Assert-True (![IO.Directory]::GetFiles($store, '.style.json.reconcile.*.tmp').Length) "$label left temporary files"
    $script:lastReceipt = $r
    Confirm-Case $label
}

function Test-ManagedPages {
    Assert-True (![IO.File]::Exists($style)) 'Unexpected initial style file'
    Invoke-Case 'CheckOnly absent' 'missing_created' 0 @{CheckOnly=$true}
    Assert-True ($lastReceipt.checkOnly -and $lastReceipt.targetPath -eq $style) 'CheckOnly or SLIP_DATA_DIR mismatch'
    Invoke-Case 'absent file, atomic create' 'missing_created' -WriteExpected
    $seed = '{"version":1,"$comment":"\u4fdd\u7559","common":{"fontFamily":"Segoe UI","paperPaddingX":23},"paper":{"bgSurface":"#fafafa"},"charcoal":{"bgDock":"#181818"},"unknown":[true,null,["2026-02-03T01:02:03Z"],{}],"notes":{"$comment":"user","temp":{"paper":{"accent":"#abc"}},"n_deadbeef01":{"common":{"rowGap":8}}}}'
    [IO.File]::WriteAllText($style, $seed, [Text.UTF8Encoding]::new($true))
    Assert-True ([IO.File]::ReadAllBytes($style)[0] -eq 239) 'Seed lacks BOM'
    Invoke-Case 'BOM seed, both missing pages created' 'missing_created' -WriteExpected
    $created = Get-Style
    $seedObject = $seed | ConvertFrom-Json
    foreach ($key in 'version','$comment','common','paper','charcoal','unknown') {
        Assert-True ((Convert-Compact $created.$key) -ceq (Convert-Compact $seedObject.$key)) "Lost $key"
    }
    foreach ($key in '$comment','temp','n_deadbeef01') {
        Assert-True ((Convert-Compact $created.notes.$key) -ceq (Convert-Compact $seedObject.notes.$key)) "Lost notes.$key"
    }
    Assert-True (($lastReceipt.preservedUnmanagedPages -join ',') -ceq 'temp,n_deadbeef01') 'Preservation receipt'
    foreach ($id in 'today','scratch') {
        $expected = [IO.File]::ReadAllText("$root\templates\style-$id.json") | ConvertFrom-Json
        $expected.PSObject.Properties.Remove('$comment')
        Assert-True ((Convert-Compact $created.notes.$id) -ceq (Convert-Compact $expected)) "$id template mismatch"
        Assert-True ($lastReceipt.pages.$id.action -ceq 'missing_created') "$id action"
    }
    $original = [IO.File]::ReadAllText($style)
    [IO.File]::SetLastWriteTimeUtc($style, [datetime]::UtcNow.AddHours(-2))
    Invoke-Case 'matched, exact SHA256 and mtime' 'matched_noop'
    $today = $created.notes.today
    $created.notes.today = [ordered]@{charcoal=$today.charcoal; paper=$today.paper; common=$today.common}
    $reordered = (Convert-Compact $created).Replace('"dividerHeight":1,','"dividerHeight":1.0,')
    [IO.File]::WriteAllText($style, $reordered, [Text.UTF8Encoding]::new($true))
    Invoke-Case 'BOM, reversed keys, numeric equivalence' 'matched_noop'
    # Avoid round-tripping unmanaged ISO strings through the host's date parser.
    $height = [regex]'"dividerHeight":1,'
    Set-Style ($height.Replace($original, '"dividerHeight":true,', 1))
    Invoke-Case 'CheckOnly drift' 'drifted_patched' 0 @{CheckOnly=$true}
    Invoke-Case 'mode override off' 'off' 0 @{Mode='off'}
    Invoke-Case 'boolean drift on today only' 'drifted_patched' -WriteExpected
    Assert-True ($lastReceipt.pages.today.action -ceq 'drifted_patched' -and
        $lastReceipt.pages.scratch.action -ceq 'matched_noop') 'Wrong page patched'
    Assert-True ([IO.File]::ReadAllText($style) -ceq $original) 'Patch changed unrelated values'
    Invoke-Case 'patch idempotence' 'matched_noop'
    Set-Style '{}'
    $map = @{today='n_123456789a';scratch='n_abcdef0123'}
    Invoke-Case 'verified ID map' 'missing_created' 0 @{PageIdMap=$map} -WriteExpected
    Assert-True (((Get-Style).notes.PSObject.Properties.Name -join ',') -ceq 'n_123456789a,n_abcdef0123') 'Wrong mapped keys'
    Invoke-Case 'colliding IDs' 'aborted_invalid_template' 2 @{PageIdMap=@{today='scratch'}}
    Invoke-Case 'temp forbidden' 'aborted_invalid_template' 2 @{PageIdMap=@{today='temp'}}
    Invoke-Case 'constructor forbidden' 'aborted_invalid_template' 2 @{PageIdMap=@{today='constructor'}}
    Invoke-Case 'Constructor allowed' 'missing_created' 0 @{PageIdMap=@{today='Constructor'}} -WriteExpected
    Assert-True ((Get-Style).notes.PSObject.Properties.Name -ccontains 'Constructor') 'Missing Constructor page'
    Set-Style '{"extension":9223372036854775808}'
    Invoke-Case 'preserve unsigned 64-bit extension' 'missing_created' -WriteExpected
    Assert-True ([IO.File]::ReadAllText($style) -cmatch '"extension":9223372036854775808[,}]') 'Lost unsigned integer'
}
function Test-InvalidDocuments {
    foreach ($invalid in @(
        '{','null','[{}]','{"x":0,}','{"x":+1}','{"x":1}{}','{"x":/*bad*/1}',
        '{"x":"\q"}','{"a":0,"a":1}','{"notes":{"temp":{"X":1,"\u0078":2}}}'
    )) {
        Set-Style $invalid
        Invoke-Case "invalid JSON $invalid" 'aborted_invalid_json' 2
    }
    [IO.File]::WriteAllBytes($style, [byte[]](123,34,255,34,58,49,125))
    Invoke-Case 'invalid UTF-8' 'aborted_invalid_json' 2
    foreach ($version in '2','1.0','1e0','true','"1"','null') {
        Set-Style ('{"version":' + $version + '}')
        Invoke-Case "invalid version $version" 'aborted_unsupported_version' 2
    }
    foreach ($notes in '[]','null','"string"','false','0') {
        Set-Style ('{"notes":' + $notes + '}')
        Invoke-Case "non-object notes $notes" 'aborted_invalid_notes' 2
    }
    Set-Style ('{}' + (' ' * 65535))
    Invoke-Case '65537 input bytes' 'aborted_size_exceeded' 2
    Set-Style ('{}' + (' ' * 65534))
    Invoke-Case '65536 input bytes accepted' 'missing_created' -WriteExpected
    $compact = [IO.File]::ReadAllText($style)
    $exact = $compact.Insert(1, ('"pad":"' + ('x' * (65536 - 9 - $utf8.GetByteCount($compact))) + '",'))
    $drift = $exact.Replace('"dividerHeight":1,','"dividerHeight":0,')
    Set-Style $drift
    Invoke-Case '65536 output bytes accepted' 'drifted_patched' -WriteExpected
    Assert-True ($lastReceipt.bytesWritten -eq 65536) 'Incorrect byte boundary'
    Set-Style ('{"pad":"' + ([string][char]0x4fdd * 21500) + '"}')
    Invoke-Case 'multibyte output overflow' 'aborted_size_exceeded' 2

    $doc = @{notes=[ordered]@{'$comment'='excluded'}}
    foreach ($number in 1..33) {
        $doc.notes["n_$number"] = @{common=@{rowGap=2}}
        if ($number -eq 30) {
            Set-Style (Convert-Compact $doc)
            Invoke-Case '32 notes plus comment' 'missing_created' -WriteExpected
            Set-Style ((Convert-Compact $doc).Replace('$comment', '$comm\u00ADent'))
            Invoke-Case '30 notes plus soft-hyphen comment and 2 managed' 'aborted_note_limit_exceeded' 2
        }
        if ($number -in 31,33) {
            Set-Style (Convert-Compact $doc)
            Invoke-Case "$number existing notes overflow" 'aborted_note_limit_exceeded' 2
        }
    }
    Set-Style '{}'
    $clock = [Diagnostics.Stopwatch]::StartNew()
    Invoke-Case 'exclusive read lock' 'aborted_read' 2 -ExclusiveLock
    Assert-True ($clock.ElapsedMilliseconds -ge 60) 'Missing read retry delay'
    $locked = [IO.File]::Open($style, 'Open', 'Read', 'Read')
    try {
        $clock = [Diagnostics.Stopwatch]::StartNew()
        Invoke-Case 'sharing violation, no overwrite or tmp residue' 'aborted_write' 2
        Assert-True ($clock.ElapsedMilliseconds -ge 60) 'Missing sharing retry delay'
    } finally { $locked.Dispose() }
}

function Test-Paths {
    Invoke-Case 'UNC target' 'aborted_unsafe_target' 2 @{TargetPath='\\127.0.0.1\C$\slip-e2e\style.json'}
    Invoke-Case 'registry target' 'refused_invalid_target' 1 @{TargetPath='HKCU:\Software\style.json'}
    Invoke-Case 'soft-hyphen filename' 'refused_invalid_target' 1 @{TargetPath="$store\sty$([char]0xad)le.json"}
    foreach ($rel in 'notes\style.json','notes\..\style.json','.snapshots\style.json','ARCHIVE\style.json','meta.json','other.json') {
        $file = "$store\$rel"
        $old = Get-Stamp $file
        Invoke-Case "forbidden $rel" 'refused_invalid_target' 1 @{TargetPath=$file}
        Assert-True ((Get-Stamp $file) -ceq $old) "Modified $rel"
    }
    $other = "$store\other"
    $alt = "$other\style.json"
    Invoke-Case 'missing directory' 'aborted_uninitialized_store' 2 @{TargetPath=$alt}
    $null = [IO.Directory]::CreateDirectory($other)
    [IO.File]::WriteAllText($alt, '{}', $utf8)
    $old = Get-Stamp $alt
    Invoke-Case 'missing meta.json' 'aborted_uninitialized_store' 2 @{TargetPath=$alt}
    [IO.File]::Copy("$store\meta.json", "$other\meta.json")
    Invoke-Case 'TargetPath wins over environment' 'missing_created' 0 @{TargetPath=$alt;CheckOnly=$true}
    Assert-True ($lastReceipt.targetPath -eq $alt -and (Get-Stamp $alt) -ceq $old) 'Explicit target mismatch'

    $templates = "$store\fixture\templates"
    $null = [IO.Directory]::CreateDirectory($templates)
    $bridgeFile = "$templates\bridge.json"
    $config = [IO.File]::ReadAllText("$root\templates\bridge.json") | ConvertFrom-Json
    $config.style.targetPath = $alt
    $config.style.sync = 'off'
    [IO.File]::WriteAllText($bridgeFile, (Convert-Compact $config), $utf8)
    Invoke-Case 'bridge sync off without templates' 'off' 0 @{BridgePath=$bridgeFile}
    foreach ($id in 'today','scratch') {
        [IO.File]::Copy("$root\templates\style-$id.json", "$templates\style-$id.json")
    }
    try {
        $env:SLIP_DATA_DIR = $null
        Invoke-Case 'bridge fallback and enforce override' 'missing_created' 0 @{BridgePath=$bridgeFile;Mode='enforce';CheckOnly=$true}
        Assert-True ($lastReceipt.targetPath -eq $alt -and (Get-Stamp $alt) -ceq $old) 'Bridge target mismatch'
        [IO.File]::WriteAllText($bridgeFile, '{"style":{"sync":"enforce"}}', $utf8)
        Invoke-Case 'missing style.targetPath' 'aborted_invalid_bridge' 2 @{BridgePath=$bridgeFile}
        [IO.File]::WriteAllText($bridgeFile, '{"style":[]}', $utf8)
        Invoke-Case 'non-object style' 'aborted_invalid_bridge' 2 @{BridgePath=$bridgeFile;Mode='enforce';TargetPath=$alt}
    } finally { $env:SLIP_DATA_DIR = $store }
    $config.style.sync = 'enforce'
    $config.style.templates.today = '../outside.json'
    [IO.File]::Copy("$templates\style-today.json", "$store\outside.json")
    [IO.File]::WriteAllText($bridgeFile, (Convert-Compact $config), $utf8)
    Invoke-Case 'valid template outside skill root' 'aborted_invalid_template' 2 @{BridgePath=$bridgeFile}

    $junction = "$store\linked"
    $symlink = "$other\style.json"
    try {
        try { $null = New-Item -ItemType Junction -Path $junction -Target $other -ErrorAction Stop }
        catch { Write-Host "Junction unavailable: $_" }
        if ([IO.Directory]::Exists($junction)) {
            Invoke-Case 'junction ancestor' 'aborted_unsafe_target' 2 @{TargetPath="$junction\style.json"}
            Assert-True ((Get-Stamp $alt) -ceq $old) 'Junction destination modified'
        } else { $script:skipped++; Write-Host 'SKIP junction ancestor' }
    } finally {
        if ([IO.Directory]::Exists($junction)) { [IO.Directory]::Delete($junction) }
    }
    [IO.File]::Delete($alt)
    try {
        try { $null = New-Item -ItemType SymbolicLink -Path $symlink -Target $style -ErrorAction Stop }
        catch {
            # Windows PowerShell's provider requires elevation even in Developer
            # Mode. If available, use the newer provider just to set up the link.
            if ($PSVersionTable.PSVersion.Major -eq 5 -and (Get-Command pwsh.exe -ErrorAction SilentlyContinue)) {
                & pwsh.exe -NoProfile -NonInteractive -Command {
                    $dir = $env:SLIP_DATA_DIR
                    if ([IO.Path]::GetFileName($dir) -notmatch '^slip-e2e-[0-9a-f-]{36}$') { exit 1 }
                    $null = New-Item -ItemType SymbolicLink -Path "$dir\other\style.json" -Target "$dir\style.json" -ErrorAction SilentlyContinue
                }
            }
            if (![IO.File]::Exists($symlink)) { Write-Host "File symlink unavailable: $_" }
        }
        if ([IO.File]::Exists($symlink)) {
            Invoke-Case 'file symlink' 'aborted_unsafe_target' 2 @{TargetPath=$symlink}
        } else { $script:skipped++; Write-Host 'SKIP file symlink' }
    } finally { [IO.File]::Delete($symlink) }

    # [F2-01] Precision-loss 30-digit integer aborts safely without mutating
    Set-Style '{"version":1,"extension":100000000000000000000000000001,"notes":{}}'
    Invoke-Case 'oversize exact integer aborts safely' 'aborted_invalid_json' 2

    # [F2-03] Soft-hyphen key inside managed page triggers drifted_patched (not matched_noop)
    [IO.File]::Delete($style)
    Invoke-Case 'reseed clean style for soft-hyphen drift' 'missing_created' 0 @{} -WriteExpected
    $cleanText = [IO.File]::ReadAllText($style, $utf8)
    Assert-True ($cleanText.Contains('"rowGap":3')) 'expected compact rowGap:3 in today'
    Set-Style ($cleanText.Replace('"rowGap":3', '"row' + [char]0x00ad + 'Gap":null'))
    Invoke-Case 'soft-hyphen key in managed page detected as drift' 'drifted_patched' 0 @{} -WriteExpected
    Assert-True ((Get-Style).notes.today.common.rowGap -eq 3) 'soft-hyphen drift must restore today.common.rowGap'

    # [R2-01] Junctioned skill root (skill-hub mount) succeeds, while symlink inside templates/ is rejected
    $skillMount = "$store\skill-mount"
    try {
        $null = New-Item -ItemType Junction -Path $skillMount -Target $root -ErrorAction Stop
        Invoke-Case 'junctioned skill root mount succeeds' 'matched_noop' 0 @{BridgePath="$skillMount\templates\bridge.json"}
    } finally {
        if ([IO.Directory]::Exists($skillMount)) { [IO.Directory]::Delete($skillMount) }
    }
    $innerLink = "$store\mini-skill"
    $innerTpl = "$innerLink\templates"
    $null = [IO.Directory]::CreateDirectory($innerTpl)
    [IO.File]::Copy("$root\templates\bridge.json", "$innerTpl\bridge.json")
    [IO.File]::Copy("$root\templates\style-scratch.json", "$innerTpl\style-scratch.json")
    try {
        $tplLink = "$innerTpl\style-today.json"
        try { $null = New-Item -ItemType SymbolicLink -Path $tplLink -Target "$root\templates\style-today.json" -ErrorAction Stop }
        catch {
            if ($PSVersionTable.PSVersion.Major -eq 5 -and (Get-Command pwsh.exe -ErrorAction SilentlyContinue)) {
                $env:SLIP_TEST_TPL_LINK = $tplLink
                $env:SLIP_TEST_TPL_SRC = "$root\templates\style-today.json"
                & pwsh.exe -NoProfile -NonInteractive -Command {
                    $null = New-Item -ItemType SymbolicLink -Path $env:SLIP_TEST_TPL_LINK -Target $env:SLIP_TEST_TPL_SRC -ErrorAction SilentlyContinue
                }
                Remove-Item Env:SLIP_TEST_TPL_LINK, Env:SLIP_TEST_TPL_SRC -ErrorAction SilentlyContinue
            }
        }
        if ([IO.File]::Exists($tplLink)) {
            Invoke-Case 'symlink inside skill templates rejected' 'aborted_invalid_template' 2 @{BridgePath="$innerTpl\bridge.json"}
        } else { $script:skipped++; Write-Host 'SKIP symlink inside skill templates' }
    } finally {
        if ([IO.Directory]::Exists($innerLink)) { [IO.Directory]::Delete($innerLink, $true) }
    }
}
$previous = $env:SLIP_DATA_DIR
Assert-True (![IO.Directory]::Exists($store)) 'Store already exists'
try {
    $env:SLIP_DATA_DIR = $store
    $null = [IO.Directory]::CreateDirectory($store)
    Write-Host "PS $($PSVersionTable.PSVersion) | $SlipBin | $store"
    Initialize-Store
    $baseline = Get-ContentHashes
    Test-ManagedPages
    Test-InvalidDocuments
    Test-Paths
} finally {
    $env:SLIP_DATA_DIR = $previous
    if ([IO.Directory]::Exists($store)) {
        $resolved = (Resolve-Path -LiteralPath $store).ProviderPath
        Assert-True ($resolved -eq $store -and [IO.Path]::GetDirectoryName($resolved) -eq $temp -and
            [IO.Path]::GetFileName($resolved) -match '^slip-e2e-[0-9a-f-]{36}$') 'Unsafe cleanup path'
        [IO.Directory]::Delete($resolved, $true)
    }
    Assert-True (!(Test-Path -LiteralPath $store) -and ![IO.File]::Exists("$store.jsonl")) 'Test residue'
    Confirm-Case 'zero residue'
}
Write-Host "RESULT $passed passed, $skipped skipped"
