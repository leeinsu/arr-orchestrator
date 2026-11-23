import asyncio
import base64
import threading
from datetime import UTC, datetime, timedelta
from ipaddress import ip_network

import httpx
from fastapi.testclient import TestClient

from app.config import Settings
from app.crypto import ApiKeyCipher
from app.db import Database
from app.health import HealthMonitor
from app.main import create_app
from app.submission_worker import SubmissionWorker
from app.submissions import build_managed_payload, serialize_payload


def make_settings(tmp_path) -> Settings:
    key_path = tmp_path / "master.key"
    key_path.write_text(base64.b64encode(b"k" * 32).decode())
    return Settings(
        database_path=tmp_path / "test.db",
        master_key_path=key_path,
        allowed_networks=(ip_network("127.0.0.0/8"),),
        initial_admin_password="test-password",
    )


def insert_instance(database: Database, cipher: ApiKeyCipher) -> str:
    instance_id = "radarr-1"
    now = datetime.now(UTC).isoformat()
    database.insert_instance(
        {
            "instance_id": instance_id,
            "connector_id": "radarr",
            "alias": "Movies",
            "alias_normalized": "movies",
            "base_url": "http://arr.test",
            "api_key_encrypted": cipher.encrypt(instance_id, "secret-key"),
            "enabled": 1,
            "created_at": now,
            "updated_at": now,
        }
    )
    return instance_id


def insert_job(
    database: Database,
    cipher: ApiKeyCipher,
    instance_id: str,
    *,
    request_id: str,
    state: str = "READY",
    stage: str = "ENSURE_CONTENT",
    lease_owner: str | None = None,
    lease_expires_at: str | None = None,
) -> None:
    now = datetime.now(UTC).isoformat()
    payload = build_managed_payload(
        candidate_id="candidate-1",
        canonical_id="202",
        root_folder_id=1,
        quality_profile_id=2,
        metadata_match={
            "canonical_id": "202",
            "title": "The Matrix",
            "year": 1999,
            "detail": "1999",
        },
        release={
            "title": "The.Matrix.1999.1080p",
            "protocol": "torrent",
            "publishDate": "2026-11-12T00:00:00Z",
            "downloadUrl": "https://indexer.test/download",
        },
    )
    database.insert_submission_job(
        {
            "request_id": request_id,
            "route": "managed",
            "state": state,
            "stage": stage,
            "instance_id": instance_id,
            "candidate_title": "The.Matrix.1999.1080p",
            "release_fingerprint": "sha256:test",
            "payload_encrypted": cipher.encrypt_submission(
                request_id, serialize_payload(payload)
            ),
            "attempt_count": 1 if state == "SUBMITTING" else 0,
            "next_attempt_at": None,
            "lease_owner": lease_owner,
            "lease_expires_at": lease_expires_at,
            "parent_request_id": None,
            "external_reference": 77 if stage == "PUSH_RELEASE" else None,
            "last_error_code": None,
            "created_at": now,
            "updated_at": now,
        }
    )


def test_single_worker_task_stops_cleanly(tmp_path):
    app = create_app(make_settings(tmp_path), httpx.MockTransport(lambda request: httpx.Response(404)))

    with TestClient(app, base_url="https://testserver"):
        worker = app.state.submission_worker
        task = app.state.submission_worker_task
        monitor = app.state.health_monitor
        monitor_task = app.state.health_monitor_task
        assert isinstance(worker, SubmissionWorker)
        assert isinstance(task, asyncio.Task)
        assert not task.done()
        assert isinstance(monitor, HealthMonitor)
        assert isinstance(monitor_task, asyncio.Task)
        assert not monitor_task.done()

    assert task.done()
    assert task.cancelled()
    assert monitor_task.done()
    assert monitor_task.cancelled()


def test_background_tasks_can_be_disabled(tmp_path):
    app = create_app(
        make_settings(tmp_path),
        httpx.MockTransport(lambda request: httpx.Response(404)),
        start_submission_worker=False,
        start_health_monitor=False,
    )

    with TestClient(app, base_url="https://testserver"):
        assert app.state.submission_worker_task is None
        assert app.state.health_monitor_task is None


