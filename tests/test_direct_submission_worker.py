import asyncio
import json
from datetime import UTC, datetime
from ipaddress import ip_network

import httpx
import pytest

from app.config import Settings
from app.crypto import ApiKeyCipher
from app.db import Database
from app.instances import ApplicationError
from app.prowlarr import ProwlarrService
from app.submission_worker import SubmissionWorker
from app.submissions import (
    build_release_payload,
    deserialize_payload,
    serialize_payload,
)


def make_worker(
    tmp_path, handler, route="direct", release_changes=None, candidate_fallback=False
):
    database = Database(tmp_path / f"{route}.db")
    database.initialize()
    cipher = ApiKeyCipher(b"k" * 32)
    database.upsert_prowlarr_settings(
        "http://prowlarr.test",
        cipher.encrypt_prowlarr("prowlarr-key"),
        ["api_key", "base_url"],
    )
    release = {
        "title": "The.Matrix.1999.1080p",
        "protocol": "torrent",
        "publishDate": "2026-11-12T00:00:00Z",
        "downloadUrl": "https://indexer.test/download/secret",
        "magnetUrl": "magnet:?xt=urn:btih:secret",
        "guid": "release-guid",
        "indexerId": 12,
        "indexer": "Example",
        "size": 1024,
        "downloadClientId": 7,
    }
    if release_changes is not None:
        release_changes(release)
    request_id = f"{route}-request"
    candidate_id = "candidate-1" if route == "direct" or candidate_fallback else None
    parent_request_id = (
        "managed-parent" if route == "fallback" and not candidate_fallback else None
    )
    payload = build_release_payload(candidate_id, parent_request_id, release)
    now = datetime.now(UTC).isoformat()
    if parent_request_id is not None:
        parent_payload = build_release_payload("parent-candidate", None, release)
        database.insert_submission_job(
            {
                "request_id": parent_request_id,
                "route": "direct",
                "state": "FAILED",
                "stage": "PUSH_RELEASE",
                "instance_id": None,
                "candidate_title": str(release["title"]),
                "release_fingerprint": "sha256:parent",
                "payload_encrypted": cipher.encrypt_submission(
                    parent_request_id, serialize_payload(parent_payload)
                ),
                "attempt_count": 1,
                "next_attempt_at": None,
                "lease_owner": None,
                "lease_expires_at": None,
                "parent_request_id": None,
                "external_reference": None,
                "last_error_code": "STATE_CONFLICT",
                "created_at": now,
                "updated_at": now,
            }
        )
    database.insert_submission_job(
        {
            "request_id": request_id,
            "route": route,
            "state": "READY",
            "stage": "PUSH_RELEASE",
            "instance_id": None,
            "candidate_title": str(release["title"]),
            "release_fingerprint": "sha256:test",
            "payload_encrypted": cipher.encrypt_submission(
                request_id, serialize_payload(payload)
            ),
            "attempt_count": 0,
            "next_attempt_at": None,
            "lease_owner": None,
            "lease_expires_at": None,
            "parent_request_id": parent_request_id,
            "external_reference": None,
            "last_error_code": None,
            "created_at": now,
            "updated_at": now,
        }
    )
    settings = Settings(
        database_path=tmp_path / f"{route}.db",
        master_key_path=tmp_path / "unused.key",
        allowed_networks=(ip_network("127.0.0.0/8"),),
    )
    transport = httpx.MockTransport(handler)
    prowlarr = ProwlarrService(settings, database, cipher, transport)
    worker = SubmissionWorker(database, cipher, transport, prowlarr=prowlarr)
    return worker, database, cipher, request_id, release, prowlarr


@pytest.mark.parametrize(
    ("route", "candidate_fallback"),
    [("direct", False), ("fallback", False), ("fallback", True)],
)
def test_release_route_posts_complete_release_after_submitting(
    tmp_path, route, candidate_fallback
):
    requests = []
    database_ref = None
    request_id_ref = None

    def handler(request):
        requests.append(request)
        assert database_ref.submission_job(request_id_ref)["state"] == "SUBMITTING"
        return httpx.Response(200, json=json.loads(request.content))

    worker, database, cipher, request_id, release, _prowlarr = make_worker(
        tmp_path, handler, route, candidate_fallback=candidate_fallback
    )
    database_ref = database
    request_id_ref = request_id

    assert asyncio.run(worker.run_once()) is True

    row = database.submission_job(request_id)
    assert row["state"] == "SUBMITTED"
    assert len(requests) == 1
    assert requests[0].method == "POST"
    assert requests[0].url.path == "/api/v1/search"
    assert requests[0].headers["X-Api-Key"] == "prowlarr-key"
    assert json.loads(requests[0].content) == release
    terminal = deserialize_payload(
        cipher.decrypt_submission(request_id, row["payload_encrypted"])
    )
    assert "downloadUrl" not in terminal["release"]
    assert "magnetUrl" not in terminal["release"]


