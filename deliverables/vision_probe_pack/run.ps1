<#
  run.ps1 —— vision_probe_pack 一键示例（Windows PowerShell）

  前置：设置管理员 Key（三选一，脚本自动按顺序找）
    setx NEWAPI_ADMIN_KEY "sk-xxxxxxxx"          # 用户级环境变量，新开终端生效
    # 或已存在于 HKCU\Environment（本工作区常见）
    # 或放在包同级的 .secrets\sites.env 里 NEWAPI_ADMIN_KEY=sk-...

  渠道号靠 Key 后缀 Pin 穿透：脚本内部拼 sk-<主体>-<渠道号>，无需手工改 Key。
#>

param(
  [string]$Channels = "252",
  [string]$Model    = "glm-5.3-flash",
  [string]$Gateway  = "https://pinducloud.com.cn",
  [switch]$EmitOnly
)

$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

Write-Host "=== 1. 打包（生成 images/ payloads/ manifest.json） ===" -ForegroundColor Cyan
python vision_probe.py --emit-pack . --sizes 256,512,1024,2048 --rect 1024x512 --noise-size 256 --levels 1,6,9

if ($EmitOnly) {
  Write-Host "`n[--EmitOnly] 已打包，未发送请求。" -ForegroundColor Yellow
  exit 0
}

Write-Host "`n=== 2. 用打包好的 payload 打渠道 $Channels ===" -ForegroundColor Cyan
python vision_probe.py --send-pack . --channels $Channels --model $Model --url $Gateway --out ..\..\_tasks\pack_verify_$($Channels -replace ',','_').json

if ($LASTEXITCODE -eq 0) {
  Write-Host "`n=== 完成：全部请求 200 ===" -ForegroundColor Green
} else {
  Write-Host "`n=== 有请求失败，退出码 $LASTEXITCODE ===" -ForegroundColor Red
  Write-Host "常见原因：Key 非 sk- 形态（PAT 会 401）／渠道号不存在／模型名不在该渠道" -ForegroundColor Yellow
}
