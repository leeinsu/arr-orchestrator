import asyncio
import json

import httpx
import pytest

from app.managed_arr import (
    ManagedArrAmbiguousError,
    ManagedArrClient,
    ManagedArrIncompatibleError,
    ManagedArrPolicyRejected,
    ManagedArrReadError,
    ManagedArrRejectedError,
    ManagedArrRetryableError,
    ManagedRegistration,
)


def run(coroutine):
    return asyncio.run(coroutine)


def client(handler):
    return ManagedArrClient(httpx.MockTransport(handler))


def registration(connector_id, canonical_id):
    return ManagedRegistration(
        connector_id=connector_id,
        canonical_id=canonical_id,
        title="The Matrix",
        root_folder_path="/media/library",
        quality_profile_id=3,
        metadata_profile_id=5 if connector_id == "lidarr" else None,
    )


@pytest.mark.parametrize(
    ("connector_id", "canonical_id", "search_field"),
    [
        ("sonarr", 81189, "searchForMissingEpisodes"),
        ("radarr", 603, "searchForMovie"),
        (
            "lidarr",
            "f4e5f0c7-3bf1-4b7f-9b55-96bdb0348b1d",
            "searchForMissingAlbums",
        ),
        ("whisparr", "tpdbId:145b44a8-1f7c-45ae-81da-0a7cc3b86979", "searchForMovie"),
    ],
)
def test_registration_can_enable_each_product_search(
    connector_id, canonical_id, search_field
):
    requests = []

    def handler(request):
        requests.append(request)
        if request.method == "GET" and request.url.path.endswith("/lookup"):
            return httpx.Response(404)
        return httpx.Response(201, json={"id": 11})

    selected = registration(connector_id, canonical_id)
    run(
        client(handler).register_content(
            "http://arr.test",
            "secret",
            ManagedRegistration(
                connector_id=selected.connector_id,
                canonical_id=selected.canonical_id,
                title=selected.title,
                root_folder_path=selected.root_folder_path,
                quality_profile_id=selected.quality_profile_id,
                metadata_profile_id=selected.metadata_profile_id,
                search_on_add=True,
            ),
        )
    )

    posts = [request for request in requests if request.method == "POST"]
    assert len(posts) == 1
    body = json.loads(posts[0].content)
    assert body["addOptions"][search_field] is True


@pytest.mark.parametrize(
    ("connector_id", "canonical_id", "path", "query", "response"),
    [
        ("sonarr", 81189, "/api/v3/series", {"tvdbId": "81189"}, {"tvdbId": 81189}),
        ("radarr", 603, "/api/v3/movie", {"tmdbId": "603"}, {"tmdbId": 603}),
        (
            "lidarr",
            "f4e5f0c7-3bf1-4b7f-9b55-96bdb0348b1d",
            "/api/v1/artist",
            {"mbId": "f4e5f0c7-3bf1-4b7f-9b55-96bdb0348b1d"},
            {"foreignArtistId": "f4e5f0c7-3bf1-4b7f-9b55-96bdb0348b1d"},
        ),
        (
            "whisparr",
            "f95b7e92-0174-4660-bdf1-af50f81f9de4",
            "/api/v3/movie",
            {},
            {"foreignId": "f95b7e92-0174-4660-bdf1-af50f81f9de4"},
        ),
    ],
)
def test_lookup_uses_each_product_canonical_query(
    connector_id, canonical_id, path, query, response
):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=[{"id": 11, **response}])

    content_id = run(
        client(handler).lookup_content(connector_id, "http://arr.test", "secret", canonical_id)
    )

    assert content_id == 11
    assert requests[0].method == "GET"
    assert requests[0].url.path == path
    assert dict(requests[0].url.params) == query
    assert requests[0].headers["X-Api-Key"] == "secret"


