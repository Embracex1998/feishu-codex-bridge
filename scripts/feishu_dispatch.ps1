#requires -Version 5.1
# SPDX-License-Identifier: AGPL-3.0-only
<#
.SYNOPSIS
    管理当前用户的飞书派单扫描器。默认只查询，Install 和 Uninstall 仅管理登录启动。
.EXAMPLE
    .\scripts\feishu_dispatch.ps1 Install
    .\scripts\feishu_dispatch.ps1 Start
    .\scripts\feishu_dispatch.ps1 Status
.EXAMPLE
    .\scripts\feishu_dispatch.ps1 Stop
    .\scripts\feishu_dispatch.ps1 Uninstall
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet('Install', 'Start', 'Status', 'Stop', 'Uninstall')]
    [string] $Action = 'Status'
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($identity)
if ($identity.IsSystem -or $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw '请在登录飞书和 Codex 的普通用户会话中运行，禁止以管理员身份运行。'
}

$project = Split-Path -Path $PSScriptRoot -Parent
$runner = Join-Path $PSScriptRoot 'feishu_dispatch.py'
$profilePath = Join-Path $project 'bridge.local.json'
$stateFolder = 'FeishuCodexBridge'
if (Test-Path -LiteralPath $profilePath -PathType Leaf) {
    $settings = Get-Content -LiteralPath $profilePath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($settings.PSObject.Properties['stateFolder']) { $stateFolder = $settings.stateFolder }
} elseif ($Action -notin @('Status','Stop','Uninstall')) {
    throw '请先填写 bridge.local.json。'
}
if ($stateFolder -isnot [string] -or $stateFolder -cnotmatch '^[A-Za-z][A-Za-z0-9_-]{0,47}$') {
    throw 'stateFolder 需要有效的本地目录名。'
}
$configPath = Join-Path $env:LOCALAPPDATA "$stateFolder\config.json"
$startup = [Environment]::GetFolderPath([Environment+SpecialFolder]::Startup)
if (-not $startup) { throw '无法定位当前用户的登录启动目录。' }
$linkPath = Join-Path $startup "$stateFolder.lnk"
$hostPath = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$linkArgs = '-NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -File "{0}" Start' -f $PSCommandPath
$signature = "$stateFolder / Feishu / v1"

function Get-FeishuBridgeLinkState {
    if (-not (Test-Path -LiteralPath $linkPath)) { return '未安装' }
    $item = Get-Item -LiteralPath $linkPath -Force
    if ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        return '同名文件占用'
    }
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($linkPath)
    if ($shortcut.Description -eq $signature -and $shortcut.TargetPath -eq $hostPath -and
        $shortcut.Arguments -eq $linkArgs -and $shortcut.WorkingDirectory -eq $project) {
        return '已安装'
    }
    return '同名文件占用'
}

function Get-FeishuBridgeExecutable([string] $Name) {
    $exe = Get-Command -Name $Name -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($exe) { return $exe.Source }
}

function Get-FeishuBridgeCodex {
    # Windows 应用包升级后版本目录会变化，不能固定上次安装的绝对路径。
    try {
        $package = Get-AppxPackage -Name 'OpenAI.Codex' -ErrorAction Stop |
            Sort-Object -Property Version -Descending | Select-Object -First 1
        if ($package) {
            $candidate = Join-Path $package.InstallLocation 'app\resources\codex.exe'
            if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
        }
    } catch {
        Write-Verbose '应用包查询不可用，继续检查命令行安装。'
    }
    return Get-FeishuBridgeExecutable 'codex.exe'
}

if ($Action -eq 'Uninstall') {
    $state = Get-FeishuBridgeLinkState
    if ($state -eq '同名文件占用') { throw "保留其他快捷方式 $linkPath" }
    if ($state -eq '已安装') { Remove-Item -LiteralPath $linkPath }
    Write-Output '登录启动已关闭。当前扫描器如需停止，请另用 Stop。'
    return
}

