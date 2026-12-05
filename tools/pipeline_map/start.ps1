param(
  [int]$Port = 8770,
  [string]$Token = $env:MAP_TOKEN,
  [string]$Python = "D:\python\python.exe"
)

# 测试分支图谱 · 后台启动脚本（供定时任务/手动调起）
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$logDir = Join-Path $here "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

$running = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
  Where-Object { $_.CommandLine -like "*pipeline_map*serve.py*" }
if ($running) {
  Write-Host "已在运行（PID $($running.ProcessId)），跳过启动"
  exit 0
}

$args = @((Join-Path $here "serve.py"), "--port", $Port)
if ($Token) { $args += @("--token", $Token) }

$p = Start-Process -FilePath $Python -ArgumentList $args -WindowStyle Hidden -PassThru `
  -RedirectStandardOutput (Join-Path $logDir "serve.out.log") `
  -RedirectStandardError (Join-Path $logDir "serve.err.log")
Start-Sleep -Seconds 2

try {
  $r = Invoke-WebRequest "http://127.0.0.1:$Port/api/health" -UseBasicParsing -TimeoutSec 8 `
    -Headers @{ "X-Map-Token" = $Token } -ErrorAction Stop
  Write-Host "已启动：PID $($p.Id)，健康检查 $($r.StatusCode)"
} catch {
  Write-Warning "启动后健康检查失败：$($_.Exception.Message)（看 logs\serve.err.log）"
}
