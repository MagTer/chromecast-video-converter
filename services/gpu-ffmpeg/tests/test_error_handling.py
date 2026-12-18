# Add services/gpu-ffmpeg to path so we can import app
import asyncio
import contextlib
import subprocess
import sys
import threading
import time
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
    assert signalled_at >= 2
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


class _FakeDev:
    """Stand-in for Path("/dev") whose glob finds leftover NVIDIA device nodes."""

    def glob(self, pattern):  # noqa: ARG002
        return [Path("/dev/nvidia0")]


def _ffmpeg_lists_nvenc(cmd, **kwargs):  # noqa: ARG001
    if cmd[0] == "ffmpeg":
        listing = {"-hwaccels": "cuda\n", "-encoders": " V..... h264_nvenc\n"}.get(cmd[-1], "")
        return subprocess.CompletedProcess(cmd, 0, stdout=listing, stderr="")
    raise AssertionError(f"unexpected command {cmd}")


def test_gpu_unavailable_when_nvidia_smi_fails_but_device_nodes_remain(monkeypatch):
    # After a host driver update NVML can fail while /dev/nvidia0 still exists
    # and the ffmpeg build still lists NVENC; that must not count as a GPU.
    def fake_run(cmd, **kwargs):
        if cmd[0] == "nvidia-smi":
            raise subprocess.CalledProcessError(
                9,
                cmd,
                output="",
                stderr="Failed to initialize NVML: Driver/library version mismatch\n",
            )
        return _ffmpeg_lists_nvenc(cmd, **kwargs)

    monkeypatch.setattr(worker.subprocess, "run", fake_run)
    monkeypatch.setattr(worker, "Path", lambda _path: _FakeDev())

    state = worker.snapshot_gpu_state()

    assert state["available"] is False
    assert state["devices"] == ["nvidia0"]
    assert "Driver/library version mismatch" in state["message"]


def test_gpu_unavailable_when_nvidia_smi_times_out(monkeypatch):
    seen_timeouts = []

    def fake_run(cmd, **kwargs):
        seen_timeouts.append(kwargs.get("timeout"))
        if cmd[0] == "nvidia-smi":
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        return _ffmpeg_lists_nvenc(cmd, **kwargs)

    monkeypatch.setattr(worker.subprocess, "run", fake_run)
    monkeypatch.setattr(worker, "Path", lambda _path: _FakeDev())

    state = worker.snapshot_gpu_state()

    assert state["available"] is False
    assert "nvidia-smi probe failed" in state["message"]
    # Every probe command is bounded, not only nvidia-smi.
    assert seen_timeouts and all(
        t == worker.GPU_PROBE_COMMAND_TIMEOUT_SECONDS for t in seen_timeouts
    )


def test_gpu_available_when_nvidia_smi_lists_a_gpu(monkeypatch):
    def fake_run(cmd, **kwargs):
        if cmd[0] == "nvidia-smi":
            return subprocess.CompletedProcess(
                cmd, 0, stdout="NVIDIA GeForce RTX 3060\n", stderr=""
            )
        return _ffmpeg_lists_nvenc(cmd, **kwargs)

    monkeypatch.setattr(worker.subprocess, "run", fake_run)

    state = worker.snapshot_gpu_state()

    assert state["available"] is True
    assert state["devices"] == ["NVIDIA GeForce RTX 3060"]


