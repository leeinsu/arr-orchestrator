import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest

from app.crypto import ApiKeyCipher
from app.db import Database
from app.submission_worker import SubmissionWorker
from app.submissions import (
    build_managed_payload,
    deserialize_payload,
    serialize_payload,
)

PRODUCTS = {
    "sonarr": ("/api/v3/series", "tvdbId", "101", 101),
    "radarr": ("/api/v3/movie", "tmdbId", "202", 202),
    "lidarr": (
        "/api/v1/artist",
        "foreignArtistId",
        "e77b8300-1c99-48f0-84e9-65852e9d8cf5",
        "e77b8300-1c99-48f0-84e9-65852e9d8cf5",
    ),
    "whisparr": (
        "/api/v3/movie",
        "foreignId",
        "f95b7e92-0174-4660-bdf1-af50f81f9de4",
        "f95b7e92-0174-4660-bdf1-af50f81f9de4",
    ),
}


@dataclass
class MutableClock:
    value: datetime

    def __call__(self) -> datetime:
        return self.value

    def advance(self, seconds: int) -> None:
        self.value += timedelta(seconds=seconds)


def make_worker(
    tmp_path,
    connector_id: str,
    handler,
    *,
    enabled: bool = True,
    payload_changes=None,
    clock: MutableClock | None = None,
):
    database = Database(tmp_path / f"{connector_id}-{uuid4()}.db")
    database.initialize()
    cipher = ApiKeyCipher(b"k" * 32)
    instance_id = f"{connector_id}-1"
    now = datetime.now(UTC).isoformat()
    database.insert_instance(
        {
            "instance_id": instance_id,
            "connector_id": connector_id,
            "alias": "Primary",
            "alias_normalized": "primary",
            "base_url": "http://arr.test",
            "api_key_encrypted": cipher.encrypt(instance_id, "secret-key"),
            "enabled": int(enabled),
            "created_at": now,
            "updated_at": now,
        }
    )
    _path, _field, canonical_text, _canonical_value = PRODUCTS[connector_id]
    payload = build_managed_payload(
        candidate_id="candidate-1",
        canonical_id=canonical_text,
        root_folder_id=1,
        quality_profile_id=2,
        metadata_profile_id=3 if connector_id == "lidarr" else None,
        metadata_match={
            "canonical_id": canonical_text,
            "title": "The Matrix",
            "year": 1999,
            "detail": "1999",
        },
        release={
            "title": "The.Matrix.1999.1080p",
            "protocol": "torrent",
            "publishDate": "2026-11-12T00:00:00Z",
            "downloadUrl": "https://indexer.test/download/secret",
            "magnetUrl": "magnet:?xt=urn:btih:secret",
            "indexer": "Example",
        },
    )
    if payload_changes is not None:
        payload_changes(payload)
    request_id = f"request-{uuid4()}"
    database.insert_submission_job(
        {
            "request_id": request_id,
            "route": "managed",
            "state": "READY",
            "stage": "ENSURE_CONTENT",
            "instance_id": instance_id,
            "candidate_title": "The.Matrix.1999.1080p",
            "release_fingerprint": "sha256:test",
            "payload_encrypted": cipher.encrypt_submission(
                request_id, serialize_payload(payload)
            ),
            "attempt_count": 0,
            "next_attempt_at": None,
            "lease_owner": None,
            "lease_expires_at": None,
            "parent_request_id": None,
            "external_reference": None,
            "last_error_code": None,
            "created_at": now,
            "updated_at": now,
        }
    )
    mutable_clock = clock or MutableClock(datetime.now(UTC) + timedelta(minutes=1))
    worker = SubmissionWorker(
        database,
        cipher,
        httpx.MockTransport(handler),
        clock=mutable_clock,
    )
    return worker, database, cipher, request_id, mutable_clock


