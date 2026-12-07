Clear-Host
$env:PYTHONIOENCODING = 'utf-8'
$d = 'C:\MarsadAgent_Store'
$py = 'C:\Program Files\Python312\python.exe'
$pyw = 'C:\Program Files\Python312\pythonw.exe'
Set-Location $d
$drv = (Get-OdbcDriver -Platform 64-bit | Where-Object Name -match '^ODBC Driver 1[78] for SQL Server$' | Select-Object -Last 1).Name
if (-not $drv) { $drv = 'SQL Server' }
"driver: $drv"
$find = @"
import pyodbc
c = pyodbc.connect(r'DRIVER={$drv};SERVER=.\ABOGHRISSQL;Trusted_Connection=yes;TrustServerCertificate=yes', autocommit=True)
best = None
for (n,) in c.execute("SELECT name FROM sys.databases WHERE database_id>4").fetchall():
    try:
        r = c.execute(f"SELECT COUNT(*), MAX(S_DATE) FROM [{n}].dbo.SALE_INVOICE").fetchone()
        print('DB', n, 'invoices', r[0], 'last', r[1])
        if best is None or r[0] > best[1]: best = (n, r[0])
    except Exception as e:
        print('DB', n, '-')
print('BEST', best[0] if best else '')
"@
$o = ($find | & $py - 2>&1 | Out-String)
$o
$db = ([regex]::Match($o, 'BEST (\S+)')).Groups[1].Value
if (-not $db) { 'NO DATABASE FOUND'; return }
$cfg = [ordered]@{
  server_url = 'https://marsad-ziad.onrender.com'
  token = 'YdmsBKrYW9vIfYcVHhgT1Y3CypUvZlRsZNMx8FX_M4g'
  database = [ordered]@{ driver = 'sqlserver'; connection_string = "DRIVER={$drv};SERVER=.\ABOGHRISSQL;DATABASE=$db;Trusted_Connection=yes;TrustServerCertificate=yes" }
}
[IO.File]::WriteAllText("$d\config.json", ($cfg | ConvertTo-Json -Depth 5), (New-Object Text.UTF8Encoding $false))
"config written for $db"
# allow SYSTEM to read the database (Windows login)
$grant = "IF NOT EXISTS (SELECT 1 FROM sys.server_principals WHERE name='NT AUTHORITY\SYSTEM') CREATE LOGIN [NT AUTHORITY\SYSTEM] FROM WINDOWS; USE [$db]; IF NOT EXISTS (SELECT 1 FROM sys.database_principals WHERE name='NT AUTHORITY\SYSTEM') CREATE USER [NT AUTHORITY\SYSTEM] FOR LOGIN [NT AUTHORITY\SYSTEM]; EXEC sp_addrolemember 'db_datareader','NT AUTHORITY\SYSTEM';"
$gp = "import pyodbc`nc=pyodbc.connect(r'DRIVER={$drv};SERVER=.\ABOGHRISSQL;Trusted_Connection=yes;TrustServerCertificate=yes',autocommit=True)`ntry:`n c.execute(r`"$grant`")`n print('grant ok')`nexcept Exception as e: print('grant:',e)"
$gp | & $py - 2>&1
& $py agent.py --test 2>&1 | Out-String
Unregister-ScheduledTask -TaskName 'MarsadAgent_Store' -Confirm:$false -ErrorAction SilentlyContinue
$a = New-ScheduledTaskAction -Execute $pyw -Argument "`"$d\agent.py`" --run-for 290" -WorkingDirectory $d
$t = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
$t2 = New-ScheduledTaskTrigger -AtStartup
$p = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
$s = New-ScheduledTaskSettingsSet -StartWhenAvailable -DontStopOnIdleEnd -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName 'MarsadAgent_Store' -Action $a -Trigger @($t, $t2) -Principal $p -Settings $s -Force | Out-Null
Start-ScheduledTask -TaskName 'MarsadAgent_Store'
"task: " + (Get-ScheduledTask -TaskName 'MarsadAgent_Store').State
Start-Sleep 25
"--- log ---"
Get-Content "$d\agent.log" -Tail 15 -Encoding UTF8 -ErrorAction SilentlyContinue
"STEP2 DONE"
