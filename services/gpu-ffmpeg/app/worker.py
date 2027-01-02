import asyncio
import atexit
import concurrent.futures
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from asyncio.subprocess import PIPE, STDOUT, Process
from collections import deque
from contextlib import suppress
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

import httpx
from tenacity import retry, stop_after_attempt, wait_exponential

from .capabilities import FfmpegCapabilities
from .compliance import compliance_failure, evaluate_chromecast_compliance
from .ffmpeg_builder import DEFAULT_LANGUAGE_PREFERENCES, FFmpegBuilder
from .utils import detect_host_environment, resolve_media_path

logging.addLevelName(logging.DEBUG, "VERBOSE")

_current_request_id: ContextVar[Optional[str]] = ContextVar("request_id", default=None)

LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
if LOG_LEVEL == "VERBOSE":
    LOG_LEVEL = "DEBUG"
ORCHESTRATOR_URL = os.environ.get("ORCHESTRATOR_URL", "http://localhost:9000")
JOB_VISIBILITY_TIMEOUT = int(os.environ.get("JOB_VISIBILITY_TIMEOUT", "300"))
STREAM_READER_LIMIT = int(os.environ.get("GPU_STREAM_READER_LIMIT", "1000000"))
WORKER_ID = os.environ.get("WORKER_ID", f"worker-{os.getpid()}")
FFPROBE_TIMEOUT = max(1, int(os.environ.get("GPU_FFPROBE_TIMEOUT", "120")))
_ffmpeg_timeout_raw = int(os.environ.get("GPU_FFMPEG_TIMEOUT", "7200"))
FFMPEG_TIMEOUT = _ffmpeg_timeout_raw if _ffmpeg_timeout_raw > 0 else None
_ffmpeg_idle_timeout_raw = int(os.environ.get("GPU_FFMPEG_IDLE_TIMEOUT", "600"))
FFMPEG_IDLE_TIMEOUT = _ffmpeg_idle_timeout_raw if _ffmpeg_idle_timeout_raw > 0 else None
_subtitle_timeout_raw = int(os.environ.get("GPU_SUBTITLE_TIMEOUT", "180"))
SUBTITLE_EXTRACTION_TIMEOUT = _subtitle_timeout_raw if _subtitle_timeout_raw > 0 else None


def _normalize_level(level: str) -> str:
    normalized = level.upper()
    if normalized == "DEBUG":
        return "VERBOSE"
    return normalized


def _derive_source_category(logger_name: str) -> tuple[str, str]:
    normalized = logger_name or "gpu-ffmpeg"
    parts = normalized.split(".")
    source = parts[0] if parts else normalized
    category = ".".join(parts[1:]) if len(parts) > 1 else normalized
    return source, category or source


class OrchestratorLogHandler(logging.Handler):
    """Ship log records to the orchestrator in background batches.

    emit() only buffers, so logging never blocks the worker's event loop.
    A daemon thread flushes batches on an interval; transport failures put
    the batch back into the (bounded) buffer, so worker logs survive short
    orchestrator restarts instead of being dropped line by line.
    """

    def __init__(
        self, base_url: str, *, flush_interval: float = 2.0, max_buffer: int = 2000
    ) -> None:
        super().__init__()
        self._client = httpx.Client(base_url=base_url, timeout=5.0)
        self._buffer: list[dict] = []
        self._buffer_lock = threading.Lock()
        self._max_buffer = max_buffer
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._flush_loop,
            args=(flush_interval,),
            daemon=True,
            name="log-shipper",
        )
        self._thread.start()
        atexit.register(self.flush_pending)

    def emit(self, record: logging.LogRecord) -> None:
        message = self.format(record)
        severity = _normalize_level(record.levelname)
        source, category = _derive_source_category(record.name)
        entry = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "severity": severity,
            "source": source,
            "category": category,
            "logger": record.name,
            "message": message,
            "request_id": _current_request_id.get(),
        }
        with self._buffer_lock:
            self._buffer.append(entry)
            if len(self._buffer) > self._max_buffer:
                del self._buffer[0]

    def _flush_loop(self, interval: float) -> None:
        while not self._stop.wait(interval):
            self.flush_pending()

    def flush_pending(self) -> None:
        with self._buffer_lock:
            if not self._buffer:
                return
            batch = self._buffer
            self._buffer = []
        try:
            response = self._client.post("/api/logs/ingest", json={"entries": batch})
            if response.status_code >= 500:
                raise httpx.TransportError("orchestrator unavailable")
            # 4xx means the payload itself was rejected; requeueing a poison
            # batch would wedge the shipper, so drop it.
        except httpx.HTTPError:
            with self._buffer_lock:
                # Keep the newest max_buffer entries; recent lines matter most.
                self._buffer = (batch + self._buffer)[-self._max_buffer :]


