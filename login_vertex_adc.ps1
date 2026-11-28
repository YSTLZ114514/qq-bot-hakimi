$ErrorActionPreference = "Continue"

$gcloud = "$env:LOCALAPPDATA\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd"
if (-not (Test-Path $gcloud)) {
    $cmd = Get-Command gcloud -ErrorAction SilentlyContinue
    if ($cmd) { $gcloud = $cmd.Source }
}

# Read VERTEX_PROJECT_ID from bot.env if present
$ProjectId = ""
$envFile = Join-Path $PSScriptRoot "bot.env"
if (Test-Path $envFile) {
    foreach ($ln in (Get-Content $envFile -Encoding UTF8)) {
        if ($ln -match '^\s*VERTEX_PROJECT_ID\s*=\s*(.+?)\s*$') {
            $ProjectId = $Matches[1].Trim().Trim('"').Trim("'")
            break
        }
    }
}
if (-not $ProjectId -or $ProjectId -like '<*' -or $ProjectId -like 'your-*') {
    $ProjectId = (Read-Host "请输入你的 Google Cloud 项目 ID (VERTEX_PROJECT_ID)").Trim()
}

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  Step 1: Google Cloud ADC Login (browser will open once)" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan

if (-not (Test-Path $gcloud)) {
    Write-Host "[!] gcloud not found, running official setup_adc.ps1..." -ForegroundColor Yellow
    $scriptText = Invoke-RestMethod -Uri "https://storage.googleapis.com/cloud-samples-data/adc/setup_adc.ps1" -TimeoutSec 30
    Invoke-Expression $scriptText
    $gcloud = "$env:LOCALAPPDATA\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd"
}

& $gcloud auth application-default login
if ($ProjectId) {
    & $gcloud auth application-default set-quota-project $ProjectId
    & $gcloud config set project $ProjectId
}

Write-Host ""
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  Step 2: Testing Vertex AI Connectivity" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan

$py = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) { $py = "python" }
Push-Location $PSScriptRoot
& $py (Join-Path $PSScriptRoot "test_vertex_live.py")
Pop-Location
