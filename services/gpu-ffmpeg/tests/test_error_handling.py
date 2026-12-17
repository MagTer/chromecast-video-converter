# Add services/gpu-ffmpeg to path so we can import app
import asyncio
import contextlib
import subprocess
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).parents[1]))

from app import worker  # type: ignore  # noqa: E402
from app.worker import (  # type: ignore  # noqa: E402
    _augment_analysis_with_video_metadata,
    classify_ffmpeg_error,
)


def test_classify_ffmpeg_error_retryable_and_category():
    logs = [
        "Some info",
        "Device busy or resource temporarily unavailable",
    ]
    result = classify_ffmpeg_error(logs, return_code=1)
    assert result["category"] == "device_busy"
    assert result["retryable"] is True


def test_classify_ffmpeg_error_unknown_defaults():
    result = classify_ffmpeg_error([], return_code=1)
    assert result["category"] == "unknown"
    assert result["retryable"] is False


def test_augment_analysis_adds_hdr_metadata():
    analysis = {
        "streams": [
            {
                "codec_type": "video",
                "pix_fmt": "yuv420p10le",
                "color_transfer": "smpte2084",
            }
        ]
    }
    enriched = _augment_analysis_with_video_metadata(analysis)
    assert enriched["streams"][0]["is_hdr"] is True
    assert enriched["streams"][0]["bit_depth"] == 10


def test_augment_analysis_10bit_sdr_is_not_hdr():
    analysis = {
        "streams": [
            {
                "codec_type": "video",
                "pix_fmt": "yuv420p10le",
                # No colour transfer or HDR side data: 10-bit SDR rip
            }
        ]
    }
    enriched = _augment_analysis_with_video_metadata(analysis)
    assert enriched["streams"][0]["is_hdr"] is False
    assert enriched["streams"][0]["bit_depth"] == 10


def test_probe_file_handles_timeout(monkeypatch, tmp_path):
    target = tmp_path / "movie.mkv"
    target.write_bytes(b"fake")

    def fake_run(*args, **kwargs):  # noqa: ARG001
        raise subprocess.TimeoutExpired(cmd="ffprobe", timeout=worker.FFPROBE_TIMEOUT)

    monkeypatch.setattr(worker.subprocess, "run", fake_run)

    result = worker.probe_file(target)
    assert result == {}


def test_run_conversion_filters_progress_noise(monkeypatch):
    lines = [
        b"[hevc @ 0x1] decoder warning\n",
        b"frame=  100 fps= 25 q=18.0 size=1024KiB\n",
        b"fps=25.00\n",
        b"stream_0_0_q=18.0\n",
        b"bitrate=5000kbits/s\n",
        b"total_size=1048576\n",
        b"out_time_us=1000000\n",
        b"out_time_ms=1000000\n",
        b"out_time=00:00:01.000000\n",
        b"dup_frames=0\n",
        b"drop_frames=0\n",
        b"speed=1.5x\n",
        b"progress=continue\n",
        b"Conversion failed!\n",
        b"",  # EOF
    ]

    class FakeStdout:
        def __init__(self, items):
            self._items = list(items)

        async def readline(self):
            return self._items.pop(0)

    class FakeProcess:
        def __init__(self):
            self.stdout = FakeStdout(lines)

        async def wait(self):
            return 0

    async def fake_create(*args, **kwargs):  # noqa: ARG001
        return FakeProcess()

    monkeypatch.setattr(worker.asyncio, "create_subprocess_exec", fake_create)

    progress_ticks: list[int] = []
    code, logs = asyncio.run(worker.run_conversion(["ffmpeg"], progress_ticks.append))

    assert code == 0
    # Progress telemetry must reach the callback but stay out of the log buffer
    assert progress_ticks == [1000000]
    assert logs == ["[hevc @ 0x1] decoder warning", "Conversion failed!"]


def test_run_conversion_handles_missing_binary(monkeypatch):
    async def fake_create(*args, **kwargs):  # noqa: ARG001
        raise FileNotFoundError("ffmpeg not found")

    monkeypatch.setattr(worker.asyncio, "create_subprocess_exec", fake_create)
    code, logs = asyncio.run(worker.run_conversion(["ffmpeg"], lambda _: None))

    assert code == 127
    assert logs == ["ffmpeg not found"]


def test_restart_threshold_accepts_positive_integers():
    assert worker._parse_restart_threshold("5") == 5
    assert worker._parse_restart_threshold(" 1 ") == 1
    assert worker._parse_restart_threshold(None) == 3
    assert worker._parse_restart_threshold("") == 3


def test_restart_threshold_falls_back_on_invalid_values():
    # Non-integers and values below 1 must not crash the worker at import.
    for raw in ("abc", "2.5", "0", "-3"):
        assert worker._parse_restart_threshold(raw) == 3


