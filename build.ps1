param(
    [string]$Python = "",
    [string]$VendorPath = "",
    [switch]$CleanBuildDir,
    [switch]$SkipTests
)

$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path

if (-not $Python) {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $cmd) {
        throw "未找到 python，请先安装 Python 3.11+ 并加入 PATH，或通过 -Python 指定路径。"
    }
    $Python = $cmd.Source
}

$pyOk = & $Python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)"
if ($LASTEXITCODE -ne 0) {
    throw "需要 Python 3.11 或更高版本。"
}

$env:PYTHONPATH = if ($VendorPath) {
    "$VendorPath;$projectRoot"
} else {
    $projectRoot
}

if (-not $SkipTests) {
    Write-Host "Running unit tests before packaging..."
    Push-Location $projectRoot
    try {
        & $Python -m unittest discover -s tests -v
        if ($LASTEXITCODE -ne 0) {
            throw "单元测试未通过，已终止打包。"
        }
    } finally {
        Pop-Location
    }
}

$check = & $Python -c "import PyInstaller; print(PyInstaller.__version__)" 2>&1
if ($LASTEXITCODE -ne 0) {
    throw "未检测到 PyInstaller。请先运行：`"$Python -m pip install pyinstaller`"，然后再执行 build.ps1。"
}
Write-Host "Using Python: $Python (PyInstaller $check)"

$buildDir = Join-Path $projectRoot "build"
$distDir = Join-Path $projectRoot "dist"

& $Python -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --windowed `
    --name CinemaWatcher `
    --distpath $distDir `
    --workpath $buildDir `
    --specpath $buildDir `
    (Join-Path $projectRoot "app.py")

if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller 打包失败（退出码 $LASTEXITCODE）。"
}

$exePath = Join-Path $distDir "CinemaWatcher.exe"
$marker = Join-Path $env:TEMP "cinema-build-smoke-$([guid]::NewGuid().ToString('N')).txt"
try {
    $proc = Start-Process -FilePath $exePath -ArgumentList "--smoke-test", $marker -PassThru
    if (-not $proc.WaitForExit(30000)) {
        try { $proc.Kill() } catch {}
        throw "EXE 烟雾测试超过 30 秒未退出。"
    }
    $markerText = if (Test-Path $marker) { (Get-Content $marker -Raw).Trim() } else { "" }
    if ($proc.ExitCode -ne 0 -or $markerText -ne "EXE_SMOKE_OK") {
        throw "EXE 烟雾测试失败（ExitCode=$($proc.ExitCode), Marker=$markerText）。"
    }
    Write-Host "EXE smoke test passed: $markerText"
} finally {
    Remove-Item $marker -Force -ErrorAction SilentlyContinue
}

if ($CleanBuildDir -and (Test-Path $buildDir)) {
    Remove-Item -Recurse -Force $buildDir
}

Write-Host "Build succeeded: $exePath"
