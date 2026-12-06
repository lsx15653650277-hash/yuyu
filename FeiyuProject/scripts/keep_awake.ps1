# 让鱼在合上盖子之后继续活着（需要管理员）
#
# 为什么需要这一步：这台机器只有「现代待机（S0 连接待机）」，没有 S3、没有休眠。
# 待机时桌面进程会被冻住——鱼不崩，只是被按了暂停：不回话、定时器不走、
# 搬运工的 socket 超时。默认的「合盖 = 睡眠」正好触发它。
#
# 这个脚本做三件事：
#   1. 合上盖子 = 不采取任何操作（屏幕灭，系统继续跑）；
#   2. 待机/休眠超时 = 从不（插电和电池都一样）；
#   3. 把上面两项读回来核对，别只做了不说。
#
# 用法：右键「以管理员身份运行」，或者在 PowerShell 里：
#   Start-Process powershell -Verb RunAs -ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File','<安装目录>\FeiyuProject\scripts\keep_awake.ps1'

$ErrorActionPreference = 'SilentlyContinue'

# Windows 里这些设置的"隐藏"属性要先去，否则 /setacvalueindex 会报找不到
$SUB_BUTTONS = '4f971e89-eebd-4455-a8de-9e59040e7347'
$LID_ACTION = '5ca83367-6e45-459f-a27b-476b1d01c936'
$SUB_SLEEP = '238c9fa8-0aad-41ed-83f4-97be242c8f20'
$STANDBY = '29f6c1db-86da-48c5-9fdb-f2b67b1f44da'
$HIBERNATE = '9d7815a6-7ee4-497e-8888-515a05f02364'

function Say($message) {
    Write-Host $message
}

Say "=== 1. 露出「关闭盖子」这项设置 ==="
powercfg /attributes $SUB_BUTTONS $LID_ACTION -ATTRIB_HIDE | Out-Null

Say "=== 2. 合盖 = 不采取任何操作（0） ==="
powercfg /setacvalueindex SCHEME_CURRENT $SUB_BUTTONS $LID_ACTION 0
powercfg /setdcvalueindex SCHEME_CURRENT $SUB_BUTTONS $LID_ACTION 0

Say "=== 3. 待机 / 休眠超时 = 从不（0 / 0xFFFFFFFF） ==="
powercfg /setacvalueindex SCHEME_CURRENT $SUB_SLEEP $STANDBY 0
powercfg /setdcvalueindex SCHEME_CURRENT $SUB_SLEEP $STANDBY 0
powercfg /setacvalueindex SCHEME_CURRENT $SUB_SLEEP $HIBERNATE 0
powercfg /setdcvalueindex SCHEME_CURRENT $SUB_SLEEP $HIBERNATE 0

powercfg /setactive SCHEME_CURRENT

Say ""
Say "=== 4. 读回来核对 ==="
$lid = powercfg /query SCHEME_CURRENT $SUB_BUTTONS $LID_ACTION
$sleep = powercfg /query SCHEME_CURRENT $SUB_SLEEP $STANDBY
$acLid = ($lid | Select-String '当前交流电源设置索引').Line
$dcLid = ($lid | Select-String '当前直流电源设置索引').Line
$acSleep = ($sleep | Select-String '当前交流电源设置索引').Line
$dcSleep = ($sleep | Select-String '当前直流电源设置索引').Line

Say ("合盖（插电）： " + $acLid)
Say ("合盖（电池）： " + $dcLid)
Say ("待机（插电）： " + $acSleep)
Say ("待机（电池）： " + $dcSleep)

Say ""
Say "预期的样子：合盖那两行都是 0x00000000（不采取任何操作），待机那两行也是 0x00000000（从不）。"
Say "如果合盖那两行还是别的值，说明这台机器的固件不允许改，只能插电 + 不盖盖子。"
Say ""
Say "另外：屏幕还是会灭（这是好事）。要让屏幕亮着，把「关闭显示器」的超时调长，不是这个脚本的事。"