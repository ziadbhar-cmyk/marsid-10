[Net.ServicePointManager]::SecurityProtocol = 'Tls12'
function global:g {
    $u = "https://raw.githubusercontent.com/ziadbhar-cmyk/marsid-10/tools/t.ps1?x=" + (Get-Random)
    Invoke-WebRequest -UseBasicParsing $u -OutFile C:\MarsadAgent_Shop\t.ps1
    & C:\MarsadAgent_Shop\t.ps1
}
'bootstrap ok - type g to run the latest step'