def configure_logging() -> logging.Logger:
    logging.basicConfig(
        level=logging.getLevelName(LOG_LEVEL),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    # Attach to the service-root logger so every module under the
    # "gpu-ffmpeg." namespace (worker, builder, capabilities, ...) ships to
    # the orchestrator — not just the worker's own logger.
    service_logger = logging.getLogger("gpu-ffmpeg")
    handler = OrchestratorLogHandler(ORCHESTRATOR_URL)
    handler.setLevel(logging.getLevelName(LOG_LEVEL))
    # Store the raw message only; timestamp/level/logger travel as fields.
    handler.setFormatter(logging.Formatter("%(message)s"))
    service_logger.addHandler(handler)
    return logging.getLogger("gpu-ffmpeg.worker")


LOGGER = configure_logging()

POLL_INTERVAL = int(os.environ.get("GPU_POLL_INTERVAL", "5"))

SUPPORTED_TEXT_SUBTITLE_CODECS = {
    "subrip",
    "ass",
    "ssa",
    "webvtt",
    "mov_text",
    "stl",
    "srt",
}

EXPORT_SUBTITLE_LANGUAGES = {"en", "eng", "sv", "swe"}


def _sanitize_language_tag(language: str | None) -> str:
    if not language:
        return "und"
    cleaned = "".join(ch for ch in language.lower() if ch.isalnum())
    return cleaned[:8] or "und"


def _subtitle_sidecar_path(output_path: Path, stream_index: int, language: str | None) -> Path:
    name = output_path.stem
    lang_tag = _sanitize_language_tag(language)
    return output_path.with_name(f"{name}.{lang_tag}.sub{stream_index}.srt")


def _is_text_subtitle(stream: dict) -> bool:
    codec = (stream.get("codec_name") or "").lower()
    return codec in SUPPORTED_TEXT_SUBTITLE_CODECS


HOST_ENVIRONMENT = detect_host_environment()
FFMPEG_CAPABILITIES = FfmpegCapabilities()

PROFILES: dict = {}
OPERATIONAL_CONFIG: dict = {}
REMOVE_ORIGINAL = False
GPU_TELEMETRY_INTERVAL = int(os.environ.get("GPU_TELEMETRY_INTERVAL", "30"))
# The orchestrator treats telemetry older than 90 s as a dead worker (dashboard
# "worker offline", and the reaper fails its running job); see
# WORKER_TELEMETRY_STALE_SECONDS in services/orchestrator/app/jobs.py.
if GPU_TELEMETRY_INTERVAL > 45:
    LOGGER.warning(
        "GPU_TELEMETRY_INTERVAL=%ss leaves under two heartbeats per 90 s staleness window; "
        "the orchestrator may report this worker offline and reap its running job",
        GPU_TELEMETRY_INTERVAL,
    )
# Set by main(). A failed pre-job GPU check requests shutdown through it, so a
# lost GPU ends the worker after at most two failed job attempts instead of
# failing every queued job until the telemetry streak reaches the threshold.
SHUTDOWN_REQUESTED: asyncio.Event | None = None
# Delay before re-probing a GPU that failed the pre-job check.
GPU_RECHECK_DELAY_SECONDS = 5.0
# Per-command timeout for the GPU probe, same as the container healthcheck. A
# GPU in a bad state can make nvidia-smi hang; a timed-out probe counts as an
# unavailable GPU. The ffmpeg capability listings (also bounded by it) describe
# the build, not the GPU, so they run until they succeed once and are cached:
# a periodic probe is one nvidia-smi call, well inside the budget below.
GPU_PROBE_COMMAND_TIMEOUT_SECONDS = 10
# How long one caller waits for a probe, from when it starts waiting. A probe
# can outlive its subprocess timeouts (a child stuck in uninterruptible sleep
# cannot be reaped), so a caller stops waiting after this and treats the GPU as
# unavailable. Kept well below the 90 s staleness window so telemetry still
# goes out in time.
GPU_PROBE_TIMEOUT_SECONDS = 25.0
# A host driver/Docker update can invalidate the /dev/nvidia* mapping of an
# already-running container; only a restart re-runs the NVIDIA runtime hooks
# and restores it. After this many consecutive failed GPU probes the worker
# exits so `restart: unless-stopped` brings it back with a fresh mapping.
DEFAULT_GPU_UNAVAILABLE_RESTART_THRESHOLD = 3


def _parse_restart_threshold(raw: str | None) -> int:
    """Validate GPU_UNAVAILABLE_RESTART_THRESHOLD (integer >= 1).

    An invalid value must not crash the worker at import (that would put the
    container in a restart loop), so it falls back to the default with an error.
    """
    if raw is None or not raw.strip():
        return DEFAULT_GPU_UNAVAILABLE_RESTART_THRESHOLD
    try:
        value = int(raw.strip())
    except ValueError:
        value = 0
    if value < 1:
        LOGGER.error(
            "Invalid GPU_UNAVAILABLE_RESTART_THRESHOLD=%r (must be an integer >= 1); using %d",
            raw,
            DEFAULT_GPU_UNAVAILABLE_RESTART_THRESHOLD,
        )
        return DEFAULT_GPU_UNAVAILABLE_RESTART_THRESHOLD
    return value


GPU_UNAVAILABLE_RESTART_THRESHOLD = _parse_restart_threshold(
    os.environ.get("GPU_UNAVAILABLE_RESTART_THRESHOLD")
)
LANGUAGE_PREFERENCES: tuple[str, ...] = DEFAULT_LANGUAGE_PREFERENCES
# Keep in sync with the "chromecast" profile in the orchestrator's
# DEFAULT_CONFIG (services/orchestrator/app/config.py).
BUILTIN_PROFILE = {
    "name": "chromecast",
    "gpu": {
        "mode": "gpu",
        "codec": "h264",
        "profile": "high",
        "level": "4.1",
        "resolution": "1280x720",
        "max_fps": 30,
        "bitrate": "3M",
        "max_bitrate": "8M",
        "bufsize": "20M",
        "preset": "p7",
        "rc": "vbr_hq",
        "cq": 18,
        "bframes": 3,
        "lookahead": 32,
        "adaptive_b_frames": True,
        "aq": True,
        "spatial_aq": True,
        "temporal_aq": True,
        "aq_strength": 7,
        "audio": {"codec": "aac", "bitrate": "192k", "channels": 2},
    },
    "cpu": {
        "mode": "cpu",
        "codec": "h264",
        "profile": "high",
        "level": "4.1",
        "resolution": "1280x720",
        "max_fps": 30,
        "bitrate": "3M",
        "max_bitrate": "8M",
        "bufsize": "20M",
        "preset": "veryslow",
        "rc": "vbr",
        "cq": 18,
        "bframes": 3,
        "lookahead": 32,
        "adaptive_b_frames": True,
        "aq": True,
        "spatial_aq": True,
        "temporal_aq": True,
        "aq_strength": 7,
        "audio": {"codec": "aac", "bitrate": "192k", "channels": 2},
    },
    "pipeline": {
        "decode_type": "gpu",
        "scale_type": "gpu",
        "encode_type": "gpu",
        "attempt": 1,
        "max_attempts": 5,
    },
}


def _hydrate_config(raw: dict) -> None:
    global PROFILES, OPERATIONAL_CONFIG, REMOVE_ORIGINAL, LANGUAGE_PREFERENCES
    profiles_raw = raw.get("profiles", {}) or {}
    if isinstance(profiles_raw, list):
        PROFILES = {item.get("name"): item for item in profiles_raw if item.get("name")}
    else:
        PROFILES = profiles_raw
    OPERATIONAL_CONFIG = raw.get("operational", {}) or {}
    REMOVE_ORIGINAL = bool(OPERATIONAL_CONFIG.get("remove_original_after_success", False))
    language_pref = OPERATIONAL_CONFIG.get("language_preferences") or DEFAULT_LANGUAGE_PREFERENCES
    LANGUAGE_PREFERENCES = tuple(str(lang).lower() for lang in language_pref if lang)


def _load_config_from_api() -> bool:
    try:
        response = httpx.get(
            f"{ORCHESTRATOR_URL}/api/config?ts={int(time.time())}",
            timeout=10.0,
            headers={"Cache-Control": "no-store"},
        )
        response.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Unable to fetch config from orchestrator: %s", exc)
        return False
    _hydrate_config(response.json())
    LOGGER.info("Loaded settings config from orchestrator (%s profiles)", len(PROFILES))
    return True


if not _load_config_from_api():
    _hydrate_config({"profiles": {"chromecast": BUILTIN_PROFILE}})
    LOGGER.info("Loaded built-in fallback profile (chromecast) because API was unreachable")
FFPROBE_ANALYSIS_CMD = [
    "ffprobe",
    "-hide_banner",
    "-loglevel",
    "warning",
    "-of",
    "json",
    "-show_format",
    "-show_streams",
]


def _probe_gpu_devices() -> tuple[list[str], list[str], bool]:
    """List GPUs; the flag says whether nvidia-smi itself confirmed one.

    Only a GPU that nvidia-smi lists counts as usable. Device nodes can outlive
    a working driver (e.g. "Driver/library version mismatch" after a host driver
    update), so the ``/dev/nvidia*`` names are a display fallback only.
    """
    devices: list[str] = []
    errors: list[str] = []
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],  # noqa: S607 image PATH
            check=True,
            capture_output=True,
            text=True,
            timeout=GPU_PROBE_COMMAND_TIMEOUT_SECONDS,
        )
        for line in result.stdout.splitlines():
            name = line.strip()
            if name:
                devices.append(name)
        if not devices:
            errors.append("nvidia-smi lists no GPU")
    except FileNotFoundError:
        errors.append("nvidia-smi not installed")
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip() or f"exit {exc.returncode}"
        errors.append(f"nvidia-smi probe failed: {detail}")
    except (subprocess.SubprocessError, OSError) as exc:
        # OSError: e.g. PermissionError or EIO on a stale runtime-injected binary.
        errors.append(f"nvidia-smi probe failed: {exc}")

    confirmed = bool(devices)
    if not devices:
        for device in sorted(Path("/dev").glob("nvidia[0-9]*")):
            devices.append(device.name)

    return devices, errors, confirmed


