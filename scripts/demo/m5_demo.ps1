<#
.SYNOPSIS
  M5 demonstration: versioned prompts and pinned Python, REST and MCP tools.

.DESCRIPTION
  Without switches, runs the whole demonstration and prints one line per step. With -Serve, writes
  the request bodies to a folder and starts the demo host for Swagger; follow
  docs\testing\m5-manual-walkthrough.md. Uses the disposable database run_agentic_test (or memory
  with -Backend memory), the offline fake model and loopback test servers. Never touches
  run_agentic_db, never reads .env and prints no secret. Each run uses new registry keys.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\demo\m5_demo.ps1

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\demo\m5_demo.ps1 -Serve
#>
[CmdletBinding()]
param(
    [switch]$Serve,
    [ValidateSet('postgresql-test', 'memory')]
    [string]$Backend = 'postgresql-test',
    [int]$Port = 8000,
    [ValidatePattern('^[a-z0-9]{1,12}$')]
    [string]$RunTag
)

$ErrorActionPreference = 'Stop'
$root = Resolve-Path (Join-Path $PSScriptRoot '..\..')
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) {
    throw 'No .venv found. Run: py -3.12 -m uv sync --frozen --python 3.12 --all-extras'
}
$arguments = @((Join-Path $root 'scripts\demo\m5_demo.py'), '--backend', $Backend, '--port', $Port)
if ($Serve) { $arguments += '--serve' }
if ($RunTag) { $arguments += @('--run-tag', $RunTag) }
& $python @arguments
exit $LASTEXITCODE
