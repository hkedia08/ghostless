param([int]$Port = 8790)
Set-Location $PSScriptRoot
Start-Process "http://127.0.0.1:$Port"
& python -m jobos serve --port $Port
