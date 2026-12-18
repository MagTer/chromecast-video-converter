import pytest
from app import worker


@pytest.fixture(autouse=True)
def _no_shared_gpu_probe(monkeypatch):
    # probe_gpu_state shares an in-flight probe through a module global; a
    # probe left running by one test must not be joined by the next.
    monkeypatch.setattr(worker, "_GPU_PROBE_INFLIGHT", None)
    # The ffmpeg capability cache is per process; each test probes afresh.
    monkeypatch.setattr(worker, "_FFMPEG_SUPPORT_CACHE", None)
