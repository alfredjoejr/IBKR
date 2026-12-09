$ErrorActionPreference = 'Stop'

$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$escapedRoot = $projectRoot.Replace("'", "''")

$venvPython = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (Test-Path $venvPython) {
    $pythonPath = $venvPython
} else {
    $pythonCommand = Get-Command python3.12 -ErrorAction SilentlyContinue
    if (-not $pythonCommand) {
        $pythonCommand = Get-Command python -ErrorAction SilentlyContinue
    }
    if (-not $pythonCommand) {
        throw 'Python 3.12 was not found. Install Python 3.12 or create a project .venv first.'
    }
    $pythonPath = $pythonCommand.Source
}

& $pythonPath -c 'import fastapi, google.genai, langgraph, uvicorn'
if ($LASTEXITCODE -ne 0) {
    throw "Backend dependencies are missing for '$pythonPath'. Run python -m pip install -r backend\requirements.txt first."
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
$backendCommand = "Set-Location -LiteralPath '$escapedRoot'; & '$escapedPython' -m uvicorn backend.app.main:app --reload; if (`$LASTEXITCODE -ne 0) { Write-Error ('Backend exited with code {0}.' -f `$LASTEXITCODE) }"
$frontendCommand = "Set-Location -LiteralPath '$escapedRoot'; & '$escapedNpm' run dev -- --bypass-lock; if (`$LASTEXITCODE -ne 0) { Write-Error ('Frontend exited with code {0}.' -f `$LASTEXITCODE) }"
$terminalName = if ($PSVersionTable.PSEdition -eq 'Core') { 'pwsh.exe' } else { 'powershell.exe' }
$terminal = Join-Path $PSHOME $terminalName

try {
    $backendWindow = Start-Process -FilePath $terminal -WorkingDirectory $projectRoot -ArgumentList @(
        '-NoExit',
        '-NoProfile',
        '-Command',
        $backendCommand
    ) -PassThru
} catch {
    throw "Failed to open the backend PowerShell window: $($_.Exception.Message)"
}

try {
    $frontendWindow = Start-Process -FilePath $terminal -WorkingDirectory $projectRoot -ArgumentList @(
        '-NoExit',
        '-NoProfile',
        '-Command',
        $frontendCommand
    ) -PassThru
} catch {
    throw "Backend window (process $($backendWindow.Id)) opened, but failed to open the frontend PowerShell window: $($_.Exception.Message)"
}

Write-Host "Opened backend PowerShell window (process $($backendWindow.Id)); API health: http://127.0.0.1:8000/api/health"
Write-Host "Opened frontend PowerShell window (process $($frontendWindow.Id)); use the Vite URL printed there."
Write-Host 'A 404 at http://127.0.0.1:8000/ is expected; the backend serves /api routes.'

$backendReady = $false
$backendDeadline = [DateTime]::UtcNow.AddSeconds(30)
while ([DateTime]::UtcNow -lt $backendDeadline) {
    try {
        $health = Invoke-RestMethod -Uri 'http://127.0.0.1:8000/api/health' -TimeoutSec 2 -ErrorAction Stop
        if ($health.status -eq 'ok') {
            $backendReady = $true
            break
        }
    } catch [System.Net.Http.HttpRequestException] {
        # The backend may still be starting.
    } catch [System.Threading.Tasks.TaskCanceledException] {
        # The backend may still be starting.
    } catch [System.Net.WebException] {
        # Windows PowerShell reports connection failures as WebException.
    }

    Start-Sleep -Milliseconds 500
}

if (-not $backendReady) {
    throw "Backend did not become ready at http://127.0.0.1:8000/api/health within 30 seconds. Inspect backend PowerShell window (process $($backendWindow.Id)) for the startup error."
}

Write-Host 'Backend is ready at http://127.0.0.1:8000/api/health.'

$frontendUrl = 'http://localhost:5173'
$frontendReady = $false
$frontendDeadline = [DateTime]::UtcNow.AddSeconds(30)
while ([DateTime]::UtcNow -lt $frontendDeadline) {
    try {
        $resp = Invoke-WebRequest -Uri $frontendUrl -UseBasicParsing -TimeoutSec 2 -ErrorAction Stop
        if ($resp.StatusCode -ge 200 -and $resp.StatusCode -lt 400) {
            $frontendReady = $true
            break
        }
    } catch [System.Net.Http.HttpRequestException] {
        # The frontend dev server may still be starting.
    } catch [System.Threading.Tasks.TaskCanceledException] {
        # The frontend dev server may still be starting.
    } catch [System.Net.WebException] {
        # Windows PowerShell reports connection failures as WebException.
    }

    Start-Sleep -Milliseconds 500
}

if (-not $frontendReady) {
    throw "Frontend did not become ready at $frontendUrl within 30 seconds. Inspect frontend PowerShell window (process $($frontendWindow.Id)) for the startup error."
}

Start-Process $frontendUrl
Write-Host "Frontend is ready; opened $frontendUrl in your default browser."

$watcherCommand = @'
$bPid = __BACKEND_PID__
$fPid = __FRONTEND_PID__
while ($true) {
    $bAlive = $null -ne (Get-Process -Id $bPid -ErrorAction SilentlyContinue)
    $fAlive = $null -ne (Get-Process -Id $fPid -ErrorAction SilentlyContinue)
    if (-not $bAlive -and $fAlive) {
        taskkill.exe /PID $fPid /T /F 2>$null | Out-Null
        break
    }
    if (-not $fAlive -and $bAlive) {
        taskkill.exe /PID $bPid /T /F 2>$null | Out-Null
        break
    }
    if (-not $bAlive -and -not $fAlive) {
        break
    }
    Start-Sleep -Milliseconds 500
}
'@.Replace('__BACKEND_PID__', [string]$backendWindow.Id).Replace('__FRONTEND_PID__', [string]$frontendWindow.Id)

Start-Process -FilePath $terminal -WindowStyle Hidden -ArgumentList @(
    '-NoProfile',
    '-Command',
    $watcherCommand
) | Out-Null

Write-Host 'Closing either the backend or frontend window will automatically close the other.'
