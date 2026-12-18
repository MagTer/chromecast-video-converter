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
    decision to the next run. It is idempotent, and cheap while gpu-ffmpeg is
    fine: one `docker compose ps` and normally one `docker inspect` per run (up
    to three attempts on failure). It acts only when something is wrong. State
    changes (Docker unreachable or back, a compose error and its end, unhealthy,
    a Docker Desktop restart becoming blocked) are logged once; each recovery
    attempt is logged when it runs, so a container that cannot be recreated
    logs its failed attempt on every run. Every docker call has a timeout, and
    so does reading its output, so a wedged engine cannot hang a run and leave
    the lock held. A failing `docker compose ps` while the engine answers
    (broken compose file, wrong -ComposeFile) is logged as such, once per
    distinct error and again when it clears. A run that cannot take its
    single-instance lock for any reason other than another run holding it logs
    why, as long as the log file itself can be written. It always exits 0 so
    the scheduled task never reports a failure.

    Recreating the container does not help when Docker Desktop's generated CDI
    spec (/var/run/cdi/nvidia.yaml inside its VM) is stale: after a host NVIDIA
    driver update it still points at the previous driver-store folder under
    /usr/lib/wsl/drivers, so every create fails with "failed to fulfil mount
    request: open /usr/lib/wsl/drivers/...: no such file or directory"
    (observed 2026-12-13, down 3 days). Only a Docker Desktop restart
    regenerates the spec. Docker keeps that error on the container until it is
    recreated, so on that signature the watchdog first tries a quiet recreate,
    and only if the create still fails on the stale spec runs
    `docker desktop restart` — at most once per -DockerRestartCooldownMinutes,
    because it restarts every container on the host, not just gpu-ffmpeg. After
    -MaxDockerRestarts (default 3) restarts that did not bring gpu-ffmpeg back
    it stops restarting Docker Desktop, but every run still tries the quiet
    recreate. Each blocked state (disabled, cooldown, capped) is logged once
    when it begins, not on every run. The count resets when a run finds the
    service healthy, or when data/gpu_watchdog.docker-restart is deleted.

    When Docker itself does not answer and Docker Desktop is not running at all
    (no com.docker.backend process: it was quit, crashed or was killed, as on
    2026-12-18 when the whole stack stayed down for an hour), the watchdog runs
    `docker desktop start` on every such run, and logs each attempt and its
    result. The engine then starts the containers itself (`restart:
    unless-stopped`) and the next run checks gpu-ffmpeg. It does not start a
    Docker Desktop whose backend process exists (still starting, or wedged).
    -NoDockerStart turns this off, for a host where Docker Desktop is quit on
    purpose or deliberately not started at logon (otherwise it is started
    within one task interval of logging on). -DockerBackendProcess names the
    process whose absence means "not running" (default com.docker.backend); a
    trailing ".exe" is dropped, because Get-Process matches names without it.
    Known limits: a run that lands between Docker Desktop's front-end starting
    and its backend process appearing starts it once more; a run can start a
    Docker Desktop that is quit for its own update or between the steps of a
    manual `wsl --shutdown` fix; and if the started Docker Desktop keeps the
    CLI's output open, the attempt is logged as "exit=-1 ... output still open
    15 s after exit" although the start worked.

    Flags reach the script through the launcher: the scheduled task can run
    `wscript //B gpu_watchdog.vbs -NoDockerRestart`, for example.

    Note: this will also revive a container an operator stopped by hand, and
    start a Docker Desktop that was quit by hand. If you want gpu-ffmpeg to
    stay stopped, disable the scheduled task first; if only Docker Desktop
    should stay quit, pass -NoDockerStart.
