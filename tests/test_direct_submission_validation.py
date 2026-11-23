import base64
import sqlite3
from ipaddress import ip_network
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

RELEASE = {
    "guid": "private-guid",
    "title": "The.Matrix.1999.1080p",
    "indexer": "Example Indexer",
    "indexerId": 7,
    "protocol": "torrent",
    "size": 123456,
    "publishDate": "2026-11-11T10:00:00Z",
    "categories": [2000],
    "downloadUrl": "https://private.example/download",
}


def make_settings(tmp_path):
    key_path = tmp_path / "master.key"
    key_path.write_text(base64.b64encode(b"k" * 32).decode())
    return Settings(
        database_path=tmp_path / "test.db",
        master_key_path=key_path,
        allowed_networks=(ip_network("127.0.0.0/8"),),
        initial_admin_password="test-password",
    )


def client_payload(
    client_id,
    name,
    protocol,
    field_name,
    category,
    *,
    enabled=True,
):
    return {
        "id": client_id,
        "name": name,
        "enable": enabled,
        "protocol": protocol,
        "fields": [{"name": field_name, "value": category}],
    }


def validation_transport(
    requests, prowlarr_clients, arr_clients, *, metadata_matches=False
):
    def handler(request):
        requests.append(request)
        if request.url.path.endswith("/system/status"):
            products = {
                9696: ("Prowlarr", "2.1.0"),
                7878: ("Radarr", "6.0.1"),
                8989: ("Sonarr", "4.0.1"),
            }
            app_name, version = products[request.url.port]
            return httpx.Response(200, json={"appName": app_name, "version": version})
        if request.url.path == "/api/v1/search":
            return httpx.Response(200, json=[RELEASE])
        if request.url.path == "/api/v1/downloadclient":
            return httpx.Response(200, json=prowlarr_clients)
        if request.url.path == "/api/v3/downloadclient":
            return httpx.Response(200, json=arr_clients[request.url.port])
        if request.url.path == "/api/v3/parse":
            return httpx.Response(
                200, json={"parsedMovieInfo": {"movieTitle": "The Matrix"}}
            )
        if request.url.path == "/api/v3/movie/lookup":
            matches = (
                [
                    {
                        "title": "The Matrix",
                        "year": 1999,
                        "tmdbId": 603,
                        "studio": "Warner Bros.",
                    }
                ]
                if metadata_matches
                else []
            )
            return httpx.Response(200, json=matches)
        if request.url.path == "/api/v3/rootfolder":
            return httpx.Response(200, json=[{"id": 1, "path": "/media/movies"}])
        if request.url.path == "/api/v3/qualityprofile":
            return httpx.Response(200, json=[{"id": 3, "name": "HD-1080p"}])
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def login(client):
    response = client.post("/api/v1/auth/login", json={"password": "test-password"})
    assert response.status_code == 200
    return {"X-CSRF-Token": response.json()["csrf_token"]}


def configure(client, headers, *, add_sonarr=False):
    radarr = client.post(
        "/api/v1/instances",
        headers=headers,
        json={
            "connector_id": "radarr",
            "alias": "Movies",
            "base_url": "http://127.0.0.1:7878",
            "api_key": "radarr-secret",
            "enabled": True,
        },
    )
    assert radarr.status_code == 201
    if add_sonarr:
        sonarr = client.post(
            "/api/v1/instances",
            headers=headers,
            json={
                "connector_id": "sonarr",
                "alias": "Television",
                "base_url": "http://127.0.0.1:8989",
                "api_key": "sonarr-secret",
                "enabled": True,
            },
        )
        assert sonarr.status_code == 201
    prowlarr = client.put(
        "/api/v1/prowlarr",
        headers=headers,
        json={
            "base_url": "http://127.0.0.1:9696",
            "api_key": "prowlarr-secret",
        },
    )
    assert prowlarr.status_code == 200
    return radarr.json()


