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
    container is missing or stopped. A running but *unhealthy* container is
    left alone: the worker itself exits between jobs after sustained GPU-probe
    failures, and recreating it would kill an encode that may well survive a
    flaky probe. Only if it stays unhealthy longer than -UnhealthyGraceMinutes
    (default 180, beyond the 2 h GPU_FFMPEG_TIMEOUT) is it recreated as a last
    resort. A run that cannot decide (health still "starting", or
    `docker inspect` failing three times in a row) does nothing and leaves the
    decision to the next run. It is idempotent and cheap:
    one `docker compose ps` and normally one `docker inspect` per run (up to
    three attempts on failure). It acts only when something is wrong, and logs
    only actions and state changes (problem found, unhealthy, recovered, Docker
    unreachable or back, a restart becoming blocked), each once. If Docker itself is unreachable (e.g.
    Docker Desktop not started) it logs that once and again when Docker is back,
    not on every run. A failing `docker compose ps` while the engine answers
    (broken compose file, wrong -ComposeFile) is logged as such, once per
    distinct error and again when it clears. A run that cannot take its
    single-instance lock for any reason other than another run holding it logs
    why. It always exits 0 so the scheduled task never reports a failure.

    Recreating the container does not help when Docker Desktop's generated CDI
    spec (/var/run/cdi/nvidia.yaml inside its VM) is stale: after a host NVIDIA
    driver update it still points at the previous driver-store folder under
    /usr/lib/wsl/drivers, so every create fails with "failed to fulfil mount
    request: open /usr/lib/wsl/drivers/...: no such file or directory"
    (observed 2026-12-13, down 3 days). Only a Docker Desktop restart
    regenerates the spec, so on that signature the watchdog runs
    `docker desktop restart` — at most once per -DockerRestartCooldownMinutes,
    because it restarts every container on the host, not just gpu-ffmpeg. After
    -MaxDockerRestarts (default 3) restarts that did not bring gpu-ffmpeg back
    it stops trying. Each blocked state (disabled, cooldown, capped) is logged once
    when it begins, not on every run. The count resets when a run finds the
    service healthy, or when data/gpu_watchdog.docker-restart is deleted.

    Note: this will also revive a container an operator stopped by hand. If you
    want gpu-ffmpeg to stay stopped, disable the scheduled task first.
#>
[CmdletBinding()]
param(
    [string]$Service = "gpu-ffmpeg",
    [string]$ComposeFile,
    [string]$LogPath,
    [int]$DockerRestartCooldownMinutes = 60,
    [int]$MaxDockerRestarts = 3,
    [int]$UnhealthyGraceMinutes = 180,
    [switch]$NoDockerRestart
)

# Native commands (docker) report failure through $LASTEXITCODE and write
# progress to stderr; with ErrorActionPreference=Stop PowerShell 5.1 would treat
# that stderr as a terminating error. Keep it non-terminating and check codes.
$ErrorActionPreference = "Continue"
$RepoRoot = Split-Path -Parent $PSScriptRoot
if (-not $ComposeFile) { $ComposeFile = Join-Path $RepoRoot "docker-compose.yml" }
if (-not $LogPath) { $LogPath = Join-Path $RepoRoot "data\gpu_watchdog.log" }
# Resolve a relative -LogPath (even a bare file name) against the current
# location, so the state directory derived from it is never empty.
$LogPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($LogPath)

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
    $base = $_.Exception.GetBaseException()
    # ERROR_SHARING_VIOLATION (32): another run holds the lock and owns recovery.
    if ($base -is [System.IO.IOException] -and ($base.HResult -band 0xFFFF) -eq 32) {
        exit 0
    }
    # Anything else (unwritable state directory, bad path) would otherwise stop
    # every run silently; say why, then skip this run.
    Write-WatchdogLog "cannot take the single-instance lock in ${StateDir}: $($base.Message); skipping this run"
    exit 0
}

