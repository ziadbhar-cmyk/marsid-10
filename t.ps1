Clear-Host
[Net.ServicePointManager]::SecurityProtocol = 'Tls12'
$d = 'C:\MarsadAgent_Store'
New-Item -ItemType Directory $d -Force | Out-Null
Invoke-WebRequest -UseBasicParsing https://codeload.github.com/ziadbhar-cmyk/marsid-10/zip/refs/heads/main -OutFile $env:TEMP\marsad.zip
Expand-Archive $env:TEMP\marsad.zip $env:TEMP\marsad -Force
Copy-Item $env:TEMP\marsad\marsid-10-main\agent\* $d -Force
"agent files: " + (Get-ChildItem $d).Count
"--- services ---"
Get-Service *sql*,*fire*,*maria*,*postgre* -ErrorAction SilentlyContinue | Where-Object Name -match 'MSSQL|Firebird|MySQL|postgres' | ForEach-Object { "{0}  {1}" -f $_.Name, $_.Status }
"--- databases ---"
$inst = @()
try { $inst = (Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Microsoft SQL Server' -ErrorAction Stop).InstalledInstances } catch {}
foreach ($i in $inst) {
  $srv = if ($i -eq 'MSSQLSERVER') { '.' } else { ".\$i" }
  try {
    $c = New-Object System.Data.SqlClient.SqlConnection "Server=$srv;Database=master;Integrated Security=True;Connect Timeout=5"
    $c.Open(); $cm = $c.CreateCommand()
    $cm.CommandText = "SELECT d.name, CAST(SUM(f.size)*8/1024 AS int) FROM sys.databases d JOIN sys.master_files f ON f.database_id=d.database_id WHERE d.database_id>4 GROUP BY d.name"
    $r = $cm.ExecuteReader(); while ($r.Read()) { "SERVER={0}  DB={1}  ({2} MB)" -f $srv, $r[0], $r[1] }; $c.Close()
  } catch { "SERVER=$srv  error: " + $_.Exception.Message }
}
"--- python ---"
$py = 'C:\Program Files\Python312\python.exe'
if (Test-Path $py) { & $py --version } else {
  Invoke-WebRequest -UseBasicParsing https://www.python.org/ftp/python/3.12.8/python-3.12.8-amd64.exe -OutFile $env:TEMP\py312.exe
  Start-Process $env:TEMP\py312.exe -ArgumentList '/quiet InstallAllUsers=1 PrependPath=1 Include_test=0' -Wait
  & $py --version
}
& $py -m pip install --quiet pyodbc 2>&1 | Select-Object -Last 1
"ODBC: " + ((Get-OdbcDriver -Platform 64-bit | Where-Object Name -like '*SQL Server*').Name -join ', ')
"STEP1 DONE"
