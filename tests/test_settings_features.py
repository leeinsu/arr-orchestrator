import base64
import json
import logging
import sqlite3
from ipaddress import ip_network

import httpx
from fastapi.testclient import TestClient

from app.auth import SESSION_COOKIE
from app.config import Settings
from app.main import create_app


def make_settings(tmp_path, password="initial-password"):
    key_path = tmp_path / "master.key"
    key_path.write_text(base64.b64encode(b"k" * 32).decode())
    return Settings(
        database_path=tmp_path / "test.db",
        master_key_path=key_path,
        allowed_networks=(ip_network("127.0.0.0/8"),),
        initial_admin_password=password,
    )


def login(client, password="initial-password"):
    response = client.post("/api/v1/auth/login", json={"password": password})
    assert response.status_code == 200
    return {"X-CSRF-Token": response.json()["csrf_token"]}


def prowlarr_payload():
    return {
        "base_url": "http://127.0.0.1:9696",
        "api_key": "prowlarr-secret-key",
    }


def radarr_payload(**changes):
    payload = {
        "connector_id": "radarr",
        "alias": "Movies",
        "base_url": "http://127.0.0.1:7878",
        "api_key": "radarr-secret-key",
        "enabled": True,
    }
    payload.update(changes)
    return payload


def make_prowlarr_transport(
    requests,
    *,
    existing_applications=None,
    fail_applications=False,
):
    applications = list(existing_applications or [])

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("/system/status"):
            app_name = "Radarr" if request.url.port == 7878 else "Prowlarr"
            version = "6.1.0" if app_name == "Radarr" else "2.1.0"
            return httpx.Response(200, json={"appName": app_name, "version": version})
        if request.url.path.startswith("/api/v1/applications"):
            if fail_applications:
                raise httpx.ConnectError("prowlarr unreachable", request=request)
            if request.url.path == "/api/v1/applications/schema":
                return httpx.Response(
                    200,
                    json=[
                        {
                            "name": "Radarr",
                            "implementation": "Radarr",
                            "implementationName": "Radarr",
                            "configContract": "RadarrSettings",
                            "fields": [
                                {"name": "prowlarrUrl", "value": ""},
                                {"name": "baseUrl", "value": ""},
                                {"name": "apiKey", "value": ""},
                                {"name": "syncCategories", "value": [2000]},
                            ],
                            "tags": [],
                        }
                    ],
                )
            if request.url.path == "/api/v1/applications" and request.method == "GET":
                return httpx.Response(200, json=applications)
            if request.url.path == "/api/v1/applications" and request.method == "POST":
                created = {**json.loads(request.content), "id": 55}
                applications.append(created)
                return httpx.Response(200, json=created)
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def test_change_password_validation_rotation_invalidation_and_audit(tmp_path):
    settings = make_settings(tmp_path)
    app = create_app(
        settings, start_submission_worker=False, start_health_monitor=False
    )

    with (
        TestClient(app, base_url="https://testserver") as primary,
        TestClient(app, base_url="https://testserver") as secondary,
    ):
        unauthenticated = primary.post(
            "/api/v1/auth/password",
            json={
                "current_password": "initial-password",
                "new_password": "updated-secret-password",
                "confirm_password": "updated-secret-password",
            },
        )
        assert unauthenticated.status_code == 401

        primary_headers = login(primary)
        secondary_headers = login(secondary)
        assert secondary.get("/api/v1/connectors").status_code == 200

        old_session_cookie = primary.cookies.get(SESSION_COOKIE)
        old_csrf = primary_headers["X-CSRF-Token"]
        assert old_session_cookie

        missing_csrf = primary.post(
            "/api/v1/auth/password",
            json={
                "current_password": "initial-password",
                "new_password": "updated-secret-password",
                "confirm_password": "updated-secret-password",
            },
        )
        assert missing_csrf.status_code == 403
        assert missing_csrf.json()["code"] == "CSRF_REJECTED"

        wrong_current = primary.post(
            "/api/v1/auth/password",
            headers=primary_headers,
            json={
                "current_password": "wrong-current-secret",
                "new_password": "updated-secret-password",
                "confirm_password": "updated-secret-password",
            },
        )
        assert wrong_current.status_code == 401
        assert wrong_current.json()["code"] == "INVALID_CREDENTIALS"

        mismatched = primary.post(
            "/api/v1/auth/password",
            headers=primary_headers,
            json={
                "current_password": "initial-password",
                "new_password": "updated-secret-password",
                "confirm_password": "different-secret-password",
            },
        )
        assert mismatched.status_code == 422
        assert mismatched.json()["code"] == "VALIDATION_ERROR"

        too_short = primary.post(
            "/api/v1/auth/password",
            headers=primary_headers,
            json={
                "current_password": "initial-password",
                "new_password": "short77",
                "confirm_password": "short77",
            },
        )
        assert too_short.status_code == 422
        assert too_short.json()["code"] == "VALIDATION_ERROR"

        changed = primary.post(
            "/api/v1/auth/password",
            headers=primary_headers,
            json={
                "current_password": "initial-password",
                "new_password": "updated-secret-password",
                "confirm_password": "updated-secret-password",
            },
        )
        assert changed.status_code == 200
        body = changed.json()
        assert body["authenticated"] is True
        new_csrf = body["csrf_token"]
        assert new_csrf != old_csrf

        set_cookie = changed.headers["set-cookie"]
        assert "HttpOnly" in set_cookie
        assert "Secure" in set_cookie
        assert "SameSite=strict" in set_cookie
        assert primary.cookies.get(SESSION_COOKIE) != old_session_cookie

        assert primary.get("/api/v1/connectors").status_code == 200
        stale_csrf_reject = primary.patch(
            "/api/v1/connectors/sonarr",
            headers={"X-CSRF-Token": old_csrf},
            json={"enabled": False},
        )
        assert stale_csrf_reject.status_code == 403
        assert (
            primary.patch(
                "/api/v1/connectors/sonarr",
                headers={"X-CSRF-Token": new_csrf},
                json={"enabled": False},
            ).status_code
            == 200
        )

        assert secondary.get("/api/v1/connectors").status_code == 401
        assert (
            secondary.post(
                "/api/v1/auth/logout", headers=secondary_headers
            ).status_code
            == 401
        )

    with TestClient(app, base_url="https://testserver") as fresh:
        assert (
            fresh.post(
                "/api/v1/auth/login", json={"password": "initial-password"}
            ).status_code
            == 401
        )
        assert (
            fresh.post(
                "/api/v1/auth/login", json={"password": "updated-secret-password"}
            ).status_code
            == 200
        )

    with sqlite3.connect(settings.database_path) as connection:
        events = connection.execute(
            "SELECT event_type, target_type, target_id, outcome, safe_details_json "
            "FROM audit_events WHERE target_type = 'ADMIN' ORDER BY created_at"
        ).fetchall()
    assert ("PASSWORD_CHANGE_FAILED", "ADMIN", "admin", "FAILED", "{}") in events
    assert ("PASSWORD_CHANGED", "ADMIN", "admin", "SUCCEEDED", "{}") in events

    db_bytes = settings.database_path.read_bytes().decode(errors="ignore")
    for secret in (
        "initial-password",
        "wrong-current-secret",
        "updated-secret-password",
        "different-secret-password",
    ):
        assert secret not in db_bytes


