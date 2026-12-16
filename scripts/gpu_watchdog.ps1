<#
.SYNOPSIS
    Host-side watchdog that keeps the gpu-ffmpeg container running.

.DESCRIPTION
    Docker's `restart: unless-stopped` policy only restarts a container when its
    process exits, and never restarts an unhealthy one. When the NVIDIA runtime
    prestart hook crashes while Docker creates the container (observed
    2026-10-22, see AGENTS.md "GPU device loss") the container stays down until
    someone acts, and the worker's own GPU-loss self-heal cannot help because
    recovery needs a restart from outside the container.

    This script is that external recovery. Run it on a schedule (see
    docs/user/02_configuration.md) and it recreates gpu-ffmpeg whenever the
    container is missing, stopped, or unhealthy. It is idempotent and cheap:
    one `docker inspect` per run, and it only acts — and only writes to the log
    — when something is actually wrong. If Docker itself is unreachable (e.g.
    Docker Desktop not started) it logs that once and again when Docker is back,
    not on every run. It always exits 0 so the scheduled task never reports a
    failure.

    Recreating the container does not help when Docker Desktop's generated CDI
    spec (/var/run/cdi/nvidia.yaml inside its VM) is stale: after a host NVIDIA
    driver update it still points at the previous driver-store folder under
    /usr/lib/wsl/drivers, so every create fails with "failed to fulfil mount
    request: open /usr/lib/wsl/drivers/...: no such file or directory"
    (observed 2026-12-13, down 3 days). Only a Docker Desktop restart
    regenerates the spec, so on that signature the watchdog runs
    `docker desktop restart` — at most once per -DockerRestartCooldownMinutes,
    because it restarts every container on the host, not just gpu-ffmpeg.

    Note: this will also revive a container an operator stopped by hand. If you
    want gpu-ffmpeg to stay stopped, disable the scheduled task first.
#>
[CmdletBinding()]
param(
    [string]$Service = "gpu-ffmpeg",
    [string]$ComposeFile,
    [string]$LogPath,
    [int]$DockerRestartCooldownMinutes = 60,
    [switch]$NoDockerRestart
)

# Native commands (docker) report failure through $LASTEXITCODE and write
# progress to stderr; with ErrorActionPreference=Stop PowerShell 5.1 would treat
# that stderr as a terminating error. Keep it non-terminating and check codes.
$ErrorActionPreference = "Continue"
$RepoRoot = Split-Path -Parent $PSScriptRoot
if (-not $ComposeFile) { $ComposeFile = Join-Path $RepoRoot "docker-compose.yml" }
if (-not $LogPath) { $LogPath = Join-Path $RepoRoot "data\gpu_watchdog.log" }

function Write-WatchdogLog([string]$Message) {
    $line = "{0} {1}" -f (Get-Date).ToString("o"), $Message
    try {
        $dir = Split-Path -Parent $LogPath
        if ($dir -and -not (Test-Path -LiteralPath $dir)) {
            New-Item -ItemType Directory -Path $dir -Force | Out-Null
        }
        Add-Content -LiteralPath $LogPath -Value $line
    } catch {
        # A logging failure must never break the recovery attempt.
    }
}

# Single-instance lock. The .vbs launcher does not wait for this script, so
# Task Scheduler can start a new run while a Docker Desktop restart (which can
# take > 5 min) is still in progress; that run would misreport "docker
# unreachable" or force-recreate the container during the grace period. Hold
# an exclusive handle for the whole run: the OS releases it when the process
# exits, so a crash can never leave a stale lock.
$StateDir = Split-Path -Parent $LogPath
if ($StateDir -and -not (Test-Path -LiteralPath $StateDir)) {
    New-Item -ItemType Directory -Path $StateDir -Force | Out-Null
}
try {
    $script:InstanceLock = [System.IO.File]::Open(
        (Join-Path $StateDir "gpu_watchdog.lock"),
        [System.IO.FileMode]::OpenOrCreate,
        [System.IO.FileAccess]::ReadWrite,
        [System.IO.FileShare]::None
    )
} catch {
    # Another run is active; it owns recovery.
    exit 0
}

$StatePath = Join-Path $StateDir "gpu_watchdog.docker-restart"
# Signature of a stale Docker Desktop CDI spec (see .DESCRIPTION).
$StaleCdiPattern = "failed to fulfil mount request.*/usr/lib/wsl/drivers/"

