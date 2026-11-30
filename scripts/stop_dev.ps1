# Stop only the verified process tree created by this launcher.
$records = Join-Path (Split-Path -Parent $PSScriptRoot) 'backend/data'

function Stop-OwnedTree([Diagnostics.Process]$ParentProcess) {
    foreach ($child in Get-CimInstance Win32_Process -Filter "ParentProcessId=$($ParentProcess.Id)") {
        $process = Get-Process -Id $child.ProcessId -ErrorAction SilentlyContinue
        if ($process -and $process.StartTime -ge $ParentProcess.StartTime -and -not $ParentProcess.HasExited) {
            Stop-OwnedTree $process
        }
    }
    if (-not $ParentProcess.HasExited) { Stop-Process -InputObject $ParentProcess -ErrorAction Stop }
}

foreach ($name in 'simulator','frontend','backend','broker') {
    $record = Join-Path $records "dev-process-$name.json"
    if (-not (Test-Path -LiteralPath $record)) { continue }
    $owner = Get-Content -LiteralPath $record -Raw | ConvertFrom-Json
    $process = Get-Process -Id $owner.id -ErrorAction SilentlyContinue
    if ($process -and $process.StartTime.ToUniversalTime().Ticks.ToString() -eq $owner.started -and
        $process.Path -eq $owner.executable) {
        Stop-OwnedTree $process
        Write-Host "Stopped $name"
    }
    Remove-Item -LiteralPath $record
}
