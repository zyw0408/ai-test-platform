# Xmind CLI wrapper
# 凭据优先级：环境变量 XMIND_AUTH_TOKEN / XMIND_REGION
#              > Windows 注册表 HKCU\Environment
#              > tools\xmind-home\.xmind-cli\auth.json（CLI 本地登录态，兜底）
#
# Usage:  pwsh -NoProfile -File tools\xmind.ps1 <args...>
# e.g.    pwsh -NoProfile -File tools\xmind.ps1 create "我的导图" -o out.xmind

$ErrorActionPreference = 'Stop'

$root = 'D:\AI接入测试平台'
$cli  = Join-Path $root 'tools\xmind-cli\node_modules\@xmindltd\xmind-cli\dist\cli.mjs'

if (-not (Test-Path $cli)) {
    Write-Error "Xmind CLI 未安装：$cli`n请执行：node D:\nodejs\node_modules\npm\bin\npm-cli.js install `"@xmindltd/xmind-cli`" --prefix $root\tools\xmind-cli --cache $root\.npm-cache"
    exit 1
}

# 1) 环境变量优先；Windows 下回退读取注册表 HKCU\Environment
$token  = $env:XMIND_AUTH_TOKEN
$region = $env:XMIND_REGION

if (-not $token -and $IsWindows) {
    try {
        $reg = Get-ItemProperty -Path 'HKCU:\Environment' -ErrorAction Stop
        if (-not $token)  { $token  = $reg.XMIND_AUTH_TOKEN }
        if (-not $region) { $region = $reg.XMIND_REGION }
    } catch { }
}

if ($token)  { $env:XMIND_AUTH_TOKEN = $token }
if (-not $region) { $region = 'cn' }
$env:XMIND_REGION = $region

# 2) 保持 CLI 的配置目录在工作区内（沙箱可写），凭据走上面的环境变量
#    无环境变量时才会读这里的 auth.json 登录态
$env:USERPROFILE = Join-Path $root 'tools\xmind-home'
$env:HOME        = $env:USERPROFILE

& node $cli @args
exit $LASTEXITCODE
