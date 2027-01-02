# Configuration & Runtime Controls

Everything in this guide maps directly to code under `services/orchestrator/app`, `services/folder-watcher/app`, and `services/gpu-ffmpeg/app`. Use it as the single source of truth for what the stack actually supports.

## Media paths and `.env`

- Copy `.env.template` to `.env` and set `PATH_MOVIES` / `PATH_SERIES` to host directories.
- Compose mounts each path twice:
  - `/watch/<name>` — read-only mount that the watcher tails.
  - `/media/<name>` — read-only mount used by the orchestrator (library scans, log links) and the GPU worker (ffprobe/ffmpeg inputs and outputs).
- The orchestrator normalizes both prefixes via `resolve_media_path`, so API payloads and watcher events can use either prefix interchangeably. When responding, the API favors the `/media` prefix.

## Library and profile management

The config database (`config.db`) stores all runtime settings:

- `POST /api/libraries` accepts `{name, root, profile_id}`. The server trims empty names, enforces uniqueness, normalizes paths, forces `depth="max"`, and kicks off `reconcile_library` in the background.
- `PATCH /api/libraries/{name}` switches to a different profile. Only profile IDs that exist in `PROFILE_STORE` are accepted.
- `DELETE /api/libraries/{name}` removes the definition and marks every tracked entry for that library as `removed`.
- `POST /api/scan` runs a manual walk for either a specific library (`{"library":"movies"}`) or all libraries (empty body). Scans reuse the same dedupe logic as watcher events.

Profiles are edited via `/api/config/encoding` (or `/api/profiles` CRUD endpoints). FastAPI re-validates every field through `HardwareProfile` so only Chromecast-safe resolutions, FPS, bitrates, and AAC stereo settings can be saved. Each profile stores both GPU (NVENC) and CPU (fallback) blocks. CPU settings are currently only used when the retry pipeline falls through to CPU stages after an NVENC failure.

The built-in `chromecast` profile defaults to H.264 **Constrained Baseline @ L3.1** (`bframes 0`, `bufsize 10M`, max 1280x720@30). Baseline is the lowest common denominator across Chromecast generations: older receivers reject High-profile streams and force real transcoding on the media server, while baseline outputs are accepted as-is. Validation enforces the profile/level pairing (`baseline` forbids B-frames and adaptive B-frames) and the H.264 per-level decoder buffer (CPB) limits — e.g. bufsize above 10 Mbit at level 3.1 is rejected because NVENC refuses such encodes outright (3.1: 10 Mbit, 4.0: 14 Mbit, 4.1: 24 Mbit, 4.2: 34 Mbit).

The profile `resolution` is a bounding box, not a fixed output size: the GPU worker clamps both axes (never just one), preserves the aspect ratio, and never upscales a source that already fits. Sources are additionally hard-capped at 1920x1080 and 60 fps regardless of profile contents, since that is the Chromecast Gen 2/3 decoder limit. HDR/10-bit sources are tonemapped to 8-bit BT.709 (and tagged as such), and interlaced sources are deinterlaced (`bwdif`/`yadif`, GPU variants when available) before encoding.

## Queue controls

- `POST /api/queue/pause` and `/api/queue/resume` toggle the Redis flag the worker checks before dequeuing.
- `POST /api/jobs/clear` deletes completed/failed jobs from Redis. `POST /api/jobs/purge-inactive` removes deliveries that never advanced to `running`.
- `/api/queue/state` returns the current pause reason, queue depth, and worker telemetry summary.

Job state changes always follow this sequence:

1. Worker acquires a job via `/api/jobs/next`.
2. `sync_entry_from_job` updates the library row to `converting`.
3. Worker pushes `/api/jobs/{id}/status` events during the run (`running`, `completed`, or `failed`).
4. `record_job_history` persists each transition; `/api/history` lists the most recent entries.
5. Worker acknowledges the delivery with `/api/jobs/{id}/ack`.

Retries are automatic when `classify_ffmpeg_error` labels a failure as retryable and the job has remaining attempts. Pipelines progress from all-GPU to CPU decode/scale/encode if necessary.

