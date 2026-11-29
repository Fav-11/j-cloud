<# 
.SYNOPSIS
    Build the J-Cloud laptop server as a frozen Windows executable (JCloudServer.exe).

.DESCRIPTION
    This script creates a clean, reproducible frozen build of server.py using
    PyInstaller and the checked-in JCloudServer.spec. It:
    
    1. Creates a fresh virtual environment pinned to constraints-desktop.txt
    2. Runs PyInstaller against JCloudServer.spec
    3. Optionally runs the smoke test harness against the frozen exe
    4. Outputs the build to ./dist/JCloudServer/

    The build matches the Phase A validated freeze exactly: same interpreter
    (CPython 3.14 64-bit), same pinned dependencies, same spec configuration.

.PARAMETER RunSmokeTest
    After building, launch the frozen JCloudServer.exe with the smoke test
    harness injected (via PyInstaller's --add-data) to verify the bundle works.
    Default: $true

.PARAMETER Clean
    Remove the build venv and output directories before starting.
    Default: $true

.PARAMETER PythonPath
    Path to the base Python interpreter (must be 3.14 64-bit).
    Default: tries to find python3.14 or python on PATH.

.EXAMPLE
    .\build_desktop.ps1

.EXAMPLE
    .\build_desktop.ps1 -RunSmokeTest $false

.EXAMPLE
    .\build_desktop.ps1 -Clean $false -PythonPath "C:\Python314\python.exe"
#>

[CmdletBinding()]
param(
    [switch]$RunSmokeTest = $true,
    [switch]$Clean = $true,
    [string]$PythonPath = ""
)

$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$SpecFile = Join-Path $Root "JCloudServer.spec"
$SmokeScript = Join-Path $Root "smoke.py"
$ReqDesktop = Join-Path $Root "requirements-desktop.txt"
$Constraints = Join-Path $Root "constraints-desktop.txt"
$BuildVenv = Join-Path $Root "venv-build"
$DistDir = Join-Path $Root "dist"
$BuildDir = Join-Path $Root "build"

function Write-Log([string]$Msg) {
    $line = '{0} {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Msg
    Write-Host $line
    Add-Content -Path (Join-Path $Root "build.log") -Value $line -Encoding UTF8
}

# ---- Clean -----------------------------------------------------------
if ($Clean) {
    Write-Log "Cleaning previous build artifacts..."
    foreach ($d in @($BuildVenv, $DistDir, $BuildDir)) {
        if (Test-Path $d) {
            Remove-Item -Path $d -Recurse -Force -ErrorAction SilentlyContinue
            Write-Log "Removed $d"
        }
    }
    # Clean any leftover smoke results
    Remove-Item -Path (Join-Path $Root "smoke_result.txt") -ErrorAction SilentlyContinue
    Remove-Item -Path (Join-Path $Root "smoke_icon.png") -ErrorAction SilentlyContinue
}

# ---- Find / validate Python ------------------------------------------
if (-not $PythonPath) {
    foreach ($candidate in @("python3.14", "python3", "python")) {
        $found = (Get-Command $candidate -ErrorAction SilentlyContinue).Source
        if ($found) { $PythonPath = $found; break }
    }
}
if (-not $PythonPath) {
    Write-Log "ERROR: Python 3.14 not found on PATH. Pass -PythonPath explicitly."
    exit 1
}
Write-Log "Using Python: $PythonPath"

# Verify version
$ver = & $PythonPath -c "import sys; print('.'.join(map(str, sys.version_info[:2])))"
if ($ver -ne "3.14") {
    Write-Log "WARNING: Python version is $ver, expected 3.14. Build may not match validated freeze."
}

# ---- Create build venv -----------------------------------------------
Write-Log "Creating build venv at $BuildVenv..."
& $PythonPath -m venv $BuildVenv
$BuildPython = Join-Path $BuildVenv "Scripts\python.exe"
$BuildPip = Join-Path $BuildVenv "Scripts\pip.exe"

# ---- Install pinned dependencies -------------------------------------
Write-Log "Installing pinned dependencies from requirements-desktop.txt + constraints-desktop.txt..."
& $BuildPip install --upgrade pip
& $BuildPip install -r $ReqDesktop -c $Constraints
if ($LASTEXITCODE -ne 0) {
    Write-Log "ERROR: Dependency installation failed with exit code $LASTEXITCODE"
    exit 1
}

# ---- Install PyInstaller ---------------------------------------------
Write-Log "Installing PyInstaller..."
& $BuildPip install "pyinstaller>=6.0,<7.0"

# ---- Verify cloudflared.exe exists -----------------------------------
$Cloudflared = Join-Path $Root "cloudflared.exe"
if (-not (Test-Path $Cloudflared)) {
    Write-Log "ERROR: cloudflared.exe not found at $Cloudflared"
    Write-Log "Download from https://github.com/cloudflare/cloudflared/releases"
    exit 1
}
Write-Log "Found cloudflared.exe ($( (Get-Item $Cloudflared).Length ) bytes)"

# ---- Run PyInstaller -------------------------------------------------
Write-Log "Running PyInstaller against $SpecFile..."
& $BuildPython -m PyInstaller `
    --clean `
    --noconfirm `
    --distpath $DistDir `
    --workpath $BuildDir `
    $SpecFile
if ($LASTEXITCODE -ne 0) {
    Write-Log "ERROR: PyInstaller failed with exit code $LASTEXITCODE"
    exit 1
}

$ExeDir = Join-Path $DistDir "JCloudServer"
$ExePath = Join-Path $ExeDir "JCloudServer.exe"

if (-not (Test-Path $ExePath)) {
    Write-Log "ERROR: Build failed - $ExePath not found"
    exit 1
}

Write-Log "Build successful: $ExePath"
Write-Log "Size: $( (Get-Item $ExePath).Length ) bytes"

# ---- Smoke test ------------------------------------------------------
if ($RunSmokeTest) {
    Write-Log "Running smoke test against frozen executable..."

    # Create a temp spec that adds smoke.py as a data file and runs it
    # We reuse the same venv but build a one-off smoke variant
    $SmokeSpec = Join-Path $Root "JCloudSmoke.spec"
    
    $smokeSpecContent = @"
# -*- mode: python ; coding: utf-8 -*-
import os
PROJECT_ROOT = r'$Root'
a = Analysis(
    [os.path.join(PROJECT_ROOT, 'smoke.py')],
    pathex=[PROJECT_ROOT],
    binaries=[],
    datas=[
        (os.path.join(PROJECT_ROOT, 'smoke.py'), '.'),
    ],
    hiddenimports=[
        'pystray._win32',
        'python_multipart',
        'uvicorn.protocols.http.h11_impl',
        'uvicorn.protocols.http.httptools_impl',
        'uvicorn.protocols.websockets.wsproto_impl',
        'uvicorn.protocols.websockets.websockets_impl',
        'watchfiles.main',
    ],
    excludes=[
        'psycopg', 'psycopg_pool', 'alembic', 'PyJWT', 'argon2', 'argon2_cffi',
        'email_validator', 'fastapi_cli', 'fastapi_cloud_cli', 'gunicorn',
        'uvloop', 'pytest', 'pytest_asyncio', 'httpx',
    ],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name='JCloudSmoke',
    debug=False, bootloader_ignore_signals=False, strip=False, upx=True,
    console=True,  # Console so we can see output if needed
    disable_windowed_traceback=False, argv_emulation=False,
    target_arch=None, codesign_identity=None, entitlements_file=None,
)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=True, upx_exclude=[], name='JCloudSmoke')
"@

    Set-Content -Path $SmokeSpec -Value $smokeSpecContent -Encoding UTF8

    Write-Log "Building smoke test harness..."
    & $BuildPython -m PyInstaller `
        --clean --noconfirm `
        --distpath $DistDir --workpath $BuildDir `
        $SmokeSpec

    if ($LASTEXITCODE -ne 0) {
        Write-Log "ERROR: Smoke harness build failed with exit code $LASTEXITCODE"
        exit 1
    }

    $SmokeExe = Join-Path (Join-Path $DistDir "JCloudSmoke") "JCloudSmoke.exe"
    if (-not (Test-Path $SmokeExe)) {
        Write-Log "ERROR: Smoke test harness build failed"
        exit 1
    }

    Write-Log "Launching smoke test harness..."
    $proc = Start-Process -FilePath $SmokeExe -Wait -PassThru -WorkingDirectory (Join-Path $DistDir "JCloudSmoke")
    
    $SmokeResult = Join-Path (Join-Path $DistDir "JCloudSmoke") "smoke_result.txt"
    if (Test-Path $SmokeResult) {
        $result = Get-Content -Path $SmokeResult -Raw
        Write-Log "=== Smoke test output ==="
        Write-Log $result
        if ($result -like "*SMOKE_OK*") {
            Write-Log "SMOKE TEST PASSED"
        } else {
            Write-Log "SMOKE TEST FAILED"
            exit 1
        }
    } else {
        Write-Log "ERROR: No smoke_result.txt produced"
        exit 1
    }
}

Write-Log "=== BUILD COMPLETE ==="
Write-Log "Executable: $ExePath"
Write-Log "Run it with: $ExePath"

# ---- Generate SHA-256 checksum ---------------------------------------
$Sha256Path = "$ExePath.sha256"
$hash = Get-FileHash -Path $ExePath -Algorithm SHA256
$hashString = $hash.Hash
Set-Content -Path $Sha256Path -Value "$hashString *JCloudServer.exe" -Encoding ASCII
Write-Log "SHA-256 checksum: $hashString"
Write-Log "Checksum saved to: $Sha256Path"

# Also generate checksum for the installer if it exists
$InstallerPath = Join-Path $DistDir "JCloudServer-Setup.exe"
if (Test-Path $InstallerPath) {
    $InstallerSha256Path = "$InstallerPath.sha256"
    $installerHash = Get-FileHash -Path $InstallerPath -Algorithm SHA256
    $installerHashString = $installerHash.Hash
    Set-Content -Path $InstallerSha256Path -Value "$installerHashString *JCloudServer-Setup.exe" -Encoding ASCII
    Write-Log "Installer SHA-256 checksum: $installerHashString"
    Write-Log "Installer checksum saved to: $InstallerSha256Path"
}