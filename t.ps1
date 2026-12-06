Clear-Host
$env:PYTHONIOENCODING = 'utf-8'
$d = 'C:\MarsadAgent_Shop'
$py = 'C:\Program Files\Python312\python.exe'
$pyw = 'C:\Program Files\Python312\pythonw.exe'
Set-Location $d
$o = (& $py agent.py --test 2>&1 | Out-String)
Unregister-ScheduledTask -TaskName 'MarsadAgent_Shop' -Confirm:$false -ErrorAction SilentlyContinue
$a = New-ScheduledTaskAction -Execute $pyw -Argument "`"$d\agent.py`" --run-for 290" -WorkingDirectory $d
$t = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
$t2 = New-ScheduledTaskTrigger -AtStartup
$p = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
$s = New-ScheduledTaskSettingsSet -StartWhenAvailable -DontStopOnIdleEnd -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName 'MarsadAgent_Shop' -Action $a -Trigger @($t, $t2) -Principal $p -Settings $s -Force | Out-Null
Start-ScheduledTask -TaskName 'MarsadAgent_Shop'
$o += "`ntask: " + (Get-ScheduledTask -TaskName 'MarsadAgent_Shop').State
Start-Sleep 25
$o += "`n--- log ---`n" + ((Get-Content "$d\agent.log" -Tail 20 -Encoding UTF8 -ErrorAction SilentlyContinue) -join "`n")
$o | Set-Clipboard
$o
