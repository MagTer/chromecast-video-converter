from __future__ import annotations

import importlib
import os
import re
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from app.library_entries import LibraryStatus
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError
from starlette.websockets import WebSocketDisconnect


def _build_test_app(tmp_path: Path, monkeypatch, fake_redis):
    monkeypatch.setenv("CONFIG_DB_PATH", str(tmp_path / "config.db"))
    monkeypatch.setenv("LOG_DB_PATH", str(tmp_path / "logs.db"))
    monkeypatch.setenv("LIBRARY_DB_PATH", str(tmp_path / "library.db"))

    for module in [
        "app",
        "app.main",
        "app.jobs",
        "app.utils",
        "app.profiles",
        "app.library_entries",
        "app.job_history",
        "app.logs",
        "app.config",
        "app.db",
        "app.dependencies",
        "app.services",
        "app.services.core",
        "app.routers",
        "app.routers.system",
        "app.routers.jobs",
        "app.routers.libraries",
        "app.routers.config",
        "app.routers.history",
        "app.routers.logs",
        "app.schemas",
    ]:
        sys.modules.pop(module, None)

    import app.jobs as jobs

    monkeypatch.setattr(jobs.redis, "from_url", lambda url, decode_responses=True: fake_redis())

    import app.main as main

    importlib.reload(main)

    # Ensure config is seeded
    from app.dependencies import get_app_dependencies
    from app.main import seed_profiles_and_libraries

    config_service = get_app_dependencies().config_service
    snapshot = config_service.reload()
    seed_profiles_and_libraries(snapshot)

    return main.app, main


@pytest.fixture()
def test_app(tmp_path, monkeypatch, fake_redis):
    app, main = _build_test_app(tmp_path, monkeypatch, fake_redis)
    with TestClient(app) as client:
        yield client, main


def _first_profile_id(client: TestClient) -> int:
    profiles = client.get("/api/profiles").json()
    assert profiles, "Profiles should be seeded"
    return profiles[0]["id"]


def _first_profile_name(client: TestClient) -> str:
    profiles = client.get("/api/profiles").json()
    assert profiles
    return profiles[0]["name"]


def test_events_ingest_creates_entry(test_app, tmp_path):
    client, _main = test_app
    profile_id = _first_profile_id(client)

    media_root = tmp_path / "ingest"
    media_root.mkdir()
    payload = {"name": "runtime", "root": str(media_root), "depth": "max", "profile_id": profile_id}
    create_resp = client.post("/api/libraries", json=payload)
    assert create_resp.status_code == 201

    media_file = media_root / "demo.mkv"
    media_file.write_bytes(b"demo")

    events_payload = {
        "events": [
            {
                "path": str(media_file),
                "library": "runtime",
                "event": "created",
                "is_directory": False,
            }
        ]
    }
    resp = client.post("/api/events", json=events_payload)
    assert resp.status_code == 200

    entries_response = client.get(
        "/api/library/entries",
        params={"library": "runtime", "include_total": "true"},
    ).json()
    items = (
        entries_response.get("items") if isinstance(entries_response, dict) else entries_response
    )
    assert items, "Entry should be recorded from watcher events"
    assert items[0]["path"] == str(media_file)
    assert items[0]["status"] in {LibraryStatus.PENDING, LibraryStatus.CONVERTING}

    # include_total wraps the response in an envelope with pagination metadata.
    envelope = client.get(
        "/api/library/entries",
        params={"library": "runtime", "include_total": "true", "limit": 1, "offset": 0},
    ).json()
    assert isinstance(envelope, dict)
    assert envelope["total"] >= 1
    assert envelope["limit"] == 1
    assert envelope["offset"] == 0
    assert len(envelope["items"]) == 1

    # Without include_total the legacy bare-list shape is preserved.
    bare = client.get("/api/library/entries", params={"library": "runtime"}).json()
    assert isinstance(bare, list)