def test_telemetry_loop_self_heals_sustained_gpu_loss(monkeypatch):
    calls = {"count": 0}

    def fake_snapshot():
        calls["count"] += 1
        return {"available": False, "message": "nvidia-smi not installed"}

    async def fake_publish(*args, **kwargs):  # noqa: ARG001
        return None

    monkeypatch.setattr(worker, "snapshot_gpu_state", fake_snapshot)
    monkeypatch.setattr(worker, "publish_worker_telemetry", fake_publish)
    monkeypatch.setattr(worker, "GPU_UNAVAILABLE_RESTART_THRESHOLD", 2)

    async def run_loop():
        shutdown = asyncio.Event()
        task = asyncio.create_task(worker.telemetry_loop(None, "worker-1", shutdown, interval=0))
        await asyncio.wait_for(shutdown.wait(), timeout=5)
        signalled_at = calls["count"]
        # Shutdown is only a signal: the loop must keep publishing so an
        # in-flight job is not reaped as a dead worker before main() exits.
        for _ in range(20):
            await asyncio.sleep(0)
        still_running = not task.done()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        return signalled_at, still_running

    signalled_at, still_running = asyncio.run(run_loop())
    assert signalled_at == 2
    assert still_running
    assert calls["count"] > signalled_at


def test_failed_pre_job_gpu_check_requests_shutdown(monkeypatch):
    statuses: list[str] = []

    def fake_snapshot():
        return {"available": False, "message": "nvidia-smi not installed"}

    async def fake_publish(*args, **kwargs):  # noqa: ARG001
        return None

    async def fake_status(client, job_id, status, *args, **kwargs):  # noqa: ARG001
        statuses.append(status)

    monkeypatch.setattr(worker, "snapshot_gpu_state", fake_snapshot)
    monkeypatch.setattr(worker, "publish_worker_telemetry", fake_publish)
    monkeypatch.setattr(worker, "update_job_status", fake_status)
    monkeypatch.setattr(worker, "GPU_RECHECK_DELAY_SECONDS", 0)

    async def run_check():
        shutdown = asyncio.Event()
        monkeypatch.setattr(worker, "SHUTDOWN_REQUESTED", shutdown)
        ready = await worker._ensure_gpu_ready(None, "abcdef1234")
        return ready, shutdown.is_set()

    ready, shutdown_set = asyncio.run(run_check())
    # The job fails, and the worker stops claiming more so the rest of the
    # queue is not failed before the container restarts.
    assert ready is False
    assert statuses == ["failed"]
    assert shutdown_set


def test_flaky_pre_job_gpu_check_is_rechecked(monkeypatch):
    probes = iter(
        [
            {"available": False, "message": "nvidia-smi timed out"},
            {
                "available": True,
                "devices": ["GPU 0"],
                "cuda_available": True,
                "nvenc_available": True,
            },
        ]
    )
    statuses: list[str] = []

    async def fake_status(client, job_id, status, *args, **kwargs):  # noqa: ARG001
        statuses.append(status)

    monkeypatch.setattr(worker, "snapshot_gpu_state", lambda: next(probes))

    def fake_require(state):
        if not state["available"]:
            raise RuntimeError(state["message"])

    monkeypatch.setattr(worker, "require_gpu", fake_require)
    monkeypatch.setattr(worker, "update_job_status", fake_status)
    monkeypatch.setattr(worker, "GPU_RECHECK_DELAY_SECONDS", 0)

    async def run_check():
        shutdown = asyncio.Event()
        monkeypatch.setattr(worker, "SHUTDOWN_REQUESTED", shutdown)
        ready = await worker._ensure_gpu_ready(None, "abcdef1234")
        return ready, shutdown.is_set()

    ready, shutdown_set = asyncio.run(run_check())
    # One flaky probe neither fails the job nor stops the worker.
    assert ready is True
    assert statuses == []
    assert not shutdown_set


def test_telemetry_loop_marks_gpu_seen_on_first_good_probe(monkeypatch):
    probes = iter([{"available": False}, {"available": True}])

    def fake_snapshot():
        return next(probes, {"available": True})

    async def fake_publish(*args, **kwargs):  # noqa: ARG001
        return None

    monkeypatch.setattr(worker, "snapshot_gpu_state", fake_snapshot)
    monkeypatch.setattr(worker, "publish_worker_telemetry", fake_publish)

    async def run_loop():
        shutdown = asyncio.Event()
        gpu_seen = asyncio.Event()
        task = asyncio.create_task(
            worker.telemetry_loop(None, "worker-1", shutdown, interval=0, gpu_seen=gpu_seen)
        )
        # main() claims no job until this is set, so a restart onto a host
        # without a working GPU fails nothing.
        await asyncio.wait_for(gpu_seen.wait(), timeout=5)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        return shutdown.is_set()

    assert asyncio.run(run_loop()) is False