def test_restart_recovers_submitting_before_http(tmp_path):
    settings = make_settings(tmp_path)
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500)

    app = create_app(settings, httpx.MockTransport(handler))
    database = Database(settings.database_path)
    cipher = ApiKeyCipher.from_file(settings.master_key_path)
    instance_id = insert_instance(database, cipher)
    insert_job(
        database,
        cipher,
        instance_id,
        request_id="interrupted-request",
        state="SUBMITTING",
        stage="PUSH_RELEASE",
        lease_owner="interrupted-worker",
        lease_expires_at=datetime.now(UTC).isoformat(),
    )

    with TestClient(app, base_url="https://testserver"):
        job = database.submission_job("interrupted-request")
        assert job is not None
        assert job["state"] == "SUBMISSION_UNKNOWN"
        assert requests == []


def test_shutdown_during_push_prevents_duplicate_push(tmp_path):
    settings = make_settings(tmp_path)
    push_started = threading.Event()
    requests = []

    class BlockingPushTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path.endswith("/rootfolder"):
                return httpx.Response(200, json=[{"id": 1, "path": "/movies"}])
            if request.url.path.endswith("/qualityprofile"):
                return httpx.Response(200, json=[{"id": 2, "name": "HD"}])
            if request.url.path == "/api/v3/movie":
                return httpx.Response(200, json=[{"id": 77, "tmdbId": 202}])
            if request.url.path.endswith("/release/push"):
                push_started.set()
                await asyncio.Event().wait()
            raise AssertionError(f"Unexpected request: {request.method} {request.url.path}")

    app = create_app(settings, BlockingPushTransport())
    database = Database(settings.database_path)
    cipher = ApiKeyCipher.from_file(settings.master_key_path)
    instance_id = insert_instance(database, cipher)
    insert_job(database, cipher, instance_id, request_id="push-request")

    with TestClient(app, base_url="https://testserver"):
        assert push_started.wait(timeout=2)
        task = app.state.submission_worker_task
        assert isinstance(task, asyncio.Task)

    job = database.submission_job("push-request")
    pushes = [request for request in requests if request.url.path.endswith("/release/push")]
    assert job is not None
    assert job["state"] == "SUBMISSION_UNKNOWN"
    assert task.done()
    assert task.cancelled()
    assert len(pushes) == 1


def test_disabled_worker_does_not_create_a_task(tmp_path):
    app = create_app(
        make_settings(tmp_path),
        httpx.MockTransport(lambda request: httpx.Response(404)),
        start_submission_worker=False,
    )

    with TestClient(app, base_url="https://testserver"):
        assert isinstance(app.state.submission_worker, SubmissionWorker)
        assert app.state.submission_worker_task is None


def test_reclaimed_lease_rejects_the_stale_worker(tmp_path):
    settings = make_settings(tmp_path)
    database = Database(settings.database_path)
    database.initialize()
    cipher = ApiKeyCipher.from_file(settings.master_key_path)
    instance_id = insert_instance(database, cipher)
    insert_job(database, cipher, instance_id, request_id="reclaimed-request")
    first = SubmissionWorker(database, cipher)
    second = SubmissionWorker(database, cipher)
    leased_at = datetime.now(UTC)

    first_lease = database.lease_submission_job(
        first._worker_id,
        leased_at.replace(microsecond=0).isoformat(),
        leased_at.isoformat(),
    )
    second_lease = database.lease_submission_job(
        second._worker_id,
        (leased_at + timedelta(seconds=60)).isoformat(),
        leased_at.isoformat(),
    )

    assert first._worker_id != second._worker_id
    assert first_lease is not None
    assert second_lease is not None
    assert second_lease["lease_owner"] == second._worker_id
    assert (
        database.advance_submission_job(
            "reclaimed-request", first._worker_id, external_reference=77
        )
        is None
    )
