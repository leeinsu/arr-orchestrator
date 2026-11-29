import base64
import sqlite3
from ipaddress import ip_network

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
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
    assert response.status_code == 200
    return {"X-CSRF-Token": response.json()["csrf_token"]}


def compatible_transport(requests):
    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"appName": "Radarr", "version": "6.0.1"})

    return httpx.MockTransport(handler)


def registration_payload(**changes):
    payload = {
        "connector_id": "radarr",
        "alias": "영화",
        "base_url": "http://127.0.0.1:7878",
        "api_key": "plain-secret-key",
        "enabled": True,
    }
    payload.update(changes)
    return payload


def register(client, headers, **changes):
    response = client.post(
        "/api/v1/instances", json=registration_payload(**changes), headers=headers
    )
    assert response.status_code == 201
    return response.json()


def test_registry_and_successful_persistent_registration(tmp_path, caplog):
    settings = make_settings(tmp_path)
    requests = []
    app = create_app(settings, compatible_transport(requests))

    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        connectors = client.get("/api/v1/connectors").json()
        assert len(connectors) == 5
        assert sum(item["instance_registration"] for item in connectors) == 4
        assert next(item for item in connectors if item["connector_id"] == "prowlarr")[
            "instance_registration"
        ] is False

        response = client.post(
            "/api/v1/instances", json=registration_payload(), headers=headers
        )
        assert response.status_code == 201
        body = response.json()
        assert body["label"] == "Radarr · 영화"
        assert "api_key" not in body
        assert requests[0].headers["X-Api-Key"] == "plain-secret-key"

    with TestClient(
        create_app(settings, compatible_transport([])), base_url="https://testserver"
    ) as client:
        login(client)
        listed = client.get("/api/v1/instances").json()
        assert listed == [body]

    assert "plain-secret-key" not in settings.database_path.read_bytes().decode(
        errors="ignore"
    )
    assert "plain-secret-key" not in caplog.text


def test_instance_check_reports_live_state_without_exposing_credentials(tmp_path):
    requests = []
    app = create_app(make_settings(tmp_path), compatible_transport(requests))
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        created = register(client, headers)
        response = client.post(
            f"/api/v1/instances/{created['instance_id']}/check", headers=headers
        )

    assert response.status_code == 200
    assert response.json()["instance_id"] == created["instance_id"]
    assert response.json()["state"] == "ONLINE"
    assert "checked_at" in response.json()
    assert "plain-secret-key" not in response.text
    assert len(requests) == 2
    assert requests[1].extensions["timeout"] == {
        "connect": 3.0,
        "read": 3.0,
        "write": 3.0,
        "pool": 3.0,
    }


def test_instance_check_retains_unknown_before_offline_threshold(tmp_path):
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(200, json={"appName": "Radarr", "version": "6.0.1"})
        raise httpx.ConnectError("secret upstream failure", request=request)

    app = create_app(make_settings(tmp_path), httpx.MockTransport(handler))
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        created = register(client, headers)
        unavailable = client.post(
            f"/api/v1/instances/{created['instance_id']}/check", headers=headers
        )
        missing = client.post("/api/v1/instances/missing/check", headers=headers)

    assert unavailable.status_code == 200
    assert unavailable.json()["state"] == "UNKNOWN"
    assert "secret upstream failure" not in unavailable.text
    assert missing.status_code == 404
    assert missing.json()["code"] == "NOT_FOUND"


def test_duplicate_alias_is_a_state_conflict(tmp_path):
    app = create_app(make_settings(tmp_path), compatible_transport([]))
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        assert client.post(
            "/api/v1/instances", json=registration_payload(), headers=headers
        ).status_code == 201
        response = client.post(
            "/api/v1/instances",
            json=registration_payload(alias=" 영화 ", api_key="another-secret"),
            headers=headers,
        )
    assert response.status_code == 409
    assert response.json()["code"] == "STATE_CONFLICT"
    assert "another-secret" not in response.text


def test_request_validation_does_not_echo_credentials(tmp_path):
    app = create_app(make_settings(tmp_path), compatible_transport([]))
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        response = client.post(
            "/api/v1/instances",
            json=registration_payload(alias="", api_key="validation-secret"),
            headers=headers,
        )
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"
    assert "validation-secret" not in response.text


