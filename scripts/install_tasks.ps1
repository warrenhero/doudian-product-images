<#
.SYNOPSIS
    注册商品图控制台的两个计划任务：AngeConsole（登录自启）与 AngeWatchdog（每 2 分钟自愈）。

.DESCRIPTION
    注册两个计划任务：
      AngeConsole  —— 登录时启动 scripts\console.py（Web 控制台，固定端口 8765）
      AngeWatchdog —— 每 2 分钟检查一次 8765 是否响应，不响应就重新拉起控制台

    控制台负责按需拉起执行器；默认自动处理关闭，登录启动控制台不代表开始跑图。
    看门狗只保证控制台进程活着，不碰执行器与业务状态。

    旧版 AngePipeline / AngePipelineWatchdog 不会被本脚本自动删除，请在任务计划程序
    中手动确认并删除，避免与统一控制台重复启动。

    默认是 dry run：只打印将要注册的任务定义，不注册、不删除、不启动任何东西。
    真正执行必须显式传入 -Apply。

.PARAMETER Apply
    真正注册计划任务。

.PARAMETER Python
    python 可执行文件的完整路径，默认取 PATH 中的 python。

.PARAMETER Workspace
    工作区目录，默认取 ANGE_WORKSPACE，其次 D:\ange_doubao_workspace 或用户目录。

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install_tasks.ps1
    # dry run：只打印任务定义

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install_tasks.ps1 -Apply
    # 注册“登录时启动控制台”任务
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [switch]$Apply,
    [string]$Python,
    [string]$Workspace
)

$ErrorActionPreference = 'Stop'

$ProjectRoot = Split-Path -Parent $PSScriptRoot          # 程序根目录（本目录）
$ConsoleScript = Join-Path $ProjectRoot 'scripts\console.py'
$WatchdogScript = Join-Path $ProjectRoot 'scripts\watchdog.py'
$TaskName = 'AngeConsole'
$WatchdogTaskName = 'AngeWatchdog'

if (-not $Workspace) {
    if ($env:ANGE_WORKSPACE) { $Workspace = $env:ANGE_WORKSPACE }
    elseif (Test-Path 'D:\') { $Workspace = 'D:\ange_doubao_workspace' }
    else { $Workspace = Join-Path $env:USERPROFILE 'ange_doubao_workspace' }
}
$ConfigPath = Join-Path $Workspace 'config.yaml'

if (-not $Python) {
    # 优先用工作区虚拟环境：依赖都装在那里，系统 Python 可能没有 PyYAML
    $venvPython = Join-Path $Workspace '.venv\Scripts\python.exe'
    if (Test-Path $venvPython) {
        $Python = $venvPython
    } else {
        $cmd = Get-Command python -ErrorAction SilentlyContinue
        if (-not $cmd) { throw '找不到 python，请用 -Python 指定可执行文件的完整路径' }
        $Python = $cmd.Source
    }
}

# 控制台和看门狗都用 pythonw 跑，避免登录时弹黑窗口；找不到就退回 python。
$PythonW = $null
$candidate = Join-Path (Split-Path -Parent $Python) 'pythonw.exe'
if (Test-Path $candidate) { $PythonW = $candidate }
$consoleExe = if ($PythonW) { $PythonW } else { $Python }

$action = New-ScheduledTaskAction -Execute $consoleExe `
    -Argument "`"$ConsoleScript`" --config `"$ConfigPath`"" -WorkingDirectory $ProjectRoot
$trigger = New-ScheduledTaskTrigger -AtLogOn
$settings = New-ScheduledTaskSettingsSet `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$description = '商品图统一控制台：登录时启动 Web 服务（默认不自动处理）'

# 看门狗同样用 pythonw，每 2 分钟检查不会闪黑窗。
$watchExe = $consoleExe
$watchAction = New-ScheduledTaskAction -Execute $watchExe `
    -Argument "`"$WatchdogScript`" --config `"$ConfigPath`"" -WorkingDirectory $ProjectRoot
$watchTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes 2) `
    -RepetitionDuration (New-TimeSpan -Days 3650)
$watchSettings = New-ScheduledTaskSettingsSet `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$watchDescription = '商品图控制台看门狗：每 2 分钟检查 8765，不响应就重新拉起'

if (-not (Test-Path $ConfigPath)) {
    Write-Host "工作区配置不存在：$ConfigPath"
    if ($Apply) { throw '请先运行 python scripts\bootstrap.py 生成工作区，再注册计划任务。' }
}

Write-Host '计划注册的任务：'
Write-Host ("  {0}" -f $TaskName)
Write-Host ("    执行: {0} {1}" -f $action.Execute, $action.Arguments)
Write-Host ("    工作目录: {0}" -f $action.WorkingDirectory)
Write-Host ("    说明: {0}" -f $description)
Write-Host ("  {0}" -f $WatchdogTaskName)
Write-Host ("    执行: {0} {1}" -f $watchAction.Execute, $watchAction.Arguments)
Write-Host ("    频率: 每 2 分钟")
Write-Host ("    说明: {0}" -f $watchDescription)