def _probe_ffmpeg_support() -> tuple[dict[str, Any], list[str]]:
    errors: list[str] = []
    support: dict[str, Any] = {
        "cuda": False,
        "nvenc": False,
        "tonemap_cuda": False,
        "scale_cuda": False,
        "scale_npp": False,
        "hwupload_cuda": False,
    }
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "quiet", "-hwaccels"],  # noqa: S607 image PATH
            check=True,
            capture_output=True,
            text=True,
            timeout=GPU_PROBE_COMMAND_TIMEOUT_SECONDS,
        )
        support["cuda"] = any("cuda" == line.strip().lower() for line in result.stdout.splitlines())
    except (subprocess.SubprocessError, OSError) as exc:
        errors.append(f"ffmpeg hwaccel probe failed: {exc}")

    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "quiet", "-encoders"],  # noqa: S607 image PATH
            check=True,
            capture_output=True,
            text=True,
            timeout=GPU_PROBE_COMMAND_TIMEOUT_SECONDS,
        )
        support["nvenc"] = "h264_nvenc" in result.stdout
    except (subprocess.SubprocessError, OSError) as exc:
        errors.append(f"ffmpeg encoder probe failed: {exc}")

    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "quiet", "-filters"],  # noqa: S607 image PATH
            check=True,
            capture_output=True,
            text=True,
            timeout=GPU_PROBE_COMMAND_TIMEOUT_SECONDS,
        )
        filters: set[str] = set()
        for line in result.stdout.splitlines():
            parts = line.split()
            # Format: " T.C scale ..." -> the filter name is the second column.
            if len(parts) >= 2:
                filters.add(parts[1])
        support["tonemap_cuda"] = "tonemap_cuda" in filters
        support["scale_cuda"] = "scale_cuda" in filters
        support["scale_npp"] = "scale_npp" in filters
        support["hwupload_cuda"] = "hwupload_cuda" in filters
    except (subprocess.SubprocessError, OSError) as exc:
        errors.append(f"ffmpeg filter probe failed: {exc}")

    return support, errors


# The ffmpeg capability listings from the first probe in which all of them
# succeeded; see GPU_PROBE_COMMAND_TIMEOUT_SECONDS.
_FFMPEG_SUPPORT_CACHE: dict[str, Any] | None = None


def snapshot_gpu_state() -> dict[str, Any]:
    """Probe the GPU synchronously. In the event loop use ``probe_gpu_state``."""
    global _FFMPEG_SUPPORT_CACHE
    devices, device_errors, confirmed = _probe_gpu_devices()
    ffmpeg_errors: list[str] = []
    if _FFMPEG_SUPPORT_CACHE is not None:
        ffmpeg_support = _FFMPEG_SUPPORT_CACHE
    else:
        ffmpeg_support, ffmpeg_errors = _probe_ffmpeg_support()
        if not ffmpeg_errors:
            _FFMPEG_SUPPORT_CACHE = ffmpeg_support
    message_parts = device_errors + ffmpeg_errors
    message = "; ".join(message_parts)
    # The ffmpeg listings only show what the build supports, not whether the
    # GPU works right now; nvidia-smi is the runtime check.
    available = bool(confirmed and ffmpeg_support.get("cuda") and ffmpeg_support.get("nvenc"))
    if not available and not message:
        message = "CUDA devices or NVENC encoder not detected"
    return {
        "available": available,
        "devices": devices,
        "cuda_available": bool(ffmpeg_support.get("cuda")),
        "nvenc_available": bool(ffmpeg_support.get("nvenc")),
        "message": message,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "tonemap_cuda_available": bool(ffmpeg_support.get("tonemap_cuda")),
    }


def _unavailable_gpu_state(message: str) -> dict[str, Any]:
    return {
        "available": False,
        "devices": [],
        "cuda_available": False,
        "nvenc_available": False,
        "message": message,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "tonemap_cuda_available": False,
    }


# The probe currently running (its future and time.monotonic() start), shared
# by every caller while it runs; see probe_gpu_state.
_GPU_PROBE_INFLIGHT: tuple[concurrent.futures.Future, float] | None = None


def _run_gpu_probe(result: concurrent.futures.Future) -> None:
    # The caller marked ``result`` RUNNING before starting this thread, so it
    # cannot have been cancelled and set_result cannot fail. An unexpected
    # error is a failed probe, not an exception: raised, it would skip the
    # telemetry loop's unavailable streak and the self-heal would never fire.
    try:
        state = snapshot_gpu_state()
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("GPU probe raised on %s", WORKER_ID)
        state = _unavailable_gpu_state(f"GPU probe error: {exc!r}")
    result.set_result(state)