#>
[CmdletBinding()]
param(
    [string]$Service = "gpu-ffmpeg",
    [string]$ComposeFile,
    [string]$LogPath,
    [int]$DockerRestartCooldownMinutes = 60,
    [int]$MaxDockerRestarts = 3,
    [int]$UnhealthyGraceMinutes = 180,
    [switch]$NoDockerRestart,
    [switch]$NoDockerStart,
    # Process whose absence means Docker Desktop is not running.
    [string]$DockerBackendProcess = "com.docker.backend"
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

# Every docker call is bounded. A wedged engine can make the CLI block forever,
# and a run stuck in a call would keep holding the lock, so every later run
# would exit silently and nothing would recover gpu-ffmpeg. The longest run
# (Docker Desktop restart path, every call at its timeout) is about 40 minutes;
# `docker desktop start` shares the restart's 10-minute timeout.
$DockerQueryTimeoutSec = 60
$DockerRecreateTimeoutSec = 300
$DockerRestartTimeoutSec = 600

# Runs the docker CLI with a timeout. Returns @{ Code; TimedOut; Out; Err;
# Summary }: Out and Err are non-empty lines, Code is -1 on a timeout or a
# failed start, and Summary reads "failed (exit N)" or "timed out after N s".
function Invoke-DockerCli([string[]]$DockerArgs, [int]$TimeoutSec) {
    # Docker Desktop may run as a child of `docker desktop restart` or `start`:
    # on a timeout kill only that CLI, never the engine it may have started.
    $killTree = $DockerArgs[0] -ne "desktop"
    $cmd = Get-Command docker -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $cmd) {
        return @{ Code = -1; TimedOut = $false; Out = @(); Err = @("docker CLI not found"); Summary = "failed (docker CLI not found)" }
    }
    # Windows command-line quoting for the arguments (paths, Go templates).
    $quoted = ($DockerArgs | ForEach-Object {
            if ($_ -eq "" -or $_ -match '[\s"]') { '"' + (($_ -replace '(\\*)"', '$1$1\"') -replace '(\\+)$', '$1$1') + '"' } else { $_ }
        }) -join " "
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    if ($cmd.Source -match '\.(cmd|bat)$') {
        $psi.FileName = $env:ComSpec
        $psi.Arguments = '/d /s /c ""' + $cmd.Source + '" ' + $quoted + '"'
    } else {
        $psi.FileName = $cmd.Source
        $psi.Arguments = $quoted
    }
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
    $psi.StandardErrorEncoding = [System.Text.Encoding]::UTF8
    try {
        $proc = [System.Diagnostics.Process]::Start($psi)
    } catch {
        return @{ Code = -1; TimedOut = $false; Out = @(); Err = @($_.Exception.Message); Summary = "failed ($($_.Exception.Message))" }
    }
    $outTask = $proc.StandardOutput.ReadToEndAsync()
    $errTask = $proc.StandardError.ReadToEndAsync()
    if (-not $proc.WaitForExit($TimeoutSec * 1000)) {
        # `docker compose` runs as a child plugin process: end the whole tree.
        if ($killTree) { & taskkill.exe /T /F /PID $proc.Id 2>$null | Out-Null } else { try { $proc.Kill() } catch { } }
        return @{ Code = -1; TimedOut = $true; Out = @(); Err = @(); Summary = "timed out after $TimeoutSec s" }
    }
    # The CLI has exited, but a descendant that inherited its output pipes can
    # keep them open: bound the drain too, and treat a stuck one as a timeout
    # (half-read output must not be mistaken for an answer).
    if (-not [System.Threading.Tasks.Task]::WaitAll(@($outTask, $errTask), 15000)) {
        return @{ Code = -1; TimedOut = $true; Out = @(); Err = @(); Summary = "output still open 15 s after exit" }
    }
    $code = $proc.ExitCode
    $out = @($outTask.Result -split "`r?`n" | Where-Object { $_.Trim() })
    $err = @($errTask.Result -split "`r?`n" | Where-Object { $_.Trim() })
    return @{ Code = $code; TimedOut = $false; Out = $out; Err = $err; Summary = "failed (exit $code)" }
}

