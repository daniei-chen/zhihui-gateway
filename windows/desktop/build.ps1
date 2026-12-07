param()

$ErrorActionPreference = 'Stop'
$desktopRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = Split-Path -Parent (Split-Path -Parent $desktopRoot)
$payloadPath = Join-Path $desktopRoot 'payload'
$launcherBuild = Join-Path $repoRoot 'windows\launcher\build.ps1'

Write-Host '[DESKTOP] 准备经过锁定的 Python、前端和上游运行环境。' -ForegroundColor Cyan
& $launcherBuild -RequireBundledRuntime -PayloadOutput $payloadPath
if (-not $?) { throw 'Windows 运行时 payload 构建失败。' }

Write-Host '[DESKTOP] 安装 Electron 构建依赖。' -ForegroundColor Cyan
Push-Location $desktopRoot
try {
    & npm ci --no-audit --no-fund
    if ($LASTEXITCODE -ne 0) { throw 'Electron 依赖安装失败。' }

    Write-Host '[DESKTOP] 构建 Windows Electron 安装器和更新元数据。' -ForegroundColor Cyan
    & npm run dist
    if ($LASTEXITCODE -ne 0) { throw 'Electron NSIS 安装包构建失败。' }
} finally {
    Pop-Location
}

$releaseDir = Join-Path $desktopRoot 'release'
$requiredFiles = @(
    'WorkBuddyManagerSetup.exe',
    'latest.yml',
    'WorkBuddyManagerSetup.exe.blockmap'
)
foreach ($name in $requiredFiles) {
    $path = Join-Path $releaseDir $name
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
        throw ('Electron 构建输出缺失：' + $path)
    }
}

$installer = Join-Path $releaseDir 'WorkBuddyManagerSetup.exe'
$hash = (Get-FileHash -LiteralPath $installer -Algorithm SHA256).Hash.ToLowerInvariant()
Write-Host ('[DESKTOP] 安装器 SHA-256：' + $hash) -ForegroundColor Green
Write-Host ('[DESKTOP] 安装器路径：' + $installer) -ForegroundColor Green
