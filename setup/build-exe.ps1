# Builds AgyBridgeSetup.exe in the repo root with the in-box .NET Framework C# 5 compiler.
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0

$root = Split-Path -Parent $PSScriptRoot
$src = Join-Path $PSScriptRoot 'AgyBridgeSetup.cs'
$exe = Join-Path $root 'AgyBridgeSetup.exe'
$ico = Join-Path $root 'tray\agy-tray.ico'
$maker = Join-Path $root 'tray\make_icon.py'
$csc = 'C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe'
if (-not (Test-Path $csc)) { throw "C# compiler not found: $csc" }

# The icon is cosmetic: build without it if Python is not available.
if (-not (Test-Path $ico) -and (Test-Path $maker)) {
    try { & py -I $maker } catch { Write-Warning "Could not generate the icon: $_" }
}

$options = @('/nologo', '/target:winexe', '/optimize+', '/warnaserror',
    '/r:System.Windows.Forms.dll', '/r:System.Drawing.dll', '/r:System.Web.Extensions.dll', "/out:$exe")
if (Test-Path $ico) { $options += "/win32icon:$ico" }

& $csc @options $src
if ($LASTEXITCODE -ne 0) { throw "csc.exe failed (exit $LASTEXITCODE)." }

Write-Host ("Built {0} ({1:N0} bytes)" -f $exe, (Get-Item $exe).Length)
