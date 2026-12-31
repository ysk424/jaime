<#
.SYNOPSIS
    Launch Jaime Sommers MSFS 2024 Voice Co-Pilot.
.EXAMPLE
    ./start.ps1
    ./start.ps1 RJTT
    ./start.ps1 RJTT 25R
    ./start.ps1 RJTT 25R --mock
#>
[CmdletBinding()]
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$PassThruArgs
)

$ErrorActionPreference = "Stop"

$Root = $PSScriptRoot
$Python = Join-Path $Root ".venv\Scripts\python.exe"
$Entry = Join-Path $Root "run_jaime.py"

if (-not (Test-Path $Python)) {
    Write-Error "Virtual environment not found: $Python`nRun 'py -3.13 -m venv .venv' and '.\.venv\Scripts\pip install -e .' first."
    exit 1
}

Push-Location $Root
try {
    & $Python $Entry @PassThruArgs
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}
