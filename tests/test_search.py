import asyncio
import base64
import time
from ipaddress import ip_network

import httpx
from fastapi.testclient import TestClient

from app.config import Settings
from app.crypto import ApiKeyCipher
from app.db import Database
from app.instances import ApplicationError
from app.main import create_app
from app.matching import CONTRACTS, MatchingService
from app.search import CachedCandidate, CachedMetadataMatch, SearchService


def make_settings(tmp_path):
    key_path = tmp_path / "master.key"
    key_path.write_text(base64.b64encode(b"k" * 32).decode())
    return Settings(
        database_path=tmp_path / "test.db",
        master_key_path=key_path,
        allowed_networks=(ip_network("127.0.0.0/8"),),
        initial_admin_password="test-password",
    )


def search_transport(requests, root_folders=None):
    release = {
        "guid": "private-guid",
        "title": "The.Matrix.1999.1080p",
        "indexer": "Example Indexer",
        "indexerId": 7,
        "protocol": "torrent",
        "size": 123456,
        "publishDate": "2026-11-11T10:00:00Z",
        "seeders": 10,
        "leechers": 2,
        "downloadUrl": "https://private.example/download",
        "magnetUrl": "magnet:?xt=urn:btih:private",
    }

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("/system/status"):
            app_name = "Radarr" if request.url.port == 7878 else "Prowlarr"
            version = "6.0.1" if app_name == "Radarr" else "2.1.0"
            return httpx.Response(200, json={"appName": app_name, "version": version})
        if request.url.path == "/api/v1/search":
            return httpx.Response(200, json=[release])
        if request.url.path == "/api/v3/parse":
            return httpx.Response(
                200,
                json={
                    "title": release["title"],
                    "parsedMovieInfo": {"movieTitle": "The Matrix"},
                },
            )
        if request.url.path == "/api/v3/movie/lookup":
            return httpx.Response(
                200,
                json=[
                    {
                        "title": "The Matrix",
                        "year": 1999,
                        "tmdbId": 603,
                        "studio": "Warner Bros.",
                        "overview": "Not returned by the orchestrator.",
                    }
                ],
            )
        if request.url.path == "/api/v3/rootfolder":
            return httpx.Response(
                200,
                json=root_folders
                if root_folders is not None
                else [{"id": 1, "path": "/media/movies", "freeSpace": 1000}],
            )
        if request.url.path == "/api/v3/qualityprofile":
            return httpx.Response(
                200,
                json=[{"id": 3, "name": "HD-1080p", "cutoff": 3}],
            )
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def login(client):
    response = client.post("/api/v1/auth/login", json={"password": "test-password"})
    return {"X-CSRF-Token": response.json()["csrf_token"]}


def configure(client, headers):
    registered = client.post(
        "/api/v1/instances",
        headers=headers,
        json={
            "connector_id": "radarr",
            "alias": "Movies",
            "base_url": "http://127.0.0.1:7878",
            "api_key": "arr-secret",
            "enabled": True,
        },
    ).json()
    assert client.put(
        "/api/v1/prowlarr",
        headers=headers,
        json={"base_url": "http://127.0.0.1:9696", "api_key": "prowlarr-secret"},
    ).status_code == 200
    return registered


def test_managed_search_uses_connector_categories_and_returns_safe_candidates(tmp_path):
    requests = []
    app = create_app(make_settings(tmp_path), search_transport(requests))
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        instance = configure(client, headers)
        response = client.post(
            "/api/v1/search/managed",
            headers=headers,
            json={
                "instance_id": instance["instance_id"],
                "query": "matrix",
                "indexer_ids": [7],
            },
        )

    assert response.status_code == 200
    assert response.json() == [
        {
            "candidate_id": response.json()[0]["candidate_id"],
            "title": "The.Matrix.1999.1080p",
            "indexer": "Example Indexer",
            "protocol": "torrent",
            "size": 123456,
            "publish_time": "2026-11-11T10:00:00Z",
            "seeders": 10,
            "leechers": 2,
        }
    ]
    assert len(response.json()[0]["candidate_id"]) >= 22
    search_request = next(item for item in requests if item.url.path == "/api/v1/search")
    assert search_request.url.params.get_list("categories") == ["2000"]
    assert search_request.url.params.get_list("indexerIds") == ["7"]
    assert search_request.url.params["query"] == "matrix"
    assert "private-guid" not in response.text
    assert "downloadUrl" not in response.text
    assert "magnet" not in response.text