def product_handler(connector_id: str, *, existing: bool):
    requests = []
    content_path, canonical_field, _canonical_text, canonical_value = PRODUCTS[
        connector_id
    ]
    registered = existing

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal registered
        requests.append(request)
        path = request.url.path
        if path.endswith("/rootfolder"):
            return httpx.Response(200, json=[{"id": 1, "path": "/media/library"}])
        if path.endswith("/qualityprofile"):
            return httpx.Response(200, json=[{"id": 2, "name": "HD"}])
        if path.endswith("/metadataprofile"):
            return httpx.Response(200, json=[{"id": 3, "name": "Standard"}])
        if path == f"{content_path}/lookup" and request.method == "GET":
            return httpx.Response(
                200,
                json=[
                    {
                        canonical_field: canonical_value,
                        "titleSlug": "the-matrix",
                        "images": [],
                    }
                ],
            )
        if path == content_path and request.method == "GET":
            payload = (
                [{"id": 77, canonical_field: canonical_value}] if registered else []
            )
            return httpx.Response(200, json=payload)
        if path == content_path and request.method == "POST":
            registered = True
            return httpx.Response(201, json={"id": 77})
        if path.endswith("/release/push"):
            decision = {"rejected": False}
            return httpx.Response(
                200, json=decision if connector_id == "lidarr" else [decision]
            )
        raise AssertionError(f"Unexpected request: {request.method} {path}")

    return handler, requests


@pytest.mark.parametrize("connector_id", PRODUCTS)
def test_existing_content_pushes_once_without_registration(tmp_path, connector_id):
    handler, requests = product_handler(connector_id, existing=True)
    worker, database, cipher, request_id, _clock = make_worker(
        tmp_path, connector_id, handler
    )

    assert asyncio.run(worker.run_once()) is True

    job = database.submission_job(request_id)
    content_path = PRODUCTS[connector_id][0]
    assert job["state"] == "SUBMITTED"
    assert job["external_reference"] == "77"
    assert not [
        r for r in requests if r.method == "POST" and r.url.path == content_path
    ]
    assert len([r for r in requests if r.url.path.endswith("/release/push")]) == 1
    terminal = deserialize_payload(
        cipher.decrypt_submission(request_id, job["payload_encrypted"])
    )
    assert "downloadUrl" not in terminal["release"]
    assert "magnetUrl" not in terminal["release"]


@pytest.mark.parametrize("connector_id", PRODUCTS)
def test_missing_content_registers_with_live_settings_then_pushes(
    tmp_path, connector_id
):
    handler, requests = product_handler(connector_id, existing=False)
    worker, database, _cipher, request_id, _clock = make_worker(
        tmp_path, connector_id, handler
    )

    asyncio.run(worker.run_once())

    job = database.submission_job(request_id)
    content_path = PRODUCTS[connector_id][0]
    registrations = [
        request
        for request in requests
        if request.method == "POST" and request.url.path == content_path
    ]
    assert job["state"] == "SUBMITTED"
    assert len(registrations) == 1
    body = deserialize_payload(registrations[0].content.decode())
    assert body["rootFolderPath"] == "/media/library"
    assert body["qualityProfileId"] == 2
    if connector_id in {"radarr", "whisparr"}:
        assert body["addOptions"]["searchForMovie"] is False
        assert "path" not in body
    elif connector_id == "lidarr":
        assert body["metadataProfileId"] == 3
        assert body["addOptions"]["searchForMissingAlbums"] is False
    else:
        assert body["addOptions"]["searchForMissingEpisodes"] is False
        assert body["addOptions"]["searchForCutoffUnmetEpisodes"] is False


def test_registration_timeout_reconciles_before_another_mutation(tmp_path):
    content_path, canonical_field, _canonical_text, canonical_value = PRODUCTS["radarr"]
    registrations = 0
    lookups = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal registrations, lookups
        if request.url.path.endswith("/rootfolder"):
            return httpx.Response(200, json=[{"id": 1, "path": "/movies"}])
        if request.url.path.endswith("/qualityprofile"):
            return httpx.Response(200, json=[{"id": 2}])
        if request.url.path == f"{content_path}/lookup" and request.method == "GET":
            return httpx.Response(404)
        if request.url.path == content_path and request.method == "GET":
            lookups += 1
            value = (
                [] if lookups == 1 else [{"id": 91, canonical_field: canonical_value}]
            )
            return httpx.Response(200, json=value)
        if request.url.path == content_path:
            registrations += 1
            raise httpx.ReadTimeout("response lost", request=request)
        if request.url.path.endswith("/release/push"):
            return httpx.Response(200, json=[{"rejected": False}])
        raise AssertionError(request.url.path)

    worker, database, _cipher, request_id, _clock = make_worker(
        tmp_path, "radarr", handler
    )
    asyncio.run(worker.run_once())

    assert database.submission_job(request_id)["state"] == "SUBMITTED"
    assert registrations == 1
    assert lookups == 2


