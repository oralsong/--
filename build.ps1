$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$Python = Join-Path $Root ".venv-app\Scripts\python.exe"

if (-not (Test-Path -LiteralPath $Python)) {
    python -m venv (Join-Path $Root ".venv-app")
}

& $Python -m pip install -r (Join-Path $Root "requirements.txt")
& $Python -m pip install pyinstaller
& $Python -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --windowed `
    --name TaskPilot `
    --hidden-import pystray._win32 `
    --collect-all pypinyin `
    --collect-all jieba `
    --collect-all uiautomation `
    --collect-all comtypes `
    --icon (Join-Path $Root "assets\taskpilot.ico") `
    --distpath (Join-Path $Root "dist") `
    --workpath (Join-Path $Root "build") `
    --specpath $Root `
    (Join-Path $Root "app.py")

Write-Host "Built: $(Join-Path $Root 'dist\TaskPilot.exe')"