def test_event_paths_normalized_to_canonical(tmp_path, monkeypatch, fake_redis):
    media_root = tmp_path / "canon-root"
    watch_root = tmp_path / "watch-root"
    media_root.mkdir(parents=True)
    try:
        os.symlink(media_root, watch_root)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unsupported on this platform")

    monkeypatch.setenv("DISPLAY_LIBRARY_PREFIX", str(media_root))
    monkeypatch.setenv("LIBRARY_ROOT_PREFIXES", f"{watch_root},{media_root}")

    app, _main = _build_test_app(tmp_path, monkeypatch, fake_redis)

    with TestClient(app) as client:
        profile_id = _first_profile_id(client)

        create_payload = {
            "name": "mirror",
            "root": str(media_root),
            "depth": "max",
            "profile_id": profile_id,
        }
        assert client.post("/api/libraries", json=create_payload).status_code == 201

        media_file = media_root / "dup.mkv"
        media_file.write_bytes(b"demo")
        watch_path = watch_root / "dup.mkv"

        event_body = {
            "events": [
                {
                    "path": str(watch_path),
                    "library": "mirror",
                    "event": "created",
                    "is_directory": False,
                }
            ]
        }
        assert client.post("/api/events", json=event_body).status_code == 200

        entries = client.get("/api/library/entries", params={"library": "mirror"}).json()
        assert len(entries) == 1
        assert entries[0]["path"] == str(media_file)

        jobs_payload = client.get("/api/jobs").json()
        assert len(jobs_payload) == 1
        assert jobs_payload[0]["path"] == str(media_file)

        # Re-send event using canonical path and ensure duplicates are not created.
        second_event = {
            "path": str(media_file),
            "library": "mirror",
            "event": "created",
            "is_directory": False,
        }
        assert client.post("/api/events", json=second_event).status_code == 200

        # No need to reset redis manually if using context manager properly
        # get_app_dependencies().job_manager._redis = None

        entries_after = client.get("/api/library/entries", params={"library": "mirror"}).json()
        assert len(entries_after) == 1
        assert entries_after[0]["path"] == str(media_file)

        jobs_after = client.get("/api/jobs").json()
        assert len(jobs_after) == 1
        assert jobs_after[0]["path"] == str(media_file)


def test_purge_inactive_jobs_endpoint(test_app, tmp_path):
    client, _main = test_app
    profile_id = _first_profile_id(client)

    media_root = tmp_path / "purge"
    media_root.mkdir()

    create = client.post(
        "/api/libraries",
        json={"name": "purge", "root": str(media_root), "depth": "max", "profile_id": profile_id},
    )
    assert create.status_code == 201

    media_file = media_root / "stale.mkv"
    media_file.write_bytes(b"demo")
    client.post(
        "/api/events",
        json={
            "events": [
                {
                    "path": str(media_file),
                    "library": "purge",
                    "event": "created",
                    "is_directory": False,
                }
            ]
        },
    )

    jobs_before = client.get("/api/jobs").json()
    assert jobs_before, "job should be queued"

    response = client.post("/api/jobs/purge-inactive")
    payload = response.json()
    assert response.status_code == 200
    assert payload["removed_jobs"] >= 1

    jobs_after = client.get("/api/jobs").json()
    assert jobs_after == []