def direct_candidate(client, headers):
    response = client.post(
        "/api/v1/search/direct",
        headers=headers,
        json={"query": "matrix"},
    )
    assert response.status_code == 200
    return response.json()[0]


def direct_confirmation(candidate_id, request_id=None):
    return {
        "request_id": request_id or str(uuid4()),
        "candidate_id": candidate_id,
    }


def test_direct_confirmation_validates_clients_once_before_queueing(tmp_path):
    requests = []
    prowlarr_clients = [
        client_payload(7, "Direct Torrent", "torrent", "category", "direct"),
        client_payload(8, "Other Protocol", "usenet", "category", "movies"),
    ]
    arr_clients = {
        7878: [
            client_payload(3, "Managed Torrent", "torrent", "movieCategory", "movies")
        ]
    }
    settings = make_settings(tmp_path)
    app = create_app(
        settings,
        validation_transport(requests, prowlarr_clients, arr_clients),
        start_submission_worker=False,
        start_health_monitor=False,
    )
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        configure(client, headers)
        candidate = direct_candidate(client, headers)
        payload = direct_confirmation(candidate["candidate_id"])
        created = client.post(
            "/api/v1/submissions/direct", headers=headers, json=payload
        )
        reads_after_create = [
            request.url.path
            for request in requests
            if request.url.path.endswith("/downloadclient")
        ]
        replay = client.post(
            "/api/v1/submissions/direct", headers=headers, json=payload
        )
        reads_after_replay = [
            request.url.path
            for request in requests
            if request.url.path.endswith("/downloadclient")
        ]

    assert created.status_code == 202
    assert replay.json() == created.json()
    assert reads_after_create == [
        "/api/v1/downloadclient",
        "/api/v3/downloadclient",
    ]
    assert reads_after_replay == reads_after_create


def test_direct_confirmation_checks_every_registered_arr_instance(tmp_path):
    requests = []
    prowlarr_clients = [
        client_payload(7, "Direct Torrent", "torrent", "category", " direct ")
    ]
    arr_clients = {
        7878: [
            client_payload(3, "Managed Movies", "torrent", "movieCategory", "movies")
        ],
        8989: [
            client_payload(4, "Managed Television", "torrent", "tvCategory", "DIRECT")
        ],
    }
    settings = make_settings(tmp_path)
    app = create_app(
        settings,
        validation_transport(requests, prowlarr_clients, arr_clients),
        start_submission_worker=False,
        start_health_monitor=False,
    )
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        configure(client, headers, add_sonarr=True)
        candidate = direct_candidate(client, headers)
        response = client.post(
            "/api/v1/submissions/direct",
            headers=headers,
            json=direct_confirmation(candidate["candidate_id"]),
        )
        queued = client.get("/api/v1/submissions")

    assert response.status_code == 409
    assert response.json()["code"] == "DIRECT_CATEGORY_CONFLICT"
    assert "Direct Torrent" in response.json()["message"]
    assert "Sonarr · Television" in response.json()["message"]
    assert queued.json() == []


@pytest.mark.parametrize(
    "prowlarr_clients",
    [
        [client_payload(7, "Usenet", "usenet", "category", "direct")],
        [client_payload(7, "Torrent", "torrent", "category", "   ")],
        [
            client_payload(7, "Valid", "torrent", "category", "direct"),
            client_payload(8, "Invalid", "torrent", "category", ""),
        ],
    ],
)
def test_direct_confirmation_requires_configured_compatible_clients(
    tmp_path, prowlarr_clients
):
    requests = []
    arr_clients = {
        7878: [
            client_payload(3, "Managed Torrent", "torrent", "movieCategory", "movies")
        ]
    }
    settings = make_settings(tmp_path)
    app = create_app(
        settings,
        validation_transport(requests, prowlarr_clients, arr_clients),
        start_submission_worker=False,
        start_health_monitor=False,
    )
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        configure(client, headers)
        candidate = direct_candidate(client, headers)
        response = client.post(
            "/api/v1/submissions/direct",
            headers=headers,
            json=direct_confirmation(candidate["candidate_id"]),
        )
        queued = client.get("/api/v1/submissions")

    assert response.status_code == 409
    assert response.json()["code"] == "DIRECT_CLIENT_UNAVAILABLE"
    assert queued.json() == []