def test_direct_search_allows_empty_filters_and_rejects_managed_category_override(tmp_path):
    requests = []
    app = create_app(make_settings(tmp_path), search_transport(requests))
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        instance = configure(client, headers)
        direct = client.post(
            "/api/v1/search/direct",
            headers=headers,
            json={"query": "matrix"},
        )
        invalid_managed = client.post(
            "/api/v1/search/managed",
            headers=headers,
            json={
                "instance_id": instance["instance_id"],
                "query": "matrix",
                "category_ids": [6000],
            },
        )

    assert direct.status_code == 200
    search_request = next(item for item in requests if item.url.path == "/api/v1/search")
    assert "categories" not in search_request.url.params
    assert "indexerIds" not in search_request.url.params
    assert invalid_managed.status_code == 422
    assert invalid_managed.json()["code"] == "VALIDATION_ERROR"


def test_search_rejects_invalid_filter_identifiers(tmp_path):
    app = create_app(make_settings(tmp_path), search_transport([]))
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        configure(client, headers)
        negative_category = client.post(
            "/api/v1/search/direct",
            headers=headers,
            json={"query": "matrix", "category_ids": [-1]},
        )
        string_indexer = client.post(
            "/api/v1/search/direct",
            headers=headers,
            json={"query": "matrix", "indexer_ids": ["7"]},
        )

    assert negative_category.status_code == 422
    assert string_indexer.status_code == 422


def test_managed_candidate_returns_safe_arr_metadata_matches(tmp_path):
    requests = []
    app = create_app(make_settings(tmp_path), search_transport(requests))
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        instance = configure(client, headers)
        candidate = client.post(
            "/api/v1/search/managed",
            headers=headers,
            json={"instance_id": instance["instance_id"], "query": "matrix"},
        ).json()[0]
        response = client.post(
            f"/api/v1/candidates/{candidate['candidate_id']}/matches",
            headers=headers,
        )

    assert response.status_code == 200
    assert response.json() == [
        {
            "canonical_id": "603",
            "title": "The Matrix",
            "year": 1999,
            "detail": "Warner Bros.",
        }
    ]
    parse_request = next(item for item in requests if item.url.path == "/api/v3/parse")
    lookup_request = next(
        item for item in requests if item.url.path == "/api/v3/movie/lookup"
    )
    assert parse_request.url.params["title"] == "The.Matrix.1999.1080p"
    assert lookup_request.url.params["term"] == "The Matrix"
    assert parse_request.headers["X-Api-Key"] == "arr-secret"
    assert "overview" not in response.text


def test_direct_candidate_cannot_use_arr_metadata_matching(tmp_path):
    app = create_app(make_settings(tmp_path), search_transport([]))
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        configure(client, headers)
        candidate = client.post(
            "/api/v1/search/direct", headers=headers, json={"query": "matrix"}
        ).json()[0]
        response = client.post(
            f"/api/v1/candidates/{candidate['candidate_id']}/matches",
            headers=headers,
        )

    assert response.status_code == 409
    assert response.json()["code"] == "STATE_CONFLICT"


