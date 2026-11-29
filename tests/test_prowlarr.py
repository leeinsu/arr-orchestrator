import base64
import json
import sqlite3
from ipaddress import ip_network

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


def login(client):
    response = client.post("/api/v1/auth/login", json={"password": "test-password"})
    return {"X-CSRF-Token": response.json()["csrf_token"]}


def compatible_transport(requests):
    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"appName": "Prowlarr", "version": "2.1.0"})

    return httpx.MockTransport(handler)


def configuration(**changes):
    payload = {
        "base_url": "http://127.0.0.1:9696",
        "api_key": "prowlarr-secret",
    }
    payload.update(changes)
    return payload


def test_get_is_authenticated_and_redacted_when_unconfigured(tmp_path):
    app = create_app(make_settings(tmp_path), compatible_transport([]))
    with TestClient(app, base_url="https://testserver") as client:
        rejected = client.get("/api/v1/prowlarr")
        login(client)
        response = client.get("/api/v1/prowlarr")

    assert rejected.status_code == 401
    assert response.json() == {
        "configured": False,
        "connector_enabled": True,
        "base_url": None,
        "api_key_configured": False,
        "health_state": "UNKNOWN",
    }


def test_put_requires_csrf_and_a_key_for_first_configuration(tmp_path):
    app = create_app(make_settings(tmp_path), compatible_transport([]))
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        csrf = client.put("/api/v1/prowlarr", json=configuration())
        missing_key = client.put(
            "/api/v1/prowlarr",
            json={"base_url": "http://127.0.0.1:9696"},
            headers=headers,
        )
        explicit_null = client.put(
            "/api/v1/prowlarr",
            json=configuration(api_key=None),
            headers=headers,
        )

    assert csrf.status_code == 403
    assert missing_key.status_code == 422
    assert explicit_null.status_code == 422
    assert missing_key.json()["code"] == "VALIDATION_ERROR"


def test_put_verifies_encrypts_redacts_and_audits(tmp_path, caplog):
    settings = make_settings(tmp_path)
    requests = []
    app = create_app(settings, compatible_transport(requests))
    with TestClient(app, base_url="https://testserver") as client:
        response = client.put(
            "/api/v1/prowlarr", json=configuration(), headers=login(client)
        )

    assert response.status_code == 200
    assert response.json() == {
        "configured": True,
        "connector_enabled": True,
        "base_url": "http://127.0.0.1:9696",
        "api_key_configured": True,
        "health_state": "UNKNOWN",
    }
    assert requests[0].url.path == "/api/v1/system/status"
    assert requests[0].headers["X-Api-Key"] == "prowlarr-secret"
    with sqlite3.connect(settings.database_path) as connection:
        stored = connection.execute(
            "SELECT base_url, api_key_encrypted FROM prowlarr_settings"
        ).fetchone()
        event = connection.execute(
            "SELECT target_type, target_id, safe_details_json FROM audit_events "
            "WHERE event_type = 'PROWLARR_CONFIGURATION_CHANGED'"
        ).fetchone()
    assert stored[0] == "http://127.0.0.1:9696"
    assert "prowlarr-secret" not in stored[1]
    assert event == (
        "PROWLARR",
        "1",
        '{"changed_fields":["api_key","base_url"]}',
    )
    assert "prowlarr-secret" not in settings.database_path.read_bytes().decode(errors="ignore")
    assert "prowlarr-secret" not in caplog.text
    assert "api_key" not in response.json()
    assert "api_key_encrypted" not in response.json()


@pytest.mark.parametrize("send_same_key", [False, True])
def test_no_op_preserves_ciphertext_timestamp_and_audit(tmp_path, send_same_key):
    settings = make_settings(tmp_path)
    requests = []
    app = create_app(settings, compatible_transport(requests))
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        client.put("/api/v1/prowlarr", json=configuration(), headers=headers)
        with sqlite3.connect(settings.database_path) as connection:
            before = connection.execute(
                "SELECT api_key_encrypted, updated_at FROM prowlarr_settings"
            ).fetchone()
        payload = {"base_url": "http://127.0.0.1:9696"}
        if send_same_key:
            payload["api_key"] = "prowlarr-secret"
        response = client.put("/api/v1/prowlarr", json=payload, headers=headers)

    assert response.status_code == 200
    assert len(requests) == 2
    with sqlite3.connect(settings.database_path) as connection:
        after = connection.execute(
            "SELECT api_key_encrypted, updated_at FROM prowlarr_settings"
        ).fetchone()
        audit_count = connection.execute(
            "SELECT COUNT(*) FROM audit_events "
            "WHERE event_type = 'PROWLARR_CONFIGURATION_CHANGED'"
        ).fetchone()[0]
    assert after == before
    assert audit_count == 1


@pytest.mark.parametrize("version", ["2.7.0", "3.1.0"])
def test_supported_prowlarr_majors_are_accepted(tmp_path, version):
    settings = make_settings(tmp_path)
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"appName": "Prowlarr", "version": version})
    )
    with TestClient(
        create_app(settings, transport), base_url="https://testserver"
    ) as client:
        response = client.put(
            "/api/v1/prowlarr", json=configuration(), headers=login(client)
        )

    assert response.status_code == 200
    assert response.json()["configured"] is True


