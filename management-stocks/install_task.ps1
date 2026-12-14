$ErrorActionPreference = 'Stop'
$name = 'Management Stocks by Legal Entity - Every 3 Hours'
$config = Get-Content -Raw -Encoding UTF8 -LiteralPath (Join-Path $PSScriptRoot 'stocks.local.json') | ConvertFrom-Json
$python = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot $config.pythonw)).Path
$script = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot 'sync_stocks.py')).Path
if ((Get-TimeZone).Id -ne 'Russian Standard Time') { throw 'Expected Moscow time zone' }
if (Get-ScheduledTask -TaskPath '\' -TaskName $name -ErrorAction SilentlyContinue) { throw 'Task name already exists' }
$action = New-ScheduledTaskAction -Execute $python -Argument ('-B "{0}"' -f $script) -WorkingDirectory $PSScriptRoot
$triggers = foreach ($hour in 9,13) {
    New-ScheduledTaskTrigger -Daily -At ([datetime]::Today.AddHours($hour))
}
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 20) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 5) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $name -Action $action -Trigger $triggers -Settings $settings -Principal $principal -Description 'Refresh management stocks by legal entity and category daily at 09:00 and 13:00 Moscow time.' | Select-Object TaskName,State
