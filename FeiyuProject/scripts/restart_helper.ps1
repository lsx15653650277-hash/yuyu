# 重启微信搬运工（需要管理员）
#
# 为什么需要这个脚本：搬运工是提权进程，鱼本体（普通权限）既杀不掉它、也改不了它。
# 它启动时 import 的 wechat_io 会一直用到进程结束——改了解析代码后不重启它，
# 就是「改了等于没改」（2026-11-19 引用消息收不到就是这么来的）。
#
# 用法：右键「以管理员身份运行」，或者由鱼本体用 UAC 拉起：
#   Start-Process powershell -Verb RunAs -ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File','<本文件>'

$ErrorActionPreference = 'SilentlyContinue'

# 2026-12-06 开源：路径改由 FEIYU_HOME/FEIYU_PROJECT 推导
if (-not $env:FEIYU_HOME) {
    $env:FEIYU_HOME = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
}
if (-not $env:FEIYU_PROJECT) {
    $env:FEIYU_PROJECT = Join-Path $env:FEIYU_HOME 'FeiyuProject'
}
$HomeRoot = $env:FEIYU_HOME
$ProjectRoot = $env:FEIYU_PROJECT

$port = 51999
$python = Join-Path $HomeRoot 'WeChatBridge\.venv\Scripts\python.exe'
$helper = Join-Path $ProjectRoot 'feiyu\wechat_helper_server.py'
$log = Join-Path $ProjectRoot 'logs\restart-helper.log'

function Say($message) {
    $line = "{0:yyyy-MM-dd HH:mm:ss} {1}" -f (Get-Date), $message
    Write-Host $line
    Add-Content -Path $log -Value $line -Encoding UTF8
}

if (-not (Test-Path $python)) { Say "找不到 venv python：$python"; exit 1 }
if (-not (Test-Path $helper)) { Say "找不到搬运工脚本：$helper"; exit 1 }

# 1. 找出现在占着端口的进程（连同它的 venv 壳父进程）
$owner = (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue |
    Select-Object -First 1).OwningProcess
if ($owner) {
    $parent = (Get-CimInstance Win32_Process -Filter "ProcessId=$owner").ParentProcessId
    Say "旧搬运工在跑：pid=$owner（父 $parent），先停掉"
    foreach ($pid2 in @($owner, $parent)) {
        if ($pid2) { Stop-Process -Id $pid2 -Force -ErrorAction SilentlyContinue }
    }
    for ($i = 0; $i -lt 20; $i++) {
        if (-not (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)) { break }
        Start-Sleep -Milliseconds 250
    }
    if (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) {
        Say "端口 $port 还被占着，启动新的会失败"
    }
} else {
    Say "端口 $port 上没有旧搬运工"
}

# 2. 起一个新的（它自己检测 wechat_io 改动并自动重载）
Start-Process -FilePath $python -ArgumentList ('"{0}"' -f $helper) -WindowStyle Hidden
Start-Sleep -Seconds 2

$new = (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue |
    Select-Object -First 1).OwningProcess
if ($new) {
    Say "新搬运工已在监听：pid=$new"
} else {
    Say "新搬运工没能起来，看 logs\wechat-helper.log"
    exit 1
}