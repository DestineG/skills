# Windows PowerShell 5.1. Use -Find for discovery or -Arguments for Desktop.
[CmdletBinding(DefaultParameterSetName = 'Run')]
param(
    [Parameter(Mandatory, ParameterSetName = 'Find')][switch]$Find,
    [Parameter(Mandatory, ParameterSetName = 'Run')][string[]]$Arguments
)

$ErrorActionPreference = 'Stop'

function Find-DrawioDesktop {
    if ($env:DRAWIO_PATH) {
        return (Get-Item -LiteralPath $env:DRAWIO_PATH).FullName
    }
    $app = Get-Command draw.io.exe -CommandType Application -ErrorAction SilentlyContinue
    if ($app) { return $app.Source }

    foreach ($dir in @($env:ProgramFiles, $env:ProgramW6432, ($env:LOCALAPPDATA + '\Programs'), ${env:ProgramFiles(x86)})) {
        if (!$dir) { continue }
        $path = Join-Path $dir 'draw.io\draw.io.exe'
        if ([IO.File]::Exists($path)) { return $path }
    }

    $keys = @(
        'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*'
        'HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*'
        'HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*'
    )
    $installs = Get-ItemProperty -Path $keys -ErrorAction SilentlyContinue |
        Where-Object { $_.DisplayName -like '*draw.io*' }
    foreach ($install in $installs) {
        if ($install.InstallLocation) {
            $path = Join-Path $install.InstallLocation.Trim('"') 'draw.io.exe'
            if ([IO.File]::Exists($path)) { return $path }
        }
        if ($install.DisplayIcon) {
            $path = ($install.DisplayIcon -replace ',\s*-?\d+$', '').Trim('"')
            if ($path -like '*\draw.io.exe' -and [IO.File]::Exists($path)) { return $path }
        }
    }

    foreach ($drive in [IO.DriveInfo]::GetDrives()) {
        if ($drive.DriveType -ne 'Fixed') { continue }
        $path = Join-Path $drive.RootDirectory.FullName 'Program Files\draw.io\draw.io.exe'
        if ([IO.File]::Exists($path)) { return $path }
    }
}

$exe = Find-DrawioDesktop
if ($Find) {
    if ($exe) {
        if ([Console]::IsOutputRedirected) { [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false) }
        Write-Output $exe
    }
    return
}
if (!$exe) { throw 'draw.io Desktop not found. Set DRAWIO_PATH to draw.io.exe.' }

# Start-Process joins ArgumentList with spaces. Quote each Windows argument,
# doubling backslashes before literal quotes (layout JSON) and closing quotes.
$quoted = foreach ($arg in $Arguments) {
    '"' + ($arg -replace '(\\*)"', '$1$1\"' -replace '(\\+)$', '$1$1') + '"'
}
$process = Start-Process -Wait -NoNewWindow -PassThru -FilePath $exe -ArgumentList ($quoted -join ' ')
if ($process.ExitCode -ne 0) { throw "draw.io exited with code $($process.ExitCode)" }
