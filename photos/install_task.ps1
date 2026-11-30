$ErrorActionPreference = 'Stop'
$name = 'WB Card Photos to Google Sheets - Daily 08 MSK'
$config = Get-Content -Raw -Encoding UTF8 -LiteralPath (Join-Path $PSScriptRoot 'photos.local.json') | ConvertFrom-Json
$python = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot $config.pythonw)).Path
$script = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot 'sync_photos.py')).Path
if ((Get-TimeZone).Id -ne 'Russian Standard Time') { throw 'Expected Moscow time zone' }
$existing = Get-ScheduledTask -TaskPath '\' -TaskName $name -ErrorAction SilentlyContinue
if ($existing) { throw 'Task name already exists' }
$action = New-ScheduledTaskAction -Execute $python -Argument ('-B "{0}"' -f $script) -WorkingDirectory $PSScriptRoot
$trigger = New-ScheduledTaskTrigger -Daily -At '08:00'
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 20) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 5) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Description 'Refresh WB card photos in Google Sheets daily at 08:00 Moscow time.' | Select-Object TaskName,State
