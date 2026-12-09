param(
    [string]$InstallerPath,
    [string]$PreviousInstallerPath,
    [string]$ReportPath
)

$ErrorActionPreference = 'Stop'

$desktopRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = Split-Path -Parent (Split-Path -Parent $desktopRoot)
$expectedVersion = (Get-Content -LiteralPath (Join-Path $repoRoot 'VERSION') -Raw).Trim()
if ([string]::IsNullOrWhiteSpace($InstallerPath)) {
    $installer = Join-Path $desktopRoot 'release\WorkBuddyManagerSetup.exe'
} else {
    $installer = (Resolve-Path -LiteralPath $InstallerPath).Path
}
$checkUi = Join-Path $desktopRoot 'check-console.cjs'
$runId = [Guid]::NewGuid().ToString('N')
$testRoot = Join-Path $env:TEMP ('zhihui-desktop-e2e-' + $runId)
$installRoot = Join-Path $testRoot 'install'
$profileRoot = Join-Path $testRoot 'profile'
$testPort = Get-Random -Minimum 42000 -Maximum 52000
$appName = '智汇网关.exe'

if (-not (Test-Path -LiteralPath $installer -PathType Leaf)) {
    throw ('找不到构建完成的 Windows 安装器：' + $installer)
}
New-Item -ItemType Directory -Path (Join-Path $profileRoot 'data') -Force | Out-Null
Set-Content -LiteralPath (Join-Path $profileRoot '.env') -Value 'DESKTOP_UPGRADE_SENTINEL=preserved' -Encoding UTF8
Set-Content -LiteralPath (Join-Path $profileRoot 'data\upgrade-sentinel.txt') -Value $runId -Encoding UTF8

$installerVersion = (Get-Item -LiteralPath $installer).VersionInfo.ProductVersion
if ($installerVersion -notmatch ('^' + [regex]::Escape($expectedVersion) + '(?:\.|$)')) {
    throw ('安装器文件属性版本与 VERSION 不一致：' + $installerVersion)
}
$installerHash = (Get-FileHash -LiteralPath $installer -Algorithm SHA256).Hash.ToLowerInvariant()
$firstInstaller = $installer
$firstVersion = $expectedVersion
if (-not [string]::IsNullOrWhiteSpace($PreviousInstallerPath)) {
    $firstInstaller = (Resolve-Path -LiteralPath $PreviousInstallerPath).Path
    $previousVersion = (Get-Item -LiteralPath $firstInstaller).VersionInfo.ProductVersion
    if ($previousVersion -notmatch '^(\d+\.\d+\.\d+)(?:\.|$)') { throw '旧安装器没有有效产品版本。' }
    $firstVersion = $Matches[1]
    if ([version]$firstVersion -ge [version]$expectedVersion) { throw '覆盖升级的来源版本必须低于新版本。' }
}

function Install-IsolatedPackage {
    param([string]$PackagePath = $installer)
    New-Item -ItemType Directory -Path $installRoot -Force | Out-Null
    $process = Start-Process -FilePath $PackagePath -ArgumentList @('/S', ('/D=' + $installRoot)) -Wait -PassThru -WindowStyle Hidden
    if ($process.ExitCode -ne 0) {
        throw ('隔离安装器退出码：' + $process.ExitCode)
    }
}