def test_registration_settings_reads_safe_live_arr_values(tmp_path):
    requests = []
    app = create_app(make_settings(tmp_path), search_transport(requests))
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        instance = configure(client, headers)
        response = client.get(
            f"/api/v1/instances/{instance['instance_id']}/registration-settings",
            headers=headers,
        )

    assert response.status_code == 200
    assert response.json() == {
        "root_folders": [{"id": 1, "path": "/media/movies"}],
        "quality_profiles": [{"id": 3, "name": "HD-1080p"}],
    }
    setting_requests = [
        item
        for item in requests
        if item.url.path in {"/api/v3/rootfolder", "/api/v3/qualityprofile"}
    ]
    assert len(setting_requests) == 2
    assert all(item.headers["X-Api-Key"] == "arr-secret" for item in setting_requests)
    assert "freeSpace" not in response.text
    assert "cutoff" not in response.text


def test_registration_settings_rejects_invalid_arr_payload(tmp_path):
    app = create_app(make_settings(tmp_path), search_transport([], root_folders={}))
    with TestClient(app, base_url="https://testserver") as client:
        headers = login(client)
        instance = configure(client, headers)
        response = client.get(
            f"/api/v1/instances/{instance['instance_id']}/registration-settings",
            headers=headers,
        )

    assert response.status_code == 502
    assert response.json()["code"] == "UPSTREAM_UNAVAILABLE"


def test_cached_metadata_match_is_bound_to_candidate_and_owner():
    service = SearchService(None, None)  # type: ignore[arg-type]
    service._candidates["candidate"] = CachedCandidate(
        owner="owner",
        route="managed",
        query="matrix",
        instance_id="instance",
        expires_at=time.monotonic() + 60,
        payload={"title": "The.Matrix.1999.1080p"},
    )
    match = CachedMetadataMatch("603", "The Matrix", 1999, "Warner Bros.")

    service.cache_matches("owner", "candidate", (match,))

    assert service.metadata_match("owner", "candidate", "603") == match
    try:
        service.metadata_match("owner", "candidate", "999")
    except ApplicationError as error:
        assert error.code == "STATE_CONFLICT"
    else:
        raise AssertionError("An unknown metadata match was accepted.")

    service._candidates["foreign"] = CachedCandidate(
        owner="owner",
        route="managed",
        query="matrix",
        instance_id="instance",
        expires_at=time.monotonic() + 60,
        payload={},
        matches=(match,),
    )
    try:
        service.metadata_match("other-owner", "foreign", "603")
    except ApplicationError as error:
        assert error.code == "CANDIDATE_EXPIRED"
    else:
        raise AssertionError("A different owner accessed the metadata match.")

    service._candidates["direct"] = CachedCandidate(
        owner="owner",
        route="direct",
        query="matrix",
        instance_id=None,
        expires_at=time.monotonic() + 60,
        payload={},
        matches=(match,),
    )
    try:
        service.metadata_match("owner", "direct", "603")
    except ApplicationError as error:
        assert error.code == "STATE_CONFLICT"
    else:
        raise AssertionError("A direct candidate entered managed confirmation.")


def test_registration_selection_rechecks_live_settings():
    search = SearchService(None, None)  # type: ignore[arg-type]
    match = CachedMetadataMatch("603", "The Matrix", 1999, "Warner Bros.")
    search._candidates["candidate"] = CachedCandidate(
        owner="owner",
        route="managed",
        query="matrix",
        instance_id="instance",
        expires_at=time.monotonic() + 60,
        payload={"title": "The.Matrix.1999.1080p"},
        matches=(match,),
    )
    class DatabaseStub:
        def instance(self, _instance_id):
            return {"connector_id": "radarr"}

    service = MatchingService(DatabaseStub(), None, search, None)  # type: ignore[arg-type]

    async def current_settings(_instance_id):
        return {
            "root_folders": [{"id": 1, "path": "/media/movies"}],
            "quality_profiles": [{"id": 3, "name": "HD-1080p"}],
        }

    service.registration_settings = current_settings  # type: ignore[method-assign]
    selected = asyncio.run(
        service.validate_registration_selection("owner", "candidate", "603", 1, 3, None)
    )
    assert selected == (
        match,
        {"id": 1, "path": "/media/movies"},
        {"id": 3, "name": "HD-1080p"},
        None,
    )

    try:
        asyncio.run(
            service.validate_registration_selection(
                "owner", "candidate", "603", 9, 3, None
            )
        )
    except ApplicationError as error:
        assert error.code == "STATE_CONFLICT"
    else:
        raise AssertionError("A stale root folder was accepted.")

    try:
        asyncio.run(
            service.validate_registration_selection(
                "owner", "candidate", "603", 1, 3, 5
            )
        )
    except ApplicationError as error:
        assert error.code == "STATE_CONFLICT"
    else:
        raise AssertionError("Radarr accepted a metadata profile.")


