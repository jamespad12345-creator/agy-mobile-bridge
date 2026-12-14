# Registers a hidden watcher at logon: fast sync while Antigravity/CLI is open, near-idle otherwise.
# The 3-hourly trigger only restarts the watcher if it has exited (MultipleInstances IgnoreNew).
$ErrorActionPreference = 'Stop'
$name = 'AgyMobileBridgeSync'
$dir = (Resolve-Path (Join-Path $PSScriptRoot '..\sync')).Path
$script = Join-Path $dir 'sync.py'
if (-not (Test-Path (Join-Path $dir 'config.json'))) { throw "Create $dir\config.json first (copy config.example.json)." }

$pyw = Get-Command pyw.exe -ErrorAction SilentlyContinue
if ($pyw) {
    $action = New-ScheduledTaskAction -Execute $pyw.Source -Argument "`"$script`" --watch --when-open" -WorkingDirectory $dir
} else {
    $py = (Get-Command py.exe).Source
    $cmd = "& '$($py -replace "'", "''")' '$($script -replace "'", "''")' --watch --when-open"
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -WindowStyle Hidden -Command `"$cmd`"" -WorkingDirectory $dir
}

$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$triggers = @(
    (New-ScheduledTaskTrigger -AtLogOn -User $user),
    (New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Hours 3))
)
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
# Priority 7 = BELOW_NORMAL; zero time limit because the watcher is long-running.
$settings = New-ScheduledTaskSettingsSet -Priority 7 -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable

Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
Register-ScheduledTask -TaskName $name -Action $action -Trigger $triggers -Principal $principal -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName $name
Write-Host "Registered '$name' (watcher at logon, syncs while Antigravity is open). Log: $dir\sync.log"