def test_instance_creation_auto_links_prowlarr_application(tmp_path):
    requests = []
    app = create_app(
        make_settings(tmp_path),
        make_prowlarr_transport(requests),
        start_submission_worker=False,
        start_health_monitor=False,
    )

    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        assert (
            client.put(
                "/api/v1/prowlarr", json=prowlarr_payload(), headers=headers
            ).status_code
            == 200
        )
        response = client.post(
            "/api/v1/instances", json=radarr_payload(), headers=headers
        )
        listed = client.get("/api/v1/instances").json()

    assert response.status_code == 201
    assert response.headers["X-Prowlarr-Sync"] == "linked"
    assert listed == [response.json()]

    posts = [
        request
        for request in requests
        if request.url.path == "/api/v1/applications" and request.method == "POST"
    ]
    assert len(posts) == 1
    payload = json.loads(posts[0].content)
    assert payload["syncLevel"] == "addOnly"
    assert payload["name"] == "Radarr · Movies"


def test_instance_creation_skips_duplicate_when_prowlarr_application_exists(tmp_path):
    requests = []
    existing = [
        {
            "id": 91,
            "name": "Radarr · Existing",
            "implementation": "Radarr",
            "syncLevel": "addOnly",
            "fields": [{"name": "baseUrl", "value": "http://127.0.0.1:7878"}],
        }
    ]
    app = create_app(
        make_settings(tmp_path),
        make_prowlarr_transport(requests, existing_applications=existing),
        start_submission_worker=False,
        start_health_monitor=False,
    )

    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        client.put("/api/v1/prowlarr", json=prowlarr_payload(), headers=headers)
        response = client.post(
            "/api/v1/instances", json=radarr_payload(), headers=headers
        )

    assert response.status_code == 201
    assert response.headers["X-Prowlarr-Sync"] == "already_linked"
    posts = [
        request
        for request in requests
        if request.url.path == "/api/v1/applications" and request.method == "POST"
    ]
    assert posts == []


