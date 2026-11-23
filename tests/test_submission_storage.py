import base64
import sqlite3
from ipaddress import ip_network
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import Database
from app.main import create_app


def make_settings(tmp_path):
    key_path = tmp_path / "master.key"
    key_path.write_text(base64.b64encode(b"k" * 32).decode())
    return Settings(
        database_path=tmp_path / "test.db",
        master_key_path=key_path,
        allowed_networks=(ip_network("127.0.0.0/8"),),
        initial_admin_password="test-password",
    )


def job(instance_id: str, request_id: str = "request-1") -> dict[str, object]:
    return {
        "request_id": request_id,
        "route": "managed",
        "state": "READY",
        "stage": "ENSURE_CONTENT",
        "instance_id": instance_id,
        "candidate_title": "The.Matrix.1999.1080p",
        "release_fingerprint": "sha256:abc",
        "payload_encrypted": "ciphertext",
        "attempt_count": 0,
        "next_attempt_at": None,
        "lease_owner": None,
        "lease_expires_at": None,
        "parent_request_id": None,
        "external_reference": None,
        "last_error_code": None,
        "created_at": "2026-11-12T00:00:00+00:00",
        "updated_at": "2026-11-12T00:00:00+00:00",
    }


def insert_instance(database: Database, instance_id: str = "instance-1") -> str:
    database.insert_instance(
        {
            "instance_id": instance_id,
            "connector_id": "radarr",
            "alias": "Movies",
            "alias_normalized": "movies",
            "base_url": "http://127.0.0.1:7878",
            "api_key_encrypted": "ciphertext",
            "enabled": 1,
            "created_at": "2026-11-12T00:00:00+00:00",
            "updated_at": "2026-11-12T00:00:00+00:00",
        }
    )
    return instance_id


def test_migration_and_atomic_insert(tmp_path):
    settings = make_settings(tmp_path)
    database = Database(settings.database_path)
    database.initialize()
    instance_id = insert_instance(database)

    inserted = database.insert_submission_job(job(instance_id))

    assert inserted["state"] == "READY"
    assert database.submission_job("request-1")["stage"] == "ENSURE_CONTENT"
    with database.connect() as connection:
        columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(submission_jobs)")
        }
        index = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' "
            "AND name = 'submission_jobs_eligible_idx'"
        ).fetchone()
        audit = connection.execute(
            "SELECT event_type, request_id, target_type, target_id, outcome, "
            "safe_details_json FROM audit_events WHERE request_id = 'request-1'"
        ).fetchone()

    assert columns == {
        "request_id",
        "route",
        "state",
        "stage",
        "instance_id",
        "candidate_title",
        "release_fingerprint",
        "payload_encrypted",
        "attempt_count",
        "next_attempt_at",
        "lease_owner",
        "lease_expires_at",
        "parent_request_id",
        "external_reference",
        "last_error_code",
        "created_at",
        "updated_at",
    }
    assert index is not None
    assert tuple(audit) == (
        "MANAGED_SUBMISSION_QUEUED",
        "request-1",
        "ARR_INSTANCE",
        instance_id,
        "SUCCEEDED",
        '{"route":"managed","state":"READY"}',
    )


def test_route_migration_preserves_existing_parent_link(tmp_path):
    database = Database(tmp_path / "legacy.db")
    migrations = Path(__file__).resolve().parent.parent / "migrations"
    with database.connect() as connection:
        for path in sorted(migrations.glob("*.sql")):
            if path.name.startswith("0006_"):
                continue
            connection.executescript(path.read_text())
        connection.execute(
            "INSERT INTO connector_settings VALUES('radarr', 1, '2026-11-12')"
        )
    instance_id = insert_instance(database)
    database.insert_submission_job(job(instance_id, "parent"))
    child = job(instance_id, "child")
    child["parent_request_id"] = "parent"
    database.insert_submission_job(child)

    with database.connect() as connection:
        connection.executescript(
            (migrations / "0006_submission_routes.sql").read_text()
        )
        linked = connection.execute(
            "SELECT parent_request_id FROM submission_jobs WHERE request_id = 'child'"
        ).fetchone()
        violations = connection.execute("PRAGMA foreign_key_check").fetchall()

    assert linked["parent_request_id"] == "parent"
    assert violations == []


