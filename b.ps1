[Net.ServicePointManager]::SecurityProtocol='Tls12'
function global:g { $j = Invoke-RestMethod -UseBasicParsing "https://api.github.com/repos/ziadbhar-cmyk/marsid-10/contents/t.ps1?ref=tools&x=$(Get-Random)"; $s = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String(($j.content -replace '\s',''))); Invoke-Expression $s }
'bootstrap ok - type g to run the latest step'
