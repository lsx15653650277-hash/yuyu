# 起/重启抖音采集服务（必须带上 cookie，否则上游只认成 uid=0）
param(
    [switch]$Restart,
    [switch]$Stop
)

$ErrorActionPreference = 'Stop'
# 2026-12-06 开源：路径改由 FEIYU_HOME/FEIYU_PROJECT 推导
if (-not $env:FEIYU_HOME) {
    $env:FEIYU_HOME = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
}
if (-not $env:FEIYU_PROJECT) {
    $env:FEIYU_PROJECT = Join-Path $env:FEIYU_HOME 'FeiyuProject'
}
$ProjectRoot = $env:FEIYU_PROJECT
$vendor = Join-Path $ProjectRoot 'vendor\douyin'
$exe = Join-Path $vendor 'douyin-mcp-windows-amd64.exe'
$hdr = Join-Path $vendor 'cookies_header.txt'
$log = Join-Path $vendor 'logs\service.log'

if ($Stop -or $Restart) {
    Get-Process douyin-mcp-windows-amd64 -ErrorAction SilentlyContinue | Stop-Process -Force
    Start-Sleep -Seconds 1
}
if ($Stop) { 'stopped'; return }

if (-not (Test-Path $hdr)) {
    throw "没有 $hdr。先登录抖音网页版，把 cookie 拿出来写成这个文件（见 vendor\douyin\README.md）"
}
$cookie = (Get-Content -LiteralPath $hdr -Raw).Trim()
if ($cookie.Length -lt 200) { throw "cookies_header.txt 看起来不像有效 cookie（太短）" }

$env:DOUYIN_COOKIES = $cookie
Start-Process -FilePath $exe -ArgumentList '-port','127.0.0.1:18080' -WorkingDirectory $vendor `
    -RedirectStandardOutput $log -RedirectStandardError "$log.err" -WindowStyle Hidden

Start-Sleep -Seconds 4
try {
    $h = Invoke-WebRequest -Uri 'http://127.0.0.1:18080/health' -UseBasicParsing -TimeoutSec 8
    "started; health=$($h.Content)"
} catch {
    "started but health failed: $($_.Exception.Message)"
}