@pytest.mark.parametrize("status_code", [401, 403])
def test_safe_push_rejection_retries_three_times_with_bounded_delays(
    tmp_path, status_code
):
    pushes = 0
    retry_times = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal pushes
        if request.url.path.endswith("/rootfolder"):
            return httpx.Response(200, json=[{"id": 1, "path": "/movies"}])
        if request.url.path.endswith("/qualityprofile"):
            return httpx.Response(200, json=[{"id": 2}])
        if request.url.path == PRODUCTS["radarr"][0]:
            return httpx.Response(200, json=[{"id": 77, "tmdbId": 202}])
        if request.url.path.endswith("/release/push"):
            pushes += 1
            return httpx.Response(status_code)
        raise AssertionError(request.url.path)

    clock = MutableClock(datetime.now(UTC) + timedelta(minutes=1))
    worker, database, cipher, request_id, _clock = make_worker(
        tmp_path, "radarr", handler, clock=clock
    )

    for delay in (5, 10):
        asyncio.run(worker.run_once())
        row = database.submission_job(request_id)
        assert row["state"] == "RETRY_WAIT"
        retry_times.append(datetime.fromisoformat(row["next_attempt_at"]) - clock.value)
        clock.advance(delay)
    asyncio.run(worker.run_once())

    row = database.submission_job(request_id)
    assert pushes == 3
    assert retry_times == [timedelta(seconds=5), timedelta(seconds=10)]
    assert row["state"] == "FAILED"
    assert row["last_error_code"] == "AUTH_FAILED"
    terminal = deserialize_payload(
        cipher.decrypt_submission(request_id, row["payload_encrypted"])
    )
    assert "downloadUrl" not in terminal["release"]


@pytest.mark.parametrize("status_code", [400, 500])
def test_ambiguous_push_http_rejection_is_not_retried(tmp_path, status_code):
    pushes = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal pushes
        if request.url.path.endswith("/rootfolder"):
            return httpx.Response(200, json=[{"id": 1, "path": "/movies"}])
        if request.url.path.endswith("/qualityprofile"):
            return httpx.Response(200, json=[{"id": 2}])
        if request.url.path == PRODUCTS["radarr"][0]:
            return httpx.Response(200, json=[{"id": 77, "tmdbId": 202}])
        if request.url.path.endswith("/release/push"):
            pushes += 1
            return httpx.Response(status_code)
        raise AssertionError(request.url.path)

    worker, database, cipher, request_id, _clock = make_worker(
        tmp_path, "radarr", handler
    )
    asyncio.run(worker.run_once())
    asyncio.run(worker.run_once())

    row = database.submission_job(request_id)
    assert pushes == 1
    assert row["state"] == "SUBMISSION_UNKNOWN"
    retained = deserialize_payload(
        cipher.decrypt_submission(request_id, row["payload_encrypted"])
    )
    assert retained["release"]["downloadUrl"].endswith("/secret")
    assert retained["release"]["magnetUrl"].endswith("secret")


def test_unsupported_release_push_enables_stored_fallback(tmp_path):
    pushes = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal pushes
        if request.url.path.endswith("/rootfolder"):
            return httpx.Response(200, json=[{"id": 1, "path": "/movies"}])
        if request.url.path.endswith("/qualityprofile"):
            return httpx.Response(200, json=[{"id": 2}])
        if request.url.path == PRODUCTS["radarr"][0]:
            return httpx.Response(200, json=[{"id": 77, "tmdbId": 202}])
        if request.url.path.endswith("/release/push"):
            pushes += 1
            return httpx.Response(404)
        raise AssertionError(request.url.path)

    worker, database, cipher, request_id, _clock = make_worker(
        tmp_path, "radarr", handler
    )
    asyncio.run(worker.run_once())

    row = database.submission_job(request_id)
    assert pushes == 1
    assert row["state"] == "FAILED"
    assert row["last_error_code"] == "RELEASE_PUSH_UNSUPPORTED"
    retained = deserialize_payload(
        cipher.decrypt_submission(request_id, row["payload_encrypted"])
    )
    assert retained["release"]["downloadUrl"].endswith("/secret")