def test_instance_creation_skips_auto_link_when_prowlarr_unconfigured_or_disabled(
    tmp_path,
):
    requests = []
    app = create_app(
        make_settings(tmp_path),
        make_prowlarr_transport(requests),
        start_submission_worker=False,
        start_health_monitor=False,
    )

    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        unconfigured = client.post(
            "/api/v1/instances",
            json=radarr_payload(alias="Unconfigured"),
            headers=headers,
        )
        assert unconfigured.status_code == 201
        assert unconfigured.headers["X-Prowlarr-Sync"] == "skipped"

        client.put("/api/v1/prowlarr", json=prowlarr_payload(), headers=headers)
        disabled_instance = client.post(
            "/api/v1/instances",
            json=radarr_payload(alias="Disabled", enabled=False),
            headers=headers,
        )
        assert disabled_instance.status_code == 201
        assert disabled_instance.headers["X-Prowlarr-Sync"] == "skipped"

        client.patch(
            "/api/v1/connectors/prowlarr", json={"enabled": False}, headers=headers
        )
        disabled_connector = client.post(
            "/api/v1/instances",
            json=radarr_payload(alias="ProwlarrOff"),
            headers=headers,
        )
        assert disabled_connector.status_code == 201
        assert disabled_connector.headers["X-Prowlarr-Sync"] == "skipped"

    assert not any(
        request.url.path.startswith("/api/v1/applications") for request in requests
    )


def test_instance_creation_succeeds_when_prowlarr_auto_link_fails(tmp_path):
    requests = []
    app = create_app(
        make_settings(tmp_path),
        make_prowlarr_transport(requests, fail_applications=True),
        start_submission_worker=False,
        start_health_monitor=False,
    )

    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        client.put("/api/v1/prowlarr", json=prowlarr_payload(), headers=headers)
        response = client.post(
            "/api/v1/instances", json=radarr_payload(), headers=headers
        )
        listed = client.get("/api/v1/instances").json()
        logs = client.get("/api/v1/logs").json()

    assert response.status_code == 201
    assert response.headers["X-Prowlarr-Sync"] == "failed"
    assert listed == [response.json()]
    assert any(
        entry["logger"] == "arr_orchestrator.prowlarr"
        and entry["level"] == "WARNING"
        and "UPSTREAM_UNAVAILABLE" in entry["message"]
        for entry in logs
    )


def test_logs_endpoint_auth_bounds_ordering_and_redaction(tmp_path):
    app = create_app(
        make_settings(tmp_path),
        start_submission_worker=False,
        start_health_monitor=False,
    )
    app_logger = logging.getLogger("arr_orchestrator")

    with TestClient(app, base_url="https://testserver") as client:
        unauthenticated = client.get("/api/v1/logs")
        assert unauthenticated.status_code == 401
        assert unauthenticated.json()["code"] == "AUTH_REQUIRED"

        login(client)

        for invalid_query in ("limit=0", "limit=-5", "limit=501", "limit=abc"):
            rejected = client.get(f"/api/v1/logs?{invalid_query}")
            assert rejected.status_code == 422
            assert rejected.json()["code"] == "VALIDATION_ERROR"

        assert client.get("/api/v1/logs?limit=1").status_code == 200
        assert client.get("/api/v1/logs?limit=500").status_code == 200

        test_logger = logging.getLogger("arr_orchestrator.test")
        test_logger.info("first-entry X-Api-Key: secret-api-key-123")
        test_logger.warning(
            "second-entry password=super-secret-pass magnet:?xt=urn:btih:deadbeef12345"
        )
        test_logger.error(
            "third-entry https://tracker.example/download?apikey=secret999&file=1"
        )

        entries = client.get("/api/v1/logs?limit=10").json()
        limited = client.get("/api/v1/logs?limit=2").json()

    assert app.state.log_buffer not in app_logger.handlers
    assert len(limited) == 2
    assert limited == entries[:2]

    messages = [entry["message"] for entry in entries]
    assert messages[0].startswith("third-entry ")
    assert messages[1].startswith("second-entry ")
    assert messages[2].startswith("first-entry ")
    assert any(
        entry["logger"] == "arr_orchestrator.main"
        and entry["message"] == "ARR Orchestrator started."
        for entry in entries
    )

    serialized = json.dumps(entries)
    for secret in (
        "secret-api-key-123",
        "super-secret-pass",
        "deadbeef12345",
        "secret999",
    ):
        assert secret not in serialized
    assert "[REDACTED]" in serialized
    assert "magnet:?[REDACTED]" in serialized
    assert "[REDACTED_URL]" in serialized


