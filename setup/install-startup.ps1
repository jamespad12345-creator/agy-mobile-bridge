# Registers the sync daemon to run hidden at logon, below-normal priority.
$ErrorActionPreference = 'Stop'
$name = 'AgyMobileBridgeSync'
$dir = (Resolve-Path (Join-Path $PSScriptRoot '..\sync')).Path
$script = Join-Path $dir 'sync.py'
if (-not (Test-Path (Join-Path $dir 'config.json'))) { throw "Create $dir\config.json first (copy config.example.json)." }

$pyw = Get-Command pyw.exe -ErrorAction SilentlyContinue
if ($pyw) {
    $action = New-ScheduledTaskAction -Execute $pyw.Source -Argument "`"$script`" --watch" -WorkingDirectory $dir
} else {
    $py = (Get-Command py.exe).Source
    $cmd = "& '$($py -replace "'", "''")' '$($script -replace "'", "''")' --watch"
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -WindowStyle Hidden -Command `"$cmd`"" -WorkingDirectory $dir
}

$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
# Priority 7 = BELOW_NORMAL; zero time limit = run indefinitely.
$settings = New-ScheduledTaskSettingsSet -Priority 7 -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)

Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName $name
Write-Host "Registered and started '$name'. Log: $dir\sync.log"
