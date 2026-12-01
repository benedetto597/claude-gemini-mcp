# Instala claude-gemini-mcp: venv, paquete, skill y config de ejemplo.
# No registra el MCP ni inicia sesión en agy: imprime los comandos para que los ejecutes tú.
$ErrorActionPreference = 'Stop'

$repo = Split-Path -Parent $PSScriptRoot
$venv = Join-Path $repo '.venv'
$py = Join-Path $venv 'Scripts\python.exe'

if (-not (Test-Path $py)) {
    Write-Host 'Creando venv...'
    python -m venv $venv
}
Write-Host 'Instalando paquete...'
& $py -m pip install -q -e $repo
if ($LASTEXITCODE -ne 0) { throw 'pip install falló' }

$skillSrc = Join-Path $repo 'skills\gemini-architect'
$skillDst = Join-Path $HOME '.claude\skills\gemini-architect'
New-Item -ItemType Directory -Force -Path $skillDst | Out-Null
Copy-Item -Path (Join-Path $skillSrc '*') -Destination $skillDst -Recurse -Force
Write-Host "Skill instalada en $skillDst"

$dataDir = if ($env:CGM_DATA_DIR) { $env:CGM_DATA_DIR } else { Join-Path $HOME '.claude-gemini-mcp' }
New-Item -ItemType Directory -Force -Path $dataDir | Out-Null
$cfg = Join-Path $dataDir 'config.toml'
if (-not (Test-Path $cfg)) {
    Copy-Item (Join-Path $repo 'config.example.toml') $cfg
    Write-Host "Config de ejemplo copiada a $cfg"
}

Write-Host ''
Write-Host 'Siguientes pasos (manuales):'
Write-Host '  1. Instala Antigravity CLI (agy) e inicia sesion con tu cuenta Google AI Pro; verifica con: agy --help'
Write-Host '  2. Registra el MCP en Claude Code:'
Write-Host "     claude mcp add gemini-worker -s user -- `"$py`" -m claude_gemini_mcp"
Write-Host '  3. Reinicia Claude Code y pide: "delega a Gemini <tarea>"'