@pytest.mark.parametrize(
    ("case", "enabled", "change_payload", "expected_code"),
    [
        ("disabled", False, None, "INSTANCE_DISABLED"),
        (
            "malformed_payload",
            True,
            lambda payload: payload.update({"unexpected": True}),
            "VALIDATION_ERROR",
        ),
        (
            "profile_mismatch",
            True,
            lambda payload: payload["registration"].update({"quality_profile_id": 99}),
            "VALIDATION_ERROR",
        ),
    ],
)
def test_invalid_local_state_makes_no_http_request(
    tmp_path, case, enabled, change_payload, expected_code
):
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise AssertionError("No HTTP request is permitted.")

    worker, database, _cipher, request_id, _clock = make_worker(
        tmp_path,
        "radarr",
        handler,
        enabled=enabled,
        payload_changes=change_payload,
    )
    asyncio.run(worker.run_once())

    row = database.submission_job(request_id)
    assert requests == []
    assert row["state"] == "FAILED", case
    assert row["last_error_code"] == expected_code


def test_decryptable_payload_without_release_fails_closed(tmp_path):
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise AssertionError("No HTTP request is permitted.")

    worker, database, _cipher, request_id, _clock = make_worker(
        tmp_path,
        "radarr",
        handler,
        payload_changes=lambda payload: payload.pop("release"),
    )

    assert asyncio.run(worker.run_once()) is True

    row = database.submission_job(request_id)
    assert requests == []
    assert row["state"] == "FAILED"
    assert row["last_error_code"] == "VALIDATION_ERROR"
    assert row["payload_encrypted"] is None


def test_stale_setting_makes_no_mutation(tmp_path):
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/rootfolder"):
            return httpx.Response(200, json=[{"id": 99, "path": "/other"}])
        if request.url.path.endswith("/qualityprofile"):
            return httpx.Response(200, json=[{"id": 2}])
        raise AssertionError("No mutation is permitted.")

    worker, database, _cipher, request_id, _clock = make_worker(
        tmp_path, "radarr", handler
    )
    asyncio.run(worker.run_once())

    row = database.submission_job(request_id)
    assert row["state"] == "FAILED"
    assert row["last_error_code"] == "STATE_CONFLICT"
    assert all(request.method == "GET" for request in requests)


def test_disabled_connector_makes_no_http_request(tmp_path):
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise AssertionError("No HTTP request is permitted.")

    worker, database, _cipher, request_id, _clock = make_worker(
        tmp_path, "radarr", handler
    )
    database.set_connector_enabled("radarr", False)

    asyncio.run(worker.run_once())

    row = database.submission_job(request_id)
    assert requests == []
    assert row["state"] == "FAILED"
    assert row["last_error_code"] == "CONNECTOR_DISABLED"


def test_prewrite_push_disconnect_schedules_safe_retry(tmp_path):
    pushes = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal pushes
        if request.url.path.endswith("/rootfolder"):
            return httpx.Response(200, json=[{"id": 1, "path": "/movies"}])
        if request.url.path.endswith("/qualityprofile"):
            return httpx.Response(200, json=[{"id": 2}])
        if request.url.path == PRODUCTS["radarr"][0]:
            return httpx.Response(200, json=[{"id": 77, "tmdbId": 202}])
        if request.url.path.endswith("/release/push"):
            pushes += 1
            raise httpx.ConnectError("connection refused", request=request)
        raise AssertionError(request.url.path)

    worker, database, _cipher, request_id, _clock = make_worker(
        tmp_path, "radarr", handler
    )
    asyncio.run(worker.run_once())

    row = database.submission_job(request_id)
    assert pushes == 1
    assert row["state"] == "RETRY_WAIT"
    assert row["last_error_code"] == "UPSTREAM_UNAVAILABLE"


def test_cancellation_before_submitting_releases_the_lease(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        raise asyncio.CancelledError

    worker, database, _cipher, request_id, _clock = make_worker(
        tmp_path, "radarr", handler
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(worker.run_once())

    row = database.submission_job(request_id)
    assert row["state"] == "READY"
    assert row["attempt_count"] == 0


def test_cancellation_after_submitting_marks_unknown(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/rootfolder"):
            return httpx.Response(200, json=[{"id": 1, "path": "/movies"}])
        if request.url.path.endswith("/qualityprofile"):
            return httpx.Response(200, json=[{"id": 2}])
        if request.url.path == PRODUCTS["radarr"][0]:
            return httpx.Response(200, json=[{"id": 77, "tmdbId": 202}])
        if request.url.path.endswith("/release/push"):
            raise asyncio.CancelledError
        raise AssertionError(request.url.path)

    worker, database, _cipher, request_id, _clock = make_worker(
        tmp_path, "radarr", handler
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(worker.run_once())

    row = database.submission_job(request_id)
    assert row["state"] == "SUBMISSION_UNKNOWN"
    assert row["last_error_code"] == "SUBMISSION_UNKNOWN"