@pytest.mark.parametrize(
    "upstream",
    [
        httpx.Response(200, json={"appName": "Radarr", "version": "6.0"}),
        httpx.Response(200, json={"appName": "Prowlarr", "version": "1.0.0"}),
        httpx.Response(200, json={"appName": "Prowlarr", "version": "4.0.0"}),
    ],
)
def test_failed_verification_writes_nothing(tmp_path, upstream):
    settings = make_settings(tmp_path)
    transport = httpx.MockTransport(lambda request: upstream)
    with TestClient(
        create_app(settings, transport), base_url="https://testserver"
    ) as client:
        response = client.put(
            "/api/v1/prowlarr", json=configuration(), headers=login(client)
        )

    assert response.status_code == 422
    assert response.json()["code"] == "API_INCOMPATIBLE"
    with sqlite3.connect(settings.database_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM prowlarr_settings").fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM audit_events "
            "WHERE event_type = 'PROWLARR_CONFIGURATION_CHANGED'"
        ).fetchone()[0] == 0


def test_check_retains_process_local_health_without_persisting_it(tmp_path):
    settings = make_settings(tmp_path)
    requests = []
    app = create_app(settings, compatible_transport(requests))
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        missing = client.post("/api/v1/prowlarr/check", headers=headers)
        client.put("/api/v1/prowlarr", json=configuration(), headers=headers)
        rejected = client.post(
            "/api/v1/prowlarr/check", json={"api_key": "draft"}, headers=headers
        )
        response = client.post("/api/v1/prowlarr/check", json={}, headers=headers)
        view = client.get("/api/v1/prowlarr")

    assert missing.status_code == 409
    assert missing.json()["code"] == "STATE_CONFLICT"
    assert rejected.status_code == 422
    assert response.status_code == 200
    assert response.json()["state"] == "ONLINE"
    assert response.json()["checked_at"]
    assert view.json()["health_state"] == "ONLINE"
    assert len(requests) == 2
    with sqlite3.connect(settings.database_path) as connection:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    assert "health_current" not in tables


def test_configuration_change_resets_retained_health(tmp_path):
    app = create_app(make_settings(tmp_path), compatible_transport([]))
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        client.put("/api/v1/prowlarr", json=configuration(), headers=headers)
        online = client.post("/api/v1/prowlarr/check", headers=headers)
        updated = client.put(
            "/api/v1/prowlarr",
            json={"base_url": "http://127.0.0.1:9797"},
            headers=headers,
        )

    assert online.json()["state"] == "ONLINE"
    assert updated.json()["health_state"] == "UNKNOWN"


def test_disabled_connector_allows_configuration_and_check(tmp_path):
    settings = make_settings(tmp_path)
    app = create_app(settings, compatible_transport([]))
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        client.patch(
            "/api/v1/connectors/prowlarr", json={"enabled": False}, headers=headers
        )
        configured = client.put(
            "/api/v1/prowlarr", json=configuration(), headers=headers
        )
        checked = client.post("/api/v1/prowlarr/check", headers=headers)

    assert configured.status_code == 200
    assert configured.json()["health_state"] == "DISABLED"
    assert checked.status_code == 200


def test_audit_failure_rolls_back_settings(tmp_path, monkeypatch):
    settings = make_settings(tmp_path)

    def fail_audit(*args, **kwargs):
        raise sqlite3.OperationalError("audit failed")

    monkeypatch.setattr(Database, "_add_audit_event", fail_audit)
    with TestClient(
        create_app(settings, compatible_transport([])),
        base_url="https://testserver",
        raise_server_exceptions=False,
    ) as client:
        response = client.put(
            "/api/v1/prowlarr", json=configuration(), headers=login(client)
        )

    assert response.status_code == 500
    with sqlite3.connect(settings.database_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM prowlarr_settings").fetchone()[0] == 0


def application_transport(requests):
    applications = []

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("/system/status"):
            app_name = "Radarr" if request.url.port == 7878 else "Prowlarr"
            version = "6.1.0" if app_name == "Radarr" else "2.1.0"
            return httpx.Response(200, json={"appName": app_name, "version": version})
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
                            {"name": "prowlarrUrl", "value": "http://localhost:9696"},
                            {"name": "baseUrl", "value": "http://localhost:7878"},
                            {"name": "apiKey", "value": ""},
                            {"name": "syncCategories", "value": [2000, 2010]},
                        ],
                        "tags": [],
                    }
                ],
            )
        if request.url.path == "/api/v1/applications" and request.method == "POST":
            created = {**json.loads(request.content), "id": 41}
            applications.append(created)
            return httpx.Response(200, json=created)
        if request.url.path == "/api/v1/applications" and request.method == "GET":
            return httpx.Response(200, json=applications)
        if request.url.path == "/api/v1/applications/41" and request.method == "DELETE":
            applications.clear()
            return httpx.Response(204)
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def configure_with_radarr(client, headers):
    client.put("/api/v1/prowlarr", json=configuration(), headers=headers)
    response = client.post(
        "/api/v1/instances",
        json={
            "connector_id": "radarr",
            "alias": "Movies",
            "base_url": "http://127.0.0.1:7878",
            "api_key": "radarr-secret",
            "enabled": True,
        },
        headers=headers,
    )
    return response.json()["instance_id"]


