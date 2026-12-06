# 点一下就能登录抖音：开一个最大化 Edge -> 主人扫码 -> 自动抓 cookie -> 自动重启采集服务
# 用法：双击「抖音-登录.cmd」，或面板上的「抖音登录」按钮
#
# 为什么这么啰嗦：浏览器可能已经开在后台（上次没关），也可能是上次退得不干净，
# 只剩一堆进程还占着 profile —— 这两种情况直接再开一次都会「没反应」。
# 所以先查调试端口，端口不通就把我们自己的那些 Edge 进程收掉再来。

param([switch]$Silent)

$ErrorActionPreference = 'Continue'
# 脚本里会调 python / node，它们输出的中文是 UTF-8；不设这个的话
# PowerShell 按 GBK 去解，日志里就成了一串乱码（「鎵惧埌绐楀彛」）。
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }
$env:PYTHONIOENCODING = 'utf-8'
# 2026-12-06 开源：路径改由 FEIYU_HOME/FEIYU_PROJECT 推导
if (-not $env:FEIYU_HOME) {
    $env:FEIYU_HOME = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
}
if (-not $env:FEIYU_PROJECT) {
    $env:FEIYU_PROJECT = Join-Path $env:FEIYU_HOME 'FeiyuProject'
}
$HomeRoot = $env:FEIYU_HOME
$ProjectRoot = $env:FEIYU_PROJECT
$LogFile = Join-Path $ProjectRoot 'logs\douyin-login.log'
$Profile = Join-Path $ProjectRoot 'data\browser\douyin-edge'
$Grab = Join-Path $ProjectRoot 'scripts\grab_cookies.mjs'
$Focus = Join-Path $ProjectRoot 'scripts\focus_douyin.mjs'
$WaitSeconds = 420
$CDP = 'http://127.0.0.1:9222'
$Service = 'http://127.0.0.1:18080'

function Log([string]$text) {
    try { Add-Content -LiteralPath $LogFile -Value ("[{0}] {1}" -f (Get-Date).ToString('HH:mm:ss'), $text) -Encoding UTF8 } catch { }
}

function Show([string]$text, [string]$title = '抖音') {
    if ($Silent) { Write-Host $text; return }
    try {
        Add-Type -AssemblyName System.Windows.Forms
        [System.Windows.Forms.MessageBox]::Show($text, $title) | Out-Null
    } catch {
        Write-Host $text
    }
}

function Test-Port([string]$HostName, [int]$Port, [int]$Milliseconds = 400) {
    # 用 TCP 连一下就知道服务在不在，比 Invoke-WebRequest 快两个数量级。
    # 服务没起时 HTTP 那条要等满 TimeoutSec（甚至更久，PowerShell 还会去试探代理），
    # 面板上点一下就像卡住了——「点登录没反应」多半就是这么来的。
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $task = $client.ConnectAsync($HostName, $Port)
        if (-not $task.Wait($Milliseconds)) { return $false }
        return $client.Connected
    } catch {
        return $false
    } finally {
        try { $client.Dispose() } catch { }
    }
}

function Test-AlreadyLoggedIn {
    # 直接问采集服务：现在是不是登录着的。已经登录还开浏览器让人再扫一次，
    # 就是让他白等七分钟——这一步就是为省掉那个。
    if (-not (Test-Port '127.0.0.1' 18080)) { return '' }
    try {
        $r = Invoke-WebRequest -Uri "$Service/api/v1/login/status" -UseBasicParsing -TimeoutSec 4
        $j = $r.Content | ConvertFrom-Json
        $data = $j.data
        if ($data.logged_in -and $data.uid -and [string]$data.uid -ne '0') {
            return [string]$data.uid
        }
    } catch { }
    return ''
}

$Edge = @(
    'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
    'C:\Program Files\Microsoft\Edge\Application\msedge.exe'
) | Where-Object { Test-Path $_ } | Select-Object -First 1
$Node = @(
    # 2026-12-06 开源：路径改由 FEIYU_HOME/FEIYU_PROJECT 推导
    (Join-Path $HomeRoot 'DSH_HOME\dsh-runtimes\dsh-next-primary-runtime\dependencies\node\bin\node.exe')
) | Where-Object { Test-Path $_ } | Select-Object -First 1
$Python = @(
    # 2026-12-06 开源：路径改由 FEIYU_HOME/FEIYU_PROJECT 推导
    (Join-Path $HomeRoot 'WeChatBridge\.venv\Scripts\python.exe'),
    (Join-Path $HomeRoot 'Python312\python.exe')
) | Where-Object { Test-Path $_ } | Select-Object -First 1
$Raise = Join-Path $ProjectRoot 'scripts\focus_edge.py'
$Pin = Join-Path $ProjectRoot 'scripts\douyin_pin.py'