def test_invalid_release_fails_before_prowlarr_call(tmp_path):
    requests = []

    def handler(request):
        requests.append(request)
        raise AssertionError("No request is permitted.")

    worker, database, _cipher, request_id, _release, _prowlarr = make_worker(
        tmp_path, handler, release_changes=lambda release: release.pop("guid")
    )

    asyncio.run(worker.run_once())

    row = database.submission_job(request_id)
    assert requests == []
    assert row["state"] == "FAILED"
    assert row["last_error_code"] == "VALIDATION_ERROR"


def test_connect_failure_schedules_retry(tmp_path):
    def handler(request):
        raise httpx.ConnectError("connection refused", request=request)

    worker, database, _cipher, request_id, _release, _prowlarr = make_worker(
        tmp_path, handler
    )

    asyncio.run(worker.run_once())

    row = database.submission_job(request_id)
    assert row["state"] == "RETRY_WAIT"
    assert row["last_error_code"] == "UPSTREAM_UNAVAILABLE"


@pytest.mark.parametrize("outcome", ["read-timeout", "server-error"])
def test_ambiguous_result_is_not_retried(tmp_path, outcome):
    def handler(request):
        if outcome == "read-timeout":
            raise httpx.ReadTimeout("response lost", request=request)
        return httpx.Response(500)

    worker, database, cipher, request_id, _release, _prowlarr = make_worker(
        tmp_path, handler
    )

    asyncio.run(worker.run_once())
    asyncio.run(worker.run_once())

    row = database.submission_job(request_id)
    assert row["state"] == "SUBMISSION_UNKNOWN"
    assert row["attempt_count"] == 1
    retained = deserialize_payload(
        cipher.decrypt_submission(request_id, row["payload_encrypted"])
    )
    assert retained["release"]["downloadUrl"].endswith("/secret")


@pytest.mark.parametrize(
    "response",
    [httpx.Response(204), httpx.Response(200, json=[{"accepted": True}])],
)
def test_invalid_success_response_is_ambiguous(tmp_path, response):
    worker, database, _cipher, request_id, _release, _prowlarr = make_worker(
        tmp_path, lambda _request: response
    )

    asyncio.run(worker.run_once())

    row = database.submission_job(request_id)
    assert row["state"] == "SUBMISSION_UNKNOWN"
    assert row["last_error_code"] == "SUBMISSION_UNKNOWN"


def test_history_returns_validated_records_with_indexer_filter(tmp_path):
    requests = []
    records = [
        {
            "indexerId": 12,
            "successful": True,
            "eventType": "releaseGrabbed",
            "data": {"guid": "release-guid"},
        }
    ]

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"page": 1, "records": records})

    _worker, _database, _cipher, _request_id, _release, prowlarr = make_worker(
        tmp_path, handler
    )

    assert asyncio.run(prowlarr.history(12)) == records
    assert requests[0].method == "GET"
    assert requests[0].url.path == "/api/v1/history"
    assert requests[0].url.params["indexerIds"] == "12"
    assert "indexerId" not in requests[0].url.params


def test_history_rejects_invalid_paged_response(tmp_path):
    def handler(_request):
        return httpx.Response(200, json={"page": 1, "records": ["invalid"]})

    _worker, _database, _cipher, _request_id, _release, prowlarr = make_worker(
        tmp_path, handler
    )

    with pytest.raises(ApplicationError) as error:
        asyncio.run(prowlarr.history())
    assert error.value.code == "UPSTREAM_UNAVAILABLE"


def test_direct_release_allows_null_optional_fields_and_logs_safely(tmp_path, caplog):
    def handler(request):
        return httpx.Response(200, json=json.loads(request.content))

    def set_null_optionals(release):
        release["magnetUrl"] = None
        release["infoHash"] = None
        release["seeders"] = None
        release["leechers"] = None

    worker, database, _cipher, request_id, _release, _prowlarr = make_worker(
        tmp_path, handler, release_changes=set_null_optionals
    )

    with caplog.at_level("INFO", logger="arr_orchestrator"):
        assert asyncio.run(worker.run_once()) is True

    row = database.submission_job(request_id)
    assert row["state"] == "SUBMITTED"
    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert request_id in messages
    assert "submitted to Prowlarr" in messages
    assert "prowlarr-key" not in messages
    assert "indexer.test/download/secret" not in messages
