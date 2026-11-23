import base64
import json
import sqlite3
from ipaddress import ip_network

import httpx
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import Database
from app.main import create_app
from app.reset_password import reset_password


def make_settings(tmp_path):
    key_path = tmp_path / "master.key"
    key_path.write_text(base64.b64encode(b"k" * 32).decode())
    return Settings(
        database_path=tmp_path / "test.db",
        master_key_path=key_path,
        allowed_networks=(ip_network("127.0.0.0/8"),),
        initial_admin_password="test-password",
    )


def login(client, password="test-password"):
    response = client.post("/api/v1/auth/login", json={"password": password})
    assert response.status_code == 200
    return {"X-CSRF-Token": response.json()["csrf_token"]}


def audit_workflow_transport(
    *,
    metadata_matches=True,
    existing_content_id=None,
    ambiguous_registration=False,
    reconciled_content_id=None,
):
    release = {
        "guid": "private-guid-secret",
        "title": "The.Matrix.1999.1080p",
        "indexer": "Example Indexer",
        "indexerId": 7,
        "protocol": "torrent",
        "size": 123456,
        "publishDate": "2026-11-11T10:00:00Z",
        "seeders": 10,
        "leechers": 2,
        "downloadUrl": "https://private.example/download-secret-token",
        "magnetUrl": "magnet:?xt=urn:btih:private-magnet-secret",
    }
    movie_lookup_calls = 0

    def handler(request):
        nonlocal movie_lookup_calls
        if request.url.path.endswith("/system/status"):
            app_name = "Radarr" if request.url.port == 7878 else "Prowlarr"
            version = "6.0.1" if app_name == "Radarr" else "2.1.0"
            return httpx.Response(200, json={"appName": app_name, "version": version})
        if request.url.path == "/api/v1/search":
            return httpx.Response(200, json=[release])
        if request.url.path == "/api/v3/parse":
            return httpx.Response(
                200,
                json={"parsedMovieInfo": {"movieTitle": "The Matrix"}},
            )
        if request.url.path == "/api/v3/movie/lookup":
            if not metadata_matches:
                return httpx.Response(200, json=[])
            return httpx.Response(
                200,
                json=[
                    {
                        "title": "The Matrix",
                        "year": 1999,
                        "tmdbId": 603,
                        "studio": "Warner Bros.",
                    }
                ],
            )
        if request.url.path == "/api/v3/rootfolder":
            return httpx.Response(200, json=[{"id": 1, "path": "/media/movies"}])
        if request.url.path == "/api/v3/qualityprofile":
            return httpx.Response(200, json=[{"id": 3, "name": "HD-1080p"}])
        if request.url.path == "/api/v3/movie" and request.method == "GET":
            movie_lookup_calls += 1
            if movie_lookup_calls == 1:
                content = (
                    []
                    if existing_content_id is None
                    else [{"id": existing_content_id, "tmdbId": 603}]
                )
            else:
                content = (
                    []
                    if reconciled_content_id is None
                    else [{"id": reconciled_content_id, "tmdbId": 603}]
                )
            return httpx.Response(200, json=content)
        if request.url.path == "/api/v3/movie" and request.method == "POST":
            if ambiguous_registration:
                raise httpx.ReadTimeout("timeout", request=request)
            return httpx.Response(201, json={"id": 77})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def configure_services(client, headers):
    instance = client.post(
        "/api/v1/instances",
        headers=headers,
        json={
            "connector_id": "radarr",
            "alias": "Movies",
            "base_url": "http://127.0.0.1:7878",
            "api_key": "arr-secret-key",
            "enabled": True,
        },
    ).json()
    assert (
        client.put(
            "/api/v1/prowlarr",
            headers=headers,
            json={
                "base_url": "http://127.0.0.1:9696",
                "api_key": "prowlarr-secret-key",
            },
        ).status_code
        == 200
    )
    return instance


def test_healthz_is_unauthenticated_and_safe(tmp_path):
    settings = make_settings(tmp_path)
    app = create_app(settings, start_submission_worker=False, start_health_monitor=False)

    with TestClient(app, base_url="https://testserver") as client:
        response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert str(settings.database_path) not in response.text
    assert str(settings.master_key_path) not in response.text
    assert "test-password" not in response.text


