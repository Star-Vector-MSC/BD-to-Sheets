$ErrorActionPreference = 'Stop'
$name = 'WB Quality Report - Daily 09 MSK'
$configPath = Join-Path $PSScriptRoot 'refresh.local.json'
$config = Get-Content -Raw -Encoding UTF8 -LiteralPath $configPath | ConvertFrom-Json
$python = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot $config.pythonw)).Path
$script = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot 'refresh.py')).Path
if ((Get-TimeZone).Id -ne 'Russian Standard Time') {
    throw 'The daily time is Moscow time and requires the expected Windows time zone.'
}
if (Get-ScheduledTask -TaskPath '\' -TaskName $name -ErrorAction SilentlyContinue) {
    throw 'A task with this name already exists.'
}
$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$arguments = '-X utf8 -B "{0}" --apply' -f $script
$action = New-ScheduledTaskAction -Execute $python -Argument $arguments -WorkingDirectory $PSScriptRoot
$daily = New-ScheduledTaskTrigger -Daily -At '09:00'
$logon = New-ScheduledTaskTrigger -AtLogOn -User $identity
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 20) -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 5) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskPath '\' -TaskName $name -Action $action -Trigger @($daily, $logon) `
    -Settings $settings -Principal $principal -Description 'Refresh the WB quality report without changing date inputs.' |
    Select-Object TaskName, State