def test_reprocess_endpoint_adds_job(test_app, tmp_path):
    client, main = test_app
    from app.dependencies import get_app_dependencies

    # Ensure cleanup
    client.delete("/api/libraries/runtime")

    profile_id = _first_profile_id(client)
    profile_name = client.get(f"/api/profiles/{profile_id}").json()["name"]

    media_root = tmp_path / "reprocess"
    media_root.mkdir()
    library_payload = {
        "name": "runtime",
        "root": str(media_root),
        "depth": "max",
        "profile_id": profile_id,
    }
    assert client.post("/api/libraries", json=library_payload).status_code == 201

    source = media_root / "movie.mkv"
    source.write_bytes(b"content")
    entry = get_app_dependencies().library_entry_store.update_status(
        str(source),
        LibraryStatus.CONVERTED,
        library="runtime",
        profile=profile_name,
        profile_id=profile_id,
        job_id="seed-job",
        output_path=str(get_app_dependencies().job_manager.output_path(source)),
        original_missing=False,
    )

    response = client.post(
        f"/api/library/entries/{entry.id}/reprocess", json={"profile_id": profile_id}
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["entry"]["status"] == LibraryStatus.PENDING
    assert payload["job"]["library"] == "runtime"


def test_verify_endpoint_persists_compliance_without_status_change(test_app, tmp_path):
    client, main = test_app
    from app.dependencies import get_app_dependencies

    client.delete("/api/libraries/runtime")
    profile_id = _first_profile_id(client)
    profile_name = client.get(f"/api/profiles/{profile_id}").json()["name"]

    media_root = tmp_path / "verify"
    media_root.mkdir()
    library_payload = {
        "name": "runtime",
        "root": str(media_root),
        "depth": "max",
        "profile_id": profile_id,
    }
    assert client.post("/api/libraries", json=library_payload).status_code == 201

    source = media_root / "movie.mkv"
    source.write_bytes(b"content")
    entry = get_app_dependencies().library_entry_store.update_status(
        str(source),
        LibraryStatus.CONVERTED,
        library="runtime",
        profile=profile_name,
        profile_id=profile_id,
        job_id="seed-job",
        output_path=str(get_app_dependencies().job_manager.output_path(source)),
        original_missing=False,
    )

    response = client.post(f"/api/library/entries/{entry.id}/verify")
    assert response.status_code == 200
    job_payload = response.json()["job"]
    assert job_payload["job_type"] == "verify"

    compliance = {
        "compliant": False,
        "issues": ["Width 2592 exceeds 1920"],
        "checked_at": "2026-07-15T00:00:00+00:00",
        "video": {"width": 2592, "height": 1080},
    }
    status_response = client.post(
        f"/api/jobs/{job_payload['id']}/status",
        json={"status": "completed", "progress": 100, "compliance": compliance},
    )
    assert status_response.status_code == 200

    entries = client.get("/api/library/entries", params={"library": "runtime"}).json()
    stored = next(item for item in entries if item["id"] == entry.id)
    assert stored["status"] == LibraryStatus.CONVERTED
    assert stored["output_compliant"] is False
    assert stored["compliance"]["issues"] == ["Width 2592 exceeds 1920"]

    # Entries without a converted output cannot be verified.
    pending_source = media_root / "pending.mkv"
    pending_source.write_bytes(b"content")
    pending_entry = get_app_dependencies().library_entry_store.update_status(
        str(pending_source),
        LibraryStatus.PENDING,
        library="runtime",
        profile=profile_name,
        profile_id=profile_id,
    )
    denied = client.post(f"/api/library/entries/{pending_entry.id}/verify")
    assert denied.status_code == 409


def _setup_runtime_library(client, tmp_path, name):
    from app.dependencies import get_app_dependencies

    client.delete("/api/libraries/runtime")
    profile_id = _first_profile_id(client)
    profile_name = client.get(f"/api/profiles/{profile_id}").json()["name"]

    media_root = tmp_path / name
    media_root.mkdir()
    library_payload = {
        "name": "runtime",
        "root": str(media_root),
        "depth": "max",
        "profile_id": profile_id,
    }
    assert client.post("/api/libraries", json=library_payload).status_code == 201
    return get_app_dependencies(), media_root, profile_id, profile_name


def test_scan_keeps_inflight_conversion_as_converting(test_app, tmp_path):
    client, _main = test_app
    deps, media_root, _profile_id, _profile_name = _setup_runtime_library(
        client, tmp_path, "inflight"
    )

    source = media_root / "movie.mkv"
    source.write_bytes(b"content")

    # First event queues a conversion because no output exists yet.
    created = client.post(
        "/api/events", json={"event": "created", "path": str(source), "library": "runtime"}
    )
    assert created.status_code == 200
    assert created.json()["processed"][0]["job"]["job_type"] == "convert"

    # Simulate the worker writing its output while the convert job is still active.
    output = deps.job_manager.output_path(source)
    output.write_bytes(b"partial encode")

    modified = client.post(
        "/api/events", json={"event": "modified", "path": str(source), "library": "runtime"}
    )
    assert modified.status_code == 200
    processed = modified.json()["processed"][0]
    assert processed["entry"]["status"] == LibraryStatus.CONVERTING
    assert "job" not in processed

    verify_jobs = [job for job in client.get("/api/jobs").json() if job["job_type"] == "verify"]
    assert verify_jobs == [], "an in-flight conversion must not queue a verification"


def test_scan_queues_verify_for_converted_without_active_job(test_app, tmp_path):
    client, _main = test_app
    deps, media_root, _profile_id, _profile_name = _setup_runtime_library(
        client, tmp_path, "settled"
    )

    source = media_root / "movie.mkv"
    source.write_bytes(b"content")
    output = deps.job_manager.output_path(source)
    output.write_bytes(b"finished encode")

    created = client.post(
        "/api/events", json={"event": "created", "path": str(source), "library": "runtime"}
    )
    assert created.status_code == 200
    processed = created.json()["processed"][0]
    assert processed["entry"]["status"] == LibraryStatus.CONVERTED
    assert processed["job"]["job_type"] == "verify"


def test_library_add_and_delete_marks_entries(test_app, tmp_path):
    client, main = test_app
    profile_id = _first_profile_id(client)

    media_root = tmp_path / "librarydel"
    media_root.mkdir()
    create = client.post(
        "/api/libraries",
        json={"name": "temp", "root": str(media_root), "depth": "max", "profile_id": profile_id},
    )
    assert create.status_code == 201

    media_file = media_root / "demo.mkv"
    media_file.write_bytes(b"demo")
    client.post(
        "/api/events",
        json={
            "events": [
                {
                    "path": str(media_file),
                    "library": "temp",
                    "event": "created",
                    "is_directory": False,
                }
            ]
        },
    )

    delete_resp = client.delete("/api/libraries/temp")
    assert delete_resp.status_code == 200
    remaining = client.get("/api/libraries").json()
    assert all(item["name"] != "temp" for item in remaining)

    entries = client.get("/api/library/entries", params={"library": "temp"}).json()
    assert entries
    assert all(entry["status"] == LibraryStatus.REMOVED for entry in entries)


def test_websocket_pushes_library_update(test_app, tmp_path):
    client, _main = test_app
    profile_id = _first_profile_id(client)
    media_root = tmp_path / "ws"
    media_root.mkdir()

    with client.websocket_connect("/ws") as websocket:
        create_resp = client.post(
            "/api/libraries",
            json={
                "name": "ws-lib",
                "root": str(media_root),
                "depth": "max",
                "profile_id": profile_id,
            },
        )
        assert create_resp.status_code == 201
        message = websocket.receive_json()
        assert message["type"] == "library-update"
        assert message["action"] == "created"


def test_clear_jobs_endpoint_removes_completed_jobs(test_app, tmp_path):
    client, main = test_app
    # app.jobs already imported by conftest magic?
    from app.jobs import JobStatus

    profile_id = _first_profile_id(client)

    media_root = tmp_path / "clear"
    media_root.mkdir()
    library_payload = {
        "name": "clear-lib",
        "root": str(media_root),
        "profile_id": profile_id,
    }
    assert client.post("/api/libraries", json=library_payload).status_code == 201

    source = media_root / "movie.mkv"
    source.write_bytes(b"data")

    # Create job via event
    event_body = {
        "events": [
            {
                "path": str(source),
                "library": "clear-lib",
                "event": "created",
                "is_directory": False,
            }
        ]
    }
    assert client.post("/api/events", json=event_body).status_code == 200

    # Retrieve job ID
    jobs = client.get("/api/jobs").json()
    assert len(jobs) == 1
    job_id = jobs[0]["id"]

    # Mark as completed via API
    status_update = {"status": JobStatus.COMPLETED, "progress": 100}
    assert client.post(f"/api/jobs/{job_id}/status", json=status_update).status_code == 200

    # Clear completed
    response = client.post("/api/jobs/clear")
    assert response.status_code == 200
    assert response.json()["removed"] >= 1

    jobs_after = client.get("/api/jobs").json()
    assert all(item["status"] != JobStatus.COMPLETED for item in jobs_after)


def test_next_job_reports_queue_outage(test_app, monkeypatch):
    client, _main = test_app
    failure = AsyncMock(side_effect=ConnectionError("offline"))
    monkeypatch.setattr("app.jobs.JobManager.queue_state", failure)

    response = client.get("/api/jobs/next")
    assert response.status_code == 503
    assert response.json()["detail"] == "Job queue unavailable"


def test_entries_summary_and_compliance_filters(test_app, tmp_path):
    client, _main = test_app
    from app.dependencies import get_app_dependencies

    client.delete("/api/libraries/runtime")
    profile_id = _first_profile_id(client)
    profile_name = client.get(f"/api/profiles/{profile_id}").json()["name"]

    media_root = tmp_path / "summary"
    media_root.mkdir()
    library_payload = {
        "name": "runtime",
        "root": str(media_root),
        "depth": "max",
        "profile_id": profile_id,
    }
    assert client.post("/api/libraries", json=library_payload).status_code == 201

    store = get_app_dependencies().library_entry_store

    def seed(name: str, status: str, compliant=None):
        source = media_root / name
        source.write_bytes(b"content")
        store.update_status(
            str(source),
            status,
            library="runtime",
            profile=profile_name,
            profile_id=profile_id,
        )
        if compliant is not None:
            store.update_compliance(str(source), compliant=compliant, detail="{}")

    seed("ok.mkv", LibraryStatus.CONVERTED, compliant=True)
    seed("bad.mkv", LibraryStatus.CONVERTED, compliant=False)
    seed("fresh.mkv", LibraryStatus.PENDING)
    seed("broken.mkv", LibraryStatus.FAILED)

    # Whole-table totals, independent of any pagination window.
    summary = client.get("/api/library/entries/summary", params={"library": "runtime"}).json()
    assert summary["converted"] == 2
    assert summary["pending"] == 1
    assert summary["failed"] == 1
    assert summary["noncompliant"] == 1
    assert summary["total"] == 4

    def entry_names(params):
        entries = client.get("/api/library/entries", params=params).json()
        return sorted(item["path"].rsplit("/", 1)[-1] for item in entries)

    assert entry_names({"library": "runtime", "compliance": "noncompliant"}) == ["bad.mkv"]
    assert entry_names({"library": "runtime", "compliance": "compliant"}) == ["ok.mkv"]
    assert entry_names({"library": "runtime", "compliance": "unverified"}) == [
        "broken.mkv",
        "fresh.mkv",
    ]
    assert entry_names({"library": "runtime", "query": "bad"}) == ["bad.mkv"]

    # The total in the envelope respects the same filters.
    envelope = client.get(
        "/api/library/entries",
        params={
            "library": "runtime",
            "compliance": "unverified",
            "include_total": "true",
            "limit": 1,
        },
    ).json()
    assert envelope["total"] == 2
    assert len(envelope["items"]) == 1

    assert client.get("/api/library/entries", params={"compliance": "bogus"}).status_code == 400


def test_history_reports_job_type_and_duration(test_app):
    client, _main = test_app
    from datetime import datetime, timedelta, timezone

    from app.dependencies import get_app_dependencies
    from app.job_history import JobHistoryEntry, JobHistoryStatus

    started = datetime.now(timezone.utc) - timedelta(seconds=90)
    completed = started + timedelta(seconds=75)
    get_app_dependencies().job_history_store.record(
        JobHistoryEntry(
            job_id="hist-verify-1",
            path="/watch/movies/demo.mkv",
            library="runtime",
            profile="default",
            status=JobHistoryStatus.COMPLETED,
            job_type="verify",
            started_at=started,
            completed_at=completed,
        )
    )

    history = client.get("/api/history").json()
    row = next(item for item in history if item["id"] == "hist-verify-1")
    assert row["job_type"] == "verify"
    assert row["library"] == "runtime"
    assert abs(row["elapsed_seconds"] - 75) <= 1


def test_upsert_requeue_clears_stale_verdict(test_app, tmp_path):
    _client, _main = test_app
    from app.dependencies import get_app_dependencies
    from app.library_entries import EntryUpdate

    store = get_app_dependencies().library_entry_store
    source = tmp_path / "stale.mkv"
    source.write_bytes(b"content")

    store.update_status(
        str(source),
        LibraryStatus.CONVERTED,
        library="runtime",
        profile="default",
        output_compliant=False,
        compliance_detail='{"compliant": false}',
    )

    # A scan that finds the output missing re-queues the entry via upsert;
    # the old output's verdict must not survive as a stale badge.
    entry = store.upsert(
        EntryUpdate(
            path=str(source),
            library="runtime",
            profile="default",
            status=LibraryStatus.PENDING,
        )
    )
    assert entry.output_compliant is None
    assert entry.compliance_detail is None


def _seed_converted_entry_with_output(client, tmp_path, name: str):
    from app.dependencies import get_app_dependencies

    profile_id = _first_profile_id(client)
    profile_name = client.get(f"/api/profiles/{profile_id}").json()["name"]
    media_root = tmp_path / "deletegate"
    media_root.mkdir(exist_ok=True)
    if not get_app_dependencies().library_config_store.get("deletegate"):
        payload = {
            "name": "deletegate",
            "root": str(media_root),
            "depth": "max",
            "profile_id": profile_id,
        }
        assert client.post("/api/libraries", json=payload).status_code == 201

    source = media_root / name
    source.write_bytes(b"original")
    output = get_app_dependencies().job_manager.output_path(source)
    output.write_bytes(b"converted")
    entry = get_app_dependencies().library_entry_store.update_status(
        str(source),
        LibraryStatus.CONVERTED,
        library="deletegate",
        profile=profile_name,
        profile_id=profile_id,
        output_path=str(output),
    )
    return entry, source, output


def test_remove_original_blocked_for_noncompliant_output(test_app, tmp_path):
    client, _main = test_app
    from app.dependencies import get_app_dependencies

    entry, source, _output = _seed_converted_entry_with_output(client, tmp_path, "bad.mkv")
    get_app_dependencies().library_entry_store.update_compliance(
        str(source), compliant=False, detail='{"compliant": false}'
    )

    response = client.post(f"/api/library/entries/{entry.id}/remove-original")
    assert response.status_code == 409
    assert "not Chromecast compliant" in response.json()["detail"]
    assert source.exists()


def test_remove_original_preserves_verdict_and_failed_delete_restores_entry(test_app, tmp_path):
    client, _main = test_app
    from app.dependencies import get_app_dependencies

    entry, source, _output = _seed_converted_entry_with_output(client, tmp_path, "good.mkv")
    get_app_dependencies().library_entry_store.update_compliance(
        str(source), compliant=True, detail='{"compliant": true}'
    )

    response = client.post(f"/api/library/entries/{entry.id}/remove-original")
    assert response.status_code == 200
    queued = response.json()["entry"]
    assert queued["status"] == LibraryStatus.PENDING
    # Queueing a delete must not wipe the stored verdict.
    assert queued["output_compliant"] is True

    # Claim the delete job as a worker and report the gate refusing it.
    claimed = client.get("/api/jobs/next", params={"worker_id": "gate-test"}).json()
    assert claimed["job_type"] == "delete"
    failed = client.post(
        f"/api/jobs/{claimed['id']}/status",
        json={
            "status": "failed",
            "message": "Refusing to delete original: output failed validation",
        },
    )
    assert failed.status_code == 200
    job_payload = failed.json()
    # Delete jobs never enter the encode retry ladder.
    assert job_payload["status"] == "failed"
    assert job_payload["attempt"] == claimed["attempt"]

    stored = get_app_dependencies().library_entry_store.get(entry.id)
    assert stored.status == LibraryStatus.CONVERTED
    assert source.exists()

    history = client.get("/api/history").json()
    row = next(item for item in history if item["id"] == claimed["id"])
    assert row["job_type"] == "delete"
    assert "Refusing to delete" in row["message"]


def test_log_ingest_stores_batch_in_bulk(test_app):
    client, _main = test_app

    payload = {
        "entries": [
            {
                "logger": "gpu-ffmpeg.worker",
                "level": "INFO",
                "severity": "INFO",
                "message": f"bulk line {i}",
                "timestamp": f"2026-07-16T11:00:{i:02d}+00:00",
            }
            for i in range(5)
        ]
    }
    response = client.post("/api/logs/ingest", json=payload)
    assert response.status_code == 200
    assert response.json() == {"stored": 5}

    rows = client.get("/api/logs", params={"query": "bulk line"}).json()
    assert len(rows) == 5

    # An empty batch is a no-op, not an error.
    empty = client.post("/api/logs/ingest", json={"entries": []})
    assert empty.status_code == 200
    assert empty.json() == {"stored": 0}


def test_log_ingest_preserves_request_id_and_filters(test_app):
    client, _main = test_app

    def ingest(message, request_id, ts):
        payload = {
            "entries": [
                {
                    "logger": "gpu-ffmpeg.builder",
                    "level": "INFO",
                    "severity": "INFO",
                    "message": message,
                    "request_id": request_id,
                    "timestamp": ts,
                }
            ]
        }
        assert client.post("/api/logs/ingest", json=payload).status_code == 200

    ingest("mapped 2 audio streams", "req-abc", "2026-07-16T10:00:00+00:00")
    ingest("filter chain built", "req-abc", "2026-07-16T10:00:01+00:00")
    ingest("unrelated line", "req-other", "2026-07-16T10:00:02+00:00")

    # request_id filtering returns exactly the correlated lines.
    rows = client.get("/api/logs", params={"request_id": "req-abc"}).json()
    assert [r["message"] for r in rows] == ["filter chain built", "mapped 2 audio streams"]
    assert all(r["request_id"] == "req-abc" for r in rows)

    # before= pages further back in time (exclusive), newest first.
    older = client.get(
        "/api/logs",
        params={"request_id": "req-abc", "before": "2026-07-16T10:00:01+00:00"},
    ).json()
    assert [r["message"] for r in older] == ["mapped 2 audio streams"]

    # limit is honored and clamped.
    limited = client.get("/api/logs", params={"limit": 1, "min_severity": "ALL"}).json()
    assert len(limited) == 1


def test_worker_metrics_report_stale_telemetry(test_app):
    from datetime import datetime, timedelta, timezone

    from app.dependencies import WORKER_TELEMETRY, worker_metrics_summary

    client, _main = test_app
    WORKER_TELEMETRY.clear()
    try:
        now = datetime.now(timezone.utc)
        payload = {
            "worker_id": "worker-1",
            "gpu_available": True,
            "devices": ["GPU 0"],
            "cuda_available": True,
            "nvenc_available": True,
            "checked_at": now.isoformat(),
        }
        assert client.post("/api/workers/telemetry", json=payload).status_code == 200
        fresh = worker_metrics_summary()
        assert fresh["workers"] == 1
        assert fresh["online"] == 1
        assert fresh["available"] == 1
        assert fresh["stale"] == 0

        # A worker that stopped reporting must not keep counting as ready.
        payload["checked_at"] = (now - timedelta(minutes=10)).isoformat()
        assert client.post("/api/workers/telemetry", json=payload).status_code == 200
        stale = worker_metrics_summary()
        assert stale["workers"] == 1
        assert stale["online"] == 0
        assert stale["available"] == 0
        assert stale["stale"] == 1
        assert stale["telemetry"][0]["stale"] is True
        assert stale["telemetry"][0]["age_seconds"] >= 600
    finally:
        WORKER_TELEMETRY.clear()


# The API answers browser pages from its own origin only (app/middleware.py).
UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}
# TestClient sends "Host: testserver".
OTHER_ORIGINS = [
    {"Origin": "http://other.example"},
    {"Origin": "http://testserver:8080"},
    {"Origin": "null"},
    {"Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Site": "same-site"},
    {"Origin": "null", "Sec-Fetch-Site": "same-origin"},
]
OWN_ORIGINS = [
    {},
    {"Origin": "http://testserver"},
    {"Origin": "http://testserver:80"},
    {"Origin": "https://testserver"},
    {"Origin": "http://192.168.1.10:9000", "Host": "192.168.1.10:9000"},
    {"Origin": "http://[fd00::1]:9000", "Host": "[fd00::1]:9000"},
    {"Origin": "https://nas.example", "Host": "NAS.example:443"},
    {"Sec-Fetch-Site": "same-origin"},
    {"Sec-Fetch-Site": "none"},
    # A proxy that rewrites Host: the browser's own statement decides.
    {"Origin": "https://nas.example", "Sec-Fetch-Site": "same-origin"},
]


