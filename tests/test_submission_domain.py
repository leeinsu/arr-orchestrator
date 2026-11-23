import pytest

from app.crypto import ApiKeyCipher
from app.submissions import (
    build_managed_payload,
    confirmation_tuple,
    deserialize_payload,
    parse_managed_payload,
    redact_encrypted_submission_payload,
    redact_managed_payload,
    release_fingerprint,
    serialize_payload,
)


def release() -> dict[str, object]:
    return {
        "guid": " private-guid ",
        "indexerId": 7,
        "protocol": " torrent ",
        "title": " The.Matrix.1999.1080p ",
        "size": 123456,
        "publishDate": " 2026-11-11T10:00:00Z ",
        "downloadUrl": "https://private.example/download",
        "magnetUrl": "magnet:?xt=urn:btih:private",
    }


def test_managed_submission_payload_is_exact_and_round_trips():
    original_release = release()
    payload = build_managed_payload(
        candidate_id="opaque-candidate-id",
        canonical_id="603",
        root_folder_id=1,
        quality_profile_id=3,
        metadata_match={
            "canonical_id": "603",
            "title": "The Matrix",
            "year": 1999,
            "detail": "Warner Bros.",
        },
        release=original_release,
    )

    assert payload == {
        "version": 1,
        "confirmation": {
            "candidate_id": "opaque-candidate-id",
            "canonical_id": "603",
            "root_folder_id": 1,
            "quality_profile_id": 3,
            "metadata_profile_id": None,
        },
        "metadata_match": {
            "canonical_id": "603",
            "title": "The Matrix",
            "year": 1999,
            "detail": "Warner Bros.",
        },
        "registration": {
            "root_folder_id": 1,
            "quality_profile_id": 3,
            "metadata_profile_id": None,
            "search_on_add": False,
        },
        "release": original_release,
    }
    serialized = serialize_payload(payload)
    assert "api_key" not in serialized
    restored = deserialize_payload(serialized)
    assert restored == payload
    assert confirmation_tuple(restored) == ("opaque-candidate-id", "603", 1, 3, None)


def test_submission_serializer_is_compact_and_stable():
    assert serialize_payload({"z": 1, "a": 2}) == '{"a":2,"z":1}'


def test_managed_payload_preserves_a_lidarr_metadata_profile():
    payload = build_managed_payload(
        candidate_id="opaque-candidate-id",
        canonical_id="artist-id",
        root_folder_id=1,
        quality_profile_id=3,
        metadata_profile_id=5,
        metadata_match={
            "canonical_id": "artist-id",
            "title": "Artist",
            "year": None,
            "detail": "",
        },
        release=release(),
    )

    restored = deserialize_payload(serialize_payload(payload))

    assert restored["confirmation"]["metadata_profile_id"] == 5
    assert restored["registration"]["metadata_profile_id"] == 5
    assert confirmation_tuple(restored) == ("opaque-candidate-id", "artist-id", 1, 3, 5)


def test_release_fingerprint_normalizes_fields_and_is_sensitive_to_changes():
    first = release_fingerprint(" radarr ", " instance-a ", release())
    same = release_fingerprint("radarr", "instance-a", release())
    changed_release = {**release(), "size": 123457}

    assert first == same
    assert first.startswith("sha256:")
    assert len(first) == len("sha256:") + 64
    assert release_fingerprint("radarr", "instance-a", changed_release) != first


def test_release_fingerprint_uses_documented_missing_defaults():
    missing = release_fingerprint(
        "radarr", "instance-a", {"protocol": "torrent", "title": "Release", "size": 0}
    )
    explicit = release_fingerprint(
        "radarr",
        "instance-a",
        {
            "guid": "",
            "indexerId": 0,
            "protocol": "torrent",
            "title": "Release",
            "size": 0,
            "publishDate": "",
        },
    )

    assert missing == explicit


def valid_payload(connector_id: str, canonical_id: str) -> dict[str, object]:
    metadata_profile_id = 5 if connector_id == "lidarr" else None
    return build_managed_payload(
        candidate_id="opaque-candidate-id",
        canonical_id=canonical_id,
        root_folder_id=1,
        quality_profile_id=3,
        metadata_profile_id=metadata_profile_id,
        metadata_match={
            "canonical_id": canonical_id,
            "title": "The Matrix",
            "year": 1999,
            "detail": "Warner Bros.",
        },
        release={
            "guid": "private-guid",
            "indexerId": 7,
            "protocol": "torrent",
            "title": "The.Matrix.1999.1080p",
            "size": 123456,
            "publishDate": "2026-11-11T10:00:00Z",
            "downloadUrl": "https://private.example/download",
            "magnetUrl": "magnet:?xt=urn:btih:private",
        },
    )


