[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8
$ErrorActionPreference = 'Continue'

$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PyExe = Join-Path $ProjectDir '.venv\Scripts\python.exe'
if (-not (Test-Path $PyExe)) { $PyExe = 'python' }

# Read optional ONEBOT_CLIENT_DIR (e.g. local SnowLuma/NapCat folder) from bot.env or environment
$OneBotDir = [string]$env:ONEBOT_CLIENT_DIR
$EnvFile = Join-Path $ProjectDir 'bot.env'
if (-not $OneBotDir -and (Test-Path $EnvFile)) {
    foreach ($ln in (Get-Content $EnvFile -Encoding UTF8)) {
        if ($ln -match '^\s*ONEBOT_CLIENT_DIR\s*=\s*(.+?)\s*$') {
            $OneBotDir = $Matches[1].Trim().Trim('"').Trim("'")
            break
        }
    }
}

function Test-LocalPort([int]$Port) {
    try {
        $c = New-Object System.Net.Sockets.TcpClient
        $ar = $c.BeginConnect('127.0.0.1', $Port, $null, $null)
        $ok = $ar.AsyncWaitHandle.WaitOne(300, $false)
        if ($ok -and $c.Connected) { $c.EndConnect($ar); $c.Close(); return $true }
        $c.Close()
    } catch {}
    return $false
}

Write-Host '========================================================' -ForegroundColor Cyan
Write-Host '  哈基米 QQ 机器人 一键启动 (OneBot + Bot + WebUI)' -ForegroundColor Cyan
Write-Host '========================================================' -ForegroundColor Cyan
Write-Host ''

# SnowLuma may already be running while it waits for the user to sign in.
$clientRunning = $false
if ($OneBotDir) {
    $clientExe = Join-Path $OneBotDir 'node.exe'
    $clientRunning = [bool](Get-Process -Name node -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $clientExe })
}

# 1. 启动本地 OneBot v11 协议端 (如在 bot.env 配置了 ONEBOT_CLIENT_DIR)
if ((Test-LocalPort 3000) -and (Test-LocalPort 3001)) {
    Write-Host '[1/4] OneBot v11 协议端已在运行中，跳过启动。' -ForegroundColor Green
} elseif ($clientRunning) {
    Write-Host '[1/4] 本地协议端已启动，等待 OneBot 连接。若未登录，请在现有协议端完成登录。' -ForegroundColor Yellow
} elseif ($OneBotDir -and (Test-Path (Join-Path $OneBotDir 'node.exe')) -and (Test-Path (Join-Path $OneBotDir 'index.mjs'))) {
    Write-Host "[1/4] 正在后台启动本地协议端 ($OneBotDir)..." -ForegroundColor Yellow
    Start-Process -FilePath (Join-Path $OneBotDir 'node.exe') -ArgumentList 'index.mjs' -WorkingDirectory $OneBotDir -WindowStyle Minimized
    $ready = $false
    for ($i = 0; $i -lt 25; $i++) {
        Start-Sleep -Milliseconds 800
        if ((Test-LocalPort 3000) -and (Test-LocalPort 3001)) { $ready = $true; break }
    }
    if ($ready) {
        Write-Host '      OneBot v11 协议端已就绪 (端口 3000/3001 已连通)。' -ForegroundColor Green
    } else {
        Write-Host '      [提示] 协议端仍在启动或等待登录，请查看任务栏最小化窗口。' -ForegroundColor Yellow
    }
} else {
    Write-Host '[1/4] 未检测到端口 3000/3001（如需自动拉起本地协议端，可在 bot.env 设置 ONEBOT_CLIENT_DIR）。' -ForegroundColor Yellow
}

# 2. 同步沙盒人设
Write-Host '[2/4] 同步人设与插件到聊天沙盒...' -ForegroundColor Yellow
Set-Location $ProjectDir
& $PyExe (Join-Path $ProjectDir 'bot_runner.py') sync-sandbox --quiet | Out-Null

# 3. 启动机器人核心后台服务 (ws-guard + cc-connect)
Write-Host '[3/4] 启动机器人后台服务 (ws-guard + cc-connect)...' -ForegroundColor Yellow
& $PyExe (Join-Path $ProjectDir 'bot_runner.py') start-bg
$startBgCode = $LASTEXITCODE

# 4. 启动并打开 Web 控制台
Write-Host '[4/4] 启动并打开 Web 控制台 (http://127.0.0.1:8765)...' -ForegroundColor Yellow
& $PyExe (Join-Path $ProjectDir 'bot_runner.py') webui open
$webuiCode = $LASTEXITCODE

Write-Host ''
if ($startBgCode -ne 0 -or $webuiCode -ne 0) {
    Write-Host '========================================================' -ForegroundColor Red
    Write-Host "  启动过程中发生异常 (start-bg=$startBgCode, webui=$webuiCode)" -ForegroundColor Red
    Write-Host '  请查看上方日志或运行 6-环境体检(Doctor).bat 排查。' -ForegroundColor Yellow
    Write-Host '========================================================' -ForegroundColor Red
    Read-Host '按回车键关闭窗口'
    exit 1
}

Write-Host '========================================================' -ForegroundColor Green
Write-Host '  全部启动完成！本窗口 4 秒后自动关闭...' -ForegroundColor Green
Write-Host '========================================================' -ForegroundColor Green
Start-Sleep -Seconds 4
