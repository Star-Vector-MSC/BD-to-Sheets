$ErrorActionPreference = 'Stop'
$name = 'WB Financial Model - Daily 0830 MSK'
$config = Get-Content -Raw -Encoding UTF8 -LiteralPath (Join-Path $PSScriptRoot 'model.local.json') | ConvertFrom-Json
$python = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot $config.pythonw)).Path
$script = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot 'sync_model.py')).Path
if ((Get-TimeZone).Id -ne 'Russian Standard Time') { throw 'Expected Moscow time zone' }
$arguments = '-B "{0}"' -f $script
$existing = Get-ScheduledTask -TaskPath '\' -TaskName $name -ErrorAction SilentlyContinue
if ($existing) { throw 'Task name already exists' }
$action = New-ScheduledTaskAction -Execute $python -Argument $arguments -WorkingDirectory $PSScriptRoot
$trigger = New-ScheduledTaskTrigger -Daily -At '08:30'
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 20) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 5) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Description 'Update the eight WB financial model rows daily at 08:30 Moscow time.' | Select-Object TaskName,State