def test_password_reset_records_audit_event_in_same_transaction(tmp_path, monkeypatch):
    settings = make_settings(tmp_path)
    create_app(settings, start_submission_worker=False, start_health_monitor=False)

    reset_password(settings.database_path, "new-secret-password", "new-secret-password")

    with sqlite3.connect(settings.database_path) as connection:
        row = connection.execute(
            "SELECT event_type, target_type, target_id, outcome, safe_details_json "
            "FROM audit_events WHERE event_type = 'PASSWORD_RESET'"
        ).fetchone()
    assert row == ("PASSWORD_RESET", "ADMIN", "admin", "SUCCEEDED", "{}")
    assert "new-secret-password" not in settings.database_path.read_bytes().decode(
        errors="ignore"
    )

    database = Database(settings.database_path)
    previous_revision = database.administrator()["auth_revision"]

    def fail_audit(*args, **kwargs):
        raise sqlite3.OperationalError("audit write failed")

    monkeypatch.setattr(Database, "_add_audit_event", fail_audit)
    try:
        reset_password(settings.database_path, "rolled-back", "rolled-back")
    except sqlite3.OperationalError:
        pass
    else:
        raise AssertionError("Expected audit failure to abort password reset.")

    assert database.administrator()["auth_revision"] == previous_revision


def test_search_matching_rejection_and_registration_audit_events(tmp_path):
    settings = make_settings(tmp_path)
    app = create_app(
        settings,
        audit_workflow_transport(),
        start_submission_worker=False,
        start_health_monitor=False,
    )
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        instance = configure_services(client, headers)
        instance_id = instance["instance_id"]

        managed = client.post(
            "/api/v1/search/managed",
            headers=headers,
            json={
                "instance_id": instance_id,
                "query": "matrix",
                "indexer_ids": [7],
            },
        )
        assert managed.status_code == 200
        candidate_id = managed.json()[0]["candidate_id"]

        direct = client.post(
            "/api/v1/search/direct",
            headers=headers,
            json={"query": "direct query", "category_ids": [2000, 5000], "indexer_ids": []},
        )
        assert direct.status_code == 200

        matches = client.post(
            f"/api/v1/candidates/{candidate_id}/matches", headers=headers
        )
        assert matches.status_code == 200

        rejected = client.post(
            f"/api/v1/candidates/{candidate_id}/reject", headers=headers
        )
        assert rejected.status_code == 200

        second_candidate_id = client.post(
            "/api/v1/search/managed",
            headers=headers,
            json={"instance_id": instance_id, "query": "matrix"},
        ).json()[0]["candidate_id"]
        assert (
            client.post(
                f"/api/v1/candidates/{second_candidate_id}/matches", headers=headers
            ).status_code
            == 200
        )
        registered = client.post(
            "/api/v1/registrations",
            headers=headers,
            json={
                "candidate_id": second_candidate_id,
                "canonical_id": "603",
                "root_folder_id": 1,
                "quality_profile_id": 3,
                "search_on_add": True,
            },
        )
        assert registered.status_code == 204

        audit_response = client.get("/api/v1/audit-events")
        assert audit_response.status_code == 200
        events = audit_response.json()

    by_type: dict[str, list[dict[str, object]]] = {}
    for event in events:
        by_type.setdefault(str(event["event_type"]), []).append(event)

    managed_searches = [
        event
        for event in by_type["SEARCH_EXECUTED"]
        if event["safe_details"]["route"] == "managed"
    ]
    direct_searches = [
        event
        for event in by_type["SEARCH_EXECUTED"]
        if event["safe_details"]["route"] == "direct"
    ]
    assert len(managed_searches) == 2
    assert any(
        event["target_type"] == "ARR_INSTANCE"
        and event["target_id"] == instance_id
        and event["safe_details"]
        == {
            "route": "managed",
            "query_length": 6,
            "category_count": 1,
            "indexer_count": 1,
            "result_count": 1,
        }
        for event in managed_searches
    )
    assert len(direct_searches) == 1
    assert direct_searches[0]["target_type"] == "PROWLARR"
    assert direct_searches[0]["target_id"] == "1"
    assert direct_searches[0]["safe_details"] == {
        "route": "direct",
        "query_length": 12,
        "category_count": 2,
        "indexer_count": 0,
        "result_count": 1,
    }

    assert len(by_type["MATCH_LOOKUP_COMPLETED"]) == 2
    assert by_type["MATCH_LOOKUP_COMPLETED"][0]["target_type"] == "ARR_INSTANCE"
    assert by_type["MATCH_LOOKUP_COMPLETED"][0]["target_id"] == instance_id
    assert by_type["MATCH_LOOKUP_COMPLETED"][0]["safe_details"] == {"match_count": 1}

    assert len(by_type["MATCH_REJECTED"]) == 1
    assert by_type["MATCH_REJECTED"][0]["target_type"] == "ARR_INSTANCE"
    assert by_type["MATCH_REJECTED"][0]["target_id"] == instance_id
    assert by_type["MATCH_REJECTED"][0]["safe_details"] == {"route": "managed"}

    assert len(by_type["ARR_CONTENT_REGISTERED"]) == 1
    assert by_type["ARR_CONTENT_REGISTERED"][0]["target_type"] == "ARR_INSTANCE"
    assert by_type["ARR_CONTENT_REGISTERED"][0]["target_id"] == instance_id
    assert by_type["ARR_CONTENT_REGISTERED"][0]["safe_details"] == {
        "connector_id": "radarr",
        "search_on_add": True,
    }

    serialized = json.dumps(events)
    for forbidden in (
        "arr-secret-key",
        "prowlarr-secret-key",
        "download-secret-token",
        "private-magnet-secret",
        "private-guid-secret",
        "test-password",
    ):
        assert forbidden not in serialized