async def probe_gpu_state() -> dict[str, Any]:
    """Run ``snapshot_gpu_state`` without blocking the event loop.

    The probe runs in a daemon thread: a nvidia-smi stuck in uninterruptible
    sleep can block it past its subprocess timeout, and a daemon thread neither
    stalls telemetry and the job loop nor keeps the process from exiting for
    the GPU-loss restart. A caller arriving while a probe runs (the telemetry
    loop and the pre-job check can overlap, and a re-check can follow a probe
    that is merely slow) joins that probe instead of starting another, so a
    stuck probe never piles up threads. Every caller waits up to
    ``GPU_PROBE_TIMEOUT_SECONDS`` from its own start; a caller that runs out
    gets the GPU reported unavailable, which counts toward the restart
    threshold.
    """
    global _GPU_PROBE_INFLIGHT
    now = time.monotonic()
    inflight = _GPU_PROBE_INFLIGHT
    if inflight is not None and not inflight[0].done():
        result, started = inflight
    else:
        result = concurrent.futures.Future()
        # RUNNING before any caller can await it: a caller that stops waiting
        # (timeout, or its task cancelled at shutdown) then cannot cancel the
        # result the other callers share.
        result.set_running_or_notify_cancel()
        _GPU_PROBE_INFLIGHT = (result, now)
        started = now
        threading.Thread(
            target=_run_gpu_probe, args=(result,), name="gpu-probe", daemon=True
        ).start()
    try:
        return await asyncio.wait_for(
            asyncio.wrap_future(result), timeout=GPU_PROBE_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        age = time.monotonic() - started
        LOGGER.error(
            "GPU probe on %s still running after %.0fs; treating the GPU as unavailable",
            WORKER_ID,
            age,
        )
        return _unavailable_gpu_state(f"GPU probe hung for {age:.0f}s")


def require_gpu(gpu_state: dict[str, Any] | None = None) -> dict[str, Any]:
    state = gpu_state or snapshot_gpu_state()
    if not state.get("available"):
        message = state.get("message") or "GPU unavailable for NVENC workloads"
        raise RuntimeError(message)
    return state


def _derive_bit_depth(stream: dict) -> int | None:
    bits = stream.get("bits_per_raw_sample")
    if bits:
        try:
            return int(bits)
        except (TypeError, ValueError):
            pass
    pix_fmt = stream.get("pix_fmt") or ""
    matches = re.findall(r"(\d+)", pix_fmt)
    if matches:
        try:
            return int(matches[-1])
        except ValueError:
            return None
    return None


def _detect_hdr(stream: dict) -> bool:
    transfer = (stream.get("color_transfer") or "").lower()
    if transfer in {"smpte2084", "arib-std-b67"}:
        return True
    for item in stream.get("side_data_list") or []:
        if item.get("side_data_type", "").lower() in {
            "mastering display metadata",
            "content light level metadata",
            "hdr_dynamic_metadata",
        }:
            return True
    # Bit depth alone does not imply HDR: 10-bit SDR (common for x265 rips)
    # is tracked separately via stream["bit_depth"].
    return False


def _augment_analysis_with_video_metadata(analysis: dict) -> dict:
    streams = analysis.get("streams") or []
    for stream in streams:
        if stream.get("codec_type") != "video":
            continue
        stream["bit_depth"] = _derive_bit_depth(stream)
        stream["is_hdr"] = _detect_hdr(stream)
    analysis["streams"] = streams
    return analysis


def probe_file(filepath: str | Path) -> dict:
    target_path = resolve_media_path(filepath)
    command = [*FFPROBE_ANALYSIS_CMD, str(target_path)]
    attempts = 3
    for attempt in range(1, attempts + 1):
        try:
            result = subprocess.run(  # noqa: S603 - no shell, callers check path
                command,
                check=True,
                capture_output=True,
                text=True,
                timeout=FFPROBE_TIMEOUT,
            )
            try:
                raw = json.loads(result.stdout)
                return _augment_analysis_with_video_metadata(raw)
            except json.JSONDecodeError:
                LOGGER.warning("Failed to parse ffprobe output for %s", filepath)
                return {}
        except subprocess.TimeoutExpired:
            LOGGER.error(
                "ffprobe analysis timed out after %ss for %s",
                FFPROBE_TIMEOUT,
                target_path,
            )
            return {}
        except subprocess.CalledProcessError as exc:
            stderr = (exc.stderr or "").strip()
            lowered = stderr.lower()
            if "moov atom not found" in lowered:
                LOGGER.info(
                    "ffprobe skipped %s (file still being written): %s",
                    target_path,
                    stderr or exc,
                )
            else:
                LOGGER.warning(
                    "ffprobe analysis failed for %s (exit %s): %s",
                    target_path,
                    exc.returncode,
                    stderr or exc,
                )
            if attempt < attempts and "moov atom not found" in stderr.lower():
                time.sleep(0.5 * attempt)
                continue
            return {}
        except subprocess.SubprocessError as exc:
            LOGGER.warning("ffprobe analysis failed for %s: %s", target_path, exc)
            if attempt < attempts:
                time.sleep(0.5 * attempt)
                continue
            return {}
    return {}


def _loggable_command(command: list[str]) -> str:
    return " ".join(shlex.quote(arg) for arg in command)


def _media_summary(analysis: dict) -> dict:
    streams = analysis.get("streams") or []
    video: dict = next((s for s in streams if s.get("codec_type") == "video"), {}) or {}
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    subtitle_streams = [s for s in streams if s.get("codec_type") == "subtitle"]
    return {
        "video_codec": video.get("codec_name"),
        "pix_fmt": video.get("pix_fmt"),
        "bit_depth": video.get("bit_depth") or video.get("bits_per_raw_sample"),
        "is_hdr": video.get("is_hdr"),
        "avg_frame_rate": video.get("avg_frame_rate"),
        "resolution": (
            f"{video.get('width')}x{video.get('height')}"
            if video.get("width") and video.get("height")
            else None
        ),
        "audio_streams": len(audio_streams),
        "subtitle_streams": len(subtitle_streams),
    }


def _extract_filter_chain(command: list[str]) -> str | None:
    if "-vf" not in command:
        return None
    try:
        index = command.index("-vf")
        return command[index + 1]
    except (ValueError, IndexError):
        return None


def classify_ffmpeg_error(logs: list[str], return_code: int) -> dict[str, str | bool | int]:
    """Categorize common ffmpeg failures for clearer UI messaging."""
    patterns = [
        (r"10[- ]?bit|yuv420p10", "unsupported_bit_depth", False),
        (r"pix_fmt [^ ]+ is not supported", "unsupported_pixel_format", False),
        (r"device busy|resource temporarily unavailable", "device_busy", True),
        (r"nvenc.+not available|no capable devices", "nvenc_unavailable", True),
        (r"Invalid data found when processing input", "corrupt_input", False),
        (r"moov atom not found", "incomplete_file", True),
        (r"No such filter: 'tonemap_cuda'", "unsupported_filter", False),
    ]
    tail = "\n".join(logs[-5:]) if logs else ""
    for pattern, category, retryable in patterns:
        if re.search(pattern, tail, re.IGNORECASE):
            return {
                "category": category,
                "retryable": retryable,
                "message": tail.splitlines()[-1] if tail else "",
                "return_code": return_code,
            }
    return {
        "category": "unknown",
        "retryable": False,
        "message": logs[-1] if logs else "",
        "return_code": return_code,
    }


async def _terminate_process(process: Process, reason: str, ffmpeg_logs: deque[str]) -> None:
    if reason:
        ffmpeg_logs.append(reason)
    try:
        process.terminate()
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(process.wait(), timeout=5)
    except asyncio.TimeoutError:
        try:
            process.kill()
        except ProcessLookupError:
            return
        await process.wait()


# Per-tick key=value lines emitted by `-progress pipe:1` plus ffmpeg's own
# stderr status line ("frame=  100 fps= 25 ..."). out_time_ms= is consumed
# separately for progress reporting.
_PROGRESS_STAT_PREFIXES = (
    "frame=",
    "fps=",
    "stream_",
    "bitrate=",
    "total_size=",
    "out_time_us=",
    "out_time=",
    "dup_frames=",
    "drop_frames=",
    "speed=",
    "progress=",
)


async def run_conversion(
    command: list[str],
    progress_callback,
    *,
    timeout: int | None = None,
    idle_timeout: int | None = None,
) -> tuple[int, list[str]]:
    LOGGER.info("Starting FFmpeg with command: %s", _loggable_command(command))
    ffmpeg_logs: deque[str] = deque(maxlen=100)
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=PIPE,
            stderr=STDOUT,
        )
    except FileNotFoundError as exc:
        LOGGER.error("FFmpeg binary not found: %s", exc)
        return 127, ["ffmpeg not found"]

    loop = asyncio.get_running_loop()
    start = loop.time()
    last_output = start

    assert process.stdout is not None  # noqa: S101 - narrows for mypy, checks no input
    while True:
        try:
            line = await asyncio.wait_for(process.stdout.readline(), timeout=1.0)
        except asyncio.TimeoutError:
            now = loop.time()
            if timeout and now - start > timeout:
                await _terminate_process(
                    process,
                    f"FFmpeg timed out after {timeout}s",
                    ffmpeg_logs,
                )
                return -9, list(ffmpeg_logs)
            if idle_timeout and now - last_output > idle_timeout:
                await _terminate_process(
                    process,
                    f"FFmpeg produced no output for {idle_timeout}s",
                    ffmpeg_logs,
                )
                return -9, list(ffmpeg_logs)
            continue
        if not line:
            break
        last_output = loop.time()
        text_line = line.decode("utf-8", errors="replace").strip()
        if text_line.startswith("out_time_ms="):
            try:
                out_time_ms = int(text_line.split("=", 1)[1])
            except ValueError:
                continue
            progress_callback(out_time_ms)
        elif text_line.startswith(_PROGRESS_STAT_PREFIXES):
            # -progress pipe:1 telemetry ticks (frame=, fps=, speed=, ...):
            # already surfaced via the progress API, and at DEBUG level they
            # flood the orchestrator's log ingest (~20 rows/s per encode).
            continue
        else:
            LOGGER.debug("ffmpeg: %s", text_line)
            ffmpeg_logs.append(text_line)

    return_code = await process.wait()
    return return_code, list(ffmpeg_logs)


def _extract_duration(analysis: dict) -> float:
    try:
        return float(analysis.get("format", {}).get("duration", 0))
    except (TypeError, ValueError):
        return 0.0