def test_whisparr_uses_the_current_movie_metadata_contract():
    contract = CONTRACTS["whisparr"]

    assert contract.lookup_path == "/api/v3/movie/lookup"
    assert contract.parse_term_path == ("parsedMovieInfo", "movieTitle")
    assert contract.title_field == "title"
    assert contract.canonical_field == "foreignId"
    assert contract.detail_field == "studioTitle"


def test_lidarr_registration_settings_and_selection_require_metadata_profile(tmp_path):
    settings = make_settings(tmp_path)
    database = Database(settings.database_path)
    database.initialize()
    cipher = ApiKeyCipher.from_file(settings.master_key_path)
    database.insert_instance(
        {
            "instance_id": "lidarr-instance",
            "connector_id": "lidarr",
            "alias": "Music",
            "alias_normalized": "music",
            "base_url": "http://127.0.0.1:8686",
            "api_key_encrypted": cipher.encrypt("lidarr-instance", "arr-secret"),
            "enabled": 1,
            "created_at": "2026-11-12T00:00:00+00:00",
            "updated_at": "2026-11-12T00:00:00+00:00",
        }
    )
    search = SearchService(database, None)  # type: ignore[arg-type]
    match = CachedMetadataMatch("artist-id", "Artist", None, "")
    search._candidates["candidate"] = CachedCandidate(
        owner="owner",
        route="managed",
        query="artist",
        instance_id="lidarr-instance",
        expires_at=time.monotonic() + 60,
        payload={"title": "Artist"},
        matches=(match,),
    )

    metadata_profiles = [{"id": 5, "name": "Standard"}]

    def handler(request):
        values = {
            "/api/v1/rootfolder": [{"id": 1, "path": "/media/music"}],
            "/api/v1/qualityprofile": [{"id": 3, "name": "Lossless"}],
            "/api/v1/metadataprofile": metadata_profiles,
        }
        return httpx.Response(200, json=values[request.url.path])

    service = MatchingService(
        database, cipher, search, httpx.MockTransport(handler)
    )
    current = asyncio.run(service.registration_settings("lidarr-instance"))
    selected = asyncio.run(
        service.validate_registration_selection(
            "owner", "candidate", "artist-id", 1, 3, 5
        )
    )

    assert current["metadata_profiles"] == [{"id": 5, "name": "Standard"}]
    assert selected[-1] == {"id": 5, "name": "Standard"}
    metadata_profiles.clear()
    assert asyncio.run(service.registration_settings("lidarr-instance")) == {
        "root_folders": [{"id": 1, "path": "/media/music"}],
        "quality_profiles": [{"id": 3, "name": "Lossless"}],
        "metadata_profiles": [],
    }
    try:
        asyncio.run(
            service.validate_registration_selection(
                "owner", "candidate", "artist-id", 1, 3, None
            )
        )
    except ApplicationError as error:
        assert error.code == "STATE_CONFLICT"
    else:
        raise AssertionError("Lidarr accepted no metadata profile.")

    try:
        asyncio.run(
            service.validate_registration_selection(
                "owner", "candidate", "artist-id", 1, 3, 99
            )
        )
    except ApplicationError as error:
        assert error.code == "STATE_CONFLICT"
    else:
        raise AssertionError("Lidarr accepted an unavailable metadata profile.")
