# 抖音这套东西的自检：不用记命令，跑一遍看结论
# 用法：powershell -File scripts\douyin_selftest.ps1
# 全部 OK 才算能用；哪项 FAIL 就照下面那行提示做

$ErrorActionPreference = 'Continue'
# 2026-12-06 开源：路径改由 FEIYU_HOME/FEIYU_PROJECT 推导
if (-not $env:FEIYU_HOME) {
    $env:FEIYU_HOME = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
}
if (-not $env:FEIYU_PROJECT) {
    $env:FEIYU_PROJECT = Join-Path $env:FEIYU_HOME 'FeiyuProject'
}
$ProjectRoot = $env:FEIYU_PROJECT
$Py = Join-Path $env:FEIYU_HOME 'WeChatBridge\.venv\Scripts\python.exe'
$Cookie = Join-Path $ProjectRoot 'vendor\douyin\cookies_header.txt'
$pass = 0
$fail = 0

function Check([string]$name, [bool]$ok, [string]$hint) {
    if ($ok) { Write-Host ("  [OK]   " + $name) -ForegroundColor Green; $script:pass++ }
    else { Write-Host ("  [FAIL] " + $name + "  -> " + $hint) -ForegroundColor Red; $script:fail++ }
}

Write-Host "抖音自检 $((Get-Date).ToString('yyyy-MM-dd HH:mm:ss'))" -ForegroundColor Cyan

# 1. cookie 文件在不在、够不够长
$cookieOk = $false
if (Test-Path $Cookie) {
    $len = (Get-Content -LiteralPath $Cookie -Raw).Trim().Length
    $cookieOk = $len -gt 500
    Write-Host "  cookie 长度：$len"
}
Check '有 cookie_header.txt' $cookieOk '点面板「抖音登录」扫一次码'

# 2. 服务在跑
$health = $null
try { $health = (Invoke-WebRequest -Uri 'http://127.0.0.1:18080/health' -UseBasicParsing -TimeoutSec 5).Content } catch { }
Check '采集服务 /health' ($health -match 'ok') '面板点「抖音登录」，或 scripts\douyin_service.ps1 -Restart'

# 3. 登录态是真的（uid 不为 0）
$login = $null
if ($health) {
    try { $login = Invoke-RestMethod -Uri 'http://127.0.0.1:18080/api/v1/login/status' -TimeoutSec 60 } catch { }
}
$uid = if ($login) { [string]$login.data.uid } else { '' }
Check "登录态是真的（uid=$uid）" ($uid -and $uid -ne '0') 'uid=0 是假登录，点「抖音登录」重建 cookie'

# 4. 能真拉到一批目录（1 条就够，省预算）
$scanOut = $null
if ($uid -and $uid -ne '0') {
    Push-Location $ProjectRoot
    $scanOut = & $Py -m feiyu.douyin scan --want 1 2>&1 | Out-String
    Pop-Location
}
Check '能拉到真实目录' ($scanOut -match '抖音目录') '看服务日志 logs\service.log；可能是风控或没网'

# 5. 图片额度能查
$quota = $null
if ($uid -and $uid -ne '0') {
    Push-Location $ProjectRoot
    $quota = & $Py -m feiyu.douyin quota 2>&1 | Out-String
    Pop-Location
}
Check '图片额度能查' ($quota -match '额度') '配置或账本坏了，看 docs\抖音文字阅读.md'

Write-Host ''
Write-Host ("结果：通过 $pass 项，失败 $fail 项") -ForegroundColor $(if ($fail -eq 0) { 'Green' } else { 'Yellow' })
if ($fail -eq 0) {
    Write-Host '这套能用。剩下只有人工的那两件事：点面板「抖音登录」看窗口弹不弹、微信里发链接看她读不读。' -ForegroundColor Gray
}
exit $fail
