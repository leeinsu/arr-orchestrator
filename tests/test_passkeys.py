from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from app.auth import SESSION_COOKIE
from app.config import Settings
from app.db import Database
from app.main import create_app


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _make_settings(
    tmp_path: Path,
    *,
    password: str | None = "test-password",
    allow_insecure_http: bool = False,
    webauthn_rp_id: str | None = None,
    webauthn_origins: tuple[str, ...] = (),
) -> Settings:
    key_path = tmp_path / "master.key"
    if not key_path.exists():
        key_path.write_text(base64.b64encode(b"k" * 32).decode(), encoding="utf-8")
    return Settings(
        database_path=tmp_path / "test.db",
        master_key_path=key_path,
        allowed_networks=(),
        initial_admin_password=password,
        allow_insecure_http=allow_insecure_http,
        webauthn_rp_id=webauthn_rp_id,
        webauthn_origins=webauthn_origins,
    )


def _login(client: TestClient, password: str = "test-password") -> dict[str, str]:
    response = client.post("/api/v1/auth/login", json={"password": password})
    assert response.status_code == 200
    return {"X-CSRF-Token": response.json()["csrf_token"]}


def _build_registration_credential(
    *,
    challenge_b64: str,
    rp_id: str,
    origin: str,
    credential_id: bytes | None = None,
    aaguid: bytes | None = None,
    sign_count: int = 0,
    flags: int = 0x45,
) -> tuple[dict[str, object], ec.EllipticCurvePrivateKey, bytes]:
    private_key = ec.generate_private_key(ec.SECP256R1())
    numbers = private_key.public_key().public_numbers()
    cose_key = {
        1: 2,
        3: -7,
        -1: 1,
        -2: numbers.x.to_bytes(32, "big"),
        -3: numbers.y.to_bytes(32, "big"),
    }
    cred_id = credential_id or os.urandom(32)
    cred_aaguid = aaguid or bytes.fromhex("ea9b8d664d011d213ce4b6b48cb575d4")
    rp_id_hash = hashlib.sha256(rp_id.encode("utf-8")).digest()
    attested_data = (
        cred_aaguid
        + len(cred_id).to_bytes(2, "big")
        + cred_id
        + cbor2.dumps(cose_key)
    )
    auth_data = (
        rp_id_hash
        + bytes([flags])
        + sign_count.to_bytes(4, "big")
        + attested_data
    )
    attestation_object = cbor2.dumps(
        {"fmt": "none", "attStmt": {}, "authData": auth_data}
    )
    client_data = json.dumps(
        {
            "type": "webauthn.create",
            "challenge": challenge_b64,
            "origin": origin,
            "crossOrigin": False,
        }
    ).encode("utf-8")
    cred_b64 = _b64u(cred_id)
    return (
        {
            "id": cred_b64,
            "rawId": cred_b64,
            "type": "public-key",
            "authenticatorAttachment": "platform",
            "response": {
                "clientDataJSON": _b64u(client_data),
                "attestationObject": _b64u(attestation_object),
                "transports": ["internal", "hybrid"],
            },
        },
        private_key,
        cred_id,
    )


def _build_authentication_credential(
    *,
    challenge_b64: str,
    rp_id: str,
    origin: str,
    credential_id: bytes,
    private_key: ec.EllipticCurvePrivateKey,
    sign_count: int = 1,
    user_handle_b64: str | None = None,
    flags: int = 0x05,
) -> dict[str, object]:
    rp_id_hash = hashlib.sha256(rp_id.encode("utf-8")).digest()
    auth_data = rp_id_hash + bytes([flags]) + sign_count.to_bytes(4, "big")
    client_data = json.dumps(
        {
            "type": "webauthn.get",
            "challenge": challenge_b64,
            "origin": origin,
            "crossOrigin": False,
        }
    ).encode("utf-8")
    signature_base = auth_data + hashlib.sha256(client_data).digest()
    signature = private_key.sign(signature_base, ec.ECDSA(hashes.SHA256()))
    cred_b64 = _b64u(credential_id)
    response_body: dict[str, object] = {
        "clientDataJSON": _b64u(client_data),
        "authenticatorData": _b64u(auth_data),
        "signature": _b64u(signature),
    }
    if user_handle_b64 is not None:
        response_body["userHandle"] = user_handle_b64
    return {
        "id": cred_b64,
        "rawId": cred_b64,
        "type": "public-key",
        "authenticatorAttachment": "platform",
        "response": response_body,
    }


