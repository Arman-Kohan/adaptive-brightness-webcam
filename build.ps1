param(
    [string]$OutputName = "AdaptiveBrightnessWebcam"
)

$ErrorActionPreference = "Stop"
$python = (Get-Command python -ErrorAction Stop).Source
& $python -m pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) {
    throw "Dependency installation failed with exit code $LASTEXITCODE."
}
& $python -c "import app; app.save_app_icon_ico('app_icon.ico')"
if ($LASTEXITCODE -ne 0) {
    throw "Application icon generation failed with exit code $LASTEXITCODE."
}
& $python -m PyInstaller --noconfirm --clean --onefile --windowed --icon=app_icon.ico --add-data "assets\app_icon.png;assets" --name $OutputName app.py
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed with exit code $LASTEXITCODE."
}
if (-not (Test-Path "dist\$OutputName.exe")) {
    throw "Expected executable was not created."
}
Write-Host "Build complete: dist\$OutputName.exe"