def _progress_callback_factory(
    duration: float,
    loop: asyncio.AbstractEventLoop,
    client: httpx.AsyncClient,
    job_id: str,
) -> tuple[Callable[[int], None], dict, dict]:
    last_progress = {"value": 5}
    last_update_ts = {"value": time.monotonic()}

    def progress_callback(out_time_ms: int) -> None:
        if duration <= 0:
            return
        elapsed_seconds = out_time_ms / 1_000_000.0
        percentage = min(99, int((elapsed_seconds / duration) * 100))
        now = time.monotonic()
        if percentage <= last_progress["value"] or now - last_update_ts["value"] < 1:
            return
        last_progress["value"] = percentage
        last_update_ts["value"] = now
        loop.call_soon_threadsafe(
            asyncio.create_task,
            update_job_status(
                client,
                job_id,
                "running",
                percentage,
                f"Encoded {elapsed_seconds:.1f}s",
            ),
        )

    return progress_callback, last_progress, last_update_ts


async def fetch_profile_settings(client: httpx.AsyncClient, profile_id: int) -> dict:
    try:
        response = await client.get(f"/api/profiles/{profile_id}")
        response.raise_for_status()
        return response.json()
    except httpx.HTTPError as exc:
        LOGGER.warning("Failed to fetch profile %s: %s", profile_id, exc)
        return {}


async def resolve_encoding_for_job(job: dict, client: httpx.AsyncClient) -> dict:
    encoding = job.get("encoding")
    profile_id = job.get("profile_id")
    if not encoding and profile_id is not None:
        encoding = await fetch_profile_settings(client, profile_id)
    if not encoding:
        encoding = PROFILES.get(job.get("profile"), {})
    return encoding or {}


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=10),
    reraise=True,
)
async def claim_job(client: httpx.AsyncClient) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    try:
        response = await client.get("/api/jobs/next", params={"worker_id": WORKER_ID})
        if response.status_code == 204:
            return None, None
        response.raise_for_status()
        data = response.json()
        delivery_id = data.pop("delivery_id")
        return delivery_id, data
    except httpx.HTTPError as exc:
        LOGGER.warning("Failed to claim job: %s", exc)
        return None, None


async def acknowledge_job(client: httpx.AsyncClient, job_id: str, delivery_id: str) -> None:
    try:
        await client.post(f"/api/jobs/{job_id}/ack", json={"delivery_id": delivery_id})
    except httpx.HTTPError as exc:
        LOGGER.error("Failed to acknowledge job %s: %s", job_id[:8], exc)


async def queue_paused(client: httpx.AsyncClient) -> Tuple[bool, Optional[str]]:
    try:
        response = await client.get("/api/queue/state")
        response.raise_for_status()
        state = response.json()
        return state.get("paused", False), state.get("reason")
    except httpx.HTTPError:
        return False, None


@retry(
    stop=stop_after_attempt(5),
    wait=wait_exponential(multiplier=1, min=1, max=10),
    reraise=True,
)
async def update_job_status(
    client: httpx.AsyncClient,
    job_id: str,
    status: str,
    progress: int,
    message: str | None = None,
    *,
    return_code: int | None = None,
    logs: list[str] | None = None,
    pipeline: dict | None = None,
    compliance: dict | None = None,
) -> None:
    payload: dict = {"status": status, "progress": progress}
    optional_fields = {
        "message": message,
        "return_code": return_code,
        "logs": logs,
        "pipeline": pipeline,
        "compliance": compliance,
    }
    payload.update({key: value for key, value in optional_fields.items() if value is not None})
    try:
        response = await client.post(f"/api/jobs/{job_id}/status", json=payload)
        response.raise_for_status()
    except httpx.HTTPError as exc:
        LOGGER.error("Failed to update job %s status: %s", job_id[:8], exc)


async def publish_worker_telemetry(
    client: httpx.AsyncClient, worker_id: str, gpu_state: dict[str, Any]
) -> None:
    payload = {
        "worker_id": worker_id,
        "gpu_available": bool(gpu_state.get("available")),
        "devices": gpu_state.get("devices") or [],
        "cuda_available": bool(gpu_state.get("cuda_available")),
        "nvenc_available": bool(gpu_state.get("nvenc_available")),
        "checked_at": gpu_state.get("checked_at") or datetime.now(timezone.utc).isoformat(),
        "message": gpu_state.get("message"),
    }
    try:
        await client.post("/api/workers/telemetry", json=payload)
    except httpx.HTTPError as exc:
        LOGGER.debug("Failed to publish GPU telemetry: %s", exc)


async def telemetry_loop(
    client: httpx.AsyncClient,
    worker_id: str,
    shutdown: asyncio.Event,
    interval: float | None = None,
    gpu_seen: asyncio.Event | None = None,
) -> None:
    """Publish GPU telemetry and self-heal a lost GPU device mapping.

    When the GPU is unavailable for `GPU_UNAVAILABLE_RESTART_THRESHOLD`
    consecutive probes the worker can never recover on its own (the running
    container's device nodes are stale), so it signals shutdown; the container
    restart policy then re-runs the NVIDIA runtime hooks and re-injects them.

    The loop keeps publishing after signalling: main() only checks shutdown
    between jobs, so an in-flight encode (which can survive a flaky probe)
    finishes first, and without a heartbeat the orchestrator's dead-worker
    reaper would fail that live job after WORKER_TELEMETRY_STALE_SECONDS.
    main() cancels this task once it exits.

    ``gpu_seen`` is set on the first successful probe; main() claims no job
    before that, so a worker restarted onto a host whose GPU never comes back
    does not fail one queued job per restart.
    """
    sleep_for = interval if interval is not None else max(GPU_TELEMETRY_INTERVAL, 5)
    unavailable_streak = 0
    while True:
        try:
            gpu_state = await probe_gpu_state()
            # Decide before publishing: a publish that hangs or raises must not
            # keep a lost GPU from counting toward the restart threshold.
            if gpu_state.get("available"):
                unavailable_streak = 0
                if gpu_seen is not None:
                    gpu_seen.set()
            else:
                unavailable_streak += 1
                if (
                    unavailable_streak >= GPU_UNAVAILABLE_RESTART_THRESHOLD
                    and not shutdown.is_set()
                ):
                    LOGGER.error(
                        "GPU unavailable on %s for %d consecutive checks (%s); exiting after "
                        "any in-flight job so the container restarts and the NVIDIA runtime "
                        "re-injects the devices",
                        worker_id,
                        unavailable_streak,
                        gpu_state.get("message") or "unknown",
                    )
                    shutdown.set()
            await publish_worker_telemetry(client, worker_id, gpu_state)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Telemetry loop error: %s", exc)
        await asyncio.sleep(sleep_for)


async def _ensure_gpu_ready(client: httpx.AsyncClient, job_id: str) -> bool:
    gpu_state = await probe_gpu_state()
    try:
        require_gpu(gpu_state)
        return True
    except RuntimeError as exc:
        # A single probe can be flaky (the reason the telemetry loop has a
        # threshold); confirm the loss before failing the job and exiting.
        LOGGER.warning(
            "GPU check failed before job %s (%s); re-checking in %ss",
            job_id[:8],
            exc,
            GPU_RECHECK_DELAY_SECONDS,
        )
    await asyncio.sleep(GPU_RECHECK_DELAY_SECONDS)
    gpu_state = await probe_gpu_state()
    try:
        require_gpu(gpu_state)
    except RuntimeError as exc:
        message = f"GPU unavailable: {exc}"
        LOGGER.error("%s", message)
        # Request the exit before the HTTP calls, which can hang or raise.
        if SHUTDOWN_REQUESTED is not None and not SHUTDOWN_REQUESTED.is_set():
            LOGGER.error(
                "GPU check failed twice before job %s on %s; exiting so the container restarts "
                "with a fresh GPU mapping instead of failing the rest of the queue",
                job_id[:8],
                WORKER_ID,
            )
            SHUTDOWN_REQUESTED.set()
        await publish_worker_telemetry(client, WORKER_ID, gpu_state)
        await update_job_status(client, job_id, "failed", 0, message)
        return False
    return True


