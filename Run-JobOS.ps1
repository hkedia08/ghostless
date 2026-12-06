param(
    [switch]$Discover,
    [switch]$ApplyLive,
    [int]$ApplyLimit = 5,
    [switch]$OpenDashboard
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$pyArgs = @("-m", "jobos", "run")
if ($Discover) { $pyArgs += "--discover" }
if ($ApplyLive) { $pyArgs += @("--apply-live", "--apply-limit", "$ApplyLimit") }

& python @pyArgs

if ($OpenDashboard) {
    $dash = Join-Path $PSScriptRoot "reports\jobos_dashboard.html"
    if (Test-Path $dash) { Start-Process $dash }
}