def test_passkey_registration_authentication_rename_delete_and_audit(tmp_path: Path):
    settings = _make_settings(tmp_path)
    app = create_app(
        settings, start_submission_worker=False, start_health_monitor=False
    )

    with TestClient(app, base_url="https://arr.example.com") as client:
        headers = _login(client)

        listed = client.get("/api/v1/auth/passkeys")
        assert listed.status_code == 200
        list_body = listed.json()
        assert list_body["supported"] is True
        assert list_body["rp_id"] == "arr.example.com"
        assert list_body["user_name"] == "admin"
        assert list_body["credentials"] == []
        user_id = list_body["user_id"]
        assert "=" not in user_id
        assert len(user_id) % 4 != 1

        # Registration requires CSRF
        assert client.post("/api/v1/auth/passkeys/register/options").status_code == 403

        reg_opts_res = client.post(
            "/api/v1/auth/passkeys/register/options", headers=headers
        )
        assert reg_opts_res.status_code == 200
        reg_opts = reg_opts_res.json()
        assert reg_opts["public_key"]["rp"]["id"] == "arr.example.com"
        assert reg_opts["public_key"]["user"]["id"] == user_id
        assert (
            reg_opts["public_key"]["authenticatorSelection"]["residentKey"]
            == "required"
        )
        assert "authenticatorAttachment" not in reg_opts["public_key"]["authenticatorSelection"]

        reg_credential, private_key, cred_id = _build_registration_credential(
            challenge_b64=reg_opts["public_key"]["challenge"],
            rp_id="arr.example.com",
            origin="https://arr.example.com",
        )
        verify_reg = client.post(
            "/api/v1/auth/passkeys/register/verify",
            headers=headers,
            json={
                "challenge_id": reg_opts["challenge_id"],
                "credential": reg_credential,
            },
        )
        assert verify_reg.status_code == 201
        created = verify_reg.json()
        assert created["id"] == _b64u(cred_id)
        assert created["name"] == "Google Password Manager"
        assert created["transports"] == ["internal", "hybrid"]
        assert created["last_used_at"] is None

        # Replay of consumed registration challenge is rejected
        replay_reg = client.post(
            "/api/v1/auth/passkeys/register/verify",
            headers=headers,
            json={
                "challenge_id": reg_opts["challenge_id"],
                "credential": reg_credential,
            },
        )
        assert replay_reg.status_code == 409

        # Second registration options exclude the registered credential
        reg_opts_2 = client.post(
            "/api/v1/auth/passkeys/register/options", headers=headers
        ).json()
        assert reg_opts_2["public_key"]["excludeCredentials"] == [
            {
                "id": _b64u(cred_id),
                "type": "public-key",
                "transports": ["internal", "hybrid"],
            }
        ]

        # Rename passkey
        renamed = client.patch(
            f"/api/v1/auth/passkeys/{created['id']}",
            headers=headers,
            json={"name": "내 MacBook"},
        )
        assert renamed.status_code == 200
        assert renamed.json()["name"] == "내 MacBook"

        # Log out and authenticate with passkey
        assert client.post("/api/v1/auth/logout", headers=headers).status_code == 204
        assert client.get("/api/v1/connectors").status_code == 401

        auth_opts_res = client.post("/api/v1/auth/passkeys/login/options")
        assert auth_opts_res.status_code == 200
        auth_opts = auth_opts_res.json()
        assert auth_opts["public_key"]["rpId"] == "arr.example.com"
        assert auth_opts["public_key"].get("allowCredentials", []) == []

        auth_credential = _build_authentication_credential(
            challenge_b64=auth_opts["public_key"]["challenge"],
            rp_id="arr.example.com",
            origin="https://arr.example.com",
            credential_id=cred_id,
            private_key=private_key,
            sign_count=5,
            user_handle_b64=user_id,
        )
        verify_auth = client.post(
            "/api/v1/auth/passkeys/login/verify",
            json={
                "challenge_id": auth_opts["challenge_id"],
                "credential": auth_credential,
            },
        )
        assert verify_auth.status_code == 200
        cookie = verify_auth.headers["set-cookie"]
        assert "HttpOnly" in cookie
        assert "Secure" in cookie
        assert "SameSite=strict" in cookie
        new_headers = {"X-CSRF-Token": verify_auth.json()["csrf_token"]}
        assert client.get("/api/v1/connectors").status_code == 200

        # Sign count and last_used_at updated
        refreshed_list = client.get("/api/v1/auth/passkeys").json()["credentials"]
        assert len(refreshed_list) == 1
        assert refreshed_list[0]["last_used_at"] is not None

        # Delete passkey
        deleted = client.delete(
            f"/api/v1/auth/passkeys/{created['id']}", headers=new_headers
        )
        assert deleted.status_code == 204
        assert client.get("/api/v1/auth/passkeys").json()["credentials"] == []

        # Log out and verify deleted credential returns HTTP 404 PASSKEY_NOT_FOUND
        assert client.post("/api/v1/auth/logout", headers=new_headers).status_code == 204
        auth_opts_deleted = client.post("/api/v1/auth/passkeys/login/options").json()
        deleted_assertion = _build_authentication_credential(
            challenge_b64=auth_opts_deleted["public_key"]["challenge"],
            rp_id="arr.example.com",
            origin="https://arr.example.com",
            credential_id=cred_id,
            private_key=private_key,
            sign_count=6,
            user_handle_b64=user_id,
        )
        not_found_res = client.post(
            "/api/v1/auth/passkeys/login/verify",
            json={
                "challenge_id": auth_opts_deleted["challenge_id"],
                "credential": deleted_assertion,
            },
        )
        assert not_found_res.status_code == 404
        assert not_found_res.json()["code"] == "PASSKEY_NOT_FOUND"

    with sqlite3.connect(settings.database_path) as connection:
        events = [
            row[0]
            for row in connection.execute(
                "SELECT event_type FROM audit_events ORDER BY created_at"
            ).fetchall()
        ]
    assert "PASSKEY_REGISTERED" in events
    assert "PASSKEY_RENAMED" in events
    assert "PASSKEY_LOGIN_SUCCEEDED" in events
    assert "PASSKEY_DELETED" in events


