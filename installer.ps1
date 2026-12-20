<#
    Installation de Xanubis (traduction live + doublage video).
    Cree un environnement Python local (.venv) et installe les dependances.
    Aucun droit administrateur necessaire.

    Usage :  powershell -ExecutionPolicy Bypass -File .\installer.ps1
#>
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

Write-Host "== Xanubis - installation ==" -ForegroundColor Cyan

# 1. Python 3.10+
$py = $null
foreach ($candidate in @("py -3.12", "py -3.11", "py -3.10", "python")) {
    $parts = $candidate.Split(" ")
    $exe = $parts[0]
    try {
        $ver = & $exe $parts[1..($parts.Length - 1)] -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
        if ($LASTEXITCODE -eq 0 -and $ver) {
            $major, $minor = $ver.Split(".")
            if ([int]$major -eq 3 -and [int]$minor -ge 10) { $py = $candidate; break }
        }
    } catch { }
}
if (-not $py) {
    Write-Host "Python 3.10+ introuvable. Installe-le depuis https://www.python.org/downloads/windows/" -ForegroundColor Red
    Write-Host "Coche 'Add python.exe to PATH' pendant l'installation, puis relance ce script." -ForegroundColor Red
    exit 1
}
Write-Host "Python : $py"

# 2. Environnement virtuel
if (-not (Test-Path ".\.venv\Scripts\python.exe")) {
    Write-Host "Creation de .venv..."
    Invoke-Expression "$py -m venv .venv"
}
$vpy = ".\.venv\Scripts\python.exe"

# 3. Dependances
Write-Host "Installation des dependances (numpy, soundcard, websocket-client)..."
& $vpy -m pip install --upgrade pip --quiet
& $vpy -m pip install -r requirements.txt --quiet
if ($LASTEXITCODE -ne 0) { Write-Host "Echec de l'installation des dependances." -ForegroundColor Red; exit 1 }

# 4. Fichier .env
if (-not (Test-Path ".\.env")) {
    Copy-Item ".\.env.example" ".\.env"
    Write-Host "Fichier .env cree : remplis DASHSCOPE_API_KEY (ou fais-le depuis l'interface)." -ForegroundColor Yellow
}

# 5. Auto-test audio
Write-Host ""
Write-Host "Test du chemin audio (loopback Windows)..." -ForegroundColor Cyan
& $vpy ".\tests\probe_audio.py"

Write-Host ""
Write-Host "Installation terminee. Lance : .\demarrer.bat" -ForegroundColor Green
