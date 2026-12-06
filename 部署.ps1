<#
在 Windows 上为鱼鱼创建虚拟环境、安装依赖并运行首次配置。

在源码根目录运行：
  powershell -NoProfile -ExecutionPolicy Bypass -File .\部署.ps1

  -Python <路径>   使用指定的 Python 3.12
  -SkipDeps        使用已有依赖，跳过 pip 安装
  -NoShortcut      跳过桌面快捷方式
  -WithDouyin      下载可选的抖音采集器（约 53 MiB）
#>
[CmdletBinding()]
param(
    [string]$Python = "",
    [switch]$SkipDeps,
    [switch]$NoShortcut,
    [switch]$WithDouyin
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$Project = Join-Path $Root "FeiyuProject"
$Venv = Join-Path $Root "WeChatBridge\.venv"
$VenvPy = Join-Path $Venv "Scripts\python.exe"

function Say([string]$Text = "") { Write-Host $Text }
function Step([string]$Text) { Write-Host ""; Write-Host "== $Text" -ForegroundColor Cyan }
function Ok([string]$Text) { Write-Host "   [ok] $Text" -ForegroundColor Green }
function Warn([string]$Text) { Write-Host "   [!] $Text" -ForegroundColor Yellow }
function Fail([string]$Text) { Write-Host "   [x] $Text" -ForegroundColor Red }

Say ""
Say "鱼鱼 · 一键部署"
Say "安装目录：$Root"

# ---------- 0. 基本检查 ----------
if (-not (Test-Path $Project)) {
    Fail "这个目录里没有 FeiyuProject，请在仓库根目录运行本脚本。"
    exit 1
}
$env:FEIYU_HOME = $Root
$env:FEIYU_PROJECT = $Project
$env:DSH_HOME = Join-Path $Root "DSH_HOME"
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

# ---------- 1. 找 Python 3.12 ----------
Step "[1/4] 找 Python 3.12"

function Test-Python312([string]$Exe) {
    if (-not $Exe -or -not (Test-Path $Exe)) { return $false }
    try {
        $out = & $Exe -c "import sys;print('%d.%d' % sys.version_info[:2])" 2>$null
        return ($out -eq "3.12")
    } catch { return $false }
}

$candidates = @()
if ($Python) { $candidates += $Python }
$candidates += (Join-Path $Root "Python312\python.exe")
$py = Get-Command py -ErrorAction SilentlyContinue
if ($py) {
    try {
        $p312 = & py -3.12 -c "import sys;print(sys.executable)" 2>$null
        if ($p312) { $candidates += $p312.Trim() }
    } catch { }
}
$pyCmd = Get-Command python -ErrorAction SilentlyContinue
if ($pyCmd) { $candidates += $pyCmd.Source }

$BasePython = $null
foreach ($c in $candidates) {
    if (Test-Python312 $c) { $BasePython = $c; break }
}
if (-not $BasePython) {
    Fail "没找到 Python 3.12。"
    Say ""
    Say "  装一个再来（任一即可）："
    Say "    · 官网：https://www.python.org/downloads/  安装时勾选 Add python.exe to PATH"
    Say "    · 或者：winget install Python.Python.3.12"
    Say "  装完关掉这个窗口，重新运行本脚本。"
    exit 2
}
Ok "用 $BasePython"

# ---------- 2. 建 venv + 装依赖 ----------
Step "[2/4] 准备运行环境"

if (-not (Test-Path $VenvPy)) {
    Say "   建虚拟环境：$Venv"
    & $BasePython -m venv $Venv
    if (-not (Test-Path $VenvPy)) {
        Fail "虚拟环境没建起来（大概是没有写权限，或 Python 安装不完整）。"
        exit 3
    }
}
Ok "虚拟环境就绪"

if (-not $SkipDeps) {
    Say "   装基础依赖（要联网，几分钟）…"
    & $VenvPy -m pip install --upgrade pip --quiet --disable-pip-version-check
    & $VenvPy -m pip install -r (Join-Path $Root "requirements.txt") --no-warn-script-location
    if ($LASTEXITCODE -ne 0) {
        Fail "基础依赖没装全，先解决网络/权限，再重新运行。"
        exit 4
    }
    Ok "基础依赖装好"

    Say "   装适配组件（DSH 接口 / 微信 / pywin32）…"
    & $VenvPy -m pip install --no-warn-script-location `
        "deepseek-harness-sdk==0.2.2rc2" "wechatauto-replica==1.2.10" "pywin32"
    if ($LASTEXITCODE -ne 0) {
        Warn "适配组件没装全——鱼鱼能起来，但连不上 DSH 或微信。"
        Warn "网络恢复后重跑本脚本即可（已装的不会重装）。"
    } else {
        Ok "适配组件装好"
    }

    Say "   核对能不能 import…"
    $check = & $VenvPy -c "import PIL, psutil, yaml, zstandard; print('base-ok')" 2>&1
    if ($check -notmatch "base-ok") {
        Fail "基础依赖 import 失败：$check"
        exit 5
    }
    Ok "基础依赖 import 正常"
} else {
    Warn "按你的要求跳过了依赖安装"
}

# ---------- 2b. 抖音采集器（可选） ----------
if ($WithDouyin) {
    Step "[2b/4] 抖音采集器（可选，约 54MB）"
    $fetch = Join-Path $Root "FeiyuProject\scripts\fetch_douyin.ps1"
    if (Test-Path $fetch) {
        & $fetch
        if ($LASTEXITCODE -ne 0) {
            Warn "抖音采集器没装成（不影响其它功能）。网络好了单独重跑："
            Warn "  $fetch"
        }
    } else {
        Warn "没找到 fetch_douyin.ps1，跳过"
    }
}

# ---------- 3. 首次配置 ----------
Step "[3/4] 首次配置"
$ConfigScript = Join-Path $Root "首次配置.py"
$ConfigExit = 1
if (Test-Path -LiteralPath $ConfigScript -PathType Leaf) {
    $ConfigArgs = @($ConfigScript)
    if ($SkipDeps) { $ConfigArgs += "--skip-deps" }
    & $VenvPy @ConfigArgs
    $ConfigExit = $LASTEXITCODE
    if ($ConfigExit -ne 0) {
        Warn "首次配置退出码：$ConfigExit。处理上面的报错后可单独重跑："
        Warn ('  & "{0}" "{1}"' -f $VenvPy, $ConfigScript)
    }
} else {
    Warn "找不到 首次配置.py。请核对源码是否解压完整。"
}

# ---------- 4. 桌面快捷方式 ----------
Step "[4/4] 桌面快捷方式"
if (-not $NoShortcut) {
    try {
        $desktop = [Environment]::GetFolderPath("Desktop")
        $lnk = Join-Path $desktop "鱼鱼.lnk"
        $shell = New-Object -ComObject WScript.Shell
        $shortcut = $shell.CreateShortcut($lnk)
        $shortcut.TargetPath = Join-Path $Root "启动鱼鱼.cmd"
        $shortcut.WorkingDirectory = $Root
        $icon = Join-Path $Root "assets\yuyu.ico"
        if (Test-Path $icon) { $shortcut.IconLocation = "$icon,0" }
        $shortcut.Description = "鱼鱼"
        $shortcut.Save()
        Ok "桌面已建「鱼鱼」"
    } catch {
        Warn "快捷方式没建成：$($_.Exception.Message)"
    }
} else {
    Warn "按你的要求没建快捷方式"
}

Say ""
if ($ConfigExit -eq 0) {
    Ok "部署脚本已跑完，请查看首次配置列出的待办。"
} else {
    Warn "部署未完成，请先处理首次配置失败。"
}
Say ""
Say "  下一步："
Say "    1. 双击安装目录里的 启动鱼鱼.cmd 打开面板"
Say "    2. 面板里点「模型」，填你的 API Key 和模型名"
Say "    3. 微信要保持登录、窗口别最小化（第一次会弹一次 UAC 授权，那是搬运工）"
Say ""
Say "  面板打不开时，查看 FeiyuProject\logs\startup-error.log（如有）。"
exit $ConfigExit