@pytest.mark.parametrize(
    ("payload", "expected_code"),
    [
        (registration_payload(connector_id="prowlarr"), "STATE_CONFLICT"),
        (registration_payload(base_url="http://localhost:7878"), "VALIDATION_ERROR"),
        (registration_payload(base_url="http://169.254.1.1:7878"), "VALIDATION_ERROR"),
        (registration_payload(base_url="http://100.100.100.200:7878"), "VALIDATION_ERROR"),
        (registration_payload(base_url="http://10.0.0.2:7878"), "VALIDATION_ERROR"),
        (registration_payload(base_url="http://user:pass@127.0.0.1:7878"), "VALIDATION_ERROR"),
        (registration_payload(base_url="http://127.0.0.1:7878/path"), "VALIDATION_ERROR"),
        (registration_payload(base_url="http://127.0.0.1:bad"), "VALIDATION_ERROR"),
    ],
)
def test_rejected_registration_never_sends_a_request(tmp_path, payload, expected_code):
    requests = []
    app = create_app(make_settings(tmp_path), compatible_transport(requests))
    with TestClient(app, base_url="https://testserver") as client:
        response = client.post(
            "/api/v1/instances", json=payload, headers=login(client)
        )
    assert response.status_code in {409, 422}
    assert response.json()["code"] == expected_code
    assert requests == []


def test_disabled_connector_is_rejected_before_request(tmp_path):
    settings = make_settings(tmp_path)
    requests = []
    app = create_app(settings, compatible_transport(requests))
    with sqlite3.connect(settings.database_path) as connection:
        connection.execute(
            "UPDATE connector_settings SET enabled = 0 WHERE connector_id = 'radarr'"
        )
    with TestClient(app, base_url="https://testserver") as client:
        response = client.post(
            "/api/v1/instances", json=registration_payload(), headers=login(client)
        )
    assert response.status_code == 409
    assert response.json()["code"] == "INSTANCE_DISABLED"
    assert requests == []


@pytest.mark.parametrize("version", ["6.4.4", "7.0.3"])
def test_supported_radarr_majors_are_accepted(tmp_path, version):
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"appName": "Radarr", "version": version})
    )
    with TestClient(
        create_app(make_settings(tmp_path), transport), base_url="https://testserver"
    ) as client:
        response = client.post(
            "/api/v1/instances", json=registration_payload(), headers=login(client)
        )
    assert response.status_code == 201


@pytest.mark.parametrize(
    "upstream",
    [
        httpx.Response(200, json={"appName": "Sonarr", "version": "6.0.1"}),
        httpx.Response(200, json={"appName": "Radarr", "version": "5.0.0"}),
        httpx.Response(200, json={"appName": "Radarr", "version": "8.0.0"}),
    ],
)
def test_incompatible_product_or_major_is_rejected(tmp_path, upstream):
    transport = httpx.MockTransport(lambda request: upstream)
    with TestClient(
        create_app(make_settings(tmp_path), transport), base_url="https://testserver"
    ) as client:
        response = client.post(
            "/api/v1/instances", json=registration_payload(), headers=login(client)
        )
    assert response.status_code == 422
    assert response.json()["code"] == "API_INCOMPATIBLE"


def test_redirect_is_rejected_without_following_it(tmp_path):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(302, headers={"Location": "http://127.0.0.1:9999/elsewhere"})

    with TestClient(
        create_app(make_settings(tmp_path), httpx.MockTransport(handler)),
        base_url="https://testserver",
    ) as client:
        response = client.post(
            "/api/v1/instances", json=registration_payload(), headers=login(client)
        )
    assert response.status_code == 422
    assert len(requests) == 1


def test_connector_update_requires_csrf_and_preserves_instances(tmp_path):
    settings = make_settings(tmp_path)
    app = create_app(settings, compatible_transport([]))
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        created = register(client, headers)
        rejected = client.patch("/api/v1/connectors/radarr", json={"enabled": False})
        response = client.patch(
            "/api/v1/connectors/radarr", json={"enabled": False}, headers=headers
        )
        listed = client.get("/api/v1/instances").json()

    assert rejected.status_code == 403
    assert response.status_code == 200
    assert response.json()["enabled"] is False
    assert listed == [created]
    with sqlite3.connect(settings.database_path) as connection:
        event = connection.execute(
            "SELECT event_type, safe_details_json FROM audit_events "
            "WHERE event_type = 'CONNECTOR_ENABLED_CHANGED'"
        ).fetchone()
    assert event == (
        "CONNECTOR_ENABLED_CHANGED",
        '{"new_enabled":false,"old_enabled":true}',
    )