function Invoke-Pin([string]$action) {
    if (-not $Python -or -not (Test-Path $Pin)) { return $false }
    try {
        $out = & $Python $Pin $action 2>&1 | Out-String
        $line = $out.Trim() -replace "`r?`n", ' '
        Log "微信置顶 $action：$line"
        return ($LASTEXITCODE -eq 0)
    } catch {
        Log "微信置顶 $action 失败：$($_.Exception.Message)"
        return $false
    }
}

trap {
    try { Stop-LoginEdge } catch { }
    Invoke-Pin 'resume'
    throw
}

function Raise-LoginEdge {
    # CDP 的 bringToFront 只管标签页，管不到 Windows 的窗口层级：
    # 浏览器窗口照样可能被微信/DSH 盖着，主人看到的就是「网页打不开」。
    # 这一步是把窗口真的拎到最前面（SetForegroundWindow + 保持置顶）。
    if (-not $Python -or -not (Test-Path $Raise)) { return }
    for ($try = 1; $try -le 3; $try++) {
        $out = & $Python $Raise 2>&1 | Out-String
        $line = ($out.Trim() -replace "`r?`n", ' ')
        Log "抬窗口（第 $try 次）：$line"
        if ($LASTEXITCODE -eq 0) { return }
        Start-Sleep -Milliseconds 600
    }
    Log '窗口没抬上来，但它已经开着了——主人自己点一下任务栏也能看见'
}

Log '点了登录'
if (-not $Edge) { Show '没找到 Edge，先装一下浏览器。'; exit 1 }
if (-not $Node) { Show "没找到 Node：$Node"; exit 1 }

# 单实例：面板连点两下、或者双击完又点一下，第二下不该把第一下的浏览器收掉。
# 锁的句柄活到这个进程退出为止，后面哪个实例再进来就直接走「只提窗口」那条。
$LockFile = Join-Path $ProjectRoot 'logs\douyin-login.lock'
try {
    $lock = [System.IO.File]::Open($LockFile, 'OpenOrCreate', 'ReadWrite', 'None')
} catch {
    Log '已经有一个登录流程在跑：这次只把窗口提到前面'
    & $Node $Focus 2>&1 | Out-Null
    exit 0
}

# 已经登录就别再开浏览器了：开了他只会在那儿等一张根本不用扫的码。
$LoggedUid = Test-AlreadyLoggedIn
if ($LoggedUid) {
    Log "已经是登录状态（uid=$LoggedUid），不折腾浏览器"
    Show "已经登录着了（账号 $LoggedUid），不用再扫码。`n要用的时候直接翻就行。"
    exit 0
}

# Edge 必须真正显示在微信上方，先让提权搬运工临时取消微信置顶。
if (-not (Invoke-Pin 'pause')) {
    Log '无法暂停微信置顶，拒绝打开登录窗口'
    Show '微信置顶暂时无法暂停，登录窗口不会打开。请先确认搬运工正在运行。'
    exit 4
}

function Get-CdpState {
    try {
        $list = Invoke-WebRequest -Uri "$CDP/json/list" -UseBasicParsing -TimeoutSec 3
        return $list.Content
    } catch {
        return $null
    }
}

function Stop-LoginEdge {
    # 只收我们自己这个 profile 的 Edge，主人平时用的浏览器一个字都不碰。
    # 收完必须等到真的没了再往下——不然新浏览器会撞上还没退干净的旧进程，
    # Edge 一看 profile 被占，自己就退了，主人看到的就是「点了没反应」。
    for ($round = 0; $round -lt 8; $round++) {
        $pids = Get-CimInstance Win32_Process -Filter "Name='msedge.exe'" |
            Where-Object { $_.CommandLine -and $_.CommandLine -match 'douyin-edge' } |
            Select-Object -ExpandProperty ProcessId
        if (-not $pids) { return }
        if ($round -eq 0) { Log "收掉残留的登录浏览器进程：$($pids -join ',')" }
        Stop-Process -Id $pids -Force -ErrorAction SilentlyContinue
        Start-Sleep -Milliseconds 400
    }
}

function Test-LoginEdgeAlive {
    $n = Get-CimInstance Win32_Process -Filter "Name='msedge.exe'" |
        Where-Object { $_.CommandLine -and $_.CommandLine -match 'douyin-edge' } |
        Measure-Object
    return ($n.Count -gt 0)
}