def test_match_lookup_empty_and_already_registered_audit_events(tmp_path):
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    empty_app = create_app(
        make_settings(empty_dir),
        audit_workflow_transport(metadata_matches=False),
        start_submission_worker=False,
        start_health_monitor=False,
    )
    with TestClient(empty_app, base_url="https://testserver") as client:
        headers = login(client)
        instance = configure_services(client, headers)
        candidate_id = client.post(
            "/api/v1/search/managed",
            headers=headers,
            json={"instance_id": instance["instance_id"], "query": "unknown"},
        ).json()[0]["candidate_id"]
        no_match = client.post(
            f"/api/v1/candidates/{candidate_id}/matches", headers=headers
        )
        assert no_match.status_code == 409
        assert no_match.json()["code"] == "NO_METADATA_MATCH"
        events = client.get("/api/v1/audit-events").json()

    empty_events = [e for e in events if e["event_type"] == "MATCH_LOOKUP_EMPTY"]
    assert len(empty_events) == 1
    assert empty_events[0]["target_type"] == "ARR_INSTANCE"
    assert empty_events[0]["target_id"] == instance["instance_id"]
    assert empty_events[0]["safe_details"] == {"match_count": 0}

    existing_dir = tmp_path / "existing"
    existing_dir.mkdir()
    existing_app = create_app(
        make_settings(existing_dir),
        audit_workflow_transport(existing_content_id=77),
        start_submission_worker=False,
        start_health_monitor=False,
    )
    with TestClient(existing_app, base_url="https://testserver") as client:
        headers = login(client)
        instance = configure_services(client, headers)
        candidate_id = client.post(
            "/api/v1/search/managed",
            headers=headers,
            json={"instance_id": instance["instance_id"], "query": "matrix"},
        ).json()[0]["candidate_id"]
        assert (
            client.post(
                f"/api/v1/candidates/{candidate_id}/matches", headers=headers
            ).status_code
            == 200
        )
        already = client.post(
            "/api/v1/registrations",
            headers=headers,
            json={
                "candidate_id": candidate_id,
                "canonical_id": "603",
                "root_folder_id": 1,
                "quality_profile_id": 3,
            },
        )
        assert already.status_code == 409
        assert already.json()["code"] == "ALREADY_REGISTERED"
        events = client.get("/api/v1/audit-events").json()

    already_events = [
        e for e in events if e["event_type"] == "ARR_CONTENT_ALREADY_REGISTERED"
    ]
    assert len(already_events) == 1
    assert already_events[0]["target_type"] == "ARR_INSTANCE"
    assert already_events[0]["target_id"] == instance["instance_id"]
    assert already_events[0]["safe_details"] == {
        "connector_id": "radarr",
        "search_on_add": False,
    }
    assert not any(e["event_type"] == "ARR_CONTENT_REGISTERED" for e in events)
    serialized = json.dumps(events)
    assert "arr-secret-key" not in serialized
    assert "download-secret-token" not in serialized