def _routes(app, methods):
    """Every (method, path) in the schema, so a new router is covered unasked."""
    return [
        (method.upper(), re.sub(r"{[^}]+}", "1", path))
        for path, operations in app.openapi()["paths"].items()
        for method in operations
        if method.upper() in methods
    ]


def _spy_on_handlers(monkeypatch):
    """Record every request that gets as far as a route's handler."""
    reached = []
    inner = APIRoute.handle

    async def spy(route, scope, receive, send):
        reached.append((scope["method"], scope["path"]))
        await inner(route, scope, receive, send)

    monkeypatch.setattr(APIRoute, "handle", spy)
    return reached


@pytest.mark.parametrize("headers", OTHER_ORIGINS)
def test_other_origin_changes_nothing(test_app, monkeypatch, headers):
    client, main = test_app
    routes = _routes(main.app, UNSAFE)
    assert {method for method, _ in routes} == UNSAFE
    reached = _spy_on_handlers(monkeypatch)

    statuses = {
        (method, path): client.request(method, path, headers=headers).status_code
        for method, path in routes
    }

    assert statuses == dict.fromkeys(routes, 403)
    assert reached == []


@pytest.mark.parametrize("headers", OTHER_ORIGINS)
def test_other_origin_reads_nothing_under_api(test_app, monkeypatch, headers):
    client, main = test_app
    routes = [r for r in _routes(main.app, {"GET"}) if r[1].startswith("/api/")]
    # Includes GET /api/jobs/next, which claims a job.
    assert ("GET", "/api/jobs/next") in routes
    reached = _spy_on_handlers(monkeypatch)

    for method, path in routes:
        response = client.request(method, path, headers=headers)
        assert response.status_code == 403, path
        assert "access-control-allow-origin" not in response.headers
        assert response.headers["X-Request-ID"]
    assert reached == []