function Start-LoginEdge {
    # 上次要是被强杀的，Edge 会以为「上次崩了」，下次启动去恢复上次的标签页：
    # 一是慢，二是可能多开一个窗口。把恢复记录清掉，每次都是干净的一张页面。
    $stale = @(
        (Join-Path $Profile 'Default\Sessions'),
        (Join-Path $Profile 'Default\Last Session'),
        (Join-Path $Profile 'Default\Last Tabs')
    )
    foreach ($p in $stale) {
        if (Test-Path $p) { Remove-Item $p -Recurse -Force -ErrorAction SilentlyContinue }
    }

    Start-Process -FilePath $Edge -ArgumentList @(
        '--remote-debugging-port=9222',
        "--user-data-dir=$Profile",
        '--new-window',
        '--start-maximized',
        # 当前机器上这个专用 Edge 配置不加该参数时渲染进程会立即退出，
        # 页面只剩空白窗口。它只用于本地抖音登录配置，不影响日常 Edge。
        '--no-sandbox',
        '--disable-infobars',
        '--no-first-run',
        '--no-default-browser-check',
        # 窗口被别的程序盖住时，Chromium 会认定「没人看得见」就不画了，
        # 主人看到的就是一片空白。这几个开关让它照画不误。
        '--disable-features=CalculateNativeWinOcclusion',
        '--disable-backgrounding-occluded-windows',
        '--disable-renderer-backgrounding',
        'https://www.douyin.com'
    ) | Out-Null
    # 等调试端口真的通了再往下走：端口没通就说明窗口根本没起，早点报错比干等强。
    # 300 毫秒一问：一秒一问的话，明明两秒就绪也要多等半秒到一秒。
    for ($i = 0; $i -lt 60; $i++) {
        Start-Sleep -Milliseconds 300
        if (Get-CdpState) { Log "调试端口通了（等了 $([int]($i * 0.3)) 秒）"; return $true }
    }
    return $false
}

# 一律重开一个干净的浏览器，没有「已经开着就只提到前面」这条捷径了。
# 那条捷径正是「Edge 打不开」的元凶：上一轮留下的窗口端口还通、整个窗口其实
# 看不见（或者缩在屏幕外），脚本以为它好好的，只发了句「拉到前面」就完事，
# 主人这边什么都没出现。重开多花两秒，但每次都真的有一个窗口。
Stop-LoginEdge
if (-not (Start-LoginEdge)) {
    Log '浏览器没起来'
    Invoke-Pin 'resume'
    Show '浏览器没能起来（Edge 启动失败）。`n日志：logs\douyin-login.log'
    exit 1
}

& $Node $Focus 2>&1 | ForEach-Object { if ($_) { Log "focus: $_" } }
Start-Sleep -Milliseconds 300
Raise-LoginEdge
Start-Sleep -Milliseconds 300

Log '等主人扫码'
$deadline = (Get-Date).AddSeconds($WaitSeconds)
$ok = $false
$miss = 0
$tries = 0
$restarted = $false
while ((Get-Date) -lt $deadline) {
    if (-not (Get-CdpState) -and -not (Test-LoginEdgeAlive)) {
        $miss++
        Log "调试端口没了、进程也没了（第 $miss 次）"
        # 窗口没了就别自作主张再开一个。以前这里会自动重开，结果主人一烦
        # 把窗口叉掉，它立刻又弹出来，越叉越多——像被人按着头看广告。
        # 关掉就是不想登录了，到此为止，等主人下次自己点。
        if ($miss -ge 2) {
            Log '窗口被关了，这次就到这儿'
            Invoke-Pin 'resume'
            Show '浏览器关掉了，那就先不登。想登再点一次就行。'
            exit 3
        }
        Start-Sleep -Milliseconds 800
        continue
    }
    $miss = 0
    $tries++
    $out = & $Node $Grab 2>&1 | Out-String
    $nodeExit = $LASTEXITCODE
    if ($out -match 'OK count=') { $ok = $true; break }
    if ($tries % 10 -eq 1) {
        Log ("还没好：{0}（node 退出码 {1}）" -f ($out.Trim() -replace "`r?`n", ' '), $nodeExit)
    }
    # 2 秒一问：主人在页面上点完登录，最多两秒就该被抓到，
    # 5 秒一问的话他会在「等主人扫码」上白坐好几秒。
    Start-Sleep -Seconds 2
}

if (-not $ok) {
    Log '等到超时也没抓到 cookie'
    Stop-LoginEdge
    Invoke-Pin 'resume'
    Show "等了 $([int]($WaitSeconds/60)) 分钟也没等到登录。`n再点一次就行，二维码过期是正常的。"
    exit 2
}

Log '抓到 cookie，先把浏览器关掉'
# 一抓到 cookie 就关窗口，不等服务起来：主人在旁边看着，扫完还得盯着一个
# 没用的浏览器窗口等它自己消失，像卡住了。先关掉，剩下的在后头慢慢做。
Stop-LoginEdge
Log '登录用的浏览器已关掉'

Log '重启采集服务'
& (Join-Path $ProjectRoot 'scripts\douyin_service.ps1') -Restart | Out-Null
Start-Sleep -Seconds 2

$health = 'unknown'
try { $health = (Invoke-WebRequest -Uri 'http://127.0.0.1:18080/health' -UseBasicParsing -TimeoutSec 6).Content } catch { }
Log "health=$health"
Log '抖音登录好了'
Invoke-Pin 'resume'

Show "抖音登录好了。`n采集服务：$health"