def test_management_mutations_reject_missing_csrf_and_unknown_connector(tmp_path):
    app = create_app(make_settings(tmp_path), compatible_transport([]))
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        created = register(client, headers)
        update = client.patch(
            f"/api/v1/instances/{created['instance_id']}", json={"enabled": False}
        )
        delete = client.delete(f"/api/v1/instances/{created['instance_id']}")
        missing = client.patch(
            "/api/v1/connectors/unknown", json={"enabled": False}, headers=headers
        )

    assert update.status_code == 403
    assert delete.status_code == 403
    assert missing.status_code == 404
    assert missing.json()["code"] == "NOT_FOUND"


def test_alias_update_preserves_ciphertext_without_upstream_request(tmp_path):
    settings = make_settings(tmp_path)
    requests = []
    app = create_app(settings, compatible_transport(requests))
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        created = register(client, headers)
        with sqlite3.connect(settings.database_path) as connection:
            before = connection.execute(
                "SELECT api_key_encrypted FROM arr_instances WHERE instance_id = ?",
                (created["instance_id"],),
            ).fetchone()[0]
        response = client.patch(
            f"/api/v1/instances/{created['instance_id']}",
            json={"alias": "Cinema"},
            headers=headers,
        )
        no_op = client.patch(
            f"/api/v1/instances/{created['instance_id']}",
            json={"alias": "Cinema"},
            headers=headers,
        )
        disabled = client.patch(
            f"/api/v1/instances/{created['instance_id']}",
            json={"enabled": False},
            headers=headers,
        )

    assert response.status_code == 200
    assert no_op.status_code == 200
    assert disabled.status_code == 200
    assert disabled.json()["enabled"] is False
    assert response.json()["label"] == "Radarr · Cinema"
    assert len(requests) == 1
    with sqlite3.connect(settings.database_path) as connection:
        after = connection.execute(
            "SELECT api_key_encrypted FROM arr_instances WHERE instance_id = ?",
            (created["instance_id"],),
        ).fetchone()[0]
        events = connection.execute(
            "SELECT safe_details_json FROM audit_events "
            "WHERE event_type = 'ARR_INSTANCE_UPDATED'"
        ).fetchall()
    assert after == before
    assert events == [
        ('{"changed_fields":["alias"]}',),
        ('{"changed_fields":["enabled"]}',),
    ]
    assert "Cinema" not in events[0][0]


def test_url_and_key_updates_verify_merged_credentials(tmp_path):
    settings = make_settings(tmp_path)
    requests = []
    app = create_app(settings, compatible_transport(requests))
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        created = register(client, headers)
        url_response = client.patch(
            f"/api/v1/instances/{created['instance_id']}",
            json={"base_url": "http://127.0.0.1:8989"},
            headers=headers,
        )
        key_response = client.patch(
            f"/api/v1/instances/{created['instance_id']}",
            json={"api_key": "replacement-secret"},
            headers=headers,
        )

    assert url_response.status_code == 200
    assert key_response.status_code == 200
    assert requests[1].url.port == 8989
    assert requests[1].headers["X-Api-Key"] == "plain-secret-key"
    assert requests[2].headers["X-Api-Key"] == "replacement-secret"
    assert "replacement-secret" not in key_response.text
    assert "api_key" not in key_response.json()
    with sqlite3.connect(settings.database_path) as connection:
        safe_details = " ".join(
            row[0]
            for row in connection.execute(
                "SELECT safe_details_json FROM audit_events ORDER BY created_at"
            )
        )
    for sensitive_value in (
        "영화",
        "http://127.0.0.1:7878",
        "http://127.0.0.1:8989",
        "plain-secret-key",
        "replacement-secret",
    ):
        assert sensitive_value not in safe_details


