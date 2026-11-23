import base64
import json
import sqlite3
from ipaddress import ip_network
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient

from app.config import Settings
from app.crypto import ApiKeyCipher
from app.db import Database
from app.main import create_app
from app.submissions import redact_encrypted_submission_payload


def make_settings(tmp_path):
    key_path = tmp_path / "master.key"
    key_path.write_text(base64.b64encode(b"k" * 32).decode())
    return Settings(
        database_path=tmp_path / "test.db",
        master_key_path=key_path,
        allowed_networks=(ip_network("127.0.0.0/8"),),
        initial_admin_password="test-password",
    )


def submission_transport(
    requests,
    root_folders=None,
    metadata_matches=True,
    history_records=None,
    arr_queue_records=None,
    arr_history_records=None,
):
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
        "categories": [2000],
        "downloadUrl": "https://private.example/download",
        "magnetUrl": "magnet:?xt=urn:btih:private",
    }

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("/system/status"):
            app_name = "Radarr" if request.url.port == 7878 else "Prowlarr"
            version = "6.0.1" if app_name == "Radarr" else "2.1.0"
            return httpx.Response(200, json={"appName": app_name, "version": version})
        if request.url.path.endswith("/downloadclient"):
            if request.url.port == 9696:
                return httpx.Response(
                    200,
                    json=[
                        {
                            "enable": True,
                            "protocol": "torrent",
                            "fields": [{"name": "category", "value": "direct"}],
                        }
                    ],
                )
            return httpx.Response(
                200,
                json=[
                    {
                        "enable": True,
                        "fields": [
                            {"name": "movieCategory", "value": "radarr"}
                        ],
                    }
                ],
            )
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
            values = root_folders
            if values is None:
                values = [{"id": 1, "path": "/media/movies"}]
            return httpx.Response(200, json=values)
        if request.url.path == "/api/v3/qualityprofile":
            return httpx.Response(200, json=[{"id": 3, "name": "HD-1080p"}])
        if request.url.path == "/api/v3/queue":
            return httpx.Response(200, json={"records": arr_queue_records or []})
        if request.url.path == "/api/v3/history":
            return httpx.Response(200, json={"records": arr_history_records or []})
        if request.url.path == "/api/v1/history":
            return httpx.Response(200, json={"records": history_records or []})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def registration_transport(requests, lookup_results, *, ambiguous_mutation=False):
    base_transport = submission_transport(requests)
    remaining_lookups = iter(lookup_results)

    async def handler(request):
        if request.url.path == "/api/v3/movie" and request.method == "GET":
            requests.append(request)
            content_id = next(remaining_lookups)
            content = [] if content_id is None else [{"id": content_id, "tmdbId": 603}]
            return httpx.Response(200, json=content)
        if request.url.path == "/api/v3/movie" and request.method == "POST":
            requests.append(request)
            if ambiguous_mutation:
                raise httpx.ReadTimeout("The mutation result is unknown.", request=request)
            return httpx.Response(201, json={"id": 77})
        return await base_transport.handle_async_request(request)

    return httpx.MockTransport(handler)


def login(client):
    response = client.post("/api/v1/auth/login", json={"password": "test-password"})
    assert response.status_code == 200
    return {"X-CSRF-Token": response.json()["csrf_token"]}


