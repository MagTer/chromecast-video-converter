# Agent Guide

## Project Overview

- Docker Compose stack with four services: FastAPI orchestrator (`services/orchestrator`), folder watcher (`services/folder-watcher`), GPU ffmpeg worker (`services/gpu-ffmpeg`), and Redis.
- Media libraries mount twice (`/watch/...` and `/media/...`); the orchestrator normalizes both prefixes and persists catalog/config/log data in SQLite under `./data`.
- GPU pipelines must remain NVENC-first; CPU stages only appear when retry pipelines deliberately fall back. Do not introduce CPU-only modes as a new default. Validate NVENC parameters in automated tests where feasible, and never assume a codec or resolution the profiles do not support — ask.
- Besides `convert` jobs there are lightweight `verify` jobs (ffprobe-only Chromecast compliance check, no GPU) and `delete` jobs. Verify jobs never alter entry status and never enter the encode retry ladder.
- Prebuilt images are published to GHCR by `.github/workflows/docker-publish.yml` on every push to `main` (per-service change detection; the heavy `ffmpeg-cuda` base only rebuilds when `Dockerfile.ffmpeg`/patches change). Check `org.opencontainers.image.revision` on an image to see which commit it was built from.

## Git Workflow

- Create short-lived feature branches (`feature/<desc>`, `bugfix/<issue>`, etc.) off `main`. Never push directly to `main`.
- Keep commits focused (code + matching docs/tests). Split large efforts into reviewable slices.
- Reference the relevant doc section (`docs/README.md`, `docs/user/...`, `docs/architecture/README.md`) in PR descriptions when behavior changes.

## Development & Testing Workflow

This project uses a unified root-level `pyproject.toml` for dependency management and testing configuration.

### 1. Environment Setup

```bash
python3 -m venv .venv          # create venv if not exists
source .venv/bin/activate
pip install -e .[dev]          # all dependencies including dev tools
```

### 2. Verify Code

`scripts/code_check.py` runs the same checks as CI: `ruff check .`, `black --check .`, `mypy` per service, and `pytest` per service.

```bash
./scripts/code_check.py
```

Fix automatically with `ruff check . --fix` and `black .`. Do not submit a PR if `scripts/code_check.py` fails.

### 3. End-to-end verification (optional but encouraged for API/GUI work)

The orchestrator runs fine outside Docker against a throwaway Redis:

```bash
docker run -d --rm --name dev-redis -p 127.0.0.1:6399:6379 redis:8-alpine
cd services/orchestrator
JOB_QUEUE=redis://127.0.0.1:6399/0 CONFIG_DB_PATH=/tmp/dev/config.db \
LOG_DB_PATH=/tmp/dev/logs.db LIBRARY_DB_PATH=/tmp/dev/library.db \
python -m uvicorn app.main:app --port 8099
```

You can simulate a worker over the API alone: claim with `GET /api/jobs/next?worker_id=x`, post `POST /api/jobs/{id}/status` (optionally with a `compliance` verdict), then `POST /api/jobs/{id}/ack`.

## Code Style & Quality

- Python is formatted with Black and linted via Ruff; prefer type hints and avoid unused imports/variables.
- Keep changes small and well-commented only when logic is non-obvious (short inline comments > large prose blocks).
- Mirror existing file organization (FastAPI routers under `services/orchestrator/app/routers`, shared helpers under `services/orchestrator/app/services`, etc.).
- Add or adjust tests alongside code changes, especially for config validation, job scheduling (queueing, pause/resume and retries in `services/orchestrator/app/jobs.py`, tested by `services/orchestrator/tests/test_jobs.py`), watcher behavior, ffmpeg command generation, and API payloads (endpoints, WebSocket pushes, pagination and watcher buffering: `services/orchestrator/tests/test_api_endpoints.py`). Keep sample ffprobe outputs or fixtures for regression checks.
- A new config field gets a default and a validation error in the config schema.
- Log lines carry enough context to act on: file path, job id, GPU id.
- Shell scripts are `shellcheck`-clean and POSIX where possible, and Dockerfiles `hadolint`-clean. Neither tool runs in CI or pre-commit (`.github/workflows/`, `.pre-commit-config.yaml`, read 2026-11-01), so nothing enforces this. When a Dockerfile changes its base image or GPU runtime flags, say why in the Dockerfile or `docs/architecture/README.md`.
- A design change states its impact on architecture, volumes and GPU usage in the PR and in the doc it updates.

## Frontend (dashboard) Notes