function Get-IsolatedApp {
    return Get-CimInstance Win32_Process -Filter "name='$appName'" |
        Where-Object { $_.ExecutablePath -and $_.ExecutablePath.IndexOf(
            ('\zhihui-desktop-e2e-' + $runId + '\install\'), [StringComparison]::OrdinalIgnoreCase) -ge 0 }
}

function Get-IsolatedProcesses {
    return Get-CimInstance Win32_Process | Where-Object {
        $_.ExecutablePath -and $_.ExecutablePath.IndexOf(
            ('\zhihui-desktop-e2e-' + $runId + '\'), [StringComparison]::OrdinalIgnoreCase) -ge 0
    }
}

function Start-IsolatedApp {
    if (-not (Get-IsolatedApp)) {
        Start-Process -FilePath (Join-Path $installRoot $appName) -WindowStyle Hidden | Out-Null
    }
}

function Wait-ForRuntime {
    $runtimeFile = Join-Path $profileRoot 'data\desktop-runtime.json'
    $deadline = [DateTime]::UtcNow.AddSeconds(120)
    while ([DateTime]::UtcNow -lt $deadline) {
        if (Test-Path -LiteralPath $runtimeFile -PathType Leaf) {
            $runtime = Get-Content -LiteralPath $runtimeFile -Raw -Encoding UTF8 | ConvertFrom-Json
            try {
                $manager = Invoke-RestMethod -Uri ($runtime.manager_url + '/api/healthz') -TimeoutSec 3
                $upstreamResponse = Invoke-WebRequest -Uri ($runtime.upstream_url + '/healthz') `
                    -TimeoutSec 3 -UseBasicParsing -SkipHttpErrorCheck
                $upstream = $upstreamResponse.Content | ConvertFrom-Json
                $upstreamIdentity = $upstreamResponse.Headers['X-Service'] -eq 'workbuddy2api' -and
                    $upstream.service -eq 'workbuddy2api'
                $upstreamListening = [int]$upstreamResponse.StatusCode -in @(200, 503)
                if ($manager.ok -and $upstreamListening -and $upstreamIdentity) { return $runtime }
            } catch {
                # Keep waiting while either local service is starting.
            }
        }
        Start-Sleep -Milliseconds 500
    }
    throw 'Electron 应用没有在 120 秒内启动本机管理端与 WorkBuddy 上游。'
}

function Assert-Console {
    param([Parameter(Mandatory = $true)]$Runtime)
    $result = & node $checkUi $testPort
    if ($LASTEXITCODE -ne 0) { throw 'Electron 窗口的免登录控制台检查失败。' }
    $ui = $result | ConvertFrom-Json
    if (-not $ui.url.StartsWith($Runtime.manager_url)) { throw 'Electron 窗口跳出了本机控制台。' }
    return $ui
}

function Stop-IsolatedApp {
    # Close the Electron page through its private test debugging port. CIM's
    # Win32_Process has no MainWindowHandle, and hidden windows cannot receive
    # CloseMainWindow reliably. Closing the page invokes normal app shutdown.
    if (Get-IsolatedApp) {
        try {
            $targets = Invoke-RestMethod -Uri "http://127.0.0.1:$testPort/json/list" -TimeoutSec 3
            foreach ($target in $targets | Where-Object { $_.type -eq 'page' }) {
                Invoke-RestMethod -Uri "http://127.0.0.1:$testPort/json/close/$($target.id)" -TimeoutSec 3 | Out-Null
            }
        } catch {
            # A failed startup may not have opened a debugger page yet.
        }
        $deadline = [DateTime]::UtcNow.AddSeconds(75)
        while ((Get-IsolatedProcesses) -and [DateTime]::UtcNow -lt $deadline) {
            Start-Sleep -Milliseconds 250
        }
        $remaining = @(Get-IsolatedProcesses)
        if ($remaining.Count) {
            foreach ($process in $remaining) {
                Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
            }
            throw '隔离 Electron 应用未完成正常退出，覆盖升级验收失败。'
        }
    }
}

$oldUserData = $env:ZH_DESKTOP_TEST_USER_DATA
$oldDebugPort = $env:ZH_DESKTOP_TEST_PORT
try {
    $env:ZH_DESKTOP_TEST_USER_DATA = $profileRoot
    $env:ZH_DESKTOP_TEST_PORT = [string]$testPort

    Write-Host '[ACCEPT] 首次隔离安装。'
    Install-IsolatedPackage $firstInstaller
    Start-IsolatedApp
    $firstRuntime = Wait-ForRuntime
    if ($firstRuntime.version -ne $firstVersion) { throw '首次隔离安装的实际运行版本与安装器不一致。' }
    $firstUi = Assert-Console $firstRuntime
    Write-Host '[ACCEPT] 首次启动、免登录会话和导航通过。'

    $envPath = Join-Path $profileRoot '.env'
    $dataSentinel = Join-Path $profileRoot 'data\upgrade-sentinel.txt'
    if ((Get-Content -LiteralPath $envPath -Raw -Encoding UTF8) -notmatch 'DESKTOP_UPGRADE_SENTINEL=preserved') {
        throw '首次安装改动了既有 .env。'
    }
    if ((Get-Content -LiteralPath $dataSentinel -Raw -Encoding UTF8).Trim() -ne $runId) {
        throw '首次安装改动了既有 data 文件。'
    }
    $usersHash = (Get-FileHash -LiteralPath (Join-Path $profileRoot 'data\users.json') -Algorithm SHA256).Hash

    Stop-IsolatedApp
    Write-Host '[ACCEPT] 首次实例已正常退出，开始覆盖升级。'
    Remove-Item -LiteralPath (Join-Path $profileRoot 'data\desktop-runtime.json') -Force -ErrorAction SilentlyContinue
    Install-IsolatedPackage
    Start-IsolatedApp
    $upgradeRuntime = Wait-ForRuntime
    $upgradeUi = Assert-Console $upgradeRuntime
    if ($upgradeUi.navigationLayout -ne 'manager' -or -not $upgradeUi.dockVisible) {
        throw '覆盖升级没有恢复原 manager 布局和底部导航。'
    }
    Write-Host '[ACCEPT] 覆盖升级后的启动、会话和导航通过。'

    if ((Get-Content -LiteralPath $envPath -Raw -Encoding UTF8) -notmatch 'DESKTOP_UPGRADE_SENTINEL=preserved') {
        throw '覆盖升级没有保留 .env。'
    }
    if ((Get-Content -LiteralPath $dataSentinel -Raw -Encoding UTF8).Trim() -ne $runId) {
        throw '覆盖升级没有保留 data 文件。'
    }
    $usersHashAfter = (Get-FileHash -LiteralPath (Join-Path $profileRoot 'data\users.json') -Algorithm SHA256).Hash
    if ($usersHashAfter -ne $usersHash) { throw '覆盖升级改动了本机账号存储。' }
    if ($upgradeRuntime.version -ne $expectedVersion) { throw '覆盖升级运行版本与 VERSION 不一致。' }
    if ($upgradeRuntime.manager_url -ne $firstRuntime.manager_url) { throw '覆盖升级改变了本机 API 地址。' }

    Stop-IsolatedApp
    Write-Host '[ACCEPT] 覆盖升级实例正常退出，无残留网关或上游进程。'

    $report = [pscustomobject]@{
        installer = $installer
        sha256 = $installerHash
        product_version = $installerVersion
        first_install_version = $firstRuntime.version
        upgrade_version = $upgradeRuntime.version
        first_install_manager = $firstRuntime.manager_url
        first_install_upstream = $firstRuntime.upstream_url
        first_install_role = $firstUi.identity.role
        upgrade_manager = $upgradeRuntime.manager_url
        upgrade_upstream = $upgradeRuntime.upstream_url
        upgrade_role = $upgradeUi.identity.role
        navigation_layout = $upgradeUi.navigationLayout
        env_preserved = $true
        data_preserved = $true
        users_store_sha256_preserved = $true
        api_endpoint_preserved = $true
        graceful_shutdown = $true
    } | ConvertTo-Json -Depth 4
    if (-not [string]::IsNullOrWhiteSpace($ReportPath)) {
        Set-Content -LiteralPath $ReportPath -Value $report -Encoding UTF8
    }
    $report
} finally {
    try { Stop-IsolatedApp } finally {
        if ($null -eq $oldUserData) { Remove-Item Env:\ZH_DESKTOP_TEST_USER_DATA -ErrorAction SilentlyContinue }
        else { $env:ZH_DESKTOP_TEST_USER_DATA = $oldUserData }
        if ($null -eq $oldDebugPort) { Remove-Item Env:\ZH_DESKTOP_TEST_PORT -ErrorAction SilentlyContinue }
        else { $env:ZH_DESKTOP_TEST_PORT = $oldDebugPort }
    }
}