async def _probe_duration(source: Path) -> float:
    analysis = await asyncio.to_thread(probe_file, source)
    try:
        return float(analysis.get("format", {}).get("duration", 0))
    except (TypeError, ValueError):
        LOGGER.debug("Unable to parse duration from ffprobe output for %s", source)
        return 0.0


async def _validate_output(output: Path, expected_duration: float) -> bool:
    if not output.exists():
        LOGGER.warning("Output validation failed: File %s not found", output)
        return False
    try:
        stat = output.stat()
    except OSError as exc:
        LOGGER.warning("Output validation failed: stat error %s", exc)
        return False
    if stat.st_size <= 0:
        LOGGER.warning("Output validation failed: File empty")
        return False
    if expected_duration > 0:
        output_duration = await _probe_duration(output)
        if output_duration <= 0:
            LOGGER.warning("Output validation failed: Duration probe failed (0s)")
            return False
        if abs(output_duration - expected_duration) > 1.0:
            LOGGER.warning(
                "Duration mismatch: Source %.2fs, Output %.2fs (Diff %.2fs)",
                expected_duration,
                output_duration,
                abs(output_duration - expected_duration),
            )
            return False
    return True


def _build_output_path(source: Path) -> Path:
    resolved = resolve_media_path(source)
    return resolved.parent / f"{resolved.stem}-chromecast.mp4"


def _temporary_output_path(output_path: Path) -> Path:
    """Path ffmpeg writes to before the validated output is atomically renamed.

    The ``.part`` suffix (trailing, so the final extension is no longer a video
    one) keeps media servers such as Jellyfin from picking up the in-progress
    file, while the inherited ``-chromecast`` stem keeps the orchestrator's
    scanner from treating it as a finished output (see ``should_track_file``
    and ``is_converted``). ffmpeg can no longer infer the muxer from the name,
    so the builder passes ``-f mp4`` explicitly.
    """
    return output_path.with_name(f"{output_path.name}.part")


def _legacy_temporary_output_path(output_path: Path) -> Path:
    """Pre-``.mp4.part`` scratch name (``X-chromecast.part.mp4``).

    An encode interrupted before the rename shipped can leave one behind; it
    still ends in ``.mp4``, so Jellyfin lists it as a video until removed.
    """
    return output_path.with_name(f"{output_path.stem}.part{output_path.suffix}")


def _finalize_output(writing_path: Path, output_path: Path) -> None:
    """Atomically publish a validated encode as the final output."""
    os.replace(writing_path, output_path)


def _subtitle_streams(analysis: dict | None) -> list[dict]:
    return [
        stream
        for stream in ((analysis or {}).get("streams") or [])
        if stream.get("codec_type") == "subtitle"
    ]


def _existing_sidecars(output_path: Path) -> list[Path]:
    prefix = output_path.stem + "."
    parent = output_path.parent
    if not parent.exists():
        return []
    return sorted(
        entry
        for entry in parent.iterdir()
        if entry.name.startswith(prefix) and entry.suffix.lower() == ".srt"
    )


def _make_builder(analysis: dict, source: Path, output_path: Path) -> FFmpegBuilder:
    return FFmpegBuilder(
        analysis,
        source,
        output_path,
        PROFILES,
        FFMPEG_CAPABILITIES,
        HOST_ENVIRONMENT,
        language_preferences=LANGUAGE_PREFERENCES,
    )


def _embedded_subtitle_input_indices(builder: FFmpegBuilder) -> set[int]:
    """Source subtitle indices the builder embeds in the output.

    Falls back to an empty set when the builder cannot report a selection, so
    the failure mode is the old behaviour (extract all sidecars) rather than
    dropping a subtitle.
    """
    selected = getattr(builder, "selected_subtitle_streams", None)
    if selected is None:
        selector = getattr(builder, "select_subtitle_streams", None)
        if selector is None:
            return set()
        selected, _ = selector()
    return {stream.input_index for stream in selected}


def _remove_duplicate_sidecar(stale: Path) -> None:
    # Best effort, like the rest of the extraction: a sidecar held open or on
    # a read-only share must not fail a finished job.
    if not stale.exists():
        return
    try:
        stale.unlink(missing_ok=True)
        LOGGER.info("Removed duplicate sidecar %s for embedded track", stale)
    except OSError as exc:
        LOGGER.warning("Could not remove duplicate sidecar %s: %s", stale, exc)


async def _extract_text_subtitles(
    source: Path,
    output_path: Path,
    analysis: dict,
    skip_stream_indices: set[int] | None = None,
) -> list[Path]:
    """Export text subtitles in preferred languages as .srt sidecars.

    Bitmap subtitles (PGS/VobSub) cannot become text without OCR; they are
    covered by the delete gate instead. Extraction failures never fail the
    conversion job. ``skip_stream_indices`` holds subtitle streams already
    embedded in the output, whose sidecars would only duplicate the muxed track.
    """
    extracted: list[Path] = []
    skip = skip_stream_indices or set()
    for position, stream in enumerate(_subtitle_streams(analysis)):
        if not _is_text_subtitle(stream):
            continue
        language = (stream.get("tags") or {}).get("language")
        if position in skip:
            LOGGER.info(
                "Subtitle stream 0:s:%s of %s is embedded in the output; skipping sidecar",
                position,
                source,
            )
            # A sidecar written for this track by an older conversion would
            # duplicate the muxed track; it is redundant now, so remove it.
            _remove_duplicate_sidecar(_subtitle_sidecar_path(output_path, position, language))
            continue
        if language and language.lower() not in EXPORT_SUBTITLE_LANGUAGES:
            continue
        sidecar = _subtitle_sidecar_path(output_path, position, language)
        if sidecar.exists():
            extracted.append(sidecar)
            continue
        command = [
            "ffmpeg",
            "-y",
            "-i",
            str(source),
            "-map",
            f"0:s:{position}",
            "-c:s",
            "srt",
            str(sidecar),
        ]
        try:
            process = await asyncio.create_subprocess_exec(*command, stdout=PIPE, stderr=STDOUT)
        except (OSError, FileNotFoundError) as exc:
            LOGGER.warning("Subtitle extraction unavailable (%s); skipping sidecars", exc)
            break
        try:
            stdout, _ = await asyncio.wait_for(
                process.communicate(), timeout=SUBTITLE_EXTRACTION_TIMEOUT
            )
        except asyncio.TimeoutError:
            LOGGER.warning(
                "Subtitle extraction timed out for stream 0:s:%s of %s", position, source
            )
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
            sidecar.unlink(missing_ok=True)
            continue
        if process.returncode != 0 or not sidecar.exists():
            tail = (stdout or b"").decode("utf-8", errors="replace").strip().splitlines()[-3:]
            LOGGER.warning(
                "Subtitle extraction failed for stream 0:s:%s of %s: %s",
                position,
                source,
                " | ".join(tail) or f"exit {process.returncode}",
            )
            sidecar.unlink(missing_ok=True)
            continue
        LOGGER.info("Extracted subtitle sidecar %s", sidecar)
        extracted.append(sidecar)
    return extracted