- The GUI is a single vanilla-JS module (`services/orchestrator/app/static/js/app.js`) plus `templates/index.html` and `static/css/app.css`. No build step.
- **Bump the cache-buster** (`app.js?v=N` in `index.html`) whenever `app.js` changes.
- Escape all interpolated data in `innerHTML` templates via `escapeHtml()`.
- Never display fabricated data: `formatPipeline()` returns `—` when no pipeline exists — do not reintroduce default "GPU/GPU/GPU" fallbacks.
- Summary cards read whole-table totals from `GET /api/library/entries/summary`; do not compute totals from the client-side pagination window.
- `libraryStatus` (`#library-status`) carries action feedback; WebSocket connection state lives in `#ws-status` in the nav. Keep them separate.
- Polled fetches must swallow transient network errors (see `refreshQueueState`) so a server restart doesn't spray unhandled rejections.

## Architecture Invariants

- `/api/libraries` runtime add/remove must match dashboard UX and docs.
- `/api/library/entries` takes `limit`, `offset`, `status`, `library`, `compliance` (`compliant`/`noncompliant`/`unverified`), `query` (substring match on path/library), and `include_total`. Default response is an array sorted by `updated_at` desc; `include_total=true` wraps it in `{items, total, limit, offset}`. Any change to this contract requires coordinated frontend/docs updates.
- Compliance verdict lifecycle: verdicts (`output_compliant` + `compliance_detail`) are attached by convert jobs post-encode and by verify jobs; they are **cleared whenever an entry is (re)queued to pending** (both `update_status` and `upsert` enforce this). Scans auto-queue verify jobs for converted entries lacking a verdict, deduplicated per path in Redis.
- `job_history` rows carry `job_type` (`convert`/`verify`/`delete`); `record_job_history` must keep passing it so the History page can distinguish job kinds.
- WebSocket payloads (`job-update`, `entry-update`, `library-update`), watcher spool semantics, and the pagination contract above are contractually shared with the dashboard.
- Watcher defaults (`WATCH_POLLING`, `EVENT_BUFFER_SECONDS`, `EVENT_SPOOL_FILE`, `EVENT_SPOOL_MAX_BYTES`) and spool replay-on-start behavior are canonical; keep code/docs in sync.
- Log ingestion keeps `severity`, `source`, `category`, and `request_id` fields end-to-end (worker/watcher handler → `/api/logs/ingest` → `LogIngestEvent` schema → SQLite → `/api/logs` filters). Preserve these when touching logging or telemetry.
- Logging conventions: worker/watcher handlers attach to the **service-root logger** (`gpu-ffmpeg`, `folder-watcher`) so new module loggers must live under that namespace or their logs never ship to the orchestrator; orchestrator loggers are named `orchestrator.<area>` (not module `__name__`, which would split the source into "app"); store-bound handlers use a plain `%(message)s` formatter — metadata travels as columns, not baked into the text; log messages reference jobs by the short 8-char id (`job_id[:8]`), which the GUI's "View logs" buttons rely on.
- GPU worker telemetry (`/api/workers/telemetry`) feeds the queue header and the GPU pill tooltip; keep payload shape stable. Telemetry older than `WORKER_TELEMETRY_STALE_SECONDS` (90 s, shared with the dead-worker reaper) is reported stale (`online`/`stale`/`age_seconds`) so a stopped worker is not shown as ready.
- SQLite schema changes need lightweight ALTER TABLE migrations in the store's `_ensure_schema()` (see `LibraryEntryStore` and `JobHistoryStore`) — `create_all` only creates missing tables.

## Documentation Expectations

- Root `README.md` is end-user focused; direct readers to `docs/README.md` and `docs/architecture/README.md`.
- Update user docs whenever behavior changes:
  - `docs/user/01_getting_started.md` (setup/run instructions)
  - `docs/user/02_configuration.md` (env vars, watcher/worker tuning, queue controls)
  - `docs/user/03_api_reference.md` (endpoint list tied to FastAPI routers)
  - `docs/architecture/README.md` (data flow, container roles)
- For process updates, amend this file. Rules that hold in every repository live in the shared agent agreement, not here.

## Boundaries & Safety

