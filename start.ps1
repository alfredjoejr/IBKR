$ErrorActionPreference = 'Stop'

$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$escapedRoot = $projectRoot.Replace("'", "''")

$venvPython = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (Test-Path $venvPython) {
    $pythonPath = $venvPython
} else {
    $pythonCommand = Get-Command python -ErrorAction SilentlyContinue
    if (-not $pythonCommand) {
        throw 'Python was not found. Install Python or create a project .venv first.'
    }
    $pythonPath = $pythonCommand.Source
}

$npmCommand = Get-Command npm.cmd -ErrorAction SilentlyContinue
if (-not $npmCommand) {
    throw 'npm was not found. Install Node.js before starting the frontend.'
}
if (-not (Test-Path (Join-Path $projectRoot 'node_modules'))) {
    throw 'Frontend dependencies are missing. Run npm install in the project folder first.'
}

$escapedPython = $pythonPath.Replace("'", "''")
$escapedNpm = $npmCommand.Source.Replace("'", "''")
$backendCommand = "Set-Location -LiteralPath '$escapedRoot'; & '$escapedPython' -m uvicorn backend.app.main:app --reload"
$frontendCommand = "Set-Location -LiteralPath '$escapedRoot'; & '$escapedNpm' run dev"
$terminal = (Get-Process -Id $PID).Path

Start-Process -FilePath $terminal -WorkingDirectory $projectRoot -ArgumentList @(
    '-NoExit',
    '-Command',
    $backendCommand
)

Start-Process -FilePath $terminal -WorkingDirectory $projectRoot -ArgumentList @(
    '-NoExit',
    '-Command',
    $frontendCommand
)

Write-Host 'Started the backend and frontend in separate PowerShell windows.'
