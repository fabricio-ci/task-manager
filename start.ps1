# Sobe o Task Manager em http://localhost:<porta> (padrao 8765).
# Na primeira execucao cria o venv e instala as dependencias.
param(
    [int]$Porta = 8765,
    [switch]$Reinstalar
)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$venvPy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) {
    Write-Host "Criando venv..."
    python -m venv .venv
    $Reinstalar = $true
}
if ($Reinstalar) {
    & $venvPy -m pip install --quiet --upgrade pip
    & $venvPy -m pip install --quiet -r requirements.txt
}
if (-not (Test-Path "task-manager.toml")) {
    Copy-Item "task-manager.example.toml" "task-manager.toml"
    Write-Host "Criado task-manager.toml a partir do exemplo. Configure os projetos em http://localhost:$Porta/config"
}

Write-Host "Task Manager em http://localhost:$Porta"
& $venvPy -m uvicorn app.main:app --host 127.0.0.1 --port $Porta