if ($Action -eq 'Status') {
    Write-Output "登录启动 $(Get-FeishuBridgeLinkState)"
    if (-not (Test-Path -LiteralPath $configPath -PathType Leaf)) { Write-Output '尚未配置派单。' }
}
if (-not (Test-Path -LiteralPath $runner -PathType Leaf)) { throw "找不到扫描程序 $runner" }
$python = Get-FeishuBridgeExecutable 'python.exe'
if (-not $python) { throw '找不到当前用户的 Python。' }
if ($Action -in @('Status', 'Stop')) {
    & $python -B -X utf8 $runner $Action.ToLowerInvariant()
    exit $LASTEXITCODE
}

if (-not (Test-Path -LiteralPath $configPath -PathType Leaf)) { throw "请先配置 $configPath" }
$pythonw = Join-Path (Split-Path -Path $python -Parent) 'pythonw.exe'
$needsCodex = -not $settings.PSObject.Properties['coordinator'] -or
              $settings.PSObject.Properties['autoFill'] -or $settings.PSObject.Properties['taskPolicy']
$codex = if ($needsCodex) { Get-FeishuBridgeCodex }
$git = Get-FeishuBridgeExecutable 'git.exe'
$lark = Get-FeishuBridgeExecutable 'lark-cli.exe'
if (-not $lark) {
    $lark = Get-FeishuBridgeExecutable 'lark-cli.cmd'
    if ($lark) {
        $native = Join-Path (Split-Path -Path $lark -Parent) 'node_modules\@larksuite\cli\bin\lark-cli.exe'
        $lark = if (Test-Path -LiteralPath $native -PathType Leaf) { $native }
    }
}
if (($needsCodex -and -not $codex) -or -not $git -or -not $lark -or -not (Test-Path -LiteralPath $pythonw -PathType Leaf)) {
    throw '当前用户的 Codex、Git、飞书 CLI 或 pythonw.exe 不可用。'
}

if ($Action -eq 'Install') {
    $state = Get-FeishuBridgeLinkState
    if ($state -eq '同名文件占用') { throw "保留其他快捷方式 $linkPath" }
    if ($state -eq '未安装') {
        $shell = New-Object -ComObject WScript.Shell
        $temp = Join-Path $startup ("$stateFolder-" + [guid]::NewGuid().ToString('N') + '.lnk')
        try {
            $shortcut = $shell.CreateShortcut($temp)
            $shortcut.TargetPath = $hostPath
            $shortcut.WorkingDirectory = $project
            $shortcut.Arguments = $linkArgs
            $shortcut.Description = $signature
            $shortcut.WindowStyle = 7
            $shortcut.Save()
            # Move 的双参数重载不会覆盖恰好由其他程序新建的目标。
            [IO.File]::Move($temp, $linkPath)
        } finally {
            if (Test-Path -LiteralPath $temp -PathType Leaf) { Remove-Item -LiteralPath $temp }
        }
        if ((Get-FeishuBridgeLinkState) -ne '已安装') { throw '登录启动快捷方式复核失败。' }
    }
    Write-Output "已注册当前用户登录启动 $linkPath"
    return
}

# 只在创建子进程期间调整本进程环境。保留用户的 CODEX_HOME，去掉父会话标识。
$originalPath = $env:Path
$inherited = @(Get-ChildItem Env: | Where-Object { $_.Name -like 'CODEX_*' -and $_.Name -ne 'CODEX_HOME' })
try {
    foreach ($variable in $inherited) {
        [Environment]::SetEnvironmentVariable($variable.Name, $null, 'Process')
    }
    $directories = @($codex, $git, $lark, $python) | Where-Object { $_ } | ForEach-Object { Split-Path -Path $_ -Parent }
    $env:Path = ($directories -join ';') + ';' + $originalPath
    $arguments = '-B -X utf8 "{0}" run' -f $runner
    $worker = Start-Process -FilePath $pythonw -ArgumentList $arguments -WorkingDirectory $project -WindowStyle Hidden -PassThru
} finally {
    $env:Path = $originalPath
    foreach ($variable in $inherited) {
        [Environment]::SetEnvironmentVariable($variable.Name, $variable.Value, 'Process')
    }
}
if ($worker.WaitForExit(1000)) {
    Write-Output "启动进程已退出，退出码 $($worker.ExitCode)。请用 Status 核对单实例运行状态。"
    exit $worker.ExitCode
}
Write-Output "已请求启动扫描器，进程 $($worker.Id)。用 Status 核对扫描结果。"