def test_other_origin_preflight_allows_nothing(test_app):
    client, _main = test_app
    response = client.options(
        "/api/queue/pause",
        headers={"Origin": "http://other.example", "Access-Control-Request-Method": "POST"},
    )
    assert response.status_code == 403
    assert not [name for name in response.headers if name.startswith("access-control-")]


def test_page_and_static_files_open_from_a_link_elsewhere(test_app):
    client, _main = test_app
    headers = {"Sec-Fetch-Site": "cross-site"}
    assert client.get("/", headers=headers).status_code == 200
    assert client.get("/static/js/app.js", headers=headers).status_code == 200


@pytest.mark.parametrize("headers", OWN_ORIGINS)
def test_own_origin_and_non_browsers_pass(test_app, monkeypatch, headers):
    client, main = test_app
    routes = _routes(main.app, UNSAFE | {"GET"})
    reached = _spy_on_handlers(monkeypatch)

    for method, path in routes:
        assert client.request(method, path, headers=headers).status_code != 403, path
    assert len(reached) == len(routes)


@pytest.mark.parametrize("headers", OTHER_ORIGINS)
def test_other_origin_websocket_is_refused(test_app, headers):
    client, _main = test_app
    with pytest.raises(WebSocketDisconnect) as refused:
        with client.websocket_connect("/ws", headers=headers):
            pass
    assert refused.value.code == 1008