## Library catalog & pagination

- `/api/library/entries` accepts `limit`, `offset`, `status`, and `library`.
- The endpoint returns a plain array of entries sorted by `updated_at` (no total count). The dashboard detects additional pages by comparing `items.length` to the requested limit.
- Each entry includes the normalized path, output path, status, last job ID, decode/scale/encode types, and `original_missing` flag.
- `POST /api/library/entries/{id}/reprocess` requeues a job (optionally forcing a new profile ID). The orchestrator rechecks whether the source still exists before enqueuing.
- `POST /api/library/entries/{id}/remove-original` deletes the source only when the converted output is present and non-zero. Errors return HTTP 409 with a descriptive message.

## Folder watcher knobs

Environment variables are read at import time inside `services/folder-watcher/app/watcher.py`:

| Variable | Default | Purpose |
| --- | --- | --- |
| `WATCH_ROOTS` | `movies:/watch/movies,series:/watch/series` | Comma-separated `<library>:<path>` list. Paths must match the container mounts. |
| `WATCH_POLLING` | `false` | When `true`, uses `PollingObserver` with `POLLING_INTERVAL` seconds between scans (better for WSL2/OSX bind mounts). |
| `EVENT_BUFFER_SECONDS` | `1` | Buffer window before sending collected events. `0` flushes immediately. |
| `EVENT_RETRY_ATTEMPTS` / `EVENT_RETRY_BACKOFF_SECONDS` | `5` / `2` | Exponential backoff strategy for POST `/api/events`. |
| `EVENT_SPOOL_FILE` | `/tmp/folder-watcher-spool.jsonl` | JSONL spool used whenever HTTP posting fails after retries. Replayed automatically on restart. |
| `EVENT_SPOOL_MAX_BYTES` | `10485760` | Emits a warning when the spool size exceeds this number of bytes (current implementation logs the warning but does not truncate automatically). |

Each queued event includes the library, absolute path, event type (`created`, `modified`, `deleted`), and optional size/timestamp metadata. Move events emit a synthetic `deleted` for the source and `created` for the destination.

## GPU worker configuration

Refer to `services/gpu-ffmpeg/app/worker.py` for authoritative behavior:

- `LOG_LEVEL` / `FFMPEG_LOG_LEVEL` adjust orchestrator-ingested logs and ffmpeg verbosity. The compose default is `INFO`; `DEBUG` is very chatty during encodes and should only be enabled temporarily. ffmpeg's per-tick progress lines (`frame=`, `fps=`, `speed=`, ...) are never shipped to the orchestrator regardless of level.
- `GPU_POLL_INTERVAL` (default `5s`) controls how often the worker polls for new jobs.
- `GPU_TELEMETRY_INTERVAL` (default `30`, seconds) controls how often the worker publishes GPU telemetry. Keep it at or below `45`: the orchestrator treats telemetry older than 90 s as a dead worker (the dashboard shows `worker offline` and the reaper fails its running job), and the worker logs a warning at startup when the value is higher.
- `GPU_UNAVAILABLE_RESTART_THRESHOLD` (default `3`, an integer >= 1; anything else falls back to `3` with an error in the log) is the number of consecutive failed GPU probes after which the worker exits. A probe fails unless `nvidia-smi` lists a GPU within 10 s: an `nvidia-smi` error (e.g. `Driver/library version mismatch` after a host driver update), a timeout, or an empty list all count, even when `/dev/nvidia*` nodes remain and the ffmpeg build lists NVENC. The ffmpeg capability listings describe the build, not the GPU, so they run until they succeed once and are then cached; a periodic probe is one `nvidia-smi` call. A probe still running after 25 s (e.g. `nvidia-smi` in uninterruptible sleep) also counts as failed, without stalling telemetry or the job loop; a check that arrives while a probe runs waits for that probe (up to 25 s from its own start) instead of starting another. The worker exits (once any in-flight job has finished; telemetry keeps flowing meanwhile so the dead-worker reaper does not fail it) so its `restart: unless-stopped` policy brings the container back with a fresh GPU device mapping. At the 30 s telemetry interval that is 60–90 s after the GPU disappears; probes that hang can add up to 25 s each (75 s at the default threshold), and an orchestrator that does not answer telemetry can delay it further. A GPU check at the start of a job that fails twice, 5 s apart (one flaky probe is tolerated), also fails that job and triggers the exit. A lost GPU can still fail two job attempts before the worker exits: the job in flight when it disappeared, and the next job it claims before the probe streak reaches the threshold (that job's pre-job check fails twice). Both go through the normal retry ladder, and because the worker takes the newest job first, the second attempt is often the first job's own retry, so one incident can move a job two steps down the ladder (to CPU decode). After any (re)start the worker claims no job until a telemetry probe has seen a working GPU, so a restart onto a host whose GPU is still gone fails no further jobs. On a host where the GPU never appears (no NVIDIA toolkit, wrong runtime) the worker therefore claims no jobs at all (verify and delete jobs wait too) and restarts every 60–90 s instead of idling with the GPU reported unavailable. This self-heals the case where a host driver/Docker update invalidates the `/dev/nvidia*` nodes of an already-running container (jobs would otherwise fail instantly with `GPU unavailable: nvidia-smi not installed`). The `gpu-ffmpeg` healthcheck runs `nvidia-smi -L`; it marks the container unhealthy in `docker ps` mainly while an in-flight job delays the exit (with hanging probes the exit can come after the three failed healthchecks, 120–180 s, so an idle worker can show unhealthy briefly too; the restart resets health to `starting`), otherwise the rising restart count is the visible sign. This relies on the restart actually succeeding: on 2026-10-22 the NVIDIA runtime hook segfaulted while Docker created the container, so `restart: unless-stopped` never brought it back and the worker stayed down ~18 h until a manual `docker compose up -d --force-recreate gpu-ffmpeg`. The healthcheck does not even report that state: it only runs inside a running container, so a container stuck in `Created` or `Exited` has no health status and only `docker ps -a` lists it. Nor does Docker restart a container that is merely unhealthy. The host-side watchdog below provides the external recovery.
- `GPU_FFPROBE_TIMEOUT`, `GPU_FFMPEG_TIMEOUT`, `GPU_FFMPEG_IDLE_TIMEOUT`, and `GPU_SUBTITLE_TIMEOUT` cap ffprobe, full encoding, no-progress windows, and per-subtitle extraction respectively (`0` disables a limit).
- After a successful encode the worker exports text subtitles (Swedish/English, plus untagged tracks) as `.srt` sidecar files next to the output. The subtitle stream(s) already embedded in the MP4 are skipped, so one track is not offered both muxed and as a sidecar (e.g. an embedded SDH track plus an identical `.srt`); distinct tracks such as a plain and an SDH variant each remain once. Exception: when a job finds the output already present and skips encoding, every Swedish, English or untagged text track is exported as a sidecar, because the worker cannot tell which tracks that existing MP4 embeds. Bitmap subtitles (PGS/VobSub) cannot be converted to text; when none of the source's subtitles survive (neither embedded nor as sidecars), the job message carries a warning and **originals are never deleted** — neither by `remove_original_after_success` nor by delete jobs.
- `JOB_VISIBILITY_TIMEOUT` must be at least as long as the longest expected encode so Redis does not redeliver an active job.
- `ORCHESTRATOR_URL` and `WORKER_ID` identify the worker in telemetry payloads and logs.
- `remove_original_after_success` is read from the `operational` block inside `/api/config`. When `true`, the worker deletes the source only after validating the output duration/size. Library-level removal via the API remains independent of this flag.
- Language selection currently favors Swedish audio/subtitles, then English. The preference list lives in `FFmpegBuilder.DEFAULT_LANGUAGE_PREFERENCES`.

Workers stream telemetry to `/api/workers/telemetry` (GPU names, NVENC capability flags, ffmpeg filter availability). The queue view consumes this payload to render the `GPU: X/Y ready` pill. Telemetry older than `WORKER_TELEMETRY_STALE_SECONDS` (90 s — three missed beats at the 30 s interval) is reported as stale: the summary gains `online`, `stale`, and per-entry `stale`/`age_seconds`, `available` counts only fresh workers, and the pill shows `GPU: 🔴 worker offline` instead of a stale "ready". The same 90 s threshold drives the dead-worker job reaper (`JobManager.check_dead_workers`), so "worker is gone" has one definition.

### GPU worker watchdog

`restart: unless-stopped` and the worker's own GPU-loss self-heal both depend on Docker successfully *starting* the container. If the NVIDIA runtime hook crashes at container-create time (observed 2026-10-22), the container stays down and nothing inside it can recover. `scripts/gpu_watchdog.ps1` is the external recovery: it checks the `gpu-ffmpeg` container once per run and, if it is missing or stopped, runs `docker compose up -d --force-recreate gpu-ffmpeg`. A running but *unhealthy* container is left alone (logged once): the worker exits by itself between jobs after sustained GPU-probe failures, and a recreate would kill an encode that may survive a flaky probe. Only after `-UnhealthyGraceMinutes` (default 180, beyond the 2 h `GPU_FFMPEG_TIMEOUT`) of continuous unhealthiness is it recreated as a last resort; a restart in between (a changed container `StartedAt`, or health `starting`) resets the timer. A run that cannot decide (health still `starting`, or `docker inspect` failing three times in a row) changes nothing and leaves it to the next run, so a transient Docker hiccup cannot kill an encode. It is idempotent and always exits 0. Each run calls `docker compose ps` and normally one `docker inspect` (up to three attempts on failure). It writes to `data/gpu_watchdog.log` for state changes, each logged once (Docker unreachable or back, a compose error and its end, unhealthy, a Docker Desktop restart becoming blocked), and for each recovery attempt when it runs, so a container that cannot be recreated logs its failed attempt on every run. If Docker itself is unreachable (e.g. Docker Desktop not started) it logs that once and again when Docker is back, rather than on every run; the state lives in `data/gpu_watchdog.docker-down`. When Docker is unreachable and Docker Desktop is not running at all (no `com.docker.backend` process: it was quit, crashed or was killed, as on 2026-12-18 when the whole stack stayed down for an hour), the run also executes `docker desktop start` and logs the attempt and its result; this repeats on every run until Docker answers. The engine then starts the containers itself (`restart: unless-stopped`) and the next run checks `gpu-ffmpeg`. A Docker Desktop whose backend process exists (still starting, or wedged) is not started again. Pass `-NoDockerStart` to turn this off, for example when Docker Desktop is deliberately not started at logon (otherwise the watchdog starts it within 5 minutes of logging on). `-DockerBackendProcess` names the process whose absence means "not running" (default `com.docker.backend`; a trailing `.exe` is dropped). Known limits: a run that lands between Docker Desktop's front-end starting and its backend process appearing starts it once more; a run can start a Docker Desktop that is quit for its own update or between the steps of the manual `wsl --shutdown` fix below; and if the started Docker Desktop keeps the CLI's output open, the attempt is logged as `exit=-1 ... output still open 15 s after exit` although the start worked. When `docker compose ps` fails but the engine answers (a broken `docker-compose.yml`, a wrong `-ComposeFile`), it asks compose once more (the engine may only just have started) and, if that fails too, logs the compose error instead, once per distinct error and again when it clears (`data/gpu_watchdog.compose-error`); it cannot recover `gpu-ffmpeg` until the file parses. A relative `-LogPath` is resolved against the current directory. Runs never overlap: each holds an exclusive handle on `data/gpu_watchdog.lock` (released by the OS when the process exits), and every docker call has a timeout (60 s for queries, 15 s for the engine-ready poll after a Docker Desktop restart, 5 min for the recreate, 10 min for a Docker Desktop restart or start), as does reading its output once it has exited (15 s), so a wedged engine cannot hang a run and keep the lock held (a run takes at most about 40 minutes). A run fired while a slow Docker Desktop restart is still in progress exits immediately. If the lock cannot be taken for another reason (e.g. the lock path is a directory), the run logs why and skips; that line needs a writable log file, so a state directory that cannot be written at all leaves no trace. Register it from Task Scheduler to run every 5 minutes:

```powershell
$action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument '//B "C:\Development\chromecast-video-converter\scripts\gpu_watchdog.vbs"'
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 5) -RepetitionDuration (New-TimeSpan -Days 3650)
# Defaults would skip runs on battery power and stop the task when power switches.
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName "chromecast-gpu-watchdog" -Action $action -Trigger $trigger -Settings $settings
```

Recreating does not help when Docker Desktop's generated NVIDIA CDI spec (`/var/run/cdi/nvidia.yaml` inside its VM) is stale. After a host NVIDIA driver update it can keep pointing at the old driver-store folder, and every create then fails with `failed to fulfil mount request: open /usr/lib/wsl/drivers/<old folder>/...: no such file or directory` (observed 2026-12-13; the worker stayed down three days while the watchdog recreated it ~870 times). Only a Docker Desktop restart regenerates the spec. Docker keeps that error on the container until it is recreated, so the watchdog first tries a quiet recreate (logged if it succeeds, fails for another reason, or leads to a restart; not while a restart is blocked); when the create still fails on the stale spec it runs `docker desktop restart`, waits for the engine, and recreates `gpu-ffmpeg` only if it did not come back on its own. Because this restarts **every** container on the host, it happens at most once per `-DockerRestartCooldownMinutes` (default 60) and at most `-MaxDockerRestarts` (default 3) times in a row without the service coming back; after that it logs once and stops restarting Docker Desktop (each run still tries the quiet recreate) until a run finds `gpu-ffmpeg` healthy or you delete `data/gpu_watchdog.docker-restart`. To never restart Docker Desktop, pass `-NoDockerRestart` through the launcher: `-Argument '//B "C:\...\gpu_watchdog.vbs" -NoDockerRestart'` (any of the script's parameters can be passed this way). A blocked restart (disabled, in cooldown, or capped) is logged once when that state begins, not on every 5-minute run. Manual fix: `docker desktop restart` (or quit Docker Desktop and run `wsl --shutdown`).

The task launches `scripts/gpu_watchdog.vbs`, which runs the PowerShell script, with any arguments given to the launcher, in a hidden window (`window style 0`) — running `powershell.exe` directly from a scheduled task flashes a console window every time it fires. (`-RepetitionDuration` uses 3650 days, not `[TimeSpan]::MaxValue`, which Task Scheduler rejects as out of range.) Run the task as the same user that can reach the Docker CLI (a normal Docker Desktop user is enough). Registered this way it runs only while that user is logged on, which matches Docker Desktop: its engine only runs inside a logged-in session, so there is nothing to recover while you are logged out. It will also revive a container stopped by hand and start a Docker Desktop that was quit by hand — disable the task if you want `gpu-ffmpeg` to stay stopped, or pass `-NoDockerStart` if only Docker Desktop should stay quit. The path is Windows-specific; on Linux/macOS use a systemd timer or cron entry calling the same `docker compose up -d --force-recreate gpu-ffmpeg`.

## Logging & retention

- Every service installs an `OrchestratorLogHandler` that POSTs to `/api/logs/ingest`. The payload captures timestamp, severity (with INFO/WARNING/ERROR plus `VERBOSE` for debug logs), source, category, logger name, message, and optional `request_id`.
- `/api/logs` filters by `min_severity`, `source`, `category`, `logger`, or free-text `query` across the stored rows. Results are capped at 200 entries per call.
- `/api/config/logging` updates the retention window. The handler immediately updates the SQLite store (`LogStore.update_retention`) and prunes entries older than `retention_days`.
- `/api/logs/stats` reports how many rows are stored and the configured retention so operators know when to compact.

## Live updates

The `WebsocketNotifier` broadcasts the following payloads to every `/ws` client:

- `{"type": "job-update", "job": {...}}`
- `{"type": "entry-update", "entry": {...}}`
- `{"type": "library-update", "action": "created|deleted", "library": {...}}`

Because the socket requires clients to send heartbeat frames, the dashboard keeps the connection alive by sending empty messages on an interval and will reconnect if the socket closes.

## Security & network exposure

The orchestrator has **no authentication or authorization layer**: every API
endpoint and the dashboard are open to anyone who can reach the port. This is
a deliberate scope decision for a single-operator home LAN, and it has
consequences you should understand before deploying:

- **Destructive actions are one unauthenticated POST away.**
  `POST /api/library/entries/delete-all-originals` deletes source media files;
  `POST /api/config/reset` wipes the configuration. Neither requires a body,
  a token, or a confirmation.
- **Browsers are limited to the orchestrator's own origin.** The dashboard
  works under any host name or address it is opened with. A request that a
  browser marks, by its `Origin` or `Sec-Fetch-Site` header, as coming from
  another origin gets `403`: everything under `/api/`, the `/ws` WebSocket and
  every other write. No CORS headers are sent. `GET /api/jobs/next`, which
  claims a job, also refuses a browser that does not show the orchestrator's own
  origin, a typed address included. Clients that
  are not browsers (worker, watcher, scripts, curl) are unaffected.
- **Another origin cannot embed the dashboard.** Every response carries
  `Content-Security-Policy: frame-ancestors 'self'` and
  `X-Frame-Options: SAMEORIGIN`, so a page in another site cannot show it in a
  frame.
- **This does not make the API private.** Any host name or address is accepted:
  the orchestrator keeps no list of its own names, and compares with the name
  the browser used. It is not authentication; limit who can reach the port.
- **Behind a reverse proxy, keep the `Host` header** (nginx:
  `proxy_set_header Host $http_host;`). Browsers send `Sec-Fetch-Site` only to
  HTTPS and localhost addresses, and not on every WebSocket handshake; without
  it `Origin` is compared with `Host`.
  Refusals are logged with both values under the category `security`.
  A `Host` without a port takes the default port of `Origin`'s scheme, so
  `https://name` matches an orchestrator published as plain HTTP on port 80 of
  that name. The default port 9000 is not affected.

### Hardening checklist

1. **Keep the interface binding narrow.** The default compose mapping is
   `"127.0.0.1:9000:9000"`: the dashboard/API is reachable only from the
   Docker host itself (the other services reach it over the compose network,
   which the binding does not affect). To use the dashboard from another
   device on your LAN you must widen it yourself, preferably to one interface
   rather than all of them:

   ```yaml
   services:
     orchestrator:
       ports:
         - "192.168.1.10:9000:9000"   # one LAN interface
         # "9000:9000" would listen on every interface
   ```

   Widening it re-exposes the unauthenticated, destructive API described
   above to everything that can reach that interface.

2. **Never port-forward 9000** from your router or expose it via a public
   reverse proxy without authentication.
3. **For remote access**, front the stack with an authenticating layer:
   Tailscale/WireGuard, or a reverse proxy with auth (Caddy `basic_auth`,
   nginx + `auth_basic`, Authelia/Authentik).
4. **Back up `./data` and the `redis_data` volume.** SQLite under `./data`
   holds config, the library catalog, compliance verdicts, and job history;
   library entries can be rebuilt by a rescan, but verdicts, history, and
   profiles cannot.

### Defense in depth for deletions

Even on a trusted network, every path that deletes an original file goes
through the same worker-side gate before `unlink`:

1. The converted output must exist and be non-empty.
2. Its duration must match the source within 1 second.
3. An ffprobe compliance check must return a Chromecast-compliant verdict.

A refused deletion fails the delete job with the reason (visible on the
History page), leaves the entry as `converted`, and never enters the encode
retry ladder. The orchestrator additionally rejects `remove-original`
requests up front when the stored verdict is already non-compliant, and
`delete-all-originals` skips such entries. The same compliance gate applies
to the optional `remove_original_after_success` worker setting.