async def _subtitle_report(
    source: Path,
    output_path: Path,
    source_analysis: dict | None = None,
    sidecars: list[Path] | None = None,
) -> dict:
    """Summarize whether the source's subtitles survived the conversion.

    Preserved means: the source has no subtitles, or the output embeds at
    least one subtitle stream, or .srt sidecar files exist next to it.
    """
    if source_analysis is None:
        source_analysis = await asyncio.to_thread(probe_file, source)
    source_subs = _subtitle_streams(source_analysis)
    if sidecars is None:
        sidecars = _existing_sidecars(output_path)
    embedded = 0
    if source_subs and output_path.exists():
        output_analysis = await asyncio.to_thread(probe_file, output_path)
        embedded = len(_subtitle_streams(output_analysis))
    preserved = not source_subs or embedded > 0 or bool(sidecars)
    return {
        "source_streams": len(source_subs),
        "embedded": embedded,
        "sidecars": len(sidecars),
        "preserved": preserved,
    }


async def _maybe_remove_original(
    source: Path,
    output_path: Path,
    expected_duration: float,
    compliance: dict | None = None,
    subtitle_report: dict | None = None,
) -> bool:
    source = resolve_media_path(source)
    if not REMOVE_ORIGINAL:
        return False
    if not await _validate_output(output_path, expected_duration):
        LOGGER.warning("Keeping original %s because output did not validate", source)
        return False
    if compliance is not None and not compliance.get("compliant"):
        LOGGER.warning(
            "Keeping original %s because output is not Chromecast compliant: %s",
            source,
            "; ".join(compliance.get("issues") or []) or "no detail",
        )
        return False
    if subtitle_report is None:
        subtitle_report = await _subtitle_report(source, output_path)
    if not subtitle_report.get("preserved", True):
        LOGGER.warning(
            "Keeping original %s because its %s subtitle stream(s) were not preserved "
            "(none embedded in output, no .srt sidecars)",
            source,
            subtitle_report.get("source_streams"),
        )
        return False
    try:
        source.unlink()
    except OSError as exc:
        LOGGER.warning("Failed to remove original %s: %s", source, exc)
        return False
    LOGGER.info("Removed original %s after verifying output at %s", source, output_path)
    return True


async def _probe_output_compliance(output_path: Path) -> dict:
    if not output_path.exists():
        return compliance_failure([f"Output file not found at {output_path}"])
    analysis = await asyncio.to_thread(probe_file, output_path)
    return evaluate_chromecast_compliance(analysis)


async def handle_verify_job(client: httpx.AsyncClient, job: dict) -> None:
    """Probe an existing converted output and report Chromecast compliance.

    Verify jobs never fail: problems are reported as compliance issues so the
    library entry keeps its converted state.
    """
    job_id = job["id"]
    source_path = job["path"]
    request_id = job.get("request_id")
    token = _current_request_id.set(request_id)
    try:
        output_path = _build_output_path(resolve_media_path(source_path))
        LOGGER.info("Verifying output %s for job %s", output_path, job_id[:8])
        compliance = await _probe_output_compliance(output_path)
        if compliance.get("compliant"):
            message = "Output verified Chromecast compliant"
        else:
            issues = "; ".join(compliance.get("issues") or [])
            message = f"Output is not Chromecast compliant: {issues}"
            LOGGER.warning("Job %s: %s", job_id[:8], message)
        await update_job_status(client, job_id, "completed", 100, message, compliance=compliance)
    except Exception as exc:  # noqa: BLE001
        LOGGER.error("Verify job %s failed: %s", job_id[:8], exc)
        await update_job_status(
            client,
            job_id,
            "completed",
            100,
            f"Verification error: {exc}",
            compliance=compliance_failure([f"Verification error: {exc}"]),
        )
    finally:
        _current_request_id.reset(token)


async def handle_delete_job(client: httpx.AsyncClient, job: dict) -> None:
    job_id = job["id"]
    source_path = job["path"]
    request_id = job.get("request_id")
    token = _current_request_id.set(request_id)
    try:
        LOGGER.info("Processing DELETE job %s for %s", job_id[:8], source_path)
        path = resolve_media_path(source_path)
        if not path.exists():
            await update_job_status(client, job_id, "completed", 100, "File already missing")
            return

        if path.is_dir():
            raise ValueError("Path is a directory")

        # Deleting the original is irreversible; every path to unlink goes
        # through the same gate: the converted output must exist, match the
        # source duration, and verify as Chromecast compliant.
        output_path = _build_output_path(path)
        expected_duration = await _probe_duration(path)
        if not await _validate_output(output_path, expected_duration):
            raise ValueError(
                f"Refusing to delete original: converted output at {output_path} "
                "is missing or failed duration validation"
            )
        compliance = await _probe_output_compliance(output_path)
        if not compliance.get("compliant"):
            issues = "; ".join(compliance.get("issues") or []) or "no detail"
            raise ValueError(
                "Refusing to delete original: converted output is not "
                f"Chromecast compliant ({issues}). Reprocess the entry first."
            )
        subtitle_report = await _subtitle_report(path, output_path)
        if not subtitle_report.get("preserved", True):
            raise ValueError(
                "Refusing to delete original: source has "
                f"{subtitle_report['source_streams']} subtitle stream(s) but the "
                "converted output embeds none and no .srt sidecars exist"
            )

        path.unlink()
        await update_job_status(client, job_id, "completed", 100, "File deleted")
        LOGGER.info("Deleted file %s", path)
    except Exception as exc:
        LOGGER.error("Delete job failed: %s", exc)
        await update_job_status(client, job_id, "failed", 0, str(exc))
    finally:
        _current_request_id.reset(token)