def prepare_managed_candidate(client, headers):
    instance = client.post(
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
    configured = client.put(
        "/api/v1/prowlarr",
        headers=headers,
        json={
            "base_url": "http://127.0.0.1:9696",
            "api_key": "prowlarr-secret",
        },
    )
    assert configured.status_code == 200
    candidate = client.post(
        "/api/v1/search/managed",
        headers=headers,
        json={"instance_id": instance["instance_id"], "query": "matrix"},
    ).json()[0]
    matches = client.post(
        f"/api/v1/candidates/{candidate['candidate_id']}/matches",
        headers=headers,
    )
    assert matches.status_code == 200
    return instance, candidate


def confirmation(candidate, request_id=None, **changes):
    payload = {
        "request_id": request_id or str(uuid4()),
        "candidate_id": candidate["candidate_id"],
        "canonical_id": "603",
        "root_folder_id": 1,
        "quality_profile_id": 3,
    }
    payload.update(changes)
    return payload


def registration_confirmation(candidate, **changes):
    payload = {
        "candidate_id": candidate["candidate_id"],
        "canonical_id": "603",
        "root_folder_id": 1,
        "quality_profile_id": 3,
    }
    payload.update(changes)
    return payload


def test_registration_only_defaults_to_no_search_and_accepts_explicit_search(tmp_path):
    for search_on_add in (False, True):
        case_path = tmp_path / str(search_on_add)
        case_path.mkdir()
        settings = make_settings(case_path)
        requests = []
        with TestClient(
            create_app(
                settings,
                registration_transport(requests, [None]),
                start_submission_worker=False,
            ),
            base_url="https://testserver",
        ) as client:
            headers = login(client)
            _instance, candidate = prepare_managed_candidate(client, headers)
            payload = registration_confirmation(candidate)
            if search_on_add:
                payload["search_on_add"] = True

            response = client.post(
                "/api/v1/registrations", headers=headers, json=payload
            )

        mutations = [
            request
            for request in requests
            if request.method == "POST" and request.url.path == "/api/v3/movie"
        ]
        assert response.status_code == 204
        assert len(mutations) == 1
        body = json.loads(mutations[0].content)
        assert body["addOptions"]["searchForMovie"] is search_on_add


def test_registration_only_rejects_existing_content_without_mutation(tmp_path):
    requests = []
    with TestClient(
        create_app(
            make_settings(tmp_path),
            registration_transport(requests, [77]),
            start_submission_worker=False,
        ),
        base_url="https://testserver",
    ) as client:
        headers = login(client)
        _instance, candidate = prepare_managed_candidate(client, headers)

        response = client.post(
            "/api/v1/registrations",
            headers=headers,
            json=registration_confirmation(candidate),
        )

    assert response.status_code == 409
    assert response.json()["code"] == "ALREADY_REGISTERED"
    assert not any(
        request.method == "POST" and request.url.path == "/api/v3/movie"
        for request in requests
    )


def test_registration_only_reconciles_one_ambiguous_mutation(tmp_path):
    for final_lookup, expected_status, expected_code in (
        (77, 204, None),
        (None, 502, "SUBMISSION_UNKNOWN"),
    ):
        case_path = tmp_path / str(expected_status)
        case_path.mkdir()
        requests = []
        with TestClient(
            create_app(
                make_settings(case_path),
                registration_transport(
                    requests, [None, final_lookup], ambiguous_mutation=True
                ),
                start_submission_worker=False,
            ),
            base_url="https://testserver",
        ) as client:
            headers = login(client)
            _instance, candidate = prepare_managed_candidate(client, headers)

            response = client.post(
                "/api/v1/registrations",
                headers=headers,
                json=registration_confirmation(candidate),
            )

        assert response.status_code == expected_status
        if expected_code is not None:
            assert response.json()["code"] == expected_code
        assert sum(
            request.method == "POST" and request.url.path == "/api/v3/movie"
            for request in requests
        ) == 1


def test_registration_only_enforces_authentication_csrf_and_strict_input(tmp_path):
    requests = []
    with TestClient(
        create_app(
            make_settings(tmp_path),
            registration_transport(requests, [None]),
            start_submission_worker=False,
        ),
        base_url="https://testserver",
    ) as client:
        missing_auth = client.post("/api/v1/registrations", json={})
        headers = login(client)
        _instance, candidate = prepare_managed_candidate(client, headers)
        payload = registration_confirmation(candidate)
        missing_csrf = client.post("/api/v1/registrations", json=payload)
        extra_field = client.post(
            "/api/v1/registrations",
            headers=headers,
            json={**payload, "base_url": "http://attacker.test"},
        )

    assert missing_auth.status_code == 401
    assert missing_csrf.status_code == 403
    assert extra_field.status_code == 422


def test_managed_submission_queue_and_restart_with_identical_replay(tmp_path):
    settings = make_settings(tmp_path)
    requests = []
    transport = submission_transport(requests)
    with TestClient(
        create_app(settings, transport, start_submission_worker=False),
        base_url="https://testserver",
    ) as client:
        headers = login(client)
        instance, candidate = prepare_managed_candidate(client, headers)
        payload = confirmation(candidate)
        before_submit = len(requests)

        created = client.post(
            "/api/v1/submissions/managed", headers=headers, json=payload
        )
        replay = client.post(
            "/api/v1/submissions/managed", headers=headers, json=payload
        )

    assert created.status_code == 202
    assert replay.status_code == 202
    assert replay.json() == created.json()
    assert created.json() == {
        "request_id": payload["request_id"],
        "route": "managed",
        "state": "READY",
        "stage": "ENSURE_CONTENT",
        "instance_id": instance["instance_id"],
        "candidate_title": "The.Matrix.1999.1080p",
        "attempt_count": 0,
        "last_error_code": None,
        "created_at": created.json()["created_at"],
        "updated_at": created.json()["updated_at"],
    }
    assert all(request.method == "GET" for request in requests[before_submit:])

    with sqlite3.connect(settings.database_path) as connection:
        job = connection.execute(
            "SELECT payload_encrypted, release_fingerprint FROM submission_jobs"
        ).fetchone()
        job_count = connection.execute("SELECT count(*) FROM submission_jobs").fetchone()[0]
        audit_count = connection.execute(
            "SELECT count(*) FROM audit_events WHERE request_id = ?",
            (payload["request_id"],),
        ).fetchone()[0]
        audit_json = connection.execute(
            "SELECT safe_details_json FROM audit_events WHERE request_id = ?",
            (payload["request_id"],),
        ).fetchone()[0]
    assert job_count == 1
    assert audit_count == 1
    assert job[1].startswith("sha256:")
    assert "private-guid" not in job[0]
    assert "download" not in job[0]
    assert "magnet" not in job[0]
    stored_safe_data = f"{job[1]} {audit_json}"
    assert "private-guid" not in stored_safe_data
    assert "download" not in stored_safe_data
    assert "magnet" not in stored_safe_data
    assert "arr-secret" not in stored_safe_data
    assert "prowlarr-secret" not in stored_safe_data

    with TestClient(
        create_app(settings, transport, start_submission_worker=False),
        base_url="https://testserver",
    ) as restarted:
        restarted_headers = login(restarted)
        restarted_replay = restarted.post(
            "/api/v1/submissions/managed", headers=restarted_headers, json=payload
        )
        status = restarted.get(f"/api/v1/submissions/{payload['request_id']}")

    assert restarted_replay.status_code == 202
    assert restarted_replay.json() == created.json()
    assert status.status_code == 200
    assert status.json() == created.json()


def test_changed_replay_is_rejected_and_original_job_is_preserved(tmp_path):
    settings = make_settings(tmp_path)
    with TestClient(
        create_app(settings, submission_transport([]), start_submission_worker=False),
        base_url="https://testserver",
    ) as client:
        headers = login(client)
        _instance, candidate = prepare_managed_candidate(client, headers)
        payload = confirmation(candidate)
        created = client.post(
            "/api/v1/submissions/managed", headers=headers, json=payload
        )
        changed = client.post(
            "/api/v1/submissions/managed",
            headers=headers,
            json={**payload, "quality_profile_id": 4},
        )
        status = client.get(f"/api/v1/submissions/{payload['request_id']}")

    assert created.status_code == 202
    assert changed.status_code == 409
    assert changed.json()["code"] == "STATE_CONFLICT"
    assert status.json() == created.json()


def test_legacy_non_lidarr_replay_treats_missing_metadata_profile_as_null(tmp_path):
    settings = make_settings(tmp_path)
    transport = submission_transport([])
    with TestClient(
        create_app(settings, transport, start_submission_worker=False),
        base_url="https://testserver",
    ) as client:
        headers = login(client)
        _instance, candidate = prepare_managed_candidate(client, headers)
        payload = confirmation(candidate)
        created = client.post(
            "/api/v1/submissions/managed", headers=headers, json=payload
        )

    cipher = ApiKeyCipher.from_file(settings.master_key_path)
    with sqlite3.connect(settings.database_path) as connection:
        encrypted = connection.execute(
            "SELECT payload_encrypted FROM submission_jobs WHERE request_id = ?",
            (payload["request_id"],),
        ).fetchone()[0]
        legacy_payload = json.loads(
            cipher.decrypt_submission(payload["request_id"], encrypted)
        )
        del legacy_payload["confirmation"]["metadata_profile_id"]
        del legacy_payload["registration"]["metadata_profile_id"]
        connection.execute(
            "UPDATE submission_jobs SET payload_encrypted = ? WHERE request_id = ?",
            (
                cipher.encrypt_submission(
                    payload["request_id"],
                    json.dumps(legacy_payload, separators=(",", ":"), sort_keys=True),
                ),
                payload["request_id"],
            ),
        )

    with TestClient(
        create_app(settings, transport, start_submission_worker=False),
        base_url="https://testserver",
    ) as restarted:
        headers = login(restarted)
        replay = restarted.post(
            "/api/v1/submissions/managed", headers=headers, json=payload
        )

    assert created.status_code == 202
    assert replay.status_code == 202
    assert replay.json() == created.json()


def test_identical_replay_survives_terminal_url_redaction(tmp_path):
    settings = make_settings(tmp_path)
    transport = submission_transport([])
    with TestClient(
        create_app(settings, transport, start_submission_worker=False),
        base_url="https://testserver",
    ) as client:
        headers = login(client)
        _instance, candidate = prepare_managed_candidate(client, headers)
        payload = confirmation(candidate)
        created = client.post(
            "/api/v1/submissions/managed", headers=headers, json=payload
        )

    cipher = ApiKeyCipher.from_file(settings.master_key_path)
    with sqlite3.connect(settings.database_path) as connection:
        encrypted = connection.execute(
            "SELECT payload_encrypted FROM submission_jobs WHERE request_id = ?",
            (payload["request_id"],),
        ).fetchone()[0]
        redacted = redact_encrypted_submission_payload(
            cipher, payload["request_id"], encrypted
        )
        connection.execute(
            "UPDATE submission_jobs SET payload_encrypted = ? WHERE request_id = ?",
            (redacted, payload["request_id"]),
        )

    with TestClient(
        create_app(settings, transport, start_submission_worker=False),
        base_url="https://testserver",
    ) as restarted:
        headers = login(restarted)
        replay = restarted.post(
            "/api/v1/submissions/managed", headers=headers, json=payload
        )

    assert created.status_code == 202
    assert replay.status_code == 202
    assert replay.json() == created.json()


def test_stale_setting_csrf_direct_and_no_external_mutation_are_rejected(tmp_path):
    settings = make_settings(tmp_path)
    requests = []
    with TestClient(
        create_app(settings, submission_transport(requests, root_folders=[])),
        base_url="https://testserver",
    ) as first:
        first_headers = login(first)
        _instance, candidate = prepare_managed_candidate(first, first_headers)
        client_request = confirmation(candidate, canonical_id="999")
        unknown = first.post(
            "/api/v1/submissions/managed", headers=first_headers, json=client_request
        )
        stale_setting = first.post(
            "/api/v1/submissions/managed",
            headers=first_headers,
            json=confirmation(candidate),
        )
        missing_csrf = first.post(
            "/api/v1/submissions/managed", json=confirmation(candidate)
        )
        extra_field = first.post(
            "/api/v1/submissions/managed",
            headers=first_headers,
            json={**confirmation(candidate), "instance_id": "untrusted"},
        )
        zero_metadata_profile = first.post(
            "/api/v1/submissions/managed",
            headers=first_headers,
            json=confirmation(candidate, metadata_profile_id=0),
        )
        string_metadata_profile = first.post(
            "/api/v1/submissions/managed",
            headers=first_headers,
            json=confirmation(candidate, metadata_profile_id="5"),
        )
        non_lidarr_profile = first.post(
            "/api/v1/submissions/managed",
            headers=first_headers,
            json=confirmation(candidate, metadata_profile_id=5),
        )
        direct_candidate = first.post(
            "/api/v1/search/direct",
            headers=first_headers,
            json={"query": "matrix"},
        ).json()[0]
        direct = first.post(
            "/api/v1/submissions/managed",
            headers=first_headers,
            json=confirmation(direct_candidate),
        )

    with sqlite3.connect(settings.database_path) as connection:
        count = connection.execute("SELECT count(*) FROM submission_jobs").fetchone()[0]

    assert unknown.status_code == 409
    assert stale_setting.status_code == 409
    assert missing_csrf.status_code == 403
    assert extra_field.status_code == 422
    assert zero_metadata_profile.status_code == 422
    assert string_metadata_profile.status_code == 422
    assert non_lidarr_profile.status_code == 409
    assert direct.status_code == 409
    assert count == 0
    assert all(request.method == "GET" for request in requests)


def test_cross_session_rejection_and_insert_race_handling(
    tmp_path, monkeypatch
):
    settings = make_settings(tmp_path)
    transport = submission_transport([])
    with TestClient(
        create_app(settings, transport, start_submission_worker=False),
        base_url="https://testserver",
    ) as first:
        first_headers = login(first)
        instance, candidate = prepare_managed_candidate(first, first_headers)
        payload = confirmation(candidate)
        first.cookies.clear()
        second_headers = login(first)
        foreign = first.post(
            "/api/v1/submissions/managed", headers=second_headers, json=payload
        )

        first.cookies.clear()
        owner_headers = login(first)
        owned_candidate = first.post(
            "/api/v1/search/managed",
            headers=owner_headers,
            json={"instance_id": instance["instance_id"], "query": "matrix"},
        ).json()[0]
        matched = first.post(
            f"/api/v1/candidates/{owned_candidate['candidate_id']}/matches",
            headers=owner_headers,
        )
        assert matched.status_code == 200
        raced_payload = confirmation(owned_candidate)
        original_insert = Database.insert_submission_job

        def insert_then_report_race(database, values):
            original_insert(database, values)
            raise sqlite3.IntegrityError("simulated primary-key race")

        monkeypatch.setattr(Database, "insert_submission_job", insert_then_report_race)
        raced = first.post(
            "/api/v1/submissions/managed",
            headers=owner_headers,
            json=raced_payload,
        )

    assert foreign.status_code == 410
    assert foreign.json()["code"] == "CANDIDATE_EXPIRED"
    assert raced.status_code == 202
    assert raced.json()["request_id"] == raced_payload["request_id"]
    assert raced.json()["state"] == "READY"


def test_unknown_submission_status_returns_not_found(tmp_path):
    app = create_app(make_settings(tmp_path), submission_transport([]))
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        response = client.get(f"/api/v1/submissions/{uuid4()}")

    assert response.status_code == 404
    assert response.json()["code"] == "NOT_FOUND"


def test_direct_queue_list_and_cancel_redact_release_urls(tmp_path):
    settings = make_settings(tmp_path)
    with TestClient(
        create_app(settings, submission_transport([]), start_submission_worker=False),
        base_url="https://testserver",
    ) as client:
        headers = login(client)
        configured = client.put(
            "/api/v1/prowlarr",
            headers=headers,
            json={"base_url": "http://127.0.0.1:9696", "api_key": "secret"},
        )
        assert configured.status_code == 200
        candidate = client.post(
            "/api/v1/search/direct", headers=headers, json={"query": "matrix"}
        ).json()[0]
        request_id = str(uuid4())
        created = client.post(
            "/api/v1/submissions/direct",
            headers=headers,
            json={"request_id": request_id, "candidate_id": candidate["candidate_id"]},
        )
        listed = client.get("/api/v1/submissions")
        cancelled = client.post(
            f"/api/v1/submissions/{request_id}/cancel", headers=headers
        )

    assert created.status_code == 202
    assert created.json()["route"] == "direct"
    assert created.json()["stage"] == "PUSH_RELEASE"
    assert created.json()["instance_id"] is None
    assert listed.json() == [created.json()]
    assert cancelled.status_code == 200
    assert cancelled.json()["state"] == "CANCELLED"
    cipher = ApiKeyCipher.from_file(settings.master_key_path)
    with sqlite3.connect(settings.database_path) as connection:
        encrypted = connection.execute(
            "SELECT payload_encrypted FROM submission_jobs WHERE request_id = ?",
            (request_id,),
        ).fetchone()[0]
    stored = cipher.decrypt_submission(request_id, encrypted)
    assert "downloadUrl" not in stored
    assert "magnetUrl" not in stored
    assert '"categories":[2000]' in stored


def test_candidate_and_stored_failure_fallback_sources(tmp_path):
    settings = make_settings(tmp_path)
    transport = submission_transport([], metadata_matches=False)
    with TestClient(
        create_app(settings, transport, start_submission_worker=False),
        base_url="https://testserver",
    ) as client:
        headers = login(client)
        instance = client.post(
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
            json={"base_url": "http://127.0.0.1:9696", "api_key": "secret"},
        ).status_code == 200
        candidate = client.post(
            "/api/v1/search/managed",
            headers=headers,
            json={"instance_id": instance["instance_id"], "query": "matrix"},
        ).json()[0]
        no_match = client.post(
            f"/api/v1/candidates/{candidate['candidate_id']}/matches", headers=headers
        )
        candidate_fallback = client.post(
            "/api/v1/submissions/fallback",
            headers=headers,
            json={"request_id": str(uuid4()), "candidate_id": candidate["candidate_id"]},
        )

    assert no_match.status_code == 409
    assert no_match.json()["code"] == "NO_METADATA_MATCH"
    assert candidate_fallback.status_code == 202
    assert candidate_fallback.json()["route"] == "fallback"

    with TestClient(
        create_app(settings, submission_transport([]), start_submission_worker=False),
        base_url="https://testserver",
    ) as client:
        headers = login(client)
        managed_candidate = client.post(
            "/api/v1/search/managed",
            headers=headers,
            json={"instance_id": instance["instance_id"], "query": "matrix"},
        ).json()[0]
        assert client.post(
            f"/api/v1/candidates/{managed_candidate['candidate_id']}/matches",
            headers=headers,
        ).status_code == 200
        rejected_matches = client.post(
            f"/api/v1/candidates/{managed_candidate['candidate_id']}/reject",
            headers=headers,
        )
        rejected_fallback = client.post(
            "/api/v1/submissions/fallback",
            headers=headers,
            json={
                "request_id": str(uuid4()),
                "candidate_id": managed_candidate["candidate_id"],
            },
        )
        managed_candidate = client.post(
            "/api/v1/search/managed",
            headers=headers,
            json={"instance_id": instance["instance_id"], "query": "matrix"},
        ).json()[0]
        assert client.post(
            f"/api/v1/candidates/{managed_candidate['candidate_id']}/matches",
            headers=headers,
        ).status_code == 200
        parent_payload = confirmation(managed_candidate)
        assert client.post(
            "/api/v1/submissions/managed", headers=headers, json=parent_payload
        ).status_code == 202
        with sqlite3.connect(settings.database_path) as connection:
            connection.execute(
                "UPDATE submission_jobs SET state = 'FAILED', "
                "last_error_code = 'API_INCOMPATIBLE' WHERE request_id = ?",
                (parent_payload["request_id"],),
            )
        indeterminate_fallback = client.post(
            "/api/v1/submissions/fallback",
            headers=headers,
            json={
                "request_id": str(uuid4()),
                "parent_request_id": parent_payload["request_id"],
            },
        )
        with sqlite3.connect(settings.database_path) as connection:
            connection.execute(
                "UPDATE submission_jobs SET last_error_code = "
                "'ARR_POLICY_REJECTED' WHERE request_id = ?",
                (parent_payload["request_id"],),
            )
        child_id = str(uuid4())
        stored_fallback = client.post(
            "/api/v1/submissions/fallback",
            headers=headers,
            json={
                "request_id": child_id,
                "parent_request_id": parent_payload["request_id"],
            },
        )

    assert rejected_matches.status_code == 200
    assert rejected_matches.json()["fallback_allowed"] is True
    assert rejected_fallback.status_code == 202
    assert indeterminate_fallback.status_code == 409
    assert indeterminate_fallback.json()["code"] == "STATE_CONFLICT"
    assert stored_fallback.status_code == 202
    cipher = ApiKeyCipher.from_file(settings.master_key_path)
    with sqlite3.connect(settings.database_path) as connection:
        rows = connection.execute(
            "SELECT request_id, parent_request_id, payload_encrypted FROM submission_jobs "
            "WHERE request_id IN (?, ?)",
            (parent_payload["request_id"], child_id),
        ).fetchall()
    stored = {row[0]: row for row in rows}
    assert stored[child_id][1] == parent_payload["request_id"]
    parent_clear = cipher.decrypt_submission(
        parent_payload["request_id"], stored[parent_payload["request_id"]][2]
    )
    assert "downloadUrl" not in parent_clear
    assert "magnetUrl" not in parent_clear


def test_managed_unknown_reconciliation_searches_arr_queue_and_history(tmp_path):
    settings = make_settings(tmp_path)
    requests = []
    transport = submission_transport(
        requests,
        arr_history_records=[{"data": {"guid": "private-guid"}}],
    )
    with TestClient(
        create_app(settings, transport, start_submission_worker=False),
        base_url="https://testserver",
    ) as client:
        headers = login(client)
        _instance, candidate = prepare_managed_candidate(client, headers)
        payload = confirmation(candidate)
        request_id = payload["request_id"]
        assert client.post(
            "/api/v1/submissions/managed", headers=headers, json=payload
        ).status_code == 202
        with sqlite3.connect(settings.database_path) as connection:
            connection.execute(
                "UPDATE submission_jobs SET state = 'SUBMISSION_UNKNOWN' "
                "WHERE request_id = ?",
                (request_id,),
            )
        reconciled = client.post(
            f"/api/v1/submissions/{request_id}/reconcile", headers=headers
        )

    assert reconciled.status_code == 200
    assert reconciled.json()["state"] == "SUBMITTED"
    arr_reads = [
        request.url.path
        for request in requests
        if request.url.port == 7878
        and request.url.path in {"/api/v3/queue", "/api/v3/history"}
    ]
    assert arr_reads == ["/api/v3/queue", "/api/v3/history"]


def test_unknown_resolution_requires_confirmation_and_uses_history_evidence(tmp_path):
    settings = make_settings(tmp_path)
    history = [
        {
            "successful": True,
            "indexerId": 7,
            "data": {"guid": "private-guid"},
        }
    ]
    with TestClient(
        create_app(
            settings,
            submission_transport([], history_records=history),
            start_submission_worker=False,
        ),
        base_url="https://testserver",
    ) as client:
        headers = login(client)
        assert client.put(
            "/api/v1/prowlarr",
            headers=headers,
            json={"base_url": "http://127.0.0.1:9696", "api_key": "secret"},
        ).status_code == 200
        candidate = client.post(
            "/api/v1/search/direct", headers=headers, json={"query": "matrix"}
        ).json()[0]
        request_id = str(uuid4())
        assert client.post(
            "/api/v1/submissions/direct",
            headers=headers,
            json={"request_id": request_id, "candidate_id": candidate["candidate_id"]},
        ).status_code == 202
        with sqlite3.connect(settings.database_path) as connection:
            connection.execute(
                "UPDATE submission_jobs SET state = 'SUBMISSION_UNKNOWN' "
                "WHERE request_id = ?",
                (request_id,),
            )
        rejected = client.post(
            f"/api/v1/submissions/{request_id}/resubmit",
            headers=headers,
            json={"request_id": str(uuid4()), "duplicate_risk_confirmed": False},
        )
        new_request_id = str(uuid4())
        resubmitted = client.post(
            f"/api/v1/submissions/{request_id}/resubmit",
            headers=headers,
            json={
                "request_id": new_request_id,
                "duplicate_risk_confirmed": True,
            },
        )
        reconciled = client.post(
            f"/api/v1/submissions/{request_id}/reconcile", headers=headers
        )
        cancelled = client.post(
            f"/api/v1/submissions/{new_request_id}/cancel", headers=headers
        )
        manual_id = str(uuid4())
        assert client.post(
            "/api/v1/submissions/direct",
            headers=headers,
            json={"request_id": manual_id, "candidate_id": candidate["candidate_id"]},
        ).status_code == 202
        with sqlite3.connect(settings.database_path) as connection:
            connection.execute(
                "UPDATE submission_jobs SET state = 'SUBMISSION_UNKNOWN' "
                "WHERE request_id = ?",
                (manual_id,),
            )
        manually_submitted = client.post(
            f"/api/v1/submissions/{manual_id}/mark-submitted", headers=headers
        )

    assert rejected.status_code == 409
    assert rejected.json()["code"] == "DUPLICATE_RISK_CONFIRMATION_REQUIRED"
    assert resubmitted.status_code == 202
    assert reconciled.status_code == 200
    assert reconciled.json()["state"] == "SUBMITTED"
    assert cancelled.json()["state"] == "CANCELLED"
    assert manually_submitted.json()["state"] == "SUBMITTED"
    with sqlite3.connect(settings.database_path) as connection:
        parent = connection.execute(
            "SELECT parent_request_id FROM submission_jobs WHERE request_id = ?",
            (new_request_id,),
        ).fetchone()[0]
    assert parent == request_id