@pytest.mark.parametrize("headers", [{}, {"Origin": "http://testserver"}])
def test_own_origin_websocket_connects(test_app, headers):
    client, _main = test_app
    with client.websocket_connect("/ws", headers=headers) as websocket:
        websocket.send_text("ping")


def test_refusal_is_logged(test_app):
    client, _main = test_app
    client.post("/api/queue/pause", headers={"Origin": "http://other.example"})
    entries = client.get("/api/logs", params={"logger": "orchestrator.security"}).json()
    assert "other.example" in str(entries)
    assert "/api/queue/pause" in str(entries)


BROWSER = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 "
    "Safari/537.36"
)
# PowerShell calls itself Mozilla too, without naming Gecko.
POWERSHELL = "Mozilla/5.0 (Windows NT; Windows NT 10.0; en-US) WindowsPowerShell/5.1.19041.1"


@pytest.mark.parametrize("stated", [{}, {"Sec-Fetch-Site": "none"}])
def test_browser_without_own_origin_cannot_claim_a_job(test_app, monkeypatch, stated):
    # Over plain HTTP an <img> or a followed link carries neither header; "none"
    # is a typed address or a link from outside the browser.
    client, _main = test_app
    reached = _spy_on_handlers(monkeypatch)
    # %0A: the route's pattern also matches with one trailing newline.
    for path in ("/api/jobs/next", "/api/jobs/next/", "/api/jobs/%6Eext", "/api/jobs/next%0A"):
        response = client.get(path, headers={"User-Agent": BROWSER, **stated})
        assert response.status_code == 403, path
    assert reached == []


