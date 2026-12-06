Clear-Host
$d = 'C:\MarsadAgent_Shop'
$py = 'C:\Program Files\Python312\python.exe'
$pyw = 'C:\Program Files\Python312\pythonw.exe'
Set-Location $d
$o = & $py agent.py --test 2>&1 | Out-String
schtasks /Delete /TN "MarsadAgent_Shop" /F 2>$null | Out-Null
$tr = "`"$pyw`" `"$d\agent.py`" --run-for 290"
$o += (schtasks /Create /TN "MarsadAgent_Shop" /SC MINUTE /MO 5 /RU SYSTEM /RL HIGHEST /F /TR $tr 2>&1 | Out-String)
$o += (schtasks /Run /TN "MarsadAgent_Shop" 2>&1 | Out-String)
Start-Sleep 20
$o += "`n--- log ---`n" + ((Get-Content "$d\agent.log" -Tail 25 -ErrorAction SilentlyContinue) -join "`n")
$o | Set-Clipboard
$o
