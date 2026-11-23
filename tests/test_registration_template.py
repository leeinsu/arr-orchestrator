import asyncio
import json
import logging
import time

import httpx
import pytest

from app.crypto import ApiKeyCipher
from app.db import Database
from app.instances import ApplicationError
from app.logs import LogBuffer
from app.managed_arr import (
    ManagedArrClient,
    ManagedArrRejectedError,
    ManagedRegistration,
)
from app.matching import MatchingService
from app.registrations import RegistrationService
from app.search import CachedCandidate, SearchService

STRIPPED_FIELDS = {
    "id": 99,
    "path": "/stale/library/item",
    "rootFolderPath": "/stale/root",
    "qualityProfileId": 999,
    "metadataProfileId": 888,
    "monitored": False,
    "monitorNewItems": "none",
    "addOptions": {"monitor": "none"},
    "statistics": {"sizeOnDisk": 12345},
    "sizeOnDisk": 12345,
    "hasFile": True,
    "movieFile": {"id": 44},
    "movieFileId": 44,
    "added": "2020-01-01T00:00:00Z",
    "lastSearchTime": "2020-01-02T00:00:00Z",
    "dateAdded": "2020-01-03T00:00:00Z",
}

PRODUCT_CASES = [
    (
        "sonarr",
        81189,
        "tvdbId",
        "title",
        "Breaking Bad",
        "AMC",
        "/api/v3/parse",
        {"parsedEpisodeInfo": {"seriesTitle": "Breaking Bad"}},
        "/api/v3/series/lookup",
        "tvdb:81189",
        "/api/v3/series",
        "/api/v3",
        "/media/tv",
        None,
        "searchForMissingEpisodes",
    ),
    (
        "radarr",
        603,
        "tmdbId",
        "title",
        "The Matrix",
        "Warner Bros.",
        "/api/v3/parse",
        {"parsedMovieInfo": {"movieTitle": "The Matrix"}},
        "/api/v3/movie/lookup",
        "tmdb:603",
        "/api/v3/movie",
        "/api/v3",
        "/media/movies",
        None,
        "searchForMovie",
    ),
    (
        "lidarr",
        "f4e5f0c7-3bf1-4b7f-9b55-96bdb0348b1d",
        "foreignArtistId",
        "artistName",
        "Daft Punk",
        "French electronic duo",
        "/api/v1/parse",
        {"parsedAlbumInfo": {"artistName": "Daft Punk"}},
        "/api/v1/artist/lookup",
        "lidarr:f4e5f0c7-3bf1-4b7f-9b55-96bdb0348b1d",
        "/api/v1/artist",
        "/api/v1",
        "/media/music",
        5,
        "searchForMissingAlbums",
    ),
    (
        "whisparr",
        "f95b7e92-0174-4660-bdf1-af50f81f9de4",
        "foreignId",
        "title",
        "Sample Feature",
        "Sample Studio",
        "/api/v3/parse",
        {"parsedMovieInfo": {"movieTitle": "Sample Feature"}},
        "/api/v3/movie/lookup",
        "stash:f95b7e92-0174-4660-bdf1-af50f81f9de4",
        "/api/v3/movie",
        "/api/v3",
        "/media/whisparr",
        None,
        "searchForMovie",
    ),
]


def _setup_services(tmp_path, connector_id, handler):
    database = Database(tmp_path / f"{connector_id}.db")
    database.initialize()
    cipher = ApiKeyCipher(b"k" * 32)
    instance_id = f"{connector_id}-1"
    database.insert_instance(
        {
            "instance_id": instance_id,
            "connector_id": connector_id,
            "alias": f"{connector_id}-primary",
            "alias_normalized": f"{connector_id}-primary",
            "base_url": "http://127.0.0.1:8989",
            "api_key_encrypted": cipher.encrypt(instance_id, "top-secret-api-key"),
            "enabled": 1,
            "created_at": "2026-11-23T00:00:00+00:00",
            "updated_at": "2026-11-23T00:00:00+00:00",
        }
    )
    transport = httpx.MockTransport(handler)
    search = SearchService(database, None)  # type: ignore[arg-type]
    search._candidates["cand-1"] = CachedCandidate(
        owner="owner",
        route="managed",
        query="sample",
        instance_id=instance_id,
        expires_at=time.monotonic() + 60,
        payload={"title": "Sample.Release.2026"},
    )
    matching = MatchingService(database, cipher, search, transport)
    registrations = RegistrationService(database, cipher, search, matching, transport)
    return search, matching, registrations