@pytest.mark.parametrize(
    ("connector_id", "canonical_id", "path", "expected"),
    [
        (
            "sonarr",
            81189,
            "/api/v3/series",
            {
                "title": "The Matrix",
                "tvdbId": 81189,
                "rootFolderPath": "/media/library",
                "qualityProfileId": 3,
                "monitored": True,
                "monitorNewItems": "all",
                "addOptions": {
                    "monitor": "all",
                    "searchForMissingEpisodes": False,
                    "searchForCutoffUnmetEpisodes": False,
                },
            },
        ),
        (
            "radarr",
            603,
            "/api/v3/movie",
            {
                "title": "The Matrix",
                "tmdbId": 603,
                "rootFolderPath": "/media/library",
                "qualityProfileId": 3,
                "monitored": True,
                "minimumAvailability": "released",
                "addOptions": {
                    "monitor": "movieOnly",
                    "searchForMovie": False,
                    "addMethod": "manual",
                },
            },
        ),
        (
            "lidarr",
            "f4e5f0c7-3bf1-4b7f-9b55-96bdb0348b1d",
            "/api/v1/artist",
            {
                "artistName": "The Matrix",
                "foreignArtistId": "f4e5f0c7-3bf1-4b7f-9b55-96bdb0348b1d",
                "rootFolderPath": "/media/library",
                "qualityProfileId": 3,
                "metadataProfileId": 5,
                "monitored": True,
                "monitorNewItems": "all",
                "addOptions": {
                    "monitor": "all",
                    "searchForMissingAlbums": False,
                },
            },
        ),
        (
            "whisparr",
            "tpdbId:145b44a8-1f7c-45ae-81da-0a7cc3b86979",
            "/api/v3/movie",
            {
                "title": "The Matrix",
                "foreignId": "tpdbId:145b44a8-1f7c-45ae-81da-0a7cc3b86979",
                "rootFolderPath": "/media/library",
                "qualityProfileId": 3,
                "monitored": True,
                "addOptions": {
                    "searchForMovie": False,
                    "addMethod": "manual",
                },
            },
        ),
    ],
)
def test_registration_uses_each_product_contract(
    connector_id, canonical_id, path, expected
):
    requests = []

    def handler(request):
        requests.append(request)
        if request.method == "GET" and request.url.path.endswith("/lookup"):
            return httpx.Response(404)
        return httpx.Response(201, json={"id": 11})

    run(
        client(handler).register_content(
            "http://arr.test", "secret", registration(connector_id, canonical_id)
        )
    )

    posts = [request for request in requests if request.method == "POST"]
    assert len(posts) == 1
    assert posts[0].url.path == path
    assert json.loads(posts[0].content) == expected
    assert "path" not in json.loads(posts[0].content)


@pytest.mark.parametrize(
    ("connector_id", "response", "path", "expected_protocol"),
    [
        ("sonarr", [{"rejected": False}], "/api/v3/release/push", "torrent"),
        ("radarr", [{"rejected": False}], "/api/v3/release/push", "torrent"),
        ("lidarr", {"rejected": False}, "/api/v1/release/push", "Torrent"),
        ("whisparr", [{"rejected": False}], "/api/v3/release/push", "torrent"),
    ],
)
def test_push_accepted_uses_each_product_contract(
    connector_id, response, path, expected_protocol
):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=response)

    run(
        client(handler).push_release(
            connector_id,
            "http://arr.test",
            "secret",
            {
                "title": "The.Matrix.1999.1080p",
                "protocol": "torrent",
                "publishDate": "2026-11-11T10:00:00Z",
                "guid": "release-guid",
                "downloadUrl": "https://example.test/download",
                "magnetUrl": "magnet:?xt=urn:btih:example",
                "infoUrl": "https://example.test/info",
                "indexer": "Indexer",
                "indexerId": 7,
                "size": 1234,
                "seeders": 4,
                "leechers": 2,
            },
        )
    )

    assert requests[0].method == "POST"
    assert requests[0].url.path == path
    body = json.loads(requests[0].content)
    assert body["protocol"] == expected_protocol
    assert body["downloadUrl"] == "https://example.test/download"
    assert body["magnetUrl"] == "magnet:?xt=urn:btih:example"
    assert body["indexerId"] == 7


def test_lookup_returns_absent_for_an_empty_list():
    content_id = run(
        client(lambda request: httpx.Response(200, json=[])).lookup_content(
            "radarr", "http://arr.test", "secret", 603
        )
    )

    assert content_id is None