def test_reconciled_registration_records_registered_audit_event(tmp_path):
    app = create_app(
        make_settings(tmp_path),
        audit_workflow_transport(
            existing_content_id=None,
            ambiguous_registration=True,
            reconciled_content_id=88,
        ),
        start_submission_worker=False,
        start_health_monitor=False,
    )
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        instance = configure_services(client, headers)
        candidate_id = client.post(
            "/api/v1/search/managed",
            headers=headers,
            json={"instance_id": instance["instance_id"], "query": "matrix"},
        ).json()[0]["candidate_id"]
        assert (
            client.post(
                f"/api/v1/candidates/{candidate_id}/matches", headers=headers
            ).status_code
            == 200
        )
        reconciled = client.post(
            "/api/v1/registrations",
            headers=headers,
            json={
                "candidate_id": candidate_id,
                "canonical_id": "603",
                "root_folder_id": 1,
                "quality_profile_id": 3,
            },
        )
        assert reconciled.status_code == 204
        events = client.get("/api/v1/audit-events").json()

    registered = [e for e in events if e["event_type"] == "ARR_CONTENT_REGISTERED"]
    assert len(registered) == 1
    assert registered[0]["safe_details"] == {
        "connector_id": "radarr",
        "search_on_add": False,
    }


def test_audit_events_endpoint_auth_bounds_and_combined_ordering(tmp_path):
    settings = make_settings(tmp_path)
    app = create_app(
        settings,
        audit_workflow_transport(),
        start_submission_worker=False,
        start_health_monitor=False,
    )

    with TestClient(app, base_url="https://testserver") as client:
        unauthenticated = client.get("/api/v1/audit-events")
        assert unauthenticated.status_code == 401
        assert unauthenticated.json()["code"] == "AUTH_REQUIRED"

        failed_login = client.post(
            "/api/v1/auth/login", json={"password": "wrong-secret-password"}
        )
        assert failed_login.status_code == 401

        headers = login(client)
        assert (
            client.patch(
                "/api/v1/connectors/sonarr",
                headers=headers,
                json={"enabled": False},
            ).status_code
            == 200
        )

        for invalid_query in ("limit=0", "limit=-1", "limit=501", "limit=abc"):
            rejected = client.get(f"/api/v1/audit-events?{invalid_query}")
            assert rejected.status_code == 422
            assert rejected.json()["code"] == "VALIDATION_ERROR"

        assert client.get("/api/v1/audit-events?limit=1").status_code == 200
        assert client.get("/api/v1/audit-events?limit=500").status_code == 200

        limited = client.get("/api/v1/audit-events?limit=2").json()
        assert len(limited) == 2

        all_events = client.get("/api/v1/audit-events").json()

    assert [event["event_type"] for event in all_events] == [
        "CONNECTOR_ENABLED_CHANGED",
        "LOGIN_SUCCEEDED",
        "LOGIN_FAILED",
    ]
    assert limited == all_events[:2]
    assert all(isinstance(event["safe_details"], dict) for event in all_events)
    assert all_events[0]["safe_details"] == {"new_enabled": False, "old_enabled": True}
    assert all_events[1]["outcome"] == "SUCCEEDED"
    assert all_events[1]["safe_details"] == {"client_address": "testclient"}
    assert all_events[2]["outcome"] == "FAILED"
    assert all_events[2]["safe_details"] == {"client_address": "testclient"}
    timestamps = [str(event["created_at"]) for event in all_events]
    assert timestamps == sorted(timestamps, reverse=True)
    assert "wrong-secret-password" not in json.dumps(all_events)
    assert "test-password" not in json.dumps(all_events)