async def process_job(client: httpx.AsyncClient, job: dict) -> None:  # noqa: C901
    job_id = job["id"]
    if job.get("job_type") == "delete":
        await handle_delete_job(client, job)
        return
    if job.get("job_type") == "verify":
        await handle_verify_job(client, job)
        return

    request_id = job.get("request_id")
    token = _current_request_id.set(request_id)
    try:
        source = job["path"]
        playback_target = resolve_media_path(source)
        LOGGER.info("Picked up job %s for %s (resolved %s)", job_id[:8], source, playback_target)
        await update_job_status(client, job_id, "running", 5, "Allocated to GPU worker")
        if not playback_target.exists():
            message = f"Source file not found: {source}"
            LOGGER.error("%s", message)
            await update_job_status(client, job_id, "failed", 0, message)
            return

        if not await _ensure_gpu_ready(client, job_id):
            return

        analysis = await asyncio.to_thread(probe_file, playback_target)
        analysis = analysis or {}
        duration = _extract_duration(analysis)
        LOGGER.info("Media analysis for %s: %s", job_id[:8], _media_summary(analysis))
        if duration == 0:
            LOGGER.warning("Duration probe for %s returned 0 seconds", playback_target)

        output_path = _build_output_path(playback_target)
        encoding = await resolve_encoding_for_job(job, client)
        if not encoding:
            LOGGER.warning(
                "No encoding settings supplied for profile %s; using defaults.",
                job.get("profile"),
            )

        pipeline = job.get("pipeline")
        if not pipeline and isinstance(encoding, dict):
            pipeline = encoding.get("pipeline")

        analysis["encoding"] = encoding
        analysis["profile"] = job.get("profile")
        if pipeline:
            analysis["pipeline"] = pipeline

        if not job.get("force", False) and await _validate_output(output_path, duration):
            message = f"Output already present at {output_path}; skipping encode"
            # Skip nothing here: we cannot tell which source track an existing
            # output embeds (a plain and an SDH track of one language probe
            # alike), and a wrong skip would lose a track the delete gate then
            # counts as preserved. A duplicate sidecar is the safe failure.
            sidecars = await _extract_text_subtitles(playback_target, output_path, analysis)
            compliance = await _probe_output_compliance(output_path)
            subtitle_report = await _subtitle_report(
                playback_target, output_path, source_analysis=analysis, sidecars=sidecars
            )
            compliance["subtitles"] = subtitle_report
            await update_job_status(
                client, job_id, "completed", 100, message, compliance=compliance
            )
            LOGGER.info("Job %s completed from existing output %s", job_id[:8], output_path)
            if await _maybe_remove_original(
                playback_target,
                output_path,
                duration,
                compliance,
                subtitle_report=subtitle_report,
            ):
                await update_job_status(
                    client,
                    job_id,
                    "completed",
                    100,
                    f"{message}. Original removed",
                    compliance=compliance,
                )
            return

        writing_path = _temporary_output_path(output_path)
        # Clean up any partial file left behind by a crashed/aborted attempt so
        # ffmpeg never appends to stale data.
        writing_path.unlink(missing_ok=True)
        legacy = _legacy_temporary_output_path(output_path)
        try:
            legacy.unlink(missing_ok=True)
        except OSError as exc:
            # Only a leftover; it no longer blocks the encode.
            LOGGER.warning("Could not remove leftover %s: %s", legacy, exc)
        builder = _make_builder(analysis, playback_target, writing_path)
        try:
            command = builder.build()
        except RuntimeError as exc:
            message = f"Validation failed: {exc}"
            LOGGER.error("%s", message)
            await update_job_status(client, job_id, "failed", 0, message)
            return

        pipeline_info = analysis.get("pipeline") or {}
        LOGGER.info(
            "Job %s pipeline: decode=%s scale=%s encode=%s attempt=%s/%s",
            job_id[:8],
            pipeline_info.get("decode_type"),
            pipeline_info.get("scale_type"),
            pipeline_info.get("encode_type"),
            pipeline_info.get("attempt"),
            pipeline_info.get("max_attempts"),
        )

        filter_chain = _extract_filter_chain(command)
        if filter_chain:
            LOGGER.info("Job %s video filters: %s", job_id[:8], filter_chain)

        loop = asyncio.get_running_loop()
        progress_callback, _, _ = _progress_callback_factory(duration, loop, client, job_id)

        return_code, ffmpeg_logs = await run_conversion(
            command,
            progress_callback,
            timeout=FFMPEG_TIMEOUT,
            idle_timeout=FFMPEG_IDLE_TIMEOUT,
        )

        if return_code == 0:
            message = f"Encoding finished to {output_path}"
            if not await _validate_output(writing_path, duration):
                writing_path.unlink(missing_ok=True)
                await update_job_status(
                    client,
                    job_id,
                    "failed",
                    0,
                    f"Encoding finished but output missing or invalid at {output_path}",
                )
                return
            # Publish only fully-validated output so a scan can never mistake a
            # partial encode for a finished one (which queued spurious verifies).
            _finalize_output(writing_path, output_path)
            sidecars = await _extract_text_subtitles(
                playback_target,
                output_path,
                analysis,
                skip_stream_indices=_embedded_subtitle_input_indices(builder),
            )
            compliance = await _probe_output_compliance(output_path)
            subtitle_report = await _subtitle_report(
                playback_target, output_path, source_analysis=analysis, sidecars=sidecars
            )
            compliance["subtitles"] = subtitle_report
            if not compliance.get("compliant"):
                LOGGER.warning(
                    "Job %s output is not Chromecast compliant: %s",
                    job_id[:8],
                    "; ".join(compliance.get("issues") or []),
                )
            if not subtitle_report["preserved"]:
                message = (
                    f"{message}; WARNING: {subtitle_report['source_streams']} subtitle "
                    "stream(s) not preserved (bitmap subtitles require burn-in)"
                )
                LOGGER.warning(
                    "Job %s: %s subtitle stream(s) from %s were not preserved",
                    job_id[:8],
                    subtitle_report["source_streams"],
                    playback_target,
                )
            removed = await _maybe_remove_original(
                playback_target, output_path, duration, compliance, subtitle_report=subtitle_report
            )
            if removed:
                message = f"{message} (original removed)"
            await update_job_status(
                client, job_id, "completed", 100, message, compliance=compliance
            )
            LOGGER.info("Job %s completed, output: %s", job_id[:8], output_path)
        else:
            writing_path.unlink(missing_ok=True)
            classification = classify_ffmpeg_error(ffmpeg_logs, return_code)
            message = f"FFmpeg exited with code {return_code}"
            if ffmpeg_logs:
                LOGGER.error(
                    "Job %s failed (code %s). Last FFmpeg output:\n%s",
                    job_id[:8],
                    return_code,
                    "\n".join(ffmpeg_logs),
                )
                message = (
                    f"{message}; {classification.get('category')}: "
                    f"{classification.get('message')}"
                )
            if classification.get("category") == "nvenc_unavailable":
                FFMPEG_CAPABILITIES.refresh()
            await update_job_status(
                client,
                job_id,
                "failed",
                0,
                message,
                return_code=return_code,
                logs=ffmpeg_logs,
                pipeline=pipeline_info or pipeline,
            )
    finally:
        _current_request_id.reset(token)


async def main() -> None:
    global SHUTDOWN_REQUESTED
    LOGGER.info(
        "GPU worker starting; polling %s every %ss (log level %s)",
        ORCHESTRATOR_URL,
        POLL_INTERVAL,
        LOG_LEVEL,
    )
    last_pause_reason: Optional[str] = None
    async with httpx.AsyncClient(base_url=ORCHESTRATOR_URL, timeout=30.0) as client:
        shutdown = asyncio.Event()
        SHUTDOWN_REQUESTED = shutdown
        gpu_seen = asyncio.Event()
        telemetry_task = asyncio.create_task(
            telemetry_loop(client, WORKER_ID, shutdown, gpu_seen=gpu_seen)
        )
        waiting_logged = False
        try:
            while not shutdown.is_set():
                if not gpu_seen.is_set():
                    # Claim nothing until a probe has seen the GPU: a restart
                    # onto a host whose GPU is still gone must not fail a job.
                    if not waiting_logged:
                        LOGGER.info(
                            "Worker %s waiting for a working GPU before claiming jobs", WORKER_ID
                        )
                        waiting_logged = True
                    await asyncio.sleep(1)
                    continue
                paused, reason = await queue_paused(client)
                if paused:
                    if reason != last_pause_reason:
                        LOGGER.warning("Job queue paused: %s", reason or "no reason provided")
                        last_pause_reason = reason
                    await asyncio.sleep(POLL_INTERVAL)
                    continue
                last_pause_reason = None

                delivery_id, job = await claim_job(client)
                if not job or not delivery_id:
                    LOGGER.debug("No job available; sleeping for %ss", POLL_INTERVAL)
                    await asyncio.sleep(POLL_INTERVAL)
                    continue

                try:
                    await process_job(client, job)
                except Exception as exc:  # noqa: BLE001
                    LOGGER.exception("Job %s failed: %s", job["id"][:8], exc)
                    await update_job_status(client, job["id"], "failed", 0, str(exc))
                finally:
                    await acknowledge_job(client, job["id"], delivery_id)
                await asyncio.sleep(1)
            LOGGER.error(
                "GPU worker %s shutting down so the container restarts with a fresh GPU mapping",
                WORKER_ID,
            )
        finally:
            telemetry_task.cancel()
            with suppress(asyncio.CancelledError):
                await telemetry_task


def handle_exception(exc_type, exc_value, exc_traceback):
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_traceback)
        return
    LOGGER.critical("Uncaught exception", exc_info=(exc_type, exc_value, exc_traceback))


sys.excepthook = handle_exception


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        LOGGER.critical("Fatal error in worker main loop", exc_info=exc)
        sys.exit(1)