# Returns $null when the service is fine, otherwise @{ Reason; Error; Fatal }.
# Pending marks a state that is not conclusive yet (health still "starting", or
# a docker inspect that kept failing): such a run changes nothing.
function Get-ServiceProblem {
    # Resolve the container id from compose so a project/service rename cannot
    # desync the watchdog from the real container name.
    $psArgs = @("compose", "-f", $ComposeFile, "ps", "-a", "-q", $Service)
    $ps = Invoke-DockerCli $psArgs $DockerQueryTimeoutSec
    if ($ps.Code -ne 0) {
        # compose ps also fails on a broken compose file or a missing
        # -ComposeFile; only call Docker unreachable when the engine is.
        $info = Invoke-DockerCli @("info", "--format", "{{.ServerVersion}}") $DockerQueryTimeoutSec
        if ($info.Code -ne 0) {
            return @{ Reason = "docker compose ps $($ps.Summary)"; Error = ""; Fatal = $true; Kind = "docker-down" }
        }
        # The engine answers now, but it may only just have come up (Docker
        # Desktop starting): ask compose once more before blaming the file.
        $ps = Invoke-DockerCli $psArgs $DockerQueryTimeoutSec
        if ($ps.TimedOut) {
            # Not a file problem: the engine answers `info` but hangs on compose.
            return @{ Reason = "docker compose ps $($ps.Summary) although docker info answered"; Error = ""; Fatal = $true; Kind = "docker-down" }
        }
        if ($ps.Code -ne 0) {
            # Drop the time="..." prefix compose puts on non-TTY log lines so
            # the same error compares equal across runs and is logged once.
            $stderr = ($ps.Err | ForEach-Object { ($_ -replace '^time="[^"]*"\s*', '').Trim() } | Where-Object { $_ }) -join " "
            $reason = "docker compose ps $($ps.Summary)"
            if ($stderr) { $reason += ": $stderr" }
            return @{ Reason = $reason.Trim(); Error = ""; Fatal = $true; Kind = "compose-error" }
        }
    }
    $container = ($ps.Out | Select-Object -First 1)
    if (-not $container) {
        return @{ Reason = "container not found"; Error = ""; Fatal = $false }
    }
    # A single failed inspect (engine busy, container being replaced) must not
    # trigger a recreate that would kill a running encode: retry, then leave
    # the decision to the next run.
    $state = $null
    for ($try = 0; $try -lt 3 -and -not $state; $try++) {
        if ($try -gt 0) { Start-Sleep -Seconds 5 }
        $inspect = Invoke-DockerCli @("inspect", "-f", "{{.State.Running}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}|{{.State.StartedAt}}|{{.State.Error}}", $container) $DockerQueryTimeoutSec
        if ($inspect.Code -eq 0) { $state = ($inspect.Out | Select-Object -First 1) }
    }
    if (-not $state) {
        return @{ Reason = "docker inspect failed"; Error = ""; Fatal = $false; Pending = $true }
    }
    # State.Error goes last: it is free text and may contain "|".
    $parts = $state.Split("|", 4)
    $startedAt = if ($parts.Length -ge 3) { $parts[2] } else { "" }
    $stateError = if ($parts.Length -ge 4) { $parts[3] } else { "" }
    if ($parts[0] -ne "true") { return @{ Reason = "not running"; Error = $stateError; Fatal = $false } }
    if ($parts[1] -eq "starting") { return @{ Reason = "health starting"; Error = $stateError; Fatal = $false; Pending = $true } }
    if ($parts[1] -eq "unhealthy") { return @{ Reason = "unhealthy"; Error = $stateError; Fatal = $false; Unhealthy = $true; StartedAt = $startedAt } }
    # Running and not unhealthy is fine, even with a leftover State.Error: a
    # recreate here would kill an encode without any grace period.
    return $null
}

# -Quiet logs nothing and leaves logging to the caller, so a recreate tried on
# every run while a stale CDI spec blocks it does not write lines each time.
function Invoke-Recreate([switch]$Quiet) {
    if (-not $Quiet) { Write-WatchdogLog "running docker compose up -d --force-recreate $Service" }
    $run = Invoke-DockerCli @("compose", "-f", $ComposeFile, "up", "-d", "--force-recreate", $Service) $DockerRecreateTimeoutSec
    $code = $run.Code
    $text = (@($run.Out) + @($run.Err)) -join " "
    if ($run.TimedOut) { $text = "$($run.Summary) $text".Trim() }
    if (-not $Quiet) { Write-WatchdogLog "recovery exit=${code} output: $text" }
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
    $run = Invoke-DockerCli @("desktop", "restart") $DockerRestartTimeoutSec
    $code = $run.Code
    $text = (@($run.Out) + @($run.Err)) -join " "
    if ($run.TimedOut) { $text = "$($run.Summary) $text".Trim() }
    Write-WatchdogLog "docker desktop restart exit=${code} output: $text"
    if ($code -ne 0) { return $false }
    $deadline = (Get-Date).AddMinutes(5)
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Seconds 5
        if ((Invoke-DockerCli @("info", "--format", "{{.ServerVersion}}") 15).Code -eq 0) { return $true }
    }
    Write-WatchdogLog "docker engine not reachable 5 min after restart"
    return $false
}