@pytest.mark.parametrize(
    "path, headers",
    [
        ("/api/jobs/next", {"User-Agent": "python-httpx/0.28"}),
        ("/api/jobs/next", {"User-Agent": "curl/8.0"}),
        ("/api/jobs/next", {"User-Agent": POWERSHELL}),
        ("/api/jobs/next", {"User-Agent": BROWSER, "Sec-Fetch-Site": "same-origin"}),
        ("/api/jobs/next", {"User-Agent": BROWSER, "Origin": "http://testserver"}),
        ("/api/config", {"User-Agent": BROWSER}),
    ],
)
def test_claim_rule_lets_workers_and_other_reads_pass(test_app, monkeypatch, path, headers):
    client, _main = test_app
    reached = _spy_on_handlers(monkeypatch)
    assert client.get(path, headers=headers).status_code != 403
    assert reached == [("GET", path)]


@pytest.mark.parametrize(
    "method, path, headers",
    [
        ("GET", "/", {}),
        ("GET", "/", {"Sec-Fetch-Site": "cross-site"}),
        ("HEAD", "/static/js/app.js", {}),
        ("GET", "/static/css/app.css", {}),
        ("GET", "/docs", {}),
        ("GET", "/api/healthz", {}),
        ("GET", "/missing", {}),
        ("POST", "/api/queue/pause", {"Origin": "http://other.example"}),
    ],
)
def test_no_other_origin_may_frame_a_response(test_app, method, path, headers):
    client, _main = test_app
    response = client.request(method, path, headers=headers)
    # No further CSP directive: one could block the dashboard's scripts or styles.
    assert response.headers.get_list("content-security-policy") == ["frame-ancestors 'self'"]
    assert response.headers.get_list("x-frame-options") == ["SAMEORIGIN"]
