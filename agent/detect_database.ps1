$out = @()
function Add($t) { $script:out += $t; Write-Host $t }
Add "Computer: $env:COMPUTERNAME   Date: $(Get-Date -Format 'yyyy-MM-dd HH:mm')"
Add ""
Add "== Database services =="
$svc = Get-Service | Where-Object { $_.Name -match 'MSSQL|SQLEXPRESS|SQLServer|Firebird|Interbase|MySQL|MariaDB|postgres' }
if ($svc) { foreach ($s in $svc) { Add ("  {0,-40} {1,-10} {2}" -f $s.Name, $s.Status, $s.DisplayName) } } else { Add "  (none found)" }
Add ""
Add "== SQL Server instances =="
try {
  $inst = (Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Microsoft SQL Server' -ErrorAction Stop).InstalledInstances
  foreach ($i in $inst) {
    $name = if ($i -eq 'MSSQLSERVER') { "." } else { ".\$i" }
    Add "  Instance: $i   ->  SERVER=$name"
  }
} catch { Add "  (no SQL Server)" }
Add ""
Add "== SQL Server databases (Windows login) =="
foreach ($n in @('.', '.\SQLEXPRESS') + ($inst | Where-Object { $_ -ne 'MSSQLSERVER' } | ForEach-Object { ".\$_" })) {
  try {
    $c = New-Object System.Data.SqlClient.SqlConnection "Server=$n;Database=master;Integrated Security=True;Connect Timeout=4"
    $c.Open()
    $cmd = $c.CreateCommand(); $cmd.CommandText = "SELECT name, CAST(SUM(size)*8/1024 AS int) FROM sys.databases d JOIN sys.master_files f ON f.database_id=d.database_id WHERE d.database_id>4 GROUP BY name ORDER BY 2 DESC"
    $r = $cmd.ExecuteReader()
    while ($r.Read()) { Add ("  SERVER={0}  DATABASE={1}  ({2} MB)" -f $n, $r.GetValue(0), $r.GetValue(1)) }
    $c.Close()
  } catch { }
}
Add ""
Add "== Data files of desktop systems (mdb / accdb / fdb / gdb / db) =="
$roots = @("C:\Program Files", "C:\Program Files (x86)", "C:\ProgramData", "D:\", "E:\", "C:\") | Where-Object { Test-Path $_ }
$seen = @{}
foreach ($r in $roots) {
  $depth = if ($r.Length -le 3) { 2 } else { 4 }
  Get-ChildItem -Path $r -Recurse -Depth $depth -ErrorAction SilentlyContinue -Include *.mdb,*.accdb,*.fdb,*.gdb,*.mdf |
    Where-Object { $_.Length -gt 200KB -and $_.FullName -notmatch '\\Windows\\|\\Microsoft Office\\|\\WinSxS\\' } |
    ForEach-Object { if (-not $seen[$_.FullName]) { $seen[$_.FullName] = 1; Add ("  {0}   ({1:N0} MB, modified {2:yyyy-MM-dd})" -f $_.FullName, ($_.Length/1MB), $_.LastWriteTime) } }
}
Add ""
Add "== ODBC drivers =="
try { Get-OdbcDriver -Platform 64-bit | Select-Object -ExpandProperty Name -Unique | ForEach-Object { Add "  $_" } } catch { Add "  (could not list)" }
Add ""
Add "== Programs that look like the accounting system =="
Get-ChildItem "C:\Program Files", "C:\Program Files (x86)", "C:\" -Directory -ErrorAction SilentlyContinue |
  Where-Object { $_.Name -match 'ghris|غريس|abu|ابو|account|محاسب|sales|store|مخزن' } | ForEach-Object { Add "  $($_.FullName)" }
$out | Out-File -Encoding utf8 "$PSScriptRoot\detect_result.txt"
