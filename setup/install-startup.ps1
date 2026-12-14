# Registers one-shot sync at logon and every 3 hours (no persistent background process).
$ErrorActionPreference = 'Stop'
$name = 'AgyMobileBridgeSync'
$dir = (Resolve-Path (Join-Path $PSScriptRoot '..\sync')).Path
$script = Join-Path $dir 'sync.py'
if (-not (Test-Path (Join-Path $dir 'config.json'))) { throw "Create $dir\config.json first (copy config.example.json)." }

$pyw = Get-Command pyw.exe -ErrorAction SilentlyContinue
if ($pyw) {
    $action = New-ScheduledTaskAction -Execute $pyw.Source -Argument "`"$script`" --once" -WorkingDirectory $dir
} else {
    $py = (Get-Command py.exe).Source
    $cmd = "& '$($py -replace "'", "''")' '$($script -replace "'", "''")' --once"
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -WindowStyle Hidden -Command `"$cmd`"" -WorkingDirectory $dir
}

$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$triggers = @(
    (New-ScheduledTaskTrigger -AtLogOn -User $user),
    (New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Hours 3))
)
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
# Priority 7 = BELOW_NORMAL; 5-minute cap prevents any hung run.
$settings = New-ScheduledTaskSettingsSet -Priority 7 -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable

Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
Register-ScheduledTask -TaskName $name -Action $action -Trigger $triggers -Principal $principal -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName $name
Write-Host "Registered '$name' (at logon + every 3h, one-shot). Log: $dir\sync.log"