def test_failed_insert_is_atomic(tmp_path):
    settings = make_settings(tmp_path)
    database = Database(settings.database_path)
    database.initialize()
    instance_id = insert_instance(database)
    invalid = job(instance_id)
    invalid["candidate_title"] = ""

    with pytest.raises(sqlite3.IntegrityError):
        database.insert_submission_job(invalid)

    assert database.submission_job("request-1") is None
    with database.connect() as connection:
        count = connection.execute(
            "SELECT count(*) FROM audit_events WHERE request_id = 'request-1'"
        ).fetchone()[0]
    assert count == 0


def test_referenced_instance_cannot_be_deleted(tmp_path):
    settings = make_settings(tmp_path)

    def handler(request):
        return httpx.Response(200, json={"appName": "Radarr", "version": "6.0.1"})

    with TestClient(
        create_app(
            settings,
            httpx.MockTransport(handler),
            start_submission_worker=False,
        ),
        base_url="https://testserver",
    ) as client:
        login = client.post("/api/v1/auth/login", json={"password": "test-password"})
        headers = {"X-CSRF-Token": login.json()["csrf_token"]}
        created = client.post(
            "/api/v1/instances",
            json={
                "connector_id": "radarr",
                "alias": "Movies",
                "base_url": "http://127.0.0.1:7878",
                "api_key": "secret",
                "enabled": True,
            },
            headers=headers,
        )
        assert created.status_code == 201
        instance_id = created.json()["instance_id"]
        Database(settings.database_path).insert_submission_job(job(instance_id))

        response = client.delete(
            f"/api/v1/instances/{instance_id}", headers=headers
        )

    assert response.status_code == 409
    assert response.json()["code"] == "STATE_CONFLICT"
    assert Database(settings.database_path).instance(instance_id) is not None


def test_leases_oldest_eligible_job_and_skips_future_retry(tmp_path):
    database = Database(make_settings(tmp_path).database_path)
    database.initialize()
    instance_id = insert_instance(database)
    oldest = job(instance_id, "request-oldest")
    oldest["created_at"] = "2026-11-12T00:00:00+00:00"
    retry_due = job(instance_id, "request-retry-due")
    retry_due["created_at"] = "2026-11-12T00:01:00+00:00"
    retry_due["state"] = "RETRY_WAIT"
    retry_due["next_attempt_at"] = "2026-11-12T00:02:00+00:00"
    retry_future = job(instance_id, "request-retry-future")
    retry_future["created_at"] = "2026-11-12T00:02:00+00:00"
    retry_future["state"] = "RETRY_WAIT"
    retry_future["next_attempt_at"] = "2026-11-12T00:04:00+00:00"
    for values in (oldest, retry_due, retry_future):
        database.insert_submission_job(values)

    first = database.lease_submission_job(
        "worker-a", "2026-11-12T00:10:00+00:00", "2026-11-12T00:03:00+00:00"
    )
    second = database.lease_submission_job(
        "worker-b", "2026-11-12T00:10:00+00:00", "2026-11-12T00:03:00+00:00"
    )
    third = database.lease_submission_job(
        "worker-c", "2026-11-12T00:10:00+00:00", "2026-11-12T00:03:00+00:00"
    )

    assert first["request_id"] == "request-oldest"
    assert first["state"] == "LEASED"
    assert first["lease_owner"] == "worker-a"
    assert first["attempt_count"] == 1
    assert second["request_id"] == "request-retry-due"
    assert second["attempt_count"] == 1
    assert third is None
    assert database.submission_job("request-retry-future")["state"] == "RETRY_WAIT"


def test_recovery_returns_expired_lease_and_marks_interrupted_submission_unknown(tmp_path):
    database = Database(make_settings(tmp_path).database_path)
    database.initialize()
    instance_id = insert_instance(database)
    database.insert_submission_job(job(instance_id, "request-leased"))
    database.insert_submission_job(job(instance_id, "request-submitting"))
    leased = database.lease_submission_job(
        "worker-a", "2026-11-12T00:01:00+00:00", "2026-11-12T00:00:00+00:00"
    )
    assert leased is not None
    second = database.lease_submission_job(
        "worker-b", "2026-11-12T00:02:00+00:00", "2026-11-12T00:00:00+00:00"
    )
    assert second is not None
    advanced = database.advance_submission_job("request-submitting", "worker-b", 42)
    assert advanced is not None
    submitting = database.begin_submission_push("request-submitting", "worker-b")
    assert submitting is not None

    recovered = database.recover_submission_jobs("2026-11-12T00:03:00+00:00")

    expired = database.submission_job("request-leased")
    interrupted = database.submission_job("request-submitting")
    assert recovered == {"leased": 1, "submitting": 1}
    assert expired["state"] == "READY"
    assert expired["lease_owner"] is None
    assert expired["lease_expires_at"] is None
    assert interrupted["state"] == "SUBMISSION_UNKNOWN"
    assert interrupted["lease_owner"] is None
    assert interrupted["lease_expires_at"] is None
    assert interrupted["payload_encrypted"] == "ciphertext"


