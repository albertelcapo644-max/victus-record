# Recompila Victus Record (.exe) y crea el instalador en instalador\salida.
# Uso:  clic derecho > "Ejecutar con PowerShell"  (o:  powershell -ExecutionPolicy Bypass -File crear_instalador.ps1)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$root = Split-Path $PSScriptRoot -Parent

Write-Host "1/3  Compilando el .exe con PyInstaller..." -ForegroundColor Cyan
python -m PyInstaller --noconfirm --clean --windowed --name "Victus Record" `
    --icon "$PSScriptRoot\victus.ico" --distpath dist --workpath build --specpath build `
    --collect-binaries pyaudiowpatch --collect-all webview --collect-all clr_loader --collect-all pythonnet `
    --exclude-module numpy --exclude-module matplotlib `
    "$root\victus_record.py"
if ($LASTEXITCODE -ne 0) { throw "PyInstaller falló" }

Write-Host "2/3  Copiando ffmpeg..." -ForegroundColor Cyan
$ff = "dist\Victus Record\ffmpeg"
New-Item -ItemType Directory -Force $ff | Out-Null
Copy-Item "$root\ffmpeg-nvenc\ffmpeg.exe", "$root\ffmpeg-nvenc\LICENSE" $ff

Write-Host "3/3  Creando el instalador con Inno Setup..." -ForegroundColor Cyan
$iscc = @("$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
          "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
          "$env:ProgramFiles\Inno Setup 6\ISCC.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $iscc) { throw "No se encontró Inno Setup 6" }
& $iscc /Q victus_record.iss
if ($LASTEXITCODE -ne 0) { throw "Inno Setup falló" }

Write-Host "Listo: $PSScriptRoot\salida" -ForegroundColor Green
