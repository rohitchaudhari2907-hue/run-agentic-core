<#
.SYNOPSIS
  M6 demonstration: supervisors, recovery and what survives a restart (one Windows entry point).

.DESCRIPTION
  Runs scripts\demo\m6_demo.py with the project's virtual environment and prints one
  "STEP nn PASS" line per check.

  Part A uses the standard launcher (python -m run_agentic serve) in memory mode.
  Part B needs the demo host (scripts\demo\m6_restart_host.py) on the disposable database
  run_agentic_test, because the "nap" handler and the 0.5 s step slice only exist there.
  Part C runs existing automated tests for what Swagger cannot reproduce reliably
  (simultaneous requests, a host killed inside an external call, controlled clocks, injections).

  Uses only the offline fake model, built-in mock specialists and loopback services. Never touches
  run_agentic_db, never reads .env, and prints no secret. Each run uses new registry keys.

  Close any demo host (Ctrl+C in its window) and any other test run before starting: parts B and C
  share run_agentic_test, and a host left open would be using it.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\demo\m6_demo.ps1

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\demo\m6_demo.ps1 -SkipEvidence
#>
[CmdletBinding()]
param(
    [switch]$SkipEvidence,
    [switch]$MemoryOnly,
    [ValidatePattern('^[a-z0-9]{1,12}$')]
    [string]$RunTag
)

$ErrorActionPreference = 'Stop'
$root = Resolve-Path (Join-Path $PSScriptRoot '..\..')
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) {
    throw 'No .venv found. Run: py -3.12 -m uv sync --frozen --python 3.12 --all-extras'
}
$arguments = @((Join-Path $root 'scripts\demo\m6_demo.py'))
if ($SkipEvidence) { $arguments += '--skip-evidence' }
if ($MemoryOnly) { $arguments += '--skip-database' }
if ($RunTag) { $arguments += @('--run-tag', $RunTag) }
& $python @arguments
exit $LASTEXITCODE