- **The API is unauthenticated by design** (trusted home LAN; see "Security & network exposure" in `docs/user/02_configuration.md`). Never add endpoints that make destructive actions easier to trigger remotely without flagging the security impact in the PR.
- **The delete gate is an invariant:** every code path that unlinks an original media file must go through the worker-side gate in `handle_delete_job`/`_maybe_remove_original` — output exists, duration matches the source within 1s, an ffprobe compliance check passes, and the source's subtitles are preserved (embedded in the output or as `.srt` sidecars; see `_subtitle_report`). Failed/refused delete jobs must not enter the encode retry ladder and must leave the entry as `converted`. Do not add new unlink paths that bypass this.
- **Always:** run `scripts/code_check.py` before sharing work, keep configuration/documentation synchronized with code, and document any manual steps taken during testing.
- **Ask first:** when introducing new external services, changing the job queue/storage model, or altering ffmpeg/gpu runtime dependencies.
- **Flag the security impact in the PR** when a change touches networking, credentials or bind mounts.
- **If GPU encoding fails or produces out-of-spec files**, pause the queue (`POST /api/queue/pause` with a `reason`; `POST /api/queue/resume` undoes it) and tell the operator.
- **A critical regression is answered with the smallest patch that rolls it back**, not with a forward fix.
- **Never:** commit secrets/credentials, edit production deployment settings outside `config/` unless requested, or re-enable CPU-only encoding paths as a silent fallback.


## Operational Notes