def test_fallback_confirmation_uses_direct_client_validation(tmp_path):
    requests = []
    prowlarr_clients = [
        client_payload(7, "Direct Torrent", "torrent", "category", "MOVIES")
    ]
    arr_clients = {
        7878: [
            client_payload(3, "Managed Torrent", "torrent", "movieCategory", " movies ")
        ]
    }
    settings = make_settings(tmp_path)
    app = create_app(
        settings,
        validation_transport(requests, prowlarr_clients, arr_clients),
        start_submission_worker=False,
        start_health_monitor=False,
    )
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        instance = configure(client, headers)
        search = client.post(
            "/api/v1/search/managed",
            headers=headers,
            json={"instance_id": instance["instance_id"], "query": "matrix"},
        )
        assert search.status_code == 200
        candidate = search.json()[0]
        no_match = client.post(
            f"/api/v1/candidates/{candidate['candidate_id']}/matches",
            headers=headers,
        )
        assert no_match.status_code == 409
        assert no_match.json()["code"] == "NO_METADATA_MATCH"
        response = client.post(
            "/api/v1/submissions/fallback",
            headers=headers,
            json={
                "request_id": str(uuid4()),
                "candidate_id": candidate["candidate_id"],
            },
        )
        queued = client.get("/api/v1/submissions")

    assert response.status_code == 409
    assert response.json()["code"] == "DIRECT_CATEGORY_CONFLICT"
    assert "Direct Torrent" in response.json()["message"]
    assert "Radarr · Movies" in response.json()["message"]
    assert queued.json() == []


def test_stored_parent_fallback_uses_direct_client_validation(tmp_path):
    requests = []
    prowlarr_clients = [
        client_payload(7, "Direct Torrent", "torrent", "category", "MOVIES")
    ]
    arr_clients = {
        7878: [
            client_payload(3, "Managed Torrent", "torrent", "movieCategory", "movies")
        ]
    }
    settings = make_settings(tmp_path)
    app = create_app(
        settings,
        validation_transport(
            requests, prowlarr_clients, arr_clients, metadata_matches=True
        ),
        start_submission_worker=False,
        start_health_monitor=False,
    )
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        instance = configure(client, headers)
        search = client.post(
            "/api/v1/search/managed",
            headers=headers,
            json={"instance_id": instance["instance_id"], "query": "matrix"},
        )
        assert search.status_code == 200
        candidate = search.json()[0]
        matches = client.post(
            f"/api/v1/candidates/{candidate['candidate_id']}/matches",
            headers=headers,
        )
        assert matches.status_code == 200
        parent_request_id = str(uuid4())
        parent = client.post(
            "/api/v1/submissions/managed",
            headers=headers,
            json={
                "request_id": parent_request_id,
                "candidate_id": candidate["candidate_id"],
                "canonical_id": "603",
                "root_folder_id": 1,
                "quality_profile_id": 3,
            },
        )
        assert parent.status_code == 202
        with sqlite3.connect(settings.database_path) as connection:
            connection.execute(
                "UPDATE submission_jobs SET state = 'FAILED', "
                "last_error_code = 'ARR_POLICY_REJECTED' WHERE request_id = ?",
                (parent_request_id,),
            )
        response = client.post(
            "/api/v1/submissions/fallback",
            headers=headers,
            json={
                "request_id": str(uuid4()),
                "parent_request_id": parent_request_id,
            },
        )
        queued = client.get("/api/v1/submissions")

    assert response.status_code == 409
    assert response.json()["code"] == "DIRECT_CATEGORY_CONFLICT"
    assert "Direct Torrent" in response.json()["message"]
    assert "Radarr · Movies" in response.json()["message"]
    assert [job["request_id"] for job in queued.json()] == [parent_request_id]
