#Requires -Version 5.1
[CmdletBinding(SupportsShouldProcess)]
param([switch]$Upgrade, [switch]$Dev)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
$config = Join-Path $root 'config.local.toml'
if (-not $PSCmdlet.ShouldProcess($root, 'Install TermLooper from this checkout')) { return }
Push-Location -LiteralPath $root
try {
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
        if (Test-Path -LiteralPath '.venv') { throw 'Incomplete .venv; inspect it before installing.' }
        & python -c 'import sys; sys.exit(sys.version_info < (3,12))'
        if ($LASTEXITCODE) { throw 'Python 3.12 or newer is required.' }
        & python -m venv .venv
        if ($LASTEXITCODE) { throw 'Could not create the virtual environment.' }
    }
    $package = if ($Dev) { '.[dev]' } else { '.' }
    $options = @('-m','pip','install','-e',$package)
    if ($Upgrade) { $options += '--upgrade' }
    & $python @options
    if ($LASTEXITCODE) { throw 'Installation failed. Local configuration was not changed.' }
    if (-not (Test-Path -LiteralPath $config)) {
        [IO.File]::Copy((Join-Path $root 'config.example.toml'), $config, $false)
    }
    $probe = @'
import sys
from terminal_agent.config import load_settings
from terminal_agent.agent_discovery import discover_agents
settings = load_settings(sys.argv[1])
print({a["agent"]: a["installed"] for a in discover_agents(settings)})
'@
    $probe | & $python - $config
    if ($LASTEXITCODE) { throw 'Check config.local.toml and the Python environment.' }
    Write-Host 'Ready. Set TERMINAL_AGENT_API_TOKEN (32+ characters), then run .\start.bat check and .\start.bat console.'
} finally {
    Pop-Location
}