@pytest.mark.parametrize(
    ("connector_id", "canonical_id", "expected_canonical_id"),
    [
        ("sonarr", "121361", 121361),
        ("radarr", "603", 603),
        ("lidarr", "e0140a67-e4d1-4f13-8a01-364355bee46e", "e0140a67-e4d1-4f13-8a01-364355bee46e"),
        ("whisparr", "tpdbId:145b44a8-1f7c-45ae-81da-0a7cc3b86979", "tpdbId:145b44a8-1f7c-45ae-81da-0a7cc3b86979"),
    ],
)
def test_valid_managed_payload_parses_each_connector_identifier(
    connector_id, canonical_id, expected_canonical_id
):
    parsed = parse_managed_payload(valid_payload(connector_id, canonical_id), connector_id)

    assert parsed.canonical_id == expected_canonical_id
    assert parsed.root_folder_id == 1
    assert parsed.quality_profile_id == 3
    assert parsed.metadata_profile_id == (5 if connector_id == "lidarr" else None)
    assert parsed.release["downloadUrl"] == "https://private.example/download"


@pytest.mark.parametrize(
    ("connector_id", "canonical_id", "change"),
    [
        ("radarr", "603", ("release", "downloadUrl", None)),
        ("radarr", "603", ("registration", "search_on_add", True)),
        ("radarr", "603", ("release", "protocol", "unknown")),
        ("radarr", "603", ("release", "size", True)),
        ("radarr", "603", ("release", "unexpected", "value")),
        ("radarr", "not-a-number", None),
        ("lidarr", "not-a-uuid", None),
        ("lidarr", "e0140a67-e4d1-4f13-8a01-364355bee46e", ("registration", "metadata_profile_id", 0)),
        ("sonarr", "121361", ("confirmation", "metadata_profile_id", 5)),
    ],
)
def test_invalid_managed_payload_is_rejected_before_arr_use(
    connector_id, canonical_id, change
):
    payload = valid_payload(connector_id, canonical_id)
    if change is not None:
        section, field, value = change
        if value is None:
            payload[section].pop(field)
            if section == "release" and field == "downloadUrl":
                payload[section].pop("magnetUrl")
        else:
            payload[section][field] = value

    with pytest.raises((TypeError, ValueError)):
        parse_managed_payload(payload, connector_id)


def test_terminal_redaction_reencrypts_without_release_urls():
    cipher = ApiKeyCipher(b"k" * 32)
    request_id = "request-1"
    payload = valid_payload("radarr", "603")
    encrypted = cipher.encrypt_submission(request_id, serialize_payload(payload))

    redacted = redact_encrypted_submission_payload(cipher, request_id, encrypted)

    assert redacted is not None
    restored = deserialize_payload(cipher.decrypt_submission(request_id, redacted))
    assert "downloadUrl" not in restored["release"]
    assert "magnetUrl" not in restored["release"]
    assert confirmation_tuple(restored) == ("opaque-candidate-id", "603", 1, 3, None)


def test_unknown_payload_keeps_urls_when_the_worker_does_not_redact_it():
    cipher = ApiKeyCipher(b"k" * 32)
    request_id = "request-1"
    encrypted = cipher.encrypt_submission(
        request_id, serialize_payload(valid_payload("radarr", "603"))
    )

    retained = deserialize_payload(cipher.decrypt_submission(request_id, encrypted))

    assert retained["release"]["downloadUrl"] == "https://private.example/download"
    assert retained["release"]["magnetUrl"] == "magnet:?xt=urn:btih:private"


def test_unreadable_ciphertext_can_be_removed_but_invalid_plaintext_cannot():
    cipher = ApiKeyCipher(b"k" * 32)

    assert redact_encrypted_submission_payload(cipher, "request-1", "not-a-ciphertext") is None
    invalid = cipher.encrypt_submission("request-1", "[]")
    with pytest.raises(TypeError):
        redact_encrypted_submission_payload(cipher, "request-1", invalid)


def test_redaction_rejects_a_payload_without_release_data():
    with pytest.raises(TypeError):
        redact_managed_payload({"version": 1})
