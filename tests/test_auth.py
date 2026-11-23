import base64
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import Database
from app.main import create_app
from app.reset_password import reset_password


def make_settings(tmp_path, password="test-password"):
    key_path = tmp_path / "master.key"
    key_path.write_text(base64.b64encode(b"k" * 32).decode())
    return Settings(tmp_path / "test.db", key_path, (), password)


def test_bootstrap_login_cookie_and_protected_routes(tmp_path):
    settings = make_settings(tmp_path)
    app = create_app(settings)

    with TestClient(app, base_url="https://testserver") as client:
        assert client.get("/api/v1/connectors").status_code == 401
        response = client.post(
            "/api/v1/auth/login", json={"password": "test-password"}
        )
        assert response.status_code == 200
        cookie = response.headers["set-cookie"]
        assert "HttpOnly" in cookie
        assert "Secure" in cookie
        assert "SameSite=strict" in cookie
        assert client.get("/api/v1/connectors").status_code == 200

        rejected = client.post("/api/v1/instances", json={})
        assert rejected.status_code == 403
        assert rejected.json()["code"] == "CSRF_REJECTED"

        csrf = response.json()["csrf_token"]
        assert client.post(
            "/api/v1/auth/logout", headers={"X-CSRF-Token": csrf}
        ).status_code == 204
        assert client.get("/api/v1/connectors").status_code == 401

    contents = settings.database_path.read_bytes().decode(errors="ignore")
    assert "test-password" not in contents
    assert "$argon2id$" in contents


def test_login_failures_are_redacted_and_throttled(tmp_path):
    settings = make_settings(tmp_path)
    with TestClient(create_app(settings), base_url="https://testserver") as client:
        for attempt in range(5):
            response = client.post(
                "/api/v1/auth/login", json={"password": "submitted-secret"}
            )
            assert response.status_code == (429 if attempt == 4 else 401)
        assert response.json()["code"] == "LOGIN_THROTTLED"

    with sqlite3.connect(settings.database_path) as connection:
        events = connection.execute(
            "SELECT event_type, client_address FROM auth_audit_events"
        ).fetchall()
    assert events == [("LOGIN_FAILED", "testclient")] * 5
    assert "submitted-secret" not in settings.database_path.read_bytes().decode(
        errors="ignore"
    )


def test_csrf_token_cannot_cross_sessions(tmp_path):
    app = create_app(make_settings(tmp_path))
    with (
        TestClient(app, base_url="https://testserver") as first,
        TestClient(app, base_url="https://testserver") as second,
    ):
        first_csrf = first.post(
            "/api/v1/auth/login", json={"password": "test-password"}
        ).json()["csrf_token"]
        second_csrf = second.post(
            "/api/v1/auth/login", json={"password": "test-password"}
        ).json()["csrf_token"]
        assert first_csrf != second_csrf
        response = first.post(
            "/api/v1/auth/logout", headers={"X-CSRF-Token": second_csrf}
        )
        assert response.status_code == 403
        assert response.json()["code"] == "CSRF_REJECTED"


def test_bootstrap_is_stable_and_reset_invalidates_password(tmp_path):
    settings = make_settings(tmp_path)
    create_app(settings)
    existing_hash = Database(settings.database_path).administrator()["password_hash"]

    create_app(make_settings(tmp_path, "replacement-bootstrap"))
    assert Database(settings.database_path).administrator()["password_hash"] == existing_hash

    active_app = create_app(make_settings(tmp_path, None))
    with TestClient(active_app, base_url="https://testserver") as active_client:
        assert active_client.post(
            "/api/v1/auth/login", json={"password": "test-password"}
        ).status_code == 200
        reset_password(settings.database_path, "new-password", "new-password")
        assert active_client.get("/api/v1/connectors").status_code == 401

    with TestClient(create_app(make_settings(tmp_path, None)), base_url="https://testserver") as client:
        assert client.post(
            "/api/v1/auth/login", json={"password": "test-password"}
        ).status_code == 401
        assert client.post(
            "/api/v1/auth/login", json={"password": "new-password"}
        ).status_code == 200


def test_fresh_database_requires_initial_password(tmp_path):
    with pytest.raises(ValueError, match="ARR_INITIAL_ADMIN_PASSWORD"):
        create_app(make_settings(tmp_path, None))


def test_ordered_migration_preserves_existing_instance(tmp_path):
    path = tmp_path / "existing.db"
    initial_migration = (
        Path(__file__).resolve().parent.parent / "migrations" / "0001_initial.sql"
    ).read_text()
    with sqlite3.connect(path) as connection:
        connection.executescript(initial_migration)
        now = "2026-01-01T00:00:00+00:00"
        connection.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES(1, ?)", (now,)
        )
        connection.execute(
            "INSERT INTO connector_settings(connector_id, enabled, updated_at) VALUES('radarr', 1, ?)",
            (now,),
        )
        connection.execute(
            """
            INSERT INTO arr_instances(
                instance_id, connector_id, alias, alias_normalized, base_url,
                api_key_encrypted, enabled, created_at, updated_at
            ) VALUES('id', 'radarr', 'Movies', 'movies', 'http://127.0.0.1:7878',
                     'ciphertext', 1, ?, ?)
            """,
            (now, now),
        )
    database = Database(path)
    database.initialize()
    assert database.list_instances()[0]["alias"] == "Movies"
    assert database.administrator() is None


def test_allow_insecure_http_enables_private_lan_http_sessions(tmp_path, monkeypatch):
    key_path = tmp_path / "master.key"
    key_path.write_text(base64.b64encode(b"k" * 32).decode(), encoding="utf-8")
    monkeypatch.setenv("ARR_DATABASE_PATH", str(tmp_path / "lan.db"))
    monkeypatch.setenv("ARR_MASTER_KEY_FILE", str(key_path))
    monkeypatch.setenv("ARR_INITIAL_ADMIN_PASSWORD", "lan-password")
    monkeypatch.delenv("ARR_INITIAL_ADMIN_PASSWORD_FILE", raising=False)
    monkeypatch.delenv("ARR_ALLOW_INSECURE_HTTP", raising=False)

    default_settings = Settings.from_environment()
    assert default_settings.allow_insecure_http is False

    monkeypatch.setenv("ARR_ALLOW_INSECURE_HTTP", "true")
    lan_settings = Settings.from_environment()
    assert lan_settings.allow_insecure_http is True

    app = create_app(lan_settings)
    with TestClient(app, base_url="http://192.168.2.102:8000") as client:
        login_response = client.post(
            "/api/v1/auth/login", json={"password": "lan-password"}
        )
        assert login_response.status_code == 200
        cookie = login_response.headers["set-cookie"]
        assert "HttpOnly" in cookie
        assert "SameSite=strict" in cookie
        assert "Secure" not in cookie

        assert client.get("/api/v1/connectors").status_code == 200
        csrf = login_response.json()["csrf_token"]
        logout_response = client.post(
            "/api/v1/auth/logout", headers={"X-CSRF-Token": csrf}
        )
        assert logout_response.status_code == 204
        assert "Secure" not in logout_response.headers["set-cookie"]
        assert client.get("/api/v1/connectors").status_code == 401

    monkeypatch.setenv("ARR_ALLOW_INSECURE_HTTP", "maybe")
    with pytest.raises(ValueError, match="ARR_ALLOW_INSECURE_HTTP"):
        Settings.from_environment()
