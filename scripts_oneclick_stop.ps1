[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8
$ErrorActionPreference = 'Continue'

$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PyExe = Join-Path $ProjectDir '.venv\Scripts\python.exe'
if (-not (Test-Path $PyExe)) { $PyExe = 'python' }

# Read optional ONEBOT_CLIENT_DIR from bot.env or environment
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

Write-Host '========================================================' -ForegroundColor Cyan
Write-Host '  哈基米 QQ 机器人 一键关闭 (Bot + WebUI + OneBot)' -ForegroundColor Cyan
Write-Host '========================================================' -ForegroundColor Cyan
Write-Host ''

# 1. 停止机器人核心服务与 WebUI
Write-Host '[1/2] 正在停止机器人服务 (ws-guard / cc-connect / WebUI)...' -ForegroundColor Yellow
Set-Location $ProjectDir
& $PyExe (Join-Path $ProjectDir 'bot_runner.py') stop-all

# 2. 安全停止配置的本地 OneBot 协议端 (仅结束 ONEBOT_CLIENT_DIR 下的 node.exe，不误杀其他进程)
$killedClient = 0
if ($OneBotDir) {
    Write-Host "[2/2] 正在停止本地协议端 ($OneBotDir)..." -ForegroundColor Yellow
    $matchPrefix = $OneBotDir.TrimEnd('\', '/') + '\'
    try {
        $procs = Get-CimInstance Win32_Process -Filter "Name = 'node.exe'" -ErrorAction SilentlyContinue
        foreach ($p in $procs) {
            $exe = [string]$p.ExecutablePath
            if ($exe -and $exe.StartsWith($matchPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
                Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
                $killedClient++
            }
        }
    } catch {}

    foreach ($port in @(3000, 3001, 5099, 6099)) {
        try {
            $conns = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
            foreach ($c in $conns) {
                $proc = Get-Process -Id $c.OwningProcess -ErrorAction SilentlyContinue
                if ($proc -and $proc.Path -and $proc.Path.StartsWith($matchPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
                    Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
                    $killedClient++
                }
            }
        } catch {}
    }

    if ($killedClient -gt 0) {
        Write-Host "      已关闭本地协议端进程 ($killedClient 个)。" -ForegroundColor Green
    } else {
        Write-Host '      本地协议端未在运行。' -ForegroundColor DarkGray
    }
} else {
    Write-Host '[2/2] 未配置 ONEBOT_CLIENT_DIR，跳过外部协议端进程关闭。' -ForegroundColor DarkGray
}

Write-Host ''
Write-Host '========================================================' -ForegroundColor Green
Write-Host '  全部服务已安全关闭！本窗口 3 秒后自动关闭...' -ForegroundColor Green
Write-Host '========================================================' -ForegroundColor Green
Start-Sleep -Seconds 3