# Docker does not answer: start Docker Desktop when it is not running at all.
# A backend process that exists means it is starting or wedged; starting it
# again would not help, so that case is left alone. The engine brings the
# containers back itself (restart: unless-stopped); the next run checks them.
function Start-DockerDesktopIfStopped {
    if ($NoDockerStart) { return }
    # Without the CLI there is nothing to start it with.
    if (-not (Get-Command docker -CommandType Application -ErrorAction SilentlyContinue)) { return }
    if (Get-Process -Name $DockerBackendProcess -ErrorAction SilentlyContinue) { return }
    Write-WatchdogLog "Docker Desktop is not running (no $DockerBackendProcess process); running docker desktop start"
    $run = Invoke-DockerCli @("desktop", "start") $DockerRestartTimeoutSec
    $text = (@($run.Out) + @($run.Err)) -join " "
    if ($run.TimedOut) { $text = "$($run.Summary) $text".Trim() }
    Write-WatchdogLog "docker desktop start exit=$($run.Code) output: $text"
}

# Get-Process matches process names without the extension: accept the name as
# Task Manager shows it, so "com.docker.backend.exe" does not mean "never
# running" and a start on every run.
$DockerBackendProcess = $DockerBackendProcess -replace '\.exe$', ''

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
            $lastError = (Get-Content -LiteralPath $ComposeErrorPath -Raw -Encoding UTF8)
            if ($lastError) { $lastError = $lastError.Trim() }
        }
        if ($lastError -ne $problem.Reason) {
            Write-WatchdogLog "$($problem.Reason); docker is reachable, so check $ComposeFile; cannot recover $Service until it parses, will log again when it does"
            try { Set-Content -LiteralPath $ComposeErrorPath -Value $problem.Reason -Encoding UTF8 } catch { }
        }
        exit 0
    }
    if (-not (Test-Path -LiteralPath $DockerDownPath)) {
        Write-WatchdogLog "$($problem.Reason); docker not responding, will log again when it is back"
        try { Set-Content -LiteralPath $DockerDownPath -Value (Get-Date).ToString("o") } catch { }
    }
    Start-DockerDesktopIfStopped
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
    # The marker holds when this episode was first seen and the container's
    # StartedAt then. A restart in between (which a run may never see as
    # health "starting") changes StartedAt and so starts a new grace period.
    $since = $null
    if (Test-Path -LiteralPath $UnhealthyPath) {
        try {
            $lines = @(Get-Content -LiteralPath $UnhealthyPath -Encoding UTF8)
            $markedStart = if ($lines.Length -ge 2) { $lines[1].Trim() } else { "" }
            if ($markedStart -eq $problem.StartedAt) {
                $since = [DateTime]::Parse($lines[0].Trim(), [Globalization.CultureInfo]::InvariantCulture, [Globalization.DateTimeStyles]::RoundtripKind)
            } else {
                Write-WatchdogLog "$Service restarted since it was last seen unhealthy; unhealthy grace timer reset"
            }
        } catch { }
    }
    if (-not $since) {
        try { Set-Content -LiteralPath $UnhealthyPath -Value @((Get-Date).ToString("o"), $problem.StartedAt) -Encoding UTF8 } catch { }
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
    # The stale-CDI error is the container's last State.Error and Docker keeps
    # it until the container is recreated, also after the spec was regenerated
    # (a Docker Desktop restart that failed or whose result was inconclusive,
    # or one done by hand). Try a recreate first; restart Docker Desktop only
    # if the create still fails on the stale spec. Quiet, so a blocked restart
    # still logs once and not on every run.
    $result = Invoke-Recreate -Quiet
    if ($result.Code -eq 0) {
        Write-WatchdogLog "recovered $Service with a recreate; its stale NVIDIA CDI error was outdated"
        exit 0
    }
    if ($result.Output -notmatch $StaleCdiPattern) {
        Write-WatchdogLog "recovering $Service ($($problem.Reason)): recreate failed exit=$($result.Code) output: $($result.Output)"
        exit 0
    }
    $restartState = Exit-IfRestartBlocked
    Write-WatchdogLog "recovering $Service ($($problem.Reason)); a recreate still fails on the stale spec"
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
if ($problem.Pending -or $problem.Fatal) {
    # Not conclusive (inspect kept failing, health still starting, or compose
    # not answering while the engine settles): do not call it running and do
    # not recreate against an engine that may not be ready; the next run decides.
    Write-WatchdogLog "$Service state inconclusive after Docker Desktop restart ($($problem.Reason)); next run decides"
    exit 0
}
Write-WatchdogLog "$Service still down after Docker Desktop restart ($($problem.Reason))"
Invoke-Recreate | Out-Null
exit 0