def test_transitions_require_owner_state_and_stage(tmp_path):
    database = Database(make_settings(tmp_path).database_path)
    database.initialize()
    instance_id = insert_instance(database)
    database.insert_submission_job(job(instance_id))
    leased = database.lease_submission_job(
        "worker-a", "2026-11-12T00:10:00+00:00", "2026-11-12T00:00:00+00:00"
    )
    assert leased is not None

    wrong_owner = database.advance_submission_job("request-1", "worker-b", 7)
    wrong_stage = database.begin_submission_push("request-1", "worker-a")
    advanced = database.advance_submission_job("request-1", "worker-a", 7)
    repeated = database.advance_submission_job("request-1", "worker-a", 8)
    submitting = database.begin_submission_push("request-1", "worker-a")
    submitted = database.submit_submission_job("request-1", "worker-a", "redacted")
    duplicate_terminal = database.submit_submission_job("request-1", "worker-a", "redacted")

    assert wrong_owner is None
    assert wrong_stage is None
    assert advanced["external_reference"] == "7"
    assert repeated is None
    assert submitting["state"] == "SUBMITTING"
    assert submitted["state"] == "SUBMITTED"
    assert submitted["payload_encrypted"] == "redacted"
    assert submitted["lease_owner"] is None
    assert submitted["next_attempt_at"] is None
    assert duplicate_terminal is None
    with database.connect() as connection:
        events = connection.execute(
            "SELECT event_type, request_id FROM audit_events "
            "WHERE request_id = ?",
            ("request-1",),
        ).fetchall()
    assert {(event["event_type"], event["request_id"]) for event in events} == {
        ("MANAGED_SUBMISSION_QUEUED", "request-1"),
        ("SUBMISSION_LEASED", "request-1"),
        ("SUBMISSION_CONTENT_READY", "request-1"),
        ("SUBMISSION_SUBMITTING", "request-1"),
        ("SUBMISSION_SUBMITTED", "request-1"),
    }


def test_lease_recovers_expired_jobs_and_stops_after_three_attempts(tmp_path):
    database = Database(make_settings(tmp_path).database_path)
    database.initialize()
    instance_id = insert_instance(database)
    database.insert_submission_job(job(instance_id))

    first = database.lease_submission_job(
        "worker-a", "2099-11-12T00:01:00+00:00", "2099-11-12T00:00:00+00:00"
    )
    second = database.lease_submission_job(
        "worker-b", "2099-11-12T00:03:00+00:00", "2099-11-12T00:02:00+00:00"
    )
    assert first is not None
    assert second is not None
    retry = database.retry_submission_job(
        "request-1", "worker-b", "2099-11-12T00:04:00+00:00", "CONNECT_FAILED"
    )
    assert retry is not None
    with pytest.raises(ValueError):
        database.retry_submission_job(
            "request-1", "worker-b", "2026-11-12T00:04:00+00:00", "CONNECT_FAILED"
        )
    third = database.lease_submission_job(
        "worker-c", "2099-11-12T00:06:00+00:00", "2099-11-12T00:04:00+00:00"
    )
    assert third is not None
    released = database.release_submission_job("request-1", "worker-c")
    assert released is not None
    assert released["state"] == "READY"
    assert released["attempt_count"] == 2
    assert released["stage"] == "ENSURE_CONTENT"
    fourth = database.lease_submission_job(
        "worker-d", "2099-11-12T00:06:00+00:00", "2099-11-12T00:04:00+00:00"
    )
    assert fourth is not None
    assert fourth["attempt_count"] == 3
    final_retry = database.retry_submission_job(
        "request-1", "worker-d", "2099-11-12T00:07:00+00:00", "CONNECT_FAILED"
    )
    assert final_retry is not None
    blocked = database.lease_submission_job(
        "worker-d", "2099-11-12T00:09:00+00:00", "2099-11-12T00:07:00+00:00"
    )

    assert second["attempt_count"] == 2
    assert third["attempt_count"] == 3
    assert blocked is None
    stored = database.submission_job("request-1")
    assert stored["state"] == "RETRY_WAIT"
    assert stored["attempt_count"] == 3


