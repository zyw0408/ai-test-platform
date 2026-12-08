# git_with_creds.ps1 —— 带 Forgejo 凭据执行任意 git 命令（Windows 专用）
#
# 为什么不按文档用 `git credential approve`：
#   本机 Git Bash 的 sh.exe 在 DSH 沙箱内无法 fork（fatal error - couldn't create
#   signal pipe, Win32 error 5），store / 自定义 credential helper 全部失效。
# 本脚本的等价实现：令牌经 GIT_CONFIG_* 环境变量走 http.extraHeader 注入，
# 令牌不进 argv、不进 .git/config、不进 remote URL。
#
# 用法（在仓库目录下）：
#   pwsh -File scripts/git_with_creds.ps1 -Command "ls-remote origin"
#   pwsh -File scripts/git_with_creds.ps1 -Command "push -u origin zhangyaowen/topic"
#
# 前置：.secrets/forgejo.env 存在（或用 -EnvFile 指定）。

param(
    [Parameter(Mandatory = $true)][string]$Command,
    [string]$EnvFile = ".secrets\forgejo.env",
    [string]$WorkDir = "."
)

$ErrorActionPreference = "Stop"

# ---- 1. 装载凭据（不回显值） -------------------------------------------
if (-not (Test-Path $EnvFile)) {
    $alt = Join-Path (Get-Location) ".secrets\forgejo.env"
    if (Test-Path $alt) { $EnvFile = $alt } else { throw "凭据文件不存在: $EnvFile" }
}
$creds = @{}
foreach ($line in Get-Content $EnvFile -Encoding UTF8) {
    if ($line -match '^\s*#' -or $line -match '^\s*$') { continue }
    if ($line -match '^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)="?(.*?)"?\s*$') {
        $creds[$Matches[1]] = $Matches[2]
    }
}
foreach ($k in @("FORGEJO_USER", "FORGEJO_TOKEN", "FORGEJO_URL")) {
    if (-not $creds[$k]) { throw "MISSING $k" }
}
$masked = "***" + $creds["FORGEJO_TOKEN"].Substring($creds["FORGEJO_TOKEN"].Length - 4)
Write-Host "CREDS=ready user=$($creds['FORGEJO_USER']) token=$masked"

# ---- 2. CA 证书（避免 schannel SEC_E_NO_CREDENTIALS） -------------------
$cacert = python -c "import certifi;print(certifi.where())" 2>$null
if (-not $cacert) { throw "certifi 未安装，无法取得 CA bundle：pip install certifi" }

# ---- 3. 注入 git 配置，令牌只走环境变量 ---------------------------------
$env:GIT_CONFIG_COUNT   = "3"
$env:GIT_CONFIG_KEY_0   = "http.sslBackend";  $env:GIT_CONFIG_VALUE_0 = "openssl"
$env:GIT_CONFIG_KEY_1   = "http.proxy";       $env:GIT_CONFIG_VALUE_1 = ""     # 清空本机死代理 127.0.0.1:7890
$env:GIT_CONFIG_KEY_2   = "http.extraHeader"; $env:GIT_CONFIG_VALUE_2 = "Authorization: token $($creds['FORGEJO_TOKEN'])"
$env:GIT_SSL_CAINFO        = $cacert
$env:GIT_TERMINAL_PROMPT   = "0"
$env:GIT_AUTHOR_NAME       = $creds["FORGEJO_USER"]
$env:GIT_AUTHOR_EMAIL      = "$($creds['FORGEJO_USER'])@mtest.local"
$env:GIT_COMMITTER_NAME    = $creds["FORGEJO_USER"]
$env:GIT_COMMITTER_EMAIL   = "$($creds['FORGEJO_USER'])@mtest.local"

# ---- 4. 执行 ------------------------------------------------------------
Push-Location $WorkDir
try {
    $argv = $Command -split '\s+'
    & git @argv
    $rc = $LASTEXITCODE
} finally {
    # 收尾务必清掉，避免令牌留在本会话环境里
    Remove-Item Env:GIT_CONFIG_KEY_2, Env:GIT_CONFIG_VALUE_2 -ErrorAction SilentlyContinue
    Remove-Item Env:GIT_CONFIG_COUNT -ErrorAction SilentlyContinue
    Pop-Location
}
Write-Host "GIT_RC=$rc"
exit $rc
