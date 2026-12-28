#requires -RunAsAdministrator
param(
    [string]$InstallerPath = '',
    [switch]$SkipRestart
)
<#
Run from elevated PowerShell after exiting ScreenConnect and other Parsec
sessions. Keep one working adapter if possible. A failed preflight or PnP
command aborts the repair before any further changes. No driver package
deletion, process killing or global display cleanup.
#>
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$pc = Join-Path $repo 'pc'
$py = Join-Path $pc '.venv\Scripts\python.exe'
$pyw = Join-Path $pc '.venv\Scripts\pythonw.exe'

function Get-ParsecDevices {
    Get-PnpDevice -PresentOnly -Class Display | Where-Object {
        $_.FriendlyName -eq 'Parsec Virtual Display Adapter' -and
        $_.HardwareID -contains 'Root\Parsec\VDA'
    }
}

if (-not (Test-Path -LiteralPath $py)) { throw "Missing Python: $py" }
Push-Location -LiteralPath $pc
try {
    & $py -c "from virtual_display import device; import sys; sys.exit(1 if device.attached_vdd_displays() else 0)"
    if ($LASTEXITCODE -ne 0) { throw 'Close all Parsec virtual displays before repair.' }

    $devices = @(Get-ParsecDevices)
    $keep = $devices | Where-Object Status -eq 'OK' | Sort-Object InstanceId | Select-Object -First 1
    if (-not $keep) {
        if (-not $InstallerPath) {
            $InstallerPath = & $py -c "from virtual_display.install import find_installer; print(find_installer() or '')"
        }
        if (-not $InstallerPath) { throw 'Missing Parsec installer.' }
        $installer = Get-Item -LiteralPath $InstallerPath
        $sig = Get-AuthenticodeSignature -LiteralPath $installer.FullName
        if ($sig.Status -ne 'Valid' -or $sig.SignerCertificate.Subject -notlike '*Parsec Cloud, Inc.*') {
            throw 'Expected a valid Parsec Cloud signature.'
        }
    }

    foreach ($device in $devices) {
        if ($keep -and $device.InstanceId -eq $keep.InstanceId) { continue }
        Write-Host "Removing Parsec adapter $($device.InstanceId)"
        & pnputil.exe /remove-device $device.InstanceId
        if ($LASTEXITCODE -ne 0) { throw "Device removal failed: $LASTEXITCODE" }
    }
    if (-not $keep) {
        if (@(Get-ParsecDevices).Count -ne 0) { throw 'Adapter still present. Aborting install.' }
        $proc = Start-Process -FilePath $installer.FullName -ArgumentList '/S' -Wait -PassThru -WindowStyle Hidden
        if ($proc.ExitCode -ne 0) { throw "Installer failed: $($proc.ExitCode)" }
    }
    for ($i = 0; $i -lt 30; $i++) {
        $after = @(Get-ParsecDevices)
        if ($after.Count -eq 1 -and $after[0].Status -eq 'OK') { break }
        Start-Sleep -Seconds 1
    }
    if ($after.Count -ne 1 -or $after[0].Status -ne 'OK') { throw 'Expected one healthy adapter.' }

    & $py (Join-Path $pc 'tests\vdd_smoke.py')
    if ($LASTEXITCODE -ne 0) { throw 'VDD smoke test failed.' }
    if (-not $SkipRestart) {
        Start-Process -FilePath $pyw -ArgumentList 'main.py' -WorkingDirectory $pc -WindowStyle Hidden
    }
} finally {
    Pop-Location
}
