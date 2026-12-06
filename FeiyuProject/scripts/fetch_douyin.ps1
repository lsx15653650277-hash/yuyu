<#
抖音采集器 · 下载与校验（可选组件）

抖音功能要一个本地 HTTP 采集服务（上游 douyin-mcp，MIT）。源码仓库不提交 54MB 的
二进制，这里按上游 Release v0.1.0 下载两个 Windows 包，并按固定 SHA256 校验。

用法：
  powershell -ExecutionPolicy Bypass -File .\fetch_douyin.ps1
  powershell -ExecutionPolicy Bypass -File .\fetch_douyin.ps1 -Force      # 已存在也重下
  powershell -ExecutionPolicy Bypass -File .\fetch_douyin.ps1 -Mirror "https://镜像前缀/"

国内直连 GitHub 经常超时：脚本会先直连，失败后自动试几个公共镜像（只是换个下载地址，
最终仍按 SHA256 校验，内容对不上就删掉）。也可以自己用浏览器下好，把两个 exe 放进
FeiyuProject\vendor\douyin\ 再跑本脚本校验。

下载到：FeiyuProject\vendor\douyin\
#>
param(
    [switch]$Force,
    [string]$Version = "v0.1.0",
    [string]$Mirror = ""
)

$ErrorActionPreference = "Stop"

if (-not $env:FEIYU_HOME) {
    $env:FEIYU_HOME = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
}
if (-not $env:FEIYU_PROJECT) {
    $env:FEIYU_PROJECT = Join-Path $env:FEIYU_HOME "FeiyuProject"
}
$Vendor = Join-Path $env:FEIYU_PROJECT "vendor\douyin"
New-Item -ItemType Directory -Force -Path $Vendor | Out-Null

# 上游 v0.1.0 的固定哈希（2026-12-06 核对）
$Files = @(
    @{
        Name = "douyin-mcp-windows-amd64.exe"
        Url  = "https://github.com/yunsur/douyin-mcp/releases/download/$Version/douyin-mcp-windows-amd64.exe"
        Sha  = "0795584ff1343ff3d6c963a23ec2098b96cc9cea7bfd73eac4c33149b9963134"
    },
    @{
        Name = "douyin-login-windows-amd64.exe"
        Url  = "https://github.com/yunsur/douyin-mcp/releases/download/$Version/douyin-login-windows-amd64.exe"
        Sha  = "22e3dbef22371951f32c67c324bfb122d3bf411ac8f23c3c3d738800ccd74aee"
    }
)

# 直连失败时试的镜像前缀（第三方服务，只用来换下载地址；内容仍以 SHA256 为准）
$Mirrors = @()
if ($Mirror) { $Mirrors += $Mirror }
$Mirrors += @(
    "https://ghfast.top/",
    "https://ghproxy.net/",
    "https://gh-proxy.com/"
)

function Try-Download([string]$Url, [string]$Target) {
    $curl = Get-Command curl.exe -ErrorAction SilentlyContinue
    if ($curl) {
        & curl.exe -L --fail --retry 2 --retry-delay 2 --retry-all-errors `
            --connect-timeout 20 --max-time 900 --continue-at - -o $Target $Url
        if ($LASTEXITCODE -eq 0 -and (Test-Path $Target)) { return $true }
    }
    try {
        Invoke-WebRequest -Uri $Url -OutFile $Target -UseBasicParsing -TimeoutSec 900
        return $true
    } catch {
        return $false
    }
}

Write-Host ""
Write-Host "抖音采集器 -> $Vendor" -ForegroundColor Cyan

foreach ($file in $Files) {
    $target = Join-Path $Vendor $file.Name
    if ((Test-Path $target) -and -not $Force) {
        $existing = (Get-FileHash -Algorithm SHA256 -Path $target).Hash.ToLower()
        if ($existing -eq $file.Sha) {
            Write-Host "   已有 $($file.Name) 且校验通过，跳过（要重下加 -Force）" -ForegroundColor Green
            continue
        }
        Write-Host "   已有 $($file.Name) 但哈希不对，重下" -ForegroundColor Yellow
        Remove-Item $target -Force
    }

    Write-Host "   下载 $($file.Name) …"
    $ok = $false
    foreach ($source in @($file.Url) + ($Mirrors | ForEach-Object { $_ + $file.Url })) {
        if (Test-Path $target) { Remove-Item $target -Force }
        if (Try-Download $source $target) {
            $actual = (Get-FileHash -Algorithm SHA256 -Path $target).Hash.ToLower()
            if ($actual -eq $file.Sha) {
                Write-Host "   [ok] $($file.Name) 校验通过" -ForegroundColor Green
                $ok = $true
                break
            }
            Write-Host "   这份内容对不上（$actual），换下一个地址…" -ForegroundColor Yellow
            Remove-Item $target -Force
        } else {
            Write-Host "   这个地址没下下来，换下一个…" -ForegroundColor Yellow
        }
    }
    if (-not $ok) {
        Write-Host "   下载失败：所有地址都没成功。" -ForegroundColor Red
        Write-Host "   手动下载后放到 $Vendor ，再重跑本脚本校验：" -ForegroundColor Yellow
        Write-Host "     $($file.Url)" -ForegroundColor Yellow
        exit 1
    }
}

Write-Host ""
Write-Host "下载完还要登录一次（拿 cookie），之后才能采集：" -ForegroundColor Cyan
Write-Host "  1. 面板里点「抖音」→「登录」，按提示用手机扫码"
Write-Host "  2. 登录成功后 cookie 会写到 $Vendor\cookies_header.txt"
Write-Host "  3. 再点「启动采集」，服务在 127.0.0.1:18080"
Write-Host ""
Write-Host "详见 vendor\douyin\README.md"
