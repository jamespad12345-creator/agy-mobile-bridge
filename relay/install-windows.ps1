# Registers the PC fallback relay (hidden, at logon). Uses relay\config.json, else sync\config.json.
# The 10-minute trigger only restarts the relay if it has exited (MultipleInstances IgnoreNew), so crashes recover fast.
$ErrorActionPreference = 'Stop'
$name = 'AgyMobileBridgeRelay'
$dir = $PSScriptRoot
$script = Join-Path $dir 'relay.py'
if (-not ((Test-Path (Join-Path $dir 'config.json')) -or (Test-Path (Join-Path $dir '..\sync\config.json')))) {
    throw 'No config found: create sync\config.json first (copy sync\config.example.json).'
}

$pyw = Get-Command pyw.exe -ErrorAction SilentlyContinue
if ($pyw) {
    $action = New-ScheduledTaskAction -Execute $pyw.Source -Argument "`"$script`" --role pc --log" -WorkingDirectory $dir
} else {
    $py = (Get-Command py.exe).Source
    $cmd = "& '$($py -replace "'", "''")' '$($script -replace "'", "''")' --role pc --log"
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -WindowStyle Hidden -Command `"$cmd`"" -WorkingDirectory $dir
}

$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$triggers = @(
    (New-ScheduledTaskTrigger -AtLogOn -User $user),
    (New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 10))
)
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
# Priority 7 = BELOW_NORMAL; zero time limit because the relay is long-running.
$settings = New-ScheduledTaskSettingsSet -Priority 7 -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable

Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue

# Diagnose now: the hidden task can only report to relay.log.
& py.exe $script --role pc --check
if ($LASTEXITCODE) { Write-Warning 'Check failed (see above). If the Worker rejected the token and RELAY_TOKEN is set, add "relay_token" to the config.' }

Register-ScheduledTask -TaskName $name -Action $action -Trigger $triggers -Principal $principal -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName $name
Write-Host "Registered '$name' (PC fallback relay at logon). Log: $dir\relay.log"