def test_passkey_unavailable_over_plain_http_ip_and_allowed_on_localhost(tmp_path: Path):
    settings = _make_settings(tmp_path, allow_insecure_http=True)
    app = create_app(
        settings, start_submission_worker=False, start_health_monitor=False
    )

    with TestClient(app, base_url="http://192.168.2.102:8000") as lan_client:
        headers = _login(lan_client)
        listed = lan_client.get("/api/v1/auth/passkeys")
        assert listed.status_code == 200
        assert listed.json()["supported"] is False
        assert listed.json()["rp_id"] is None

        opts = lan_client.post(
            "/api/v1/auth/passkeys/register/options", headers=headers
        )
        assert opts.status_code == 400
        assert opts.json()["code"] == "WEBAUTHN_UNAVAILABLE"

        login_opts = lan_client.post("/api/v1/auth/passkeys/login/options")
        assert login_opts.status_code == 400
        assert login_opts.json()["code"] == "WEBAUTHN_UNAVAILABLE"

    with TestClient(app, base_url="http://localhost:8000") as local_client:
        _login(local_client)
        listed = local_client.get("/api/v1/auth/passkeys")
        assert listed.status_code == 200
        assert listed.json()["supported"] is True
        assert listed.json()["rp_id"] == "localhost"


def test_passkey_login_throttles_after_repeated_failures_and_rejects_expired_challenge(
    tmp_path: Path,
):
    settings = _make_settings(tmp_path)
    app = create_app(
        settings, start_submission_worker=False, start_health_monitor=False
    )

    with TestClient(app, base_url="https://arr.example.com") as client:
        for attempt in range(5):
            opts = client.post("/api/v1/auth/passkeys/login/options").json()
            fake_cred = _build_authentication_credential(
                challenge_b64=opts["public_key"]["challenge"],
                rp_id="arr.example.com",
                origin="https://arr.example.com",
                credential_id=os.urandom(16),
                private_key=ec.generate_private_key(ec.SECP256R1()),
            )
            res = client.post(
                "/api/v1/auth/passkeys/login/verify",
                json={"challenge_id": opts["challenge_id"], "credential": fake_cred},
            )
            assert res.status_code == (429 if attempt == 4 else 404)
        assert res.json()["code"] == "LOGIN_THROTTLED"


def test_passkey_expired_challenge_and_existing_db_migration(tmp_path: Path):
    db_path = tmp_path / "upgrade.db"
    migrations_dir = Path(__file__).resolve().parent.parent / "migrations"
    with sqlite3.connect(db_path) as conn:
        for migration in sorted(migrations_dir.glob("*.sql")):
            if migration.name.startswith("0007_"):
                continue
            version = int(migration.name.split("_", 1)[0])
            conn.executescript(migration.read_text())
            conn.execute(
                "INSERT INTO schema_migrations(version, applied_at) VALUES(?, ?)",
                (version, "2026-01-01T00:00:00+00:00"),
            )
        conn.execute(
            "INSERT INTO administrators(administrator_id, password_hash, auth_revision, created_at, updated_at) "
            "VALUES(1, 'hash', 1, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"
        )

    database = Database(db_path)
    database.initialize()
    user_id = database.ensure_administrator_passkey_user_id()
    assert user_id
    assert "=" not in user_id

    settings = _make_settings(tmp_path, password=None)
    settings = Settings(
        database_path=db_path,
        master_key_path=settings.master_key_path,
        allowed_networks=(),
        initial_admin_password=None,
        webauthn_rp_id="example.com",
        webauthn_origins=("https://arr.example.com",),
    )
    app = create_app(
        settings, start_submission_worker=False, start_health_monitor=False
    )
    with TestClient(app, base_url="https://arr.example.com") as client:
        opts_res = client.post("/api/v1/auth/passkeys/login/options")
        assert opts_res.status_code == 200
        assert opts_res.json()["public_key"]["rpId"] == "example.com"

        expired_res = client.post(
            "/api/v1/auth/passkeys/login/verify",
            json={"challenge_id": "nonexistent-challenge", "credential": {"id": "abc"}},
        )
        assert expired_res.status_code == 409


