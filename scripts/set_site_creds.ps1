# 三站点凭据一键写入 Windows 用户级环境变量（HKCU\Environment）
#
# 用法：
#   1. 先按提示填好三个站点的 PAT 与 TOKEN
#   2. 在 PowerShell 里执行：  .\scripts\set_site_creds.ps1
#   3. 新开一个终端窗口让它生效，再跑：  python scripts\site_creds.py
#
# 安全：本脚本只写入当前用户的环境变量，不落盘明文、不写日志、不回显完整值。
# 说明：不用 setx —— setx 有 1024 字符截断问题。

$ErrorActionPreference = 'Stop'

function Clear-Placeholder {
    # 剥离复制模板时误带的尖括号占位符 <...> 与外层引号，避免把 <国内站PAT> 当成真值写入
    param([string]$Value)
    if ([string]::IsNullOrWhiteSpace($Value)) { return "" }
    $s = $Value.Trim()
    for ($i = 0; $i -lt 4; $i++) {
        $before = $s
        if ($s.Length -ge 2 -and $s.StartsWith('<') -and $s.EndsWith('>')) { $s = $s.Substring(1, $s.Length - 2) }
        if ($s.Length -ge 2 -and (($s.StartsWith('"') -and $s.EndsWith('"')) -or ($s.StartsWith("'") -and $s.EndsWith("'")))) { $s = $s.Substring(1, $s.Length - 2) }
        $s = $s.Trim()
        if ($s -eq $before) { break }
    }
    # 清洗后若不含任何字母数字（例如只剩占位符残渣），视为未填
    if ($s -notmatch '[A-Za-z0-9]') { return "" }
    return $s
}

function Set-UserEnv {
    param([string]$Name, [string]$Value)
    $v = Clear-Placeholder $Value
    if ([string]::IsNullOrWhiteSpace($v)) {
        Write-Host ("  [skip] " + $Name + " 未填，跳过") -ForegroundColor DarkGray
        return
    }
    if ($v -match '\s') {
        Write-Host ("  [warn] " + $Name + " 含空白字符，已按原样写入，请确认没有复制到多余内容") -ForegroundColor Yellow
    }
    [Environment]::SetEnvironmentVariable($Name, $v, "User")
    Write-Host ("  [ok]   " + $Name + "  len=" + $v.Length) -ForegroundColor Green
}

Write-Host "`n=== 国内站 http://www.pinducloud.com.cn ===" -ForegroundColor Cyan
$cnPat   = Read-Host "  管理员 PAT（直接回车跳过）"
$cnToken = Read-Host "  测试令牌 sk-（直接回车跳过）"
Set-UserEnv "PINDU_CN_BASE_URL" "http://www.pinducloud.com.cn"
Set-UserEnv "PINDU_CN_PAT"      $cnPat
Set-UserEnv "PINDU_CN_TOKEN"    $cnToken

Write-Host "`n=== 国外站 https://pinducloud.cc ===" -ForegroundColor Cyan
$glPat   = Read-Host "  管理员 PAT（直接回车跳过）"
$glToken = Read-Host "  测试令牌 sk-（直接回车跳过）"
Set-UserEnv "PINDU_GLOBAL_BASE_URL" "https://pinducloud.cc"
Set-UserEnv "PINDU_GLOBAL_PAT"      $glPat
Set-UserEnv "PINDU_GLOBAL_TOKEN"    $glToken

Write-Host "`n=== video站 https://video.pinducloud.com.cn ===" -ForegroundColor Cyan
$vdPat   = Read-Host "  管理员 PAT（直接回车跳过）"
$vdToken = Read-Host "  测试令牌 sk-（直接回车跳过）"
Set-UserEnv "PINDU_VIDEO_BASE_URL" "https://video.pinducloud.com.cn"
Set-UserEnv "PINDU_VIDEO_PAT"      $vdPat
Set-UserEnv "PINDU_VIDEO_TOKEN"    $vdToken

Write-Host "`n=== 写入完成，三站配置概览（脱敏） ===" -ForegroundColor Cyan
Push-Location (Split-Path $PSScriptRoot -Parent)
try { python scripts\site_creds.py } finally { Pop-Location }

Write-Host "`n提示：已打开的终端窗口读不到新变量，请新开窗口再验证。" -ForegroundColor Yellow