def test_submitting_retry_requires_push_stage_and_owner(tmp_path):
    database = Database(make_settings(tmp_path).database_path)
    database.initialize()
    instance_id = insert_instance(database)
    database.insert_submission_job(job(instance_id))
    assert database.lease_submission_job(
        "worker-a", "2026-11-12T00:10:00+00:00", "2026-11-12T00:00:00+00:00"
    ) is not None
    assert database.advance_submission_job("request-1", "worker-a", 4) is not None
    assert database.begin_submission_push("request-1", "worker-a") is not None

    wrong_owner = database.retry_submitting_submission_job(
        "request-1", "worker-b", "2099-11-12T00:02:00+00:00", "AUTH_FAILED"
    )
    retried = database.retry_submitting_submission_job(
        "request-1", "worker-a", "2099-11-12T00:02:00+00:00", "AUTH_FAILED"
    )

    assert wrong_owner is None
    assert retried["state"] == "RETRY_WAIT"
    assert retried["lease_owner"] is None
    assert retried["lease_expires_at"] is None
    assert retried["next_attempt_at"] == "2099-11-12T00:02:00+00:00"


def test_release_requires_lease_owner(tmp_path):
    database = Database(make_settings(tmp_path).database_path)
    database.initialize()
    instance_id = insert_instance(database)
    database.insert_submission_job(job(instance_id))
    assert database.lease_submission_job(
        "worker-a", "2026-11-12T00:10:00+00:00", "2026-11-12T00:00:00+00:00"
    ) is not None

    assert database.release_submission_job("request-1", "worker-b") is None
    stored = database.submission_job("request-1")
    assert stored["state"] == "LEASED"
    assert stored["lease_owner"] == "worker-a"


def test_fail_submitting_requires_owner_and_push_stage(tmp_path):
    database = Database(make_settings(tmp_path).database_path)
    database.initialize()
    instance_id = insert_instance(database)
    database.insert_submission_job(job(instance_id))
    assert database.lease_submission_job(
        "worker-a", "2026-11-12T00:10:00+00:00", "2026-11-12T00:00:00+00:00"
    ) is not None
    assert database.advance_submission_job("request-1", "worker-a", 4) is not None
    assert database.begin_submission_push("request-1", "worker-a") is not None

    wrong_owner = database.fail_submitting_submission_job(
        "request-1", "worker-b", "AUTH_FAILED", "redacted"
    )
    failed = database.fail_submitting_submission_job(
        "request-1", "worker-a", "AUTH_FAILED", "redacted"
    )

    assert wrong_owner is None
    assert failed["state"] == "FAILED"
    assert failed["last_error_code"] == "AUTH_FAILED"
    assert failed["payload_encrypted"] == "redacted"
    assert failed["lease_owner"] is None
    assert failed["lease_expires_at"] is None
    assert failed["next_attempt_at"] is None


def test_fail_submitting_rejects_non_push_stage(tmp_path):
    database = Database(make_settings(tmp_path).database_path)
    database.initialize()
    instance_id = insert_instance(database)
    invalid_stage = job(instance_id)
    invalid_stage.update(
        {
            "state": "SUBMITTING",
            "lease_owner": "worker-a",
            "lease_expires_at": "2026-11-12T00:10:00+00:00",
        }
    )
    database.insert_submission_job(invalid_stage)

    failed = database.fail_submitting_submission_job(
        "request-1", "worker-a", "AUTH_FAILED", "redacted"
    )

    assert failed is None
    stored = database.submission_job("request-1")
    assert stored["state"] == "SUBMITTING"
    assert stored["stage"] == "ENSURE_CONTENT"


def test_direct_submission_lifecycle_audits_prowlarr_target(tmp_path):
    database = Database(make_settings(tmp_path).database_path)
    database.initialize()
    direct_job = job(None, request_id="direct-req-1")
    direct_job.update({"route": "direct", "stage": "PUSH_RELEASE"})
    database.insert_submission_job(direct_job)
    assert (
        database.lease_submission_job(
            "worker-a", "2026-11-12T00:01:00+00:00", "2026-11-12T00:00:00+00:00"
        )
        is not None
    )
    assert database.begin_submission_push("direct-req-1", "worker-a") is not None
    assert database.recover_submission_jobs("2026-11-12T00:02:00+00:00") == {
        "leased": 0,
        "submitting": 1,
    }
    with database.connect() as connection:
        targets = connection.execute(
            "SELECT DISTINCT target_type, target_id FROM audit_events WHERE request_id = ?",
            ("direct-req-1",),
        ).fetchall()
    assert [(row["target_type"], row["target_id"]) for row in targets] == [
        ("PROWLARR", "1")
    ]