def test_matching_caches_sanitized_template_and_returns_only_safe_display_fields(
    tmp_path,
):
    lookup_item = {
        **STRIPPED_FIELDS,
        "tvdbId": 81189,
        "title": "Breaking Bad",
        "year": 2008,
        "network": "AMC",
        "titleSlug": "breaking-bad",
        "images": [
            {"coverType": "poster", "remoteUrl": "https://img.test/poster.jpg"}
        ],
        "seasons": [{"seasonNumber": 1, "monitored": True}],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v3/parse":
            return httpx.Response(
                200, json={"parsedEpisodeInfo": {"seriesTitle": "Breaking Bad"}}
            )
        if request.url.path == "/api/v3/series/lookup":
            return httpx.Response(200, json=[lookup_item])
        return httpx.Response(404)

    search, matching, _registrations = _setup_services(tmp_path, "sonarr", handler)
    display = asyncio.run(matching.matches("owner", "cand-1"))

    assert display == [
        {
            "canonical_id": "81189",
            "title": "Breaking Bad",
            "year": 2008,
            "detail": "AMC",
        }
    ]
    cached = search.metadata_match("owner", "cand-1", "81189")
    assert cached.template["titleSlug"] == "breaking-bad"
    assert cached.template["images"] == lookup_item["images"]
    assert cached.template["seasons"] == lookup_item["seasons"]
    for forbidden in STRIPPED_FIELDS:
        assert forbidden not in cached.template


@pytest.mark.parametrize(
    (
        "connector_id",
        "canonical_id",
        "canonical_field",
        "title_field",
        "title",
        "detail",
        "parse_path",
        "parse_payload",
        "lookup_path",
        "_expected_term",
        "content_path",
        "api_prefix",
        "root_folder_path",
        "metadata_profile_id",
        "search_field",
    ),
    PRODUCT_CASES,
)
def test_registration_service_sends_cached_template_with_authoritative_overrides(
    tmp_path,
    connector_id,
    canonical_id,
    canonical_field,
    title_field,
    title,
    detail,
    parse_path,
    parse_payload,
    lookup_path,
    _expected_term,
    content_path,
    api_prefix,
    root_folder_path,
    metadata_profile_id,
    search_field,
):
    detail_field = {
        "sonarr": "network",
        "radarr": "studio",
        "lidarr": "disambiguation",
        "whisparr": "studioTitle",
    }[connector_id]
    template_images = [{"coverType": "poster", "remoteUrl": "https://img.test/p.jpg"}]
    template_seasons = [{"seasonNumber": 1, "monitored": True}]
    lookup_item = {
        **STRIPPED_FIELDS,
        canonical_field: canonical_id,
        title_field: title,
        "year": 2024,
        detail_field: detail,
        "titleSlug": f"{connector_id}-slug",
        "images": template_images,
        "seasons": template_seasons,
    }
    posts: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == parse_path:
            return httpx.Response(200, json=parse_payload)
        if request.url.path == lookup_path:
            return httpx.Response(200, json=[lookup_item])
        if request.url.path == f"{api_prefix}/rootfolder":
            return httpx.Response(200, json=[{"id": 1, "path": root_folder_path}])
        if request.url.path == f"{api_prefix}/qualityprofile":
            return httpx.Response(200, json=[{"id": 3, "name": "HD-1080p"}])
        if request.url.path == f"{api_prefix}/metadataprofile":
            return httpx.Response(200, json=[{"id": 5, "name": "Standard"}])
        if request.url.path == content_path and request.method == "GET":
            return httpx.Response(200, json=[])
        if request.url.path == content_path and request.method == "POST":
            posts.append(request)
            return httpx.Response(201, json={"id": 42})
        return httpx.Response(404)

    _search, matching, registrations = _setup_services(tmp_path, connector_id, handler)
    asyncio.run(matching.matches("owner", "cand-1"))
    asyncio.run(
        registrations.confirm(
            owner="owner",
            candidate_id="cand-1",
            canonical_id=str(canonical_id),
            root_folder_id=1,
            quality_profile_id=3,
            metadata_profile_id=metadata_profile_id,
            search_on_add=True,
        )
    )

    assert len(posts) == 1
    body = json.loads(posts[0].content)
    assert body["titleSlug"] == f"{connector_id}-slug"
    assert body["images"] == template_images
    assert body["seasons"] == template_seasons
    assert body[title_field] == title
    assert body[canonical_field] == canonical_id
    assert body["rootFolderPath"] == root_folder_path
    assert body["qualityProfileId"] == 3
    assert body["monitored"] is True
    assert body["addOptions"][search_field] is True
    assert "id" not in body
    assert "path" not in body
    assert "statistics" not in body
    if connector_id == "lidarr":
        assert body["metadataProfileId"] == 5
    else:
        assert "metadataProfileId" not in body


@pytest.mark.parametrize(
    (
        "connector_id",
        "canonical_id",
        "canonical_field",
        "title_field",
        "title",
        "_detail",
        "_parse_path",
        "_parse_payload",
        "lookup_path",
        "expected_term",
        "content_path",
        "_api_prefix",
        "root_folder_path",
        "metadata_profile_id",
        "_search_field",
    ),
    PRODUCT_CASES,
)
def test_managed_arr_register_content_enriches_template_via_canonical_lookup(
    connector_id,
    canonical_id,
    canonical_field,
    title_field,
    title,
    _detail,
    _parse_path,
    _parse_payload,
    lookup_path,
    expected_term,
    content_path,
    _api_prefix,
    root_folder_path,
    metadata_profile_id,
    _search_field,
):
    requests: list[httpx.Request] = []
    lookup_item = {
        **STRIPPED_FIELDS,
        canonical_field: canonical_id,
        title_field: title,
        "titleSlug": f"canonical-{connector_id}",
        "images": [{"coverType": "poster", "remoteUrl": "https://img.test/c.jpg"}],
        "seasons": [{"seasonNumber": 1, "monitored": True}],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "GET" and request.url.path == lookup_path:
            return httpx.Response(
                200,
                json=[
                    {canonical_field: "wrong-id", "titleSlug": "wrong"},
                    lookup_item,
                ],
            )
        if request.method == "POST" and request.url.path == content_path:
            return httpx.Response(201, json={"id": 55})
        return httpx.Response(404)

    client = ManagedArrClient(httpx.MockTransport(handler))
    asyncio.run(
        client.register_content(
            "http://arr.test",
            "secret-key",
            ManagedRegistration(
                connector_id=connector_id,
                canonical_id=canonical_id,
                title=title,
                root_folder_path=root_folder_path,
                quality_profile_id=3,
                metadata_profile_id=metadata_profile_id,
            ),
        )
    )

    assert len(requests) == 2
    assert requests[0].method == "GET"
    assert requests[0].url.path == lookup_path
    assert dict(requests[0].url.params) == {"term": expected_term}
    assert requests[1].method == "POST"
    assert requests[1].url.path == content_path
    body = json.loads(requests[1].content)
    assert body["titleSlug"] == f"canonical-{connector_id}"
    assert body["images"] == lookup_item["images"]
    assert body["seasons"] == lookup_item["seasons"]
    assert body["rootFolderPath"] == root_folder_path
    assert body["qualityProfileId"] == 3
    assert "id" not in body
    assert "path" not in body


def test_managed_arr_register_content_falls_back_gracefully_when_lookup_returns_404():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "GET" and request.url.path == "/api/v3/movie/lookup":
            return httpx.Response(404)
        if request.method == "POST" and request.url.path == "/api/v3/movie":
            return httpx.Response(201, json={"id": 12})
        return httpx.Response(500)

    client = ManagedArrClient(httpx.MockTransport(handler))
    asyncio.run(
        client.register_content(
            "http://arr.test",
            "secret-key",
            ManagedRegistration(
                connector_id="radarr",
                canonical_id=603,
                title="The Matrix",
                root_folder_path="/media/movies",
                quality_profile_id=3,
            ),
        )
    )

    assert [req.method for req in requests] == ["GET", "POST"]
    body = json.loads(requests[1].content)
    assert body == {
        "title": "The Matrix",
        "tmdbId": 603,
        "rootFolderPath": "/media/movies",
        "qualityProfileId": 3,
        "monitored": True,
        "minimumAvailability": "released",
        "addOptions": {
            "monitor": "movieOnly",
            "searchForMovie": False,
            "addMethod": "manual",
        },
    }


def test_400_validation_detail_extraction_redaction_and_log_buffer(tmp_path):
    log_buffer = LogBuffer(maxlen=50)
    managed_logger = logging.getLogger("arr_orchestrator.managed_arr")
    reg_logger = logging.getLogger("arr_orchestrator.registrations")
    managed_logger.addHandler(log_buffer)
    reg_logger.addHandler(log_buffer)
    managed_logger.setLevel(logging.INFO)
    reg_logger.setLevel(logging.INFO)
    try:
        fluent_errors = [
            {
                "propertyName": "TitleSlug",
                "errorMessage": (
                    "'Title Slug' must not be empty "
                    "(apikey=super-secret-value and "
                    "https://indexer.test/download?token=abc123 "
                    "and magnet:?xt=urn:btih:deadbeef)"
                ),
            }
        ]

        def handler_fluent(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v3/parse":
                return httpx.Response(
                    200, json={"parsedMovieInfo": {"movieTitle": "The Matrix"}}
                )
            if request.url.path == "/api/v3/movie/lookup":
                return httpx.Response(
                    200,
                    json=[
                        {
                            "tmdbId": 603,
                            "title": "The Matrix",
                            "year": 1999,
                            "studio": "Warner Bros.",
                        }
                    ],
                )
            if request.url.path == "/api/v3/rootfolder":
                return httpx.Response(200, json=[{"id": 1, "path": "/media/movies"}])
            if request.url.path == "/api/v3/qualityprofile":
                return httpx.Response(200, json=[{"id": 3, "name": "HD-1080p"}])
            if request.url.path == "/api/v3/movie" and request.method == "GET":
                return httpx.Response(200, json=[])
            if request.url.path == "/api/v3/movie" and request.method == "POST":
                return httpx.Response(400, json=fluent_errors)
            return httpx.Response(404)

        _search, matching, registrations = _setup_services(
            tmp_path, "radarr", handler_fluent
        )
        asyncio.run(matching.matches("owner", "cand-1"))

        with pytest.raises(ApplicationError) as exc_info:
            asyncio.run(registrations.confirm("owner", "cand-1", "603", 1, 3))

        assert exc_info.value.code == "API_INCOMPATIBLE"
        assert "TitleSlug" in exc_info.value.message
        assert "super-secret-value" not in exc_info.value.message
        assert "abc123" not in exc_info.value.message
        assert "deadbeef" not in exc_info.value.message
        assert "top-secret-api-key" not in exc_info.value.message
        assert "127.0.0.1" not in exc_info.value.message

        long_message = "Validation failed: " + ("x" * 400)
        client = ManagedArrClient(
            httpx.MockTransport(
                lambda req: httpx.Response(404)
                if req.method == "GET"
                else httpx.Response(400, json={"message": long_message})
            )
        )
        with pytest.raises(ManagedArrRejectedError) as rejected:
            asyncio.run(
                client.register_content(
                    "http://arr.test",
                    "secret",
                    ManagedRegistration(
                        connector_id="radarr",
                        canonical_id=603,
                        title="The Matrix",
                        root_folder_path="/media/movies",
                        quality_profile_id=3,
                        template={"titleSlug": "the-matrix-603"},
                    ),
                )
            )
        assert rejected.value.detail is not None
        assert len(rejected.value.detail) <= 240
        assert rejected.value.detail.endswith("...")

        managed_logger.warning(
            "Direct secret check x-api-key=rawsecret123 password=pwsecret "
            "https://host.test/download?passkey=pksecret magnet:?xt=urn:btih:hashsecret"
        )
        entries = log_buffer.entries(limit=20)
        combined = "\n".join(entry["message"] for entry in entries)
        assert "TitleSlug" in combined
        for secret in (
            "super-secret-value",
            "abc123",
            "deadbeef",
            "top-secret-api-key",
            "127.0.0.1",
            "rawsecret123",
            "pwsecret",
            "pksecret",
            "hashsecret",
        ):
            assert secret not in combined
        assert "[REDACTED]" in combined
        assert "[REDACTED_URL]" in combined
        assert "magnet:?[REDACTED]" in combined
    finally:
        managed_logger.removeHandler(log_buffer)
        reg_logger.removeHandler(log_buffer)


def test_whisparr_tpdb_foreign_id_lookup_is_not_double_prefixed_and_5xx_body_not_logged():
    observed_terms: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/api/v3/movie/lookup":
            observed_terms.append(request.url.params["term"])
            return httpx.Response(
                200,
                json=[
                    {
                        "foreignId": "tpdbId:145b44a8-1f7c-45ae-81da-0a7cc3b86979",
                        "titleSlug": "tpdb-slug",
                        "images": [],
                    }
                ],
            )
        if request.method == "POST":
            return httpx.Response(500, json={"message": "internal-stack-secret"})
        return httpx.Response(404)

    client = ManagedArrClient(httpx.MockTransport(handler))
    with pytest.raises(ManagedArrRejectedError) as rejected:
        asyncio.run(
            client.register_content(
                "http://arr.test",
                "secret-key",
                ManagedRegistration(
                    connector_id="whisparr",
                    canonical_id="tpdbId:145b44a8-1f7c-45ae-81da-0a7cc3b86979",
                    title="Scene",
                    root_folder_path="/media/scenes",
                    quality_profile_id=3,
                ),
            )
        )

    assert observed_terms == ["tpdbId:145b44a8-1f7c-45ae-81da-0a7cc3b86979"]
    assert rejected.value.detail is None


def test_redact_log_message_covers_auth_headers_cookies_json_and_userinfo():
    from app.logs import redact_log_message

    raw = (
        "Authorization: Bearer top-bearer-secret\n"
        "Cookie: theme=dark; arr_session=sess-secret-999\n"
        '{"apiKey": "json-key-secret", "password": "json-pw-secret"} '
        "passkey=pk-123 token: tok-456 https://alice:pass123@tracker.test/get?id=1"
    )
    redacted = redact_log_message(raw)
    for secret in (
        "top-bearer-secret",
        "sess-secret-999",
        "json-key-secret",
        "json-pw-secret",
        "pk-123",
        "tok-456",
        "alice:pass123",
    ):
        assert secret not in redacted
