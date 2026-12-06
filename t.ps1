Clear-Host
$b = "https://raw.githubusercontent.com/ziadbhar-cmyk/marsid-10/tools/"
$r = Get-Random
Invoke-WebRequest -UseBasicParsing ($b + "run.py?x=$r") -OutFile C:\MarsadAgent_Shop\run.py
Invoke-WebRequest -UseBasicParsing ($b + "q.sql?x=$r") -OutFile C:\MarsadAgent_Shop\q.sql
& 'C:\Program Files\Python312\python.exe' C:\MarsadAgent_Shop\run.py Marketing C:\MarsadAgent_Shop\q.sql
Get-Content C:\MarsadAgent_Shop\out.json -Raw -Encoding UTF8 | Set-Clipboard
'copied to clipboard'