$StatePath = Join-Path $StateDir "gpu_watchdog.docker-restart"
# Signature of a stale Docker Desktop CDI spec (see .DESCRIPTION).
$StaleCdiPattern = "failed to fulfil mount request.*/usr/lib/wsl/drivers/"

# Returns $null when the service is fine, otherwise @{ Reason; Error; Fatal }.
# Pending marks a state that is not conclusive yet (health still "starting", or
# a docker inspect that kept failing): such a run changes nothing.
function Get-ServiceProblem {
    # Resolve the container id from compose so a project/service rename cannot
    # desync the watchdog from the real container name. Capture output before
    # filtering: piping a native command straight into Select-Object -First can
    # close the pipeline early and report a bogus non-zero exit code.
    $psOutput = & docker compose -f $ComposeFile ps -a -q $Service 2>&1
    $psExit = $LASTEXITCODE
    if ($psExit -ne 0) {
        # compose ps also fails on a broken compose file or a missing
        # -ComposeFile; only call Docker unreachable when the engine is.
        & docker info --format "{{.ServerVersion}}" 2>$null | Out-Null
        if ($LASTEXITCODE -ne 0) {
            return @{ Reason = "docker compose ps failed (exit $psExit)"; Error = ""; Fatal = $true; Kind = "docker-down" }
        }
        # The engine answers now, but it may only just have come up (Docker
        # Desktop starting): ask compose once more before blaming the file.
        $psOutput = & docker compose -f $ComposeFile ps -a -q $Service 2>&1
        $psExit = $LASTEXITCODE
        if ($psExit -ne 0) {
            # Drop the time="..." prefix compose puts on non-TTY log lines so
            # the same error compares equal across runs and is logged once.
            $stderr = ($psOutput | Where-Object { $_ -is [System.Management.Automation.ErrorRecord] } | ForEach-Object { ("$_" -replace '^time="[^"]*"\s*', '').Trim() } | Where-Object { $_ }) -join " "
            return @{ Reason = "docker compose ps failed (exit $psExit): $stderr"; Error = ""; Fatal = $true; Kind = "compose-error" }
        }
    }
    $container = ($psOutput | Where-Object { $_ -isnot [System.Management.Automation.ErrorRecord] -and "$_" } | Select-Object -First 1)
    if (-not $container) {
        return @{ Reason = "container not found"; Error = ""; Fatal = $false }
    }
    # A single failed inspect (engine busy, container being replaced) must not
    # trigger a recreate that would kill a running encode: retry, then leave
    # the decision to the next run.
    $state = $null
    for ($try = 0; $try -lt 3 -and -not $state; $try++) {
        if ($try -gt 0) { Start-Sleep -Seconds 5 }
        $out = & docker inspect -f "{{.State.Running}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}|{{.State.Error}}" $container 2>$null
        if ($LASTEXITCODE -eq 0) { $state = ($out | Where-Object { $_ } | Select-Object -First 1) }
    }
    if (-not $state) {
        return @{ Reason = "docker inspect failed"; Error = ""; Fatal = $false; Pending = $true }
    }
    $parts = $state.Split("|", 3)
    $stateError = if ($parts.Length -ge 3) { $parts[2] } else { "" }
    if ($parts[0] -ne "true") { return @{ Reason = "not running"; Error = $stateError; Fatal = $false } }
    if ($parts[1] -eq "starting") { return @{ Reason = "health starting"; Error = $stateError; Fatal = $false; Pending = $true } }
    if ($parts[1] -eq "unhealthy") { return @{ Reason = "unhealthy"; Error = $stateError; Fatal = $false; Unhealthy = $true } }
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

# Docker Desktop restart state: last attempt, consecutive attempts that did not
# bring the service back, and whether the give-up was already logged.
function Get-RestartState {
    $state = @{ Last = $null; Attempts = 0; BlockLogged = "" }
    if (-not (Test-Path -LiteralPath $StatePath)) { return $state }
    try {
        $json = Get-Content -LiteralPath $StatePath -Raw | ConvertFrom-Json
        if ($json.last) {
            $state.Last = [DateTime]::Parse($json.last, [Globalization.CultureInfo]::InvariantCulture, [Globalization.DateTimeStyles]::RoundtripKind)
        }
        $state.Attempts = [int]$json.attempts
        if ($json.blockLogged) { $state.BlockLogged = [string]$json.blockLogged }
    } catch { }
    return $state
}

function Save-RestartState($State) {
    $json = @{
        last = if ($State.Last) { $State.Last.ToString("o") } else { $null }
        attempts = $State.Attempts
        blockLogged = $State.BlockLogged
    } | ConvertTo-Json -Compress
    try { Set-Content -LiteralPath $StatePath -Value $json } catch { }
}

# Returns $null when a restart may run now, otherwise @{ Kind; Message }.
function Get-DockerRestartBlock($State) {
    if ($NoDockerRestart) {
        return @{ Kind = "disabled"; Message = "disabled with -NoDockerRestart" }
    }
    if ($State.Attempts -ge $MaxDockerRestarts) {
        return @{ Kind = "gaveup"; Message = "gave up after $($State.Attempts) restarts that did not help; delete $StatePath to retry" }
    }
    if ($State.Last -and ((Get-Date) - $State.Last).TotalMinutes -lt $DockerRestartCooldownMinutes) {
        return @{ Kind = "cooldown"; Message = "within ${DockerRestartCooldownMinutes} min cooldown; will retry after it" }
    }
    return $null
}

# Restart Docker Desktop and wait for the engine; returns $true when it is up.
function Restart-DockerDesktop($State) {
    # Record the attempt first so a restart that hangs or fails still counts
    # toward the cooldown and the attempt cap.
    $State.Last = Get-Date
    $State.Attempts += 1
    Save-RestartState $State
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
$DockerDownPath = Join-Path $StateDir "gpu_watchdog.docker-down"
# A compose error (broken docker-compose.yml, wrong -ComposeFile) with a
# reachable engine: log each distinct error once and again when it clears.
$ComposeErrorPath = Join-Path $StateDir "gpu_watchdog.compose-error"
if ($problem -and $problem.Fatal) {
    if ($problem.Kind -eq "compose-error") {
        if (Test-Path -LiteralPath $DockerDownPath) {
            Remove-Item -LiteralPath $DockerDownPath -ErrorAction SilentlyContinue
            Write-WatchdogLog "docker reachable again"
        }
        $lastError = $null
        if (Test-Path -LiteralPath $ComposeErrorPath) {
            $lastError = (Get-Content -LiteralPath $ComposeErrorPath -Raw)
            if ($lastError) { $lastError = $lastError.Trim() }
        }
        if ($lastError -ne $problem.Reason) {
            Write-WatchdogLog "$($problem.Reason); docker is reachable, so check $ComposeFile; cannot recover $Service until it parses, will log again when it does"
            try { Set-Content -LiteralPath $ComposeErrorPath -Value $problem.Reason } catch { }
        }
        exit 0
    }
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
if (Test-Path -LiteralPath $ComposeErrorPath) {
    Remove-Item -LiteralPath $ComposeErrorPath -ErrorAction SilentlyContinue
    Write-WatchdogLog "docker compose ps works again ($ComposeFile)"
}
$UnhealthyPath = Join-Path $StateDir "gpu_watchdog.unhealthy"
# Not conclusive yet: neither recover nor declare it healthy; the next run
# decides.
if ($problem -and $problem.Pending) {
    # Health "starting" means the container was (re)started, so an earlier
    # unhealthy episode is over: its grace timer must not shorten the next one.
    if ($problem.Reason -eq "health starting" -and (Test-Path -LiteralPath $UnhealthyPath)) {
        Remove-Item -LiteralPath $UnhealthyPath -ErrorAction SilentlyContinue
        Write-WatchdogLog "$Service restarted (health starting); unhealthy grace timer reset"
    }
    exit 0
}
if (-not $problem -or -not $problem.Unhealthy) {
    if (Test-Path -LiteralPath $UnhealthyPath) {
        Remove-Item -LiteralPath $UnhealthyPath -ErrorAction SilentlyContinue
        if (-not $problem) { Write-WatchdogLog "$Service healthy again" }
    }
}
if (-not $problem) {
    # Healthy: clear the Docker Desktop restart count so a later, unrelated
    # stale spec gets a fresh set of attempts (the cooldown timestamp stays).
    $restartState = Get-RestartState
    if ($restartState.Attempts -gt 0 -or $restartState.BlockLogged) {
        $restartState.Attempts = 0
        $restartState.BlockLogged = ""
        Save-RestartState $restartState
    }
    exit 0
}

if ($problem.Unhealthy) {
    # Running but unhealthy: the worker exits by itself between jobs after
    # sustained GPU-probe failures, and a recreate now would kill an encode
    # that may survive a flaky probe. Recreate only after a long grace period.
    $since = $null
    if (Test-Path -LiteralPath $UnhealthyPath) {
        try {
            $since = [DateTime]::Parse((Get-Content -LiteralPath $UnhealthyPath -Raw).Trim(), [Globalization.CultureInfo]::InvariantCulture, [Globalization.DateTimeStyles]::RoundtripKind)
        } catch { }
    }
    if (-not $since) {
        try { Set-Content -LiteralPath $UnhealthyPath -Value (Get-Date).ToString("o") } catch { }
        Write-WatchdogLog "$Service unhealthy but running; leaving it to the worker's own exit (recreate after ${UnhealthyGraceMinutes} min)"
        exit 0
    }
    if (((Get-Date) - $since).TotalMinutes -lt $UnhealthyGraceMinutes) { exit 0 }
    Remove-Item -LiteralPath $UnhealthyPath -ErrorAction SilentlyContinue
}

# Stale CDI spec and the Docker Desktop restart is blocked (disabled, in
# cooldown, or capped): there is nothing to do this run. Log each kind of block
# once, when it starts, so a blocked state does not write lines every 5 minutes.
function Exit-IfRestartBlocked {
    $restartState = Get-RestartState
    $block = Get-DockerRestartBlock $restartState
    if (-not $block) { return $restartState }
    if ($restartState.BlockLogged -ne $block.Kind) {
        Write-WatchdogLog "$Service blocked by a stale NVIDIA CDI spec; Docker Desktop restart skipped: $($block.Message)"
        $restartState.BlockLogged = $block.Kind
        Save-RestartState $restartState
    }
    exit 0
}

$staleCdi = $problem.Error -match $StaleCdiPattern
if (-not $staleCdi) {
    Write-WatchdogLog "recovering $Service ($($problem.Reason))"
    $result = Invoke-Recreate
    if ($result.Code -eq 0) { exit 0 }
    $staleCdi = $result.Output -match $StaleCdiPattern
    if (-not $staleCdi) { exit 0 }
    $restartState = Exit-IfRestartBlocked
} else {
    $restartState = Exit-IfRestartBlocked
    Write-WatchdogLog "recovering $Service ($($problem.Reason))"
}
# A restart is about to run; the next block (cooldown) is new and gets logged.
$restartState.BlockLogged = ""
if (-not (Restart-DockerDesktop $restartState)) { exit 0 }

# The engine restarts gpu-ffmpeg itself (restart: unless-stopped); give it a
# moment and only recreate if it did not come back, so a job it already picked
# up is not killed.
Start-Sleep -Seconds 30
$problem = Get-ServiceProblem
if (-not $problem) {
    Write-WatchdogLog "$Service running after Docker Desktop restart"
    exit 0
}
if ($problem.Pending) {
    # Not conclusive (inspect kept failing / health still starting): do not
    # call it running and do not recreate; the next run decides.
    Write-WatchdogLog "$Service state inconclusive after Docker Desktop restart ($($problem.Reason)); next run decides"
    exit 0
}
Write-WatchdogLog "$Service still down after Docker Desktop restart ($($problem.Reason))"
Invoke-Recreate | Out-Null
exit 0