# Returns $null when the service is fine, otherwise @{ Reason; Error; Fatal }.
function Get-ServiceProblem {
    # Resolve the container id from compose so a project/service rename cannot
    # desync the watchdog from the real container name. Capture output before
    # filtering: piping a native command straight into Select-Object -First can
    # close the pipeline early and report a bogus non-zero exit code.
    $psOutput = & docker compose -f $ComposeFile ps -a -q $Service 2>$null
    $psExit = $LASTEXITCODE
    $container = ($psOutput | Where-Object { $_ } | Select-Object -First 1)
    if ($psExit -ne 0) {
        return @{ Reason = "docker compose ps failed (exit $psExit)"; Error = ""; Fatal = $true }
    }
    if (-not $container) {
        return @{ Reason = "container not found"; Error = ""; Fatal = $false }
    }
    $state = & docker inspect -f "{{.State.Running}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}|{{.State.Error}}" $container 2>$null
    $inspectExit = $LASTEXITCODE
    $state = ($state | Where-Object { $_ } | Select-Object -First 1)
    if ($inspectExit -ne 0 -or -not $state) {
        return @{ Reason = "docker inspect failed"; Error = ""; Fatal = $false }
    }
    $parts = $state.Split("|", 3)
    $stateError = if ($parts.Length -ge 3) { $parts[2] } else { "" }
    if ($parts[0] -ne "true") { return @{ Reason = "not running"; Error = $stateError; Fatal = $false } }
    if ($parts[1] -eq "unhealthy") { return @{ Reason = "unhealthy"; Error = $stateError; Fatal = $false } }
    if ($stateError) { return @{ Reason = "state error: $stateError"; Error = $stateError; Fatal = $false } }
    return $null
}

function Invoke-Recreate {
    Write-WatchdogLog "running docker compose up -d --force-recreate $Service"
    $output = & docker compose -f $ComposeFile up -d --force-recreate $Service 2>&1
    $code = $LASTEXITCODE
    $text = ($output | ForEach-Object { "$_" }) -join " "
    Write-WatchdogLog "recovery exit=${code} output: $text"
    return @{ Code = $code; Output = $text }
}

function Test-DockerRestartAllowed {
    if ($NoDockerRestart) { return $false }
    if (-not (Test-Path -LiteralPath $StatePath)) { return $true }
    try {
        $raw = (Get-Content -LiteralPath $StatePath -Raw).Trim()
        $last = [DateTime]::Parse($raw, [Globalization.CultureInfo]::InvariantCulture, [Globalization.DateTimeStyles]::RoundtripKind)
    } catch {
        return $true
    }
    return ((Get-Date) - $last).TotalMinutes -ge $DockerRestartCooldownMinutes
}

# Restart Docker Desktop and wait for the engine; returns $true when it is up.
function Restart-DockerDesktop {
    # Record the attempt first so a restart that hangs or fails still counts
    # toward the cooldown.
    try { Set-Content -LiteralPath $StatePath -Value (Get-Date).ToString("o") } catch { }
    Write-WatchdogLog "stale NVIDIA CDI spec detected; running docker desktop restart"
    $output = & docker desktop restart 2>&1
    $code = $LASTEXITCODE
    Write-WatchdogLog ("docker desktop restart exit=${code} output: " + (($output | ForEach-Object { "$_" }) -join " "))
    if ($code -ne 0) { return $false }
    for ($i = 0; $i -lt 60; $i++) {
        Start-Sleep -Seconds 5
        & docker info --format "{{.ServerVersion}}" 2>$null | Out-Null
        if ($LASTEXITCODE -eq 0) { return $true }
    }
    Write-WatchdogLog "docker engine not reachable 5 min after restart"
    return $false
}

$problem = Get-ServiceProblem
# Docker unreachable (e.g. Docker Desktop not started): log the transition
# once, not every 5-minute run, and log again when it comes back.
$DockerDownPath = Join-Path (Split-Path -Parent $LogPath) "gpu_watchdog.docker-down"
if ($problem -and $problem.Fatal) {
    if (-not (Test-Path -LiteralPath $DockerDownPath)) {
        Write-WatchdogLog "$($problem.Reason); docker unreachable, will log again when it is back"
        try { Set-Content -LiteralPath $DockerDownPath -Value (Get-Date).ToString("o") } catch { }
    }
    exit 0
}
if (Test-Path -LiteralPath $DockerDownPath) {
    Remove-Item -LiteralPath $DockerDownPath -ErrorAction SilentlyContinue
    Write-WatchdogLog "docker reachable again"
}
if (-not $problem) { exit 0 }

Write-WatchdogLog "recovering $Service ($($problem.Reason))"
$staleCdi = $problem.Error -match $StaleCdiPattern
if (-not $staleCdi) {
    $result = Invoke-Recreate
    if ($result.Code -eq 0) { exit 0 }
    $staleCdi = $result.Output -match $StaleCdiPattern
}
if (-not $staleCdi) { exit 0 }

if (-not (Test-DockerRestartAllowed)) {
    Write-WatchdogLog "stale NVIDIA CDI spec detected but Docker Desktop restart skipped (disabled or within ${DockerRestartCooldownMinutes} min cooldown)"
    exit 0
}
if (-not (Restart-DockerDesktop)) { exit 0 }

# The engine restarts gpu-ffmpeg itself (restart: unless-stopped); give it a
# moment and only recreate if it did not come back, so a job it already picked
# up is not killed.
Start-Sleep -Seconds 30
$problem = Get-ServiceProblem
if (-not $problem) {
    Write-WatchdogLog "$Service running after Docker Desktop restart"
    exit 0
}
Write-WatchdogLog "$Service still down after Docker Desktop restart ($($problem.Reason))"
Invoke-Recreate | Out-Null
exit 0
