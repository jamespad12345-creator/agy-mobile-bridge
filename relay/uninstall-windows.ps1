$ErrorActionPreference = 'Stop'
$name = 'AgyMobileBridgeRelay'
if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
    Stop-ScheduledTask -TaskName $name
    Unregister-ScheduledTask -TaskName $name -Confirm:$false
    Write-Host "Removed '$name'."
} else {
    Write-Host "'$name' is not registered."
}