def test_relevant_instance_update_resets_retained_health(tmp_path):
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        if calls == 4:
            raise httpx.ConnectError("offline", request=request)
        return httpx.Response(200, json={"appName": "Radarr", "version": "6.0.1"})

    app = create_app(make_settings(tmp_path), httpx.MockTransport(handler))
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        created = register(client, headers)
        online = client.post(
            f"/api/v1/instances/{created['instance_id']}/check", headers=headers
        )
        updated = client.patch(
            f"/api/v1/instances/{created['instance_id']}",
            json={"base_url": "http://127.0.0.1:8989"},
            headers=headers,
        )
        after_reset = client.post(
            f"/api/v1/instances/{created['instance_id']}/check", headers=headers
        )

    assert online.json()["state"] == "ONLINE"
    assert updated.status_code == 200
    assert after_reset.json()["state"] == "UNKNOWN"


def test_unchanged_key_verifies_without_reencrypting_or_auditing(tmp_path):
    settings = make_settings(tmp_path)
    requests = []
    app = create_app(settings, compatible_transport(requests))
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        created = register(client, headers)
        with sqlite3.connect(settings.database_path) as connection:
            before = connection.execute(
                "SELECT api_key_encrypted FROM arr_instances WHERE instance_id = ?",
                (created["instance_id"],),
            ).fetchone()[0]
        response = client.patch(
            f"/api/v1/instances/{created['instance_id']}",
            json={"api_key": "plain-secret-key"},
            headers=headers,
        )

    assert response.status_code == 200
    assert len(requests) == 2
    with sqlite3.connect(settings.database_path) as connection:
        after = connection.execute(
            "SELECT api_key_encrypted FROM arr_instances WHERE instance_id = ?",
            (created["instance_id"],),
        ).fetchone()[0]
        update_count = connection.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type = 'ARR_INSTANCE_UPDATED'"
        ).fetchone()[0]
    assert after == before
    assert update_count == 0


def test_failed_verification_and_alias_conflict_leave_state_unchanged(tmp_path):
    settings = make_settings(tmp_path)
    requests = []

    def handler(request):
        requests.append(request)
        product = "Sonarr" if request.url.port == 8989 else "Radarr"
        return httpx.Response(200, json={"appName": product, "version": "6.0.1"})

    app = create_app(settings, httpx.MockTransport(handler))
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        first = register(client, headers, alias="First")
        register(client, headers, alias="Second", api_key="second-secret")
        failed = client.patch(
            f"/api/v1/instances/{first['instance_id']}",
            json={"base_url": "http://127.0.0.1:8989"},
            headers=headers,
        )
        conflict = client.patch(
            f"/api/v1/instances/{first['instance_id']}",
            json={"alias": " second "},
            headers=headers,
        )
        current = client.get("/api/v1/instances").json()[0]

    assert failed.status_code == 422
    assert conflict.status_code == 409
    assert current["alias"] == "First"
    assert current["base_url"] == "http://127.0.0.1:7878"
    with sqlite3.connect(settings.database_path) as connection:
        update_count = connection.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type = 'ARR_INSTANCE_UPDATED'"
        ).fetchone()[0]
    assert update_count == 0


@pytest.mark.parametrize(
    "payload",
    [{}, {"alias": None}, {"instance_id": "changed"}, {"enabled": "true"}],
)
def test_instance_update_rejects_invalid_patch_documents(tmp_path, payload):
    app = create_app(make_settings(tmp_path), compatible_transport([]))
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        created = register(client, headers)
        response = client.patch(
            f"/api/v1/instances/{created['instance_id']}", json=payload, headers=headers
        )
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"


def test_delete_removes_only_local_instance_and_records_safe_audit(tmp_path):
    settings = make_settings(tmp_path)
    requests = []
    app = create_app(settings, compatible_transport(requests))
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        created = register(client, headers)
        response = client.delete(
            f"/api/v1/instances/{created['instance_id']}", headers=headers
        )
        missing = client.delete(
            f"/api/v1/instances/{created['instance_id']}", headers=headers
        )

    assert response.status_code == 204
    assert missing.status_code == 404
    assert missing.json()["code"] == "NOT_FOUND"
    assert len(requests) == 1
    with sqlite3.connect(settings.database_path) as connection:
        row_count = connection.execute("SELECT COUNT(*) FROM arr_instances").fetchone()[0]
        event = connection.execute(
            "SELECT target_id, safe_details_json FROM audit_events "
            "WHERE event_type = 'ARR_INSTANCE_DELETED'"
        ).fetchone()
    assert row_count == 0
    assert event == (created["instance_id"], "{}")