def test_change_password_is_rate_limited_and_honors_insecure_http(tmp_path):
    settings = Settings(
        database_path=tmp_path / "lan.db",
        master_key_path=make_settings(tmp_path).master_key_path,
        allowed_networks=(ip_network("127.0.0.0/8"),),
        initial_admin_password="test-password",
        allow_insecure_http=True,
    )
    app = create_app(
        settings, start_submission_worker=False, start_health_monitor=False
    )
    with TestClient(app, base_url="http://192.168.2.102:8000") as client:
        headers = login(client, "test-password")
        changed = client.post(
            "/api/v1/auth/password",
            json={
                "current_password": "test-password",
                "new_password": "new-secure-password",
                "confirm_password": "new-secure-password",
            },
            headers=headers,
        )
        assert changed.status_code == 200
        assert "Secure" not in changed.headers["set-cookie"]
        next_headers = {"X-CSRF-Token": changed.json()["csrf_token"]}

        for attempt in range(5):
            failed = client.post(
                "/api/v1/auth/password",
                json={
                    "current_password": "wrong-password",
                    "new_password": "another-password",
                    "confirm_password": "another-password",
                },
                headers=next_headers,
            )
            assert failed.status_code == (429 if attempt == 4 else 401)
        assert failed.json()["code"] == "LOGIN_THROTTLED"


def test_prowlarr_malformed_apps_do_not_fail_instance_creation_and_sync_conflict_rejected(
    tmp_path,
):
    malformed_mode = {"malformed": True}
    applications: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/system/status"):
            if request.url.port == 9696:
                return httpx.Response(200, json={"appName": "Prowlarr", "version": "2.1.0"})
            return httpx.Response(200, json={"appName": "Radarr", "version": "6.0.1"})
        if request.url.path == "/api/v1/applications" and request.method == "GET":
            if malformed_mode["malformed"]:
                return httpx.Response(200, json=[{"id": 1, "fields": None}])
            return httpx.Response(200, json=applications)
        if request.url.path == "/api/v1/applications/schema":
            return httpx.Response(
                200,
                json=[
                    {
                        "name": "Radarr",
                        "implementation": "Radarr",
                        "fields": [
                            {"name": "prowlarrUrl", "value": "http://127.0.0.1:9696"},
                            {"name": "baseUrl", "value": ""},
                            {"name": "apiKey", "value": ""},
                        ],
                        "tags": [],
                    }
                ],
            )
        if request.url.path == "/api/v1/applications" and request.method == "POST":
            created = {**json.loads(request.content), "id": 99}
            applications.append(created)
            return httpx.Response(201, json=created)
        return httpx.Response(404)

    app = create_app(
        make_settings(tmp_path),
        httpx.MockTransport(handler),
        start_submission_worker=False,
        start_health_monitor=False,
    )
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        assert (
            client.put(
                "/api/v1/prowlarr",
                json={"base_url": "http://127.0.0.1:9696", "api_key": "prowlarr-secret"},
                headers=headers,
            ).status_code
            == 200
        )
        created = client.post(
            "/api/v1/instances", json=radarr_payload(), headers=headers
        )
        assert created.status_code == 201
        instance_id = created.json()["instance_id"]

        malformed_mode["malformed"] = False
        first_link = client.post(
            "/api/v1/prowlarr/applications",
            json={
                "instance_id": instance_id,
                "sync_level": "addOnly",
                "full_sync_confirmed": False,
            },
            headers=headers,
        )
        assert first_link.status_code == 201

        conflict_link = client.post(
            "/api/v1/prowlarr/applications",
            json={
                "instance_id": instance_id,
                "sync_level": "fullSync",
                "full_sync_confirmed": True,
            },
            headers=headers,
        )
        assert conflict_link.status_code == 409
        assert conflict_link.json()["code"] == "STATE_CONFLICT"