def test_hung_gpu_probe_does_not_block_the_event_loop(monkeypatch):
    release = threading.Event()

    def hung_snapshot():
        release.wait(timeout=10)
        return {"available": True}

    monkeypatch.setattr(worker, "snapshot_gpu_state", hung_snapshot)
    monkeypatch.setattr(worker, "GPU_PROBE_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(worker, "_GPU_PROBE_INFLIGHT", None)

    async def run():
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                ticks += 1
                await asyncio.sleep(0.01)

        ticking = asyncio.create_task(ticker())
        first = await worker.probe_gpu_state()
        await asyncio.sleep(0.05)
        # The stuck probe thread is not piled onto: the next call joins it and
        # gives up after its own budget without starting another thread.
        second = await worker.probe_gpu_state()
        ticking.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await ticking
        return first, second, ticks

    try:
        first, second, ticks = asyncio.run(run())
    finally:
        release.set()

    assert first["available"] is False
    assert "hung" in first["message"]
    assert second["available"] is False
    assert "hung" in second["message"]
    assert ticks > 5
    assert sum(t.name == "gpu-probe" for t in threading.enumerate()) <= 1


def test_hung_gpu_probes_count_toward_restart(monkeypatch):
    release = threading.Event()

    def hung_snapshot():
        release.wait(timeout=10)
        return {"available": True}

    async def fake_publish(*args, **kwargs):  # noqa: ARG001
        return None

    monkeypatch.setattr(worker, "snapshot_gpu_state", hung_snapshot)
    monkeypatch.setattr(worker, "publish_worker_telemetry", fake_publish)
    monkeypatch.setattr(worker, "GPU_PROBE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(worker, "GPU_UNAVAILABLE_RESTART_THRESHOLD", 3)
    monkeypatch.setattr(worker, "_GPU_PROBE_INFLIGHT", None)

    async def run_loop():
        shutdown = asyncio.Event()
        task = asyncio.create_task(worker.telemetry_loop(None, "worker-1", shutdown, interval=0))
        await asyncio.wait_for(shutdown.wait(), timeout=5)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        return shutdown.is_set()

    try:
        assert asyncio.run(run_loop()) is True
    finally:
        release.set()


def test_overlapping_gpu_probes_share_one_result(monkeypatch):
    # The telemetry loop and the pre-job check can probe at the same time; a
    # healthy but slow probe must not be reported as hung to the second caller.
    calls = {"count": 0}

    def slow_snapshot():
        calls["count"] += 1
        time.sleep(0.3)
        return {"available": True, "message": ""}

    monkeypatch.setattr(worker, "snapshot_gpu_state", slow_snapshot)
    monkeypatch.setattr(worker, "GPU_PROBE_TIMEOUT_SECONDS", 5.0)
    monkeypatch.setattr(worker, "_GPU_PROBE_INFLIGHT", None)

    async def run():
        return await asyncio.gather(worker.probe_gpu_state(), worker.probe_gpu_state())

    first, second = asyncio.run(run())

    assert first["available"] is True
    assert second["available"] is True
    assert calls["count"] == 1


def test_cancelled_joined_caller_does_not_cancel_shared_probe(monkeypatch):
    # A caller that is cancelled must not cancel the probe another awaits.
    release = threading.Event()

    def gated_snapshot():
        release.wait(timeout=10)
        return {"available": True, "message": ""}

    monkeypatch.setattr(worker, "snapshot_gpu_state", gated_snapshot)
    monkeypatch.setattr(worker, "GPU_PROBE_TIMEOUT_SECONDS", 5.0)
    monkeypatch.setattr(worker, "_GPU_PROBE_INFLIGHT", None)

    async def run():
        impatient = asyncio.create_task(worker.probe_gpu_state())
        await asyncio.sleep(0.05)
        patient = asyncio.create_task(worker.probe_gpu_state())
        await asyncio.sleep(0.05)
        impatient.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await impatient
        release.set()
        return await patient

    try:
        assert asyncio.run(run())["available"] is True
    finally:
        release.set()


def test_cancelled_first_caller_leaves_shared_probe_intact(monkeypatch):
    # Cancelling the only waiter before the probe thread gets to run (e.g. the
    # telemetry task at shutdown) must neither cancel the shared result nor
    # make the probe thread raise when it delivers.
    thread_errors: list[BaseException] = []
    deferred: list[threading.Thread] = []
    real_thread = threading.Thread

    class DeferredThread:
        """Starts the probe thread only when the test says so."""

        def __init__(self, *args, **kwargs):
            self._thread = real_thread(*args, **kwargs)

        def start(self):
            deferred.append(self._thread)

    monkeypatch.setattr(worker, "snapshot_gpu_state", lambda: {"available": True, "message": ""})
    monkeypatch.setattr(worker, "GPU_PROBE_TIMEOUT_SECONDS", 5.0)
    monkeypatch.setattr(worker, "_GPU_PROBE_INFLIGHT", None)
    monkeypatch.setattr(worker.threading, "Thread", DeferredThread)
    monkeypatch.setattr(threading, "excepthook", lambda args: thread_errors.append(args.exc_value))

    async def run():
        first = asyncio.create_task(worker.probe_gpu_state())
        await asyncio.sleep(0)  # let it create the probe and start waiting
        first.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await first
        await asyncio.sleep(0)  # let the cancellation reach the shared result
        shared = worker._GPU_PROBE_INFLIGHT[0]
        for thread in deferred:
            thread.start()
            thread.join(timeout=5)
        return shared

    shared = asyncio.run(run())
    assert not shared.cancelled()
    assert shared.result(timeout=5)["available"] is True
    assert thread_errors == []


def test_oserror_from_nvidia_smi_counts_as_unavailable(monkeypatch):
    # PermissionError/EIO from a stale runtime-injected binary is a failed
    # probe, not an exception that skips the telemetry loop's streak.
    def boom(*args, **kwargs):
        raise PermissionError(13, "Permission denied", args[0][0])

    monkeypatch.setattr(worker.subprocess, "run", boom)
    monkeypatch.setattr(worker, "_GPU_PROBE_INFLIGHT", None)
    state = asyncio.run(worker.probe_gpu_state())
    assert state["available"] is False
    assert "nvidia-smi probe failed" in state["message"]
    assert "ffmpeg hwaccel probe failed" in state["message"]


def test_unexpected_probe_error_counts_toward_restart_threshold(monkeypatch):
    def broken_snapshot():
        raise RuntimeError("unexpected")

    published: list[dict] = []

    async def fake_publish(client, worker_id, state):
        published.append(state)

    monkeypatch.setattr(worker, "snapshot_gpu_state", broken_snapshot)
    monkeypatch.setattr(worker, "publish_worker_telemetry", fake_publish)
    monkeypatch.setattr(worker, "GPU_UNAVAILABLE_RESTART_THRESHOLD", 2)
    monkeypatch.setattr(worker, "_GPU_PROBE_INFLIGHT", None)

    async def run():
        shutdown = asyncio.Event()
        task = asyncio.create_task(worker.telemetry_loop(None, "w", shutdown, interval=0.01))
        await asyncio.wait_for(shutdown.wait(), timeout=5)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        return shutdown.is_set()

    assert asyncio.run(run()) is True
    assert published and all(s["available"] is False for s in published)
    assert "GPU probe error" in published[0]["message"]


def test_recheck_waits_for_a_slow_probe_instead_of_failing(monkeypatch):
    # The pre-job re-check joins a probe that outlived the first wait; it gets
    # its own full budget, so a slow but healthy probe does not fail the job.
    calls = {"count": 0}

    def slow_snapshot():
        calls["count"] += 1
        time.sleep(0.3)
        return {"available": True, "message": ""}

    monkeypatch.setattr(worker, "snapshot_gpu_state", slow_snapshot)
    monkeypatch.setattr(worker, "GPU_PROBE_TIMEOUT_SECONDS", 0.2)

    async def run():
        first = await worker.probe_gpu_state()  # gives up at 0.2 s
        await asyncio.sleep(0.05)
        second = await worker.probe_gpu_state()  # joins, result at 0.3 s
        return first, second

    first, second = asyncio.run(run())
    assert first["available"] is False
    assert second["available"] is True
    assert calls["count"] == 1


def test_caller_timeout_does_not_cancel_shared_probe(monkeypatch):
    # Callers whose wait times out leave the shared result intact.
    release = threading.Event()

    def gated_snapshot():
        release.wait(timeout=10)
        return {"available": True, "message": ""}

    monkeypatch.setattr(worker, "snapshot_gpu_state", gated_snapshot)
    monkeypatch.setattr(worker, "GPU_PROBE_TIMEOUT_SECONDS", 0.1)

    async def run():
        first, second = await asyncio.gather(worker.probe_gpu_state(), worker.probe_gpu_state())
        return first, second, worker._GPU_PROBE_INFLIGHT[0]

    try:
        first, second, shared = asyncio.run(run())
        assert first["available"] is False and second["available"] is False
        assert not shared.cancelled()
        release.set()
        assert shared.result(timeout=5)["available"] is True
    finally:
        release.set()


def test_ffmpeg_listings_are_cached_after_a_clean_probe(monkeypatch):
    commands: list[str] = []

    def fake_run(cmd, *args, **kwargs):
        commands.append(cmd[0])
        if cmd[0] == "nvidia-smi":
            return subprocess.CompletedProcess(cmd, 0, stdout="RTX\n", stderr="")
        out = {"-hwaccels": "cuda\n", "-encoders": " V h264_nvenc\n", "-filters": ""}[cmd[-1]]
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    monkeypatch.setattr(worker.subprocess, "run", fake_run)
    assert worker.snapshot_gpu_state()["available"] is True
    assert worker.snapshot_gpu_state()["available"] is True
    assert commands.count("ffmpeg") == 3
    assert commands.count("nvidia-smi") == 2


def test_telemetry_counts_gpu_loss_even_when_publish_fails(monkeypatch):
    async def failing_publish(*args, **kwargs):  # noqa: ARG001
        raise RuntimeError("orchestrator broke")

    monkeypatch.setattr(
        worker, "snapshot_gpu_state", lambda: {"available": False, "message": "gone"}
    )
    monkeypatch.setattr(worker, "publish_worker_telemetry", failing_publish)
    monkeypatch.setattr(worker, "GPU_UNAVAILABLE_RESTART_THRESHOLD", 2)

    async def run():
        shutdown = asyncio.Event()
        task = asyncio.create_task(worker.telemetry_loop(None, "w", shutdown, interval=0.01))
        await asyncio.wait_for(shutdown.wait(), timeout=5)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        return shutdown.is_set()

    assert asyncio.run(run()) is True