def test_whisparr_lookup_matches_foreign_id_across_full_movie_list():
    items = [
        {"id": 10, "foreignId": "other-id"},
        {"id": 35, "foreignId": "f95b7e92-0174-4660-bdf1-af50f81f9de4"},
    ]

    found = run(
        client(lambda request: httpx.Response(200, json=items)).lookup_content(
            "whisparr", "http://arr.test", "secret", "f95b7e92-0174-4660-bdf1-af50f81f9de4"
        )
    )
    missing = run(
        client(lambda request: httpx.Response(200, json=items)).lookup_content(
            "whisparr", "http://arr.test", "secret", "missing-id"
        )
    )

    assert found == 35
    assert missing is None


def test_whisparr_lookup_rejects_duplicate_foreign_id_matches():
    duplicates = [
        {"id": 35, "foreignId": "dup-id"},
        {"id": 36, "foreignId": "dup-id"},
    ]

    with pytest.raises(ManagedArrIncompatibleError):
        run(
            client(lambda request: httpx.Response(200, json=duplicates)).lookup_content(
                "whisparr", "http://arr.test", "secret", "dup-id"
            )
        )


@pytest.mark.parametrize(
    "payload",
    [
        [{"id": 11, "tmdbId": 604}],
        [{"id": 11, "tmdbId": 603}, {"id": 12, "tmdbId": 603}],
        [{"id": 0, "tmdbId": 603}],
        {"id": 11, "tmdbId": 603},
    ],
)
def test_lookup_rejects_malformed_or_mismatched_responses(payload):
    with pytest.raises(ManagedArrIncompatibleError):
        run(
            client(lambda request: httpx.Response(200, json=payload)).lookup_content(
                "radarr", "http://arr.test", "secret", 603
            )
        )


def test_lookup_rejects_redirects_as_read_failures():
    with pytest.raises(ManagedArrReadError):
        run(
            client(lambda request: httpx.Response(302)).lookup_content(
                "radarr", "http://arr.test", "secret", 603
            )
        )


def test_push_rejected_is_definitive():
    with pytest.raises(ManagedArrPolicyRejected):
        run(
            client(lambda request: httpx.Response(200, json=[{"rejected": True}])).push_release(
                "radarr",
                "http://arr.test",
                "secret",
                {
                    "title": "Release",
                    "protocol": "torrent",
                    "publishDate": "2026-11-11T10:00:00Z",
                    "downloadUrl": "https://example.test/download",
                },
            )
        )


@pytest.mark.parametrize("payload", [[], [{"rejected": False}, {"rejected": False}], {}])
def test_push_rejects_ambiguous_success_shapes(payload):
    with pytest.raises(ManagedArrAmbiguousError):
        run(
            client(lambda request: httpx.Response(200, json=payload)).push_release(
                "radarr",
                "http://arr.test",
                "secret",
                {
                    "title": "Release",
                    "protocol": "torrent",
                    "publishDate": "2026-11-11T10:00:00Z",
                    "downloadUrl": "https://example.test/download",
                },
            )
        )


def test_mutation_redirect_is_ambiguous():
    with pytest.raises(ManagedArrAmbiguousError):
        run(
            client(lambda request: httpx.Response(302)).register_content(
                "http://arr.test", "secret", registration("radarr", 603)
            )
        )


@pytest.mark.parametrize("error_type", [httpx.ConnectError, httpx.PoolTimeout])
def test_known_pre_write_failure_is_safe_to_retry(error_type):
    def handler(request):
        raise error_type("offline", request=request)

    with pytest.raises(ManagedArrRetryableError):
        run(
            client(handler).register_content(
                "http://arr.test", "secret", registration("radarr", 603)
            )
        )


def test_mutation_timeout_is_ambiguous():
    def handler(request):
        raise httpx.ReadTimeout("timeout", request=request)

    with pytest.raises(ManagedArrAmbiguousError):
        run(
            client(handler).push_release(
                "radarr",
                "http://arr.test",
                "secret",
                {
                    "title": "Release",
                    "protocol": "torrent",
                    "publishDate": "2026-11-11T10:00:00Z",
                    "downloadUrl": "https://example.test/download",
                },
            )
        )


@pytest.mark.parametrize("status_code", [401, 409])
def test_http_mutation_rejection_is_definitive(status_code):
    with pytest.raises(ManagedArrRejectedError) as error:
        run(
            client(lambda request: httpx.Response(status_code)).register_content(
                "http://arr.test", "secret", registration("radarr", 603)
            )
        )

    assert error.value.status_code == status_code