- **Compose runtime settings approved (2026-12-17)**: the maintainer
  requested the `docker-compose.yml` deployment changes made for the GPU
  self-heal work in a PR comment (https://github.com/MagTer/chromecast-video-converter/pull/109#issuecomment-7809697590): `restart: unless-stopped` on all four
  services, the `nvidia-smi -L` healthcheck on `gpu-ffmpeg`, and binding the
  orchestrator to `127.0.0.1:9000`. Volume impact: the host watchdog writes
  its log and state files (`gpu_watchdog.log`, `.lock`, `.docker-down`,
  `.compose-error`, `.docker-restart`, `.unhealthy`) into `./data`, which is also bind-mounted
  into the orchestrator; the orchestrator ignores them.

- **Chromecast profile is now Constrained Baseline @ L3.1** (changed 2026-09-13 in
  runtime `data/config.db` → `quality.profiles.chromecast`): `bframes 0`,
  `bufsize 10M`, `adaptive_b_frames false`, max 1280 px. Rationale: legacy
  Chromecast receivers reject H264 High profile and force real per-playback
  transcoding on Jellyfin; baseline outputs are accepted and only remuxed
  (stream copy). Runtime DB is not in git — the decision lives here.
- **Mass re-encode procedure (2026-09-13, 789 files)**: renamed every
  `X-chromecast.mp4` → `X.mp4`; watcher/scan then re-queued conversions under
  the new profile. No originals were left (gen-2 from already-compressed
  files). Windows lesson: paths >260 chars fail in PowerShell 5.1
  `Rename-Item`/`Test-Path` even though the file exists — use the `\\?\`
  prefix with `[System.IO.File]::Move`.
- **Spurious verify jobs (root-caused & fixed 2026-09-15)**: `is_converted`
  treats the output as finished as soon as `X-chromecast.mp4` exists with a
  newer mtime, but ffmpeg creates that file while encoding. The 5-minute scan
  therefore saw each in-flight encode as `CONVERTED` with `output_compliant is
  None` and queued a verify (roughly one per conversion). The verdict itself
  *is* persisted on completion (`sync_entry_from_job`) — the verify was
  redundant and accumulated because the single worker only served converts.
  Fixes: (1) the worker encodes to `X-chromecast.part.mp4` and atomically
  `os.replace`s it after `_validate_output` (the scanner ignores the `.part`
  name), and (2) `record_library_entry` keeps `converting` and skips the verify
  while `JobManager.active_job_for_path` reports an in-flight convert job.
  Legacy queued verify jobs are harmless — do not bulk-XDEL in-flight work.
- **In-progress name moved to `X-chromecast.mp4.part` (2026-09-27)**: Jellyfin
  listed `X-chromecast.part.mp4` as a playable video while ffmpeg was still
  writing it. The trailing `.part` removes the video extension (the builder
  passes `-f mp4` because ffmpeg can no longer infer the muxer), and the
  scanner still ignores it by its `-chromecast` stem and `.part` suffix. The
  worker also deletes a leftover `X-chromecast.part.mp4` before encoding.
- **HDR tonemap fixes (2026-09-15)**: (1) `_build_filter_chain` now scales to
  the target size *before* the `zscale`/`tonemap` chain, so odd source
  dimensions (e.g. a 1329×720 HDR file) no longer abort zscale with "image
  dimensions must be divisible by subsampling factor" — and tonemapping runs at
  720p instead of 4K. (2) Tonemapped outputs drop the source's
  mastering-display / content-light / HDR10+ frame side data with
  `sidedata=delete:type=...` in the filter chain, so libx264/NVENC cannot
  re-emit it and the MP4 muxer writes no `mdcv`/`clli` boxes — otherwise
  `is_hdr()` flagged a correctly BT.709 output as noncompliant (a plain
  `-bsf:v filter_units=remove_types=6` is NOT enough: it strips bitstream SEI
  but the muxer still writes the boxes from frame side data). (3) `is_hdr()`
  now trusts an explicit SDR transfer (bt709 etc.) over residual side data;
  untagged transfers still fall back to side data. Existing affected outputs
  (HDR/DV movies) must be reprocessed (force) to gain the clean SDR metadata.
- **GPU decode robustness (2026-09-15)**: two independent bugs forced HDR
  conversions onto the CPU retry ladder. (1) GPU decode now uses the explicit
  `{codec}_cuvid` NVDEC decoder (e.g. `h264_cuvid`) when available — the generic
  `-hwaccel cuda` path fails with `CUDA_ERROR_INVALID_VALUE` on some streams
  (e.g. odd-width H.264) that CUVID handles fine. (2) `hwdownload` now maps to
  the surface's native software format (`nv12` for 8-bit, `p010le` for 10-bit);
  requesting `format=yuv420p` directly failed with "Invalid output format
  yuv420p for hwframe download". Note HDR tonemapping itself still runs on the
  CPU by design, so those files remain slower than plain SDR conversions.
- **ffprobe over the Docker Desktop 9p/drvfs mount is slow** (minutes for
  multi-GB files under load). `GPU_FFPROBE_TIMEOUT` defaults to 120 s and a
  timeout yields a one-shot error verdict (never retried, since
  `output_compliant` is then non-NULL). Consider raising it; the delete gate
  re-probes fresh at deletion time, so a wrong verify verdict is cosmetic.
- **9p mount flakiness**: scans can transiently report "0 media files" and
  mark entries `removed` while the host filesystem is fine; it self-heals and
  the scheduled scan (backstop for lost file events) re-tracks everything.
  Suspect the mount whenever the queue suddenly looks empty.
- **Queue hygiene**: the Redis stream retains orphaned entries from earlier
  eras (worker reads newest first, so they never run). Harmless but visible
  in the dashboard job list; can be trimmed with a one-off XDEL/XTRIM pass.
- **GPU device loss in a long-running worker container (2026-10-12; self-heal
  found incomplete 2026-10-22)**: convert jobs failed instantly with `GPU
  unavailable: nvidia-smi not installed` while the host saw the card fine
  (`nvidia-smi` on Windows: RTX 3060, driver 617.42 at the time). The
  `gpu-ffmpeg` container had been up ~2 weeks and its `/dev/nvidia*` nodes were
  gone; a fresh `--gpus all` container saw the GPU immediately, so the toolkit
  itself was healthy. Likely trigger: a host driver/Docker Desktop update
  invalidating the device mapping of a *running* container (inferred, not
  directly proven — the container predated the change). `docker restart` and
  `--force-recreate` both re-run the NVIDIA runtime hooks and restore the
  mapping (verified `nvidia-smi -L` before/after a restart). After
  `GPU_UNAVAILABLE_RESTART_THRESHOLD` (default 3, an integer >= 1; invalid
  values fall back to 3 with an error log) consecutive failed probes of the
  telemetry loop (a probe fails unless `nvidia-smi` itself lists a GPU within
  10 s; leftover `/dev/nvidia*` nodes or an ffmpeg build listing NVENC do not
  count, a probe still running after 25 s fails without blocking the event
  loop, and the ffmpeg capability listings are cached after the first clean
  run), the loop requests shutdown and the *worker process* exits —
  60–90 s after GPU loss at the 30 s telemetry interval when idle (hanging
  probes add up to 25 s each, 75 s at the default threshold) — so
  `restart: unless-stopped` re-runs the hooks with a fresh mapping. Manual
  recovery: `docker compose up -d --force-recreate gpu-ffmpeg`. A `nvidia-smi`
  healthcheck marks the container unhealthy in `docker ps` mainly while an
  in-flight job delays that exit (or briefly when probes hang; the restart
  resets health to `starting`);
  otherwise the rising restart count is the visible sign. A GPU check at the
  start of a job that fails twice, 5 s apart, fails that job and requests the
  exit. A lost GPU can still fail two job attempts before the exit: the job
  in flight when it disappeared, and the next one claimed before the probe
  streak reaches the threshold (its pre-job check fails twice). Both enter the
  retry ladder like any failed job; since the worker reads newest first, the
  next claim is often the first job's own retry, so one incident can move a
  job two steps (to CPU decode). After any (re)start the worker claims no job
  until a telemetry probe has seen a working GPU, so a restart onto a host
  whose GPU is still gone fails no further jobs. The exit happens between
  jobs: an in-flight encode (which may survive a merely flaky probe) finishes
  first, and the telemetry loop keeps publishing until then so the dead-worker
  reaper does not fail the live job after 90 s. Side effect: on a host where
  the GPU never appears (no NVIDIA toolkit, wrong runtime) the worker claims no
  jobs (verify and delete jobs wait too), exits after the probe threshold and is
  restarted every 60–90 s instead of idling with the GPU reported unavailable;
  `docker ps` shows the restarts.
- **The GPU self-heal can itself fail (2026-10-22)**: the exit above worked as
  designed — the worker logged 3 consecutive failed `nvidia-smi` probes and
  shut down — but the *restart* never completed. Docker's prestart hook
  (`nvidia-container-runtime-hook`) segfaulted (`SIGSEGV` in
  `assertModeIsLegacy`, surfacing as `OCI runtime create failed`), so
  `restart: unless-stopped` did not bring the container back and `gpu-ffmpeg`
  stayed down ~18 h until a manual `docker compose up -d --force-recreate
  gpu-ffmpeg`. The host driver had meanwhile moved 617.42 → 621.01 (consistent
  with the update-trigger hypothesis, not proof). `RestartCount` was 1 — Docker
  attempted a single restart and stopped; why it did not keep retrying is not
  established (`docker events` did not retain the window). So the automatic
  self-heal covers a lost device mapping but **not** a crashing NVIDIA runtime
  hook, and a Docker healthcheck only surfaces an unhealthy container — it
  never restarts one. External recovery is the host watchdog
  `scripts/gpu_watchdog.ps1` (launched hidden via `scripts/gpu_watchdog.vbs`
  from a 5-minute scheduled task), which recreates the container whenever it is
  missing or stopped (an unhealthy but running one only after a 180 min grace, so an in-flight encode is not killed; see `docs/user/02_configuration.md`).
  Telemetry older than `WORKER_TELEMETRY_STALE_SECONDS` (90 s) is now reported
  stale so the dashboard shows `worker offline` instead of a stale "ready".
- **Stale NVIDIA CDI spec after a driver update (2026-12-13 → found
  2026-12-16)**: `gpu-ffmpeg` sat in `Created` for 3 days with `failed to
  fulfil mount request: open /usr/lib/wsl/drivers/nvhdci.inf_amd64_35e0…/NvFBC.dll:
  no such file or directory`. Docker Desktop's `/var/run/cdi/nvidia.yaml`
  (in its VM, generated 2026-12-11) still pointed at the previous driver-store
  folder after the host driver moved to 621.47 (new folder `…87757f777…`); the
  old folder was left with only `nvcubins.bin`. Recreating the container is
  useless here (the watchdog tried ~870 times); `docker desktop restart`
  regenerated the spec and the worker came straight back. The watchdog now
  matches that error, first tries a recreate (Docker keeps the old error on
  the container), and only if the create still fails restarts Docker Desktop
  itself: at most once per hour and 3 times in a row by default, or never
  with `-NoDockerRestart`, because it restarts every container on the host. To inspect the
  VM: `docker run --rm --privileged --pid=host alpine:3 nsenter -t 1 -m -- sh`.
- **Docker Desktop itself gone (2026-12-18)**: about 15 minutes after a
  clean `docker compose up -d --build`, Docker Desktop stopped and all four
  containers were down for about an hour, until a manual `docker desktop
  start`. `com.docker.backend.exe.log` ends abruptly at 12:41:40 local time
  with no shutdown lines, so the process was killed rather than quit; the host
  did not reboot. The Claude desktop app updated itself at 12:42, which matches
  in time but is not established as the cause. The watchdog only logged "docker
  not responding". It now runs `docker desktop start` on every run where
  Docker does not answer and no `com.docker.backend` process exists (never
  with `-NoDockerStart`); a Docker Desktop that is starting or wedged still has
  that process and is left alone.
