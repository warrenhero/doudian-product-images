<#
.SYNOPSIS
    注册商品图控制台的登录自启计划任务：ProductImageConsole。

.DESCRIPTION
    只注册一个计划任务：
      ProductImageConsole  —— 登录时用 pythonw 启动 scripts\supervisor.py
                              （supervisor 托管控制台 + 执行器 + 独立托盘 + 临时隧道）

    控制台由 supervisor 拉起，默认自动处理关闭，登录启动控制台不代表开始跑图。
    任务本身带失败自动重启设置，不再额外注册外部看门狗。

    旧版 AngePipeline / AngePipelineWatchdog / AngeWatchdog 不会被本脚本自动删除，
    请在任务计划程序中手动确认并删除，避免与统一控制台重复启动；
    旧版同功能任务 AngeConsole 及其开机自启项会在注册成功后自动清理。

    默认是 dry run：只打印将要注册的任务定义，不注册、不删除、不启动任何东西。
    真正执行必须显式传入 -Apply。

.PARAMETER Apply
    真正注册计划任务。

.PARAMETER Python
    python 可执行文件的完整路径，默认取 PATH 中的 python。

.PARAMETER Workspace
    工作区目录，默认取 PRODUCT_IMAGE_WORKSPACE，其次 D:\ange_doubao_workspace 或用户目录。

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
$SupervisorScript = Join-Path $ProjectRoot 'scripts\supervisor.py'
$TaskName = 'ProductImageConsole'

if (-not $Workspace) {
    if ($env:PRODUCT_IMAGE_WORKSPACE) { $Workspace = $env:PRODUCT_IMAGE_WORKSPACE }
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

# supervisor 用 pythonw 跑，避免登录时弹黑窗口；找不到就退回 python。
$PythonW = $null
$candidate = Join-Path (Split-Path -Parent $Python) 'pythonw.exe'
if (Test-Path $candidate) { $PythonW = $candidate }
$consoleExe = if ($PythonW) { $PythonW } else { $Python }

$trigger = New-ScheduledTaskTrigger -AtLogOn
$settings = New-ScheduledTaskSettingsSet `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$description = '商品图统一控制台：登录时启动 supervisor（控制台 + 托盘 + 隧道；默认不自动处理）'

if (-not (Test-Path $ConfigPath)) {
    Write-Host "工作区配置不存在：$ConfigPath"
    if ($Apply) { throw '请先运行 python scripts\bootstrap.py 生成工作区，再注册计划任务。' }
}

$action = New-ScheduledTaskAction -Execute $consoleExe `
    -Argument "`"$SupervisorScript`" --config `"$ConfigPath`"" -WorkingDirectory $ProjectRoot
Write-Host '计划注册的任务：'
Write-Host ("  {0}" -f $TaskName)
Write-Host ("    执行: {0} {1}" -f $action.Execute, $action.Arguments)
Write-Host ("    工作目录: {0}" -f $action.WorkingDirectory)
Write-Host ("    说明: {0}" -f $description)

foreach ($legacy in @('AngePipeline', 'AngePipelineWatchdog', 'AngeWatchdog')) {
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

function Remove-LegacyTask {
    $legacy = 'AngeConsole'
    try {
        $task = Get-ScheduledTask -TaskName $legacy -ErrorAction SilentlyContinue
        if ($task) {
            Unregister-ScheduledTask -TaskName $legacy -Confirm:$false -ErrorAction Stop
            Write-Host "已移除旧计划任务：$legacy"
        }
    } catch {
        Write-Host ("[i] 旧计划任务 {0} 移除失败：{1}（可在任务计划程序中手动删除）" -f $legacy, $_.Exception.Message)
    }
    try {
        $runValue = (Get-ItemProperty -Path $RunKey -Name $legacy -ErrorAction SilentlyContinue).$legacy
        if ($null -ne $runValue) {
            Remove-RunEntry $legacy
            Write-Host "已移除旧开机自启项：$legacy"
        }
    } catch {
        Write-Host ("[i] 旧开机自启项 {0} 移除失败：{1}" -f $legacy, $_.Exception.Message)
    }
}

function Register-ConsoleTask {
    param(
        [string]$Name,
        [string]$Exe,
        [string]$Arguments,
        [string]$Description
    )

    try {
        $taskAction = New-ScheduledTaskAction -Execute $Exe -Argument $Arguments -WorkingDirectory $ProjectRoot
        Register-ScheduledTask -TaskName $Name -Action $taskAction -Trigger $trigger `
            -Settings $settings -Description $Description -Force | Out-Null
        Remove-RunEntry $Name
        Write-Host "已注册 $Name"
        return $true
    } catch {
        Write-Host ("[i] {0} 计划任务注册失败：{1}" -f $Name, $_.Exception.Message)
    }

    # schtasks 自己解析 /TR，路径里的空格和引号要按它的规则写：\"exe\" \"args\"
    $trValue = '\"{0}\" {1}' -f $Exe, ($Arguments -replace '"', '\"')
    $schArgs = @('/Create', '/F', '/TN', $Name, '/TR', $trValue, '/SC', 'ONLOGON')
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
    $consoleOk = Register-ConsoleTask -Name $TaskName -Exe $consoleExe `
        -Arguments "`"$SupervisorScript`" --config `"$ConfigPath`"" -Description $description
    $registered = [bool]$consoleOk

    if (-not $consoleOk) {
        Write-Host '[i] 计划任务需要管理员权限；改用当前用户开机自启，效果相同。'
        $runOk = Add-RunEntry $TaskName ("`"{0}`" `"{1}`" --config `"{2}`"" -f $consoleExe, $SupervisorScript, $ConfigPath)
        if ($runOk) {
            $registered = $true
            Write-Host '已启用当前用户开机自启：登录后自动启动控制台。'
        } else {
            Write-Host '[!] 开机自启也写入失败，只能手动双击「启动控制台.bat」。'
        }
    }
    if ($registered) { Remove-LegacyTask }
}