foreach ($legacy in @('AngePipeline', 'AngePipelineWatchdog')) {
    if (Get-ScheduledTask -TaskName $legacy -ErrorAction SilentlyContinue) {
        Write-Host ("  注意: 发现旧任务 {0}，请手动删除，避免与统一控制台重复启动。" -f $legacy)
    }
}

$RunKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$RunKeyPath = 'HKCU\Software\Microsoft\Windows\CurrentVersion\Run'

function Add-RunEntry([string]$Name, [string]$Command) {
    try {
        # 注意：对已存在的注册表键用 New-Item -Force 会清空该键下所有值，
        # 连续写两条自启项时会把前一条抹掉，所以只在键不存在时才创建。
        if (-not (Test-Path $RunKey)) { New-Item -Path $RunKey -Force | Out-Null }
        Set-ItemProperty -Path $RunKey -Name $Name -Value $Command
        $saved = (Get-ItemProperty -Path $RunKey -ErrorAction SilentlyContinue).$Name
        if ($saved -ne $Command) {
            # 极少数机器上 Set-ItemProperty 会静默丢失，用 reg.exe 再写一次
            & reg.exe add $RunKeyPath /v $Name /t REG_SZ /d $Command /f | Out-Null
            $saved = (Get-ItemProperty -Path $RunKey -ErrorAction SilentlyContinue).$Name
        }
        if ($saved -ne $Command) { throw '写入后回读不一致' }
        Write-Host "已写入当前用户开机自启：$Name"
        return $true
    } catch {
        Write-Host ("[!] 写入开机自启失败：{0}（{1}）" -f $Name, $_.Exception.Message)
        return $false
    }
}

function Remove-RunEntry([string]$Name) {
    Remove-ItemProperty -Path $RunKey -Name $Name -ErrorAction SilentlyContinue
}

function Register-AngeTask {
    param(
        [string]$Name,
        [string]$Exe,
        [string]$Arguments,
        [string]$Description,
        [switch]$Repeating
    )

    try {
        $taskAction = New-ScheduledTaskAction -Execute $Exe -Argument $Arguments -WorkingDirectory $ProjectRoot
        if ($Repeating) {
            Register-ScheduledTask -TaskName $Name -Action $taskAction -Trigger $watchTrigger `
                -Settings $watchSettings -Description $Description -Force | Out-Null
        } else {
            Register-ScheduledTask -TaskName $Name -Action $taskAction -Trigger $trigger `
                -Settings $settings -Description $Description -Force | Out-Null
        }
        Remove-RunEntry $Name
        Write-Host "已注册 $Name"
        return $true
    } catch {
        Write-Host ("[i] {0} 计划任务注册失败：{1}" -f $Name, $_.Exception.Message)
    }

    # schtasks 自己解析 /TR，路径里的空格和引号要按它的规则写：\"exe\" \"args\"
    $trValue = '\"{0}\" {1}' -f $Exe, ($Arguments -replace '"', '\"')
    $schArgs = @('/Create', '/F', '/TN', $Name, '/TR', $trValue)
    if ($Repeating) { $schArgs += @('/SC', 'MINUTE', '/MO', '2') } else { $schArgs += @('/SC', 'ONLOGON') }
    try {
        $out = & schtasks.exe @schArgs 2>&1
        if ($LASTEXITCODE -eq 0) {
            Remove-RunEntry $Name
            Write-Host "已注册 $Name（schtasks）"
            return $true
        }
        Write-Host ("[i] {0} 备用注册方式也失败：{1}" -f $Name, ($out -join ' '))
    } catch {
        Write-Host ("[i] {0} 备用注册方式调用失败：{1}" -f $Name, $_.Exception.Message)
    }
    return $false
}

if (-not $Apply) {
    Write-Host '[dry run] 未传 -Apply，未注册任何任务。'
    return
}

if ($PSCmdlet.ShouldProcess($TaskName, 'Register-ScheduledTask')) {
    $consoleOk = Register-AngeTask -Name $TaskName -Exe $Python `
        -Arguments "`"$ConsoleScript`" --config `"$ConfigPath`"" -Description $description
    $watchOk = Register-AngeTask -Name $WatchdogTaskName -Exe $watchExe `
        -Arguments "`"$WatchdogScript`" --config `"$ConfigPath`"" `
        -Description $watchDescription -Repeating

    if (-not $consoleOk -or -not $watchOk) {
        Write-Host '[i] 计划任务需要管理员权限；改用当前用户开机自启，效果相同。'
        $runOk = $true
        if (-not $consoleOk) {
            $runOk = (Add-RunEntry $TaskName ("`"{0}`" `"{1}`" --config `"{2}`"" -f $consoleExe, $ConsoleScript, $ConfigPath)) -and $runOk
        }
        if (-not $watchOk) {
            $runOk = (Add-RunEntry $WatchdogTaskName ("`"{0}`" `"{1}`" --config `"{2}`" --loop 120" -f $watchExe, $WatchdogScript, $ConfigPath)) -and $runOk
        }
        if ($runOk) {
            Write-Host '已启用当前用户开机自启：登录后自动启动控制台，看门狗常驻每 2 分钟自检。'
        } else {
            Write-Host '[!] 开机自启也写入失败，只能手动双击「启动控制台.bat」。'
        }
    }
}