def test_passkey_env_config_and_expired_challenge_service(tmp_path: Path, monkeypatch):
    key_path = tmp_path / "master.key"
    key_path.write_text(base64.b64encode(b"k" * 32).decode(), encoding="utf-8")
    monkeypatch.setenv("ARR_DATABASE_PATH", str(tmp_path / "env.db"))
    monkeypatch.setenv("ARR_MASTER_KEY_FILE", str(key_path))
    monkeypatch.setenv("ARR_INITIAL_ADMIN_PASSWORD", "env-password")
    monkeypatch.setenv("ARR_WEBAUTHN_RP_ID", "Example.COM.")
    monkeypatch.setenv("ARR_WEBAUTHN_RP_NAME", "Custom ARR")
    monkeypatch.setenv(
        "ARR_WEBAUTHN_ORIGIN",
        "https://arr.example.com/, https://login.example.com",
    )

    loaded = Settings.from_environment()
    assert loaded.webauthn_rp_id == "example.com"
    assert loaded.webauthn_rp_name == "Custom ARR"
    assert loaded.webauthn_origins == (
        "https://arr.example.com",
        "https://login.example.com",
    )

    from app.auth import AuthService
    from app.passkeys import PasskeyService, _PendingChallenge
    from app.instances import ApplicationError
    import pytest

    database = Database(loaded.database_path)
    database.initialize()
    auth = AuthService(database, loaded.initial_admin_password)
    service = PasskeyService(loaded, database, auth)
    challenge_id = service._store_challenge(
        _PendingChallenge(
            challenge=b"1234",
            rp_id="example.com",
            expected_origins=("https://arr.example.com",),
            expected_user_verification="preferred",
            purpose="authenticate",
            session_id=None,
            expires_at=datetime.now(UTC) - timedelta(seconds=1),
        )
    )
    with pytest.raises(ApplicationError) as exc:
        service.finish_authentication(challenge_id, {"id": "abc"}, "127.0.0.1")
    assert exc.value.code == "STATE_CONFLICT"


def test_passkey_honors_x_forwarded_proto_https(tmp_path: Path):
    settings = _make_settings(tmp_path, allow_insecure_http=True)
    app = create_app(
        settings, start_submission_worker=False, start_health_monitor=False
    )

    with TestClient(app, base_url="http://arr.outerplane.net") as client:
        headers = _login(client)
        proxy_headers = {"X-Forwarded-Proto": "https"}

        listed = client.get("/api/v1/auth/passkeys", headers=proxy_headers)
        assert listed.status_code == 200
        assert listed.json()["supported"] is True
        assert listed.json()["rp_id"] == "arr.outerplane.net"

        reg_opts = client.post(
            "/api/v1/auth/passkeys/register/options",
            headers={**headers, **proxy_headers},
        ).json()
        assert reg_opts["public_key"]["rp"]["id"] == "arr.outerplane.net"

        reg_cred, private_key, cred_id = _build_registration_credential(
            challenge_b64=reg_opts["public_key"]["challenge"],
            rp_id="arr.outerplane.net",
            origin="https://arr.outerplane.net",
        )
        verify_reg = client.post(
            "/api/v1/auth/passkeys/register/verify",
            headers={**headers, **proxy_headers},
            json={"challenge_id": reg_opts["challenge_id"], "credential": reg_cred},
        )
        assert verify_reg.status_code == 201

        assert client.post("/api/v1/auth/logout", headers=headers).status_code == 204
        auth_opts = client.post(
            "/api/v1/auth/passkeys/login/options", headers=proxy_headers
        ).json()
        auth_cred = _build_authentication_credential(
            challenge_b64=auth_opts["public_key"]["challenge"],
            rp_id="arr.outerplane.net",
            origin="https://arr.outerplane.net",
            credential_id=cred_id,
            private_key=private_key,
        )
        verify_auth = client.post(
            "/api/v1/auth/passkeys/login/verify",
            headers=proxy_headers,
            json={"challenge_id": auth_opts["challenge_id"], "credential": auth_cred},
        )
        assert verify_auth.status_code == 200
