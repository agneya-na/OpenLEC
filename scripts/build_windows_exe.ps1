<#
.SYNOPSIS
    Build dist\OpenLEC.exe, the OpenLEC desktop app as a single Windows executable.

.DESCRIPTION
    Run from the repository root with a Python 3.10+ environment active (for example
    the project's .venv). The script installs OpenLEC and PyInstaller into that
    environment, bundles the Tkinter desktop app into one windowed .exe, and checks
    that the .exe starts.

    The .exe contains Python and OpenLEC, but not Yosys: install Yosys separately
    (e.g. the OSS CAD Suite). The app finds it on PATH or in %USERPROFILE%\oss-cad-suite,
    or you can pick yosys.exe in the app.

.PARAMETER Python
    Python interpreter to use. Default: python (the active environment).

.PARAMETER SkipInstall
    Do not pip-install anything (the environment is already set up, as in CI).

.EXAMPLE
    .\.venv\Scripts\Activate.ps1
    .\scripts\build_windows_exe.ps1
#>
param(
    [string]$Python = "python",
    [switch]$SkipInstall
)

# Exit codes are checked after every step. (ErrorActionPreference=Stop would make
# Windows PowerShell 5.1 fail on PyInstaller's ordinary log lines on stderr.)
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

if (-not $SkipInstall) {
    & $Python -m pip install -r requirements.txt -r packaging/requirements-exe.txt
    if ($LASTEXITCODE -ne 0) { throw "pip install failed" }
    & $Python -m pip install -e .
    if ($LASTEXITCODE -ne 0) { throw "pip install -e . failed" }
}

& $Python -m PyInstaller --noconfirm --clean --onefile --windowed `
    --name OpenLEC `
    --distpath dist `
    --workpath build/pyinstaller `
    --specpath build/pyinstaller `
    --paths $root `
    packaging/openlec_gui.py
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }

$exe = Join-Path $root "dist\OpenLEC.exe"
if (-not (Test-Path $exe)) { throw "PyInstaller did not produce $exe" }

# The windowed .exe has no console; --smoke-test opens the window and exits.
$proc = Start-Process -FilePath $exe -ArgumentList "--smoke-test" -Wait -PassThru
if ($proc.ExitCode -ne 0) { throw "OpenLEC.exe --smoke-test exited with code $($proc.ExitCode)" }

$size = [math]::Round((Get-Item $exe).Length / 1MB, 1)
Write-Host "Built $exe ($size MB); smoke test passed."