def test_application_create_lists_redacted_state_and_delete_audits(tmp_path):
    settings = make_settings(tmp_path)
    requests = []
    app = create_app(settings, application_transport(requests))
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        instance_id = configure_with_radarr(client, headers)
        created = client.post(
            "/api/v1/prowlarr/applications",
            json={
                "instance_id": instance_id,
                "sync_level": "addOnly",
                "full_sync_confirmed": False,
            },
            headers=headers,
        )
        listed = client.get("/api/v1/prowlarr/applications")
        deleted = client.delete("/api/v1/prowlarr/applications/41", headers=headers)
        empty = client.get("/api/v1/prowlarr/applications")

    expected = {
        "application_id": 41,
        "name": "Radarr · Movies",
        "implementation": "Radarr",
        "sync_level": "addOnly",
        "instance_id": instance_id,
        "instance_label": "Radarr · Movies",
    }
    assert created.status_code == 201
    assert created.json() == expected
    assert listed.json() == [expected]
    assert deleted.status_code == 204
    assert empty.json() == []
    post = next(
        request
        for request in requests
        if request.url.path == "/api/v1/applications" and request.method == "POST"
    )
    payload = json.loads(post.content)
    assert payload["syncLevel"] == "addOnly"
    assert payload["tags"] == []
    assert next(field for field in payload["fields"] if field["name"] == "apiKey")[
        "value"
    ] == "radarr-secret"
    assert "radarr-secret" not in json.dumps(created.json())
    with sqlite3.connect(settings.database_path) as connection:
        events = connection.execute(
            "SELECT event_type, target_id, safe_details_json FROM audit_events "
            "WHERE target_type = 'PROWLARR_APPLICATION' ORDER BY created_at"
        ).fetchall()
    assert events == [
        (
            "PROWLARR_APPLICATION_CREATED",
            "41",
            json.dumps(
                {"instance_id": instance_id, "sync_level": "addOnly"},
                separators=(",", ":"),
                sort_keys=True,
            ),
        ),
        (
            "PROWLARR_APPLICATION_DELETED",
            "41",
            json.dumps(
                {"instance_id": instance_id}, separators=(",", ":"), sort_keys=True
            ),
        ),
    ]


def test_full_sync_requires_explicit_confirmation(tmp_path):
    app = create_app(make_settings(tmp_path), application_transport([]))
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        instance_id = configure_with_radarr(client, headers)
        # Remove the auto-linked addOnly application before testing explicit fullSync creation
        for existing in client.get("/api/v1/prowlarr/applications").json():
            client.delete(
                f"/api/v1/prowlarr/applications/{existing['application_id']}",
                headers=headers,
            )
        rejected = client.post(
            "/api/v1/prowlarr/applications",
            json={"instance_id": instance_id, "sync_level": "fullSync"},
            headers=headers,
        )
        accepted = client.post(
            "/api/v1/prowlarr/applications",
            json={
                "instance_id": instance_id,
                "sync_level": "fullSync",
                "full_sync_confirmed": True,
            },
            headers=headers,
        )

    assert rejected.status_code == 422
    assert rejected.json()["code"] == "VALIDATION_ERROR"
    assert accepted.status_code == 201
    assert accepted.json()["sync_level"] == "fullSync"


def test_prowlarr_search_uses_extended_read_timeout(tmp_path):
    from app.crypto import ApiKeyCipher
    from app.db import Database
    from app.prowlarr import DEFAULT_TIMEOUT, SEARCH_TIMEOUT, ProwlarrService

    settings = make_settings(tmp_path)
    database = Database(settings.database_path)
    database.initialize()
    cipher = ApiKeyCipher.from_file(settings.master_key_path)
    database.upsert_prowlarr_settings(
        "http://127.0.0.1:9696",
        cipher.encrypt_prowlarr("prowlarr-secret"),
        ["base_url", "api_key"],
    )
    observed: dict[str, dict[str, float | None]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        observed[request.url.path] = dict(request.extensions.get("timeout", {}))
        if request.url.path == "/api/v1/search":
            return httpx.Response(200, json=[])
        if request.url.path == "/api/v1/applications":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    service = ProwlarrService(settings, database, cipher, httpx.MockTransport(handler))
    import asyncio

    asyncio.run(service.search_releases("matrix", [2000], []))
    asyncio.run(service.list_applications())

    assert observed["/api/v1/search"]["read"] == SEARCH_TIMEOUT.read
    assert observed["/api/v1/search"]["read"] >= 60
    assert observed["/api/v1/applications"]["read"] == DEFAULT_TIMEOUT.read
