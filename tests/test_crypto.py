import base64

import pytest
from cryptography.exceptions import InvalidTag

from app.config import Settings
from app.crypto import ApiKeyCipher
from app.main import create_app


def test_cipher_binds_ciphertext_to_instance_context():
    cipher = ApiKeyCipher(b"k" * 32)
    encrypted = cipher.encrypt("instance-a", "secret")
    assert cipher.decrypt("instance-a", encrypted) == "secret"
    with pytest.raises(InvalidTag):
        cipher.decrypt("instance-b", encrypted)


def test_cipher_uses_a_separate_prowlarr_context():
    cipher = ApiKeyCipher(b"k" * 32)
    instance_encrypted = cipher.encrypt("1", "instance-secret")
    prowlarr_encrypted = cipher.encrypt_prowlarr("prowlarr-secret")

    assert cipher.decrypt("1", instance_encrypted) == "instance-secret"
    assert cipher.decrypt_prowlarr(prowlarr_encrypted) == "prowlarr-secret"
    with pytest.raises(InvalidTag):
        cipher.decrypt_prowlarr(instance_encrypted)


def test_submission_cipher_binds_ciphertext_to_request_context():
    cipher = ApiKeyCipher(b"k" * 32)
    first = cipher.encrypt_submission("request-a", '{"version":1}')
    second = cipher.encrypt_submission("request-a", '{"version":1}')

    assert first != second
    assert cipher.decrypt_submission("request-a", first) == '{"version":1}'
    with pytest.raises(InvalidTag):
        cipher.decrypt_submission("request-b", first)


@pytest.mark.parametrize("contents", ["not-base64", base64.b64encode(b"short").decode()])
def test_malformed_master_key_stops_startup(tmp_path, contents):
    key_path = tmp_path / "master.key"
    key_path.write_text(contents)
    settings = Settings(tmp_path / "test.db", key_path, (), "test-password")
    with pytest.raises(ValueError, match="master key"):
        create_app(settings)


@pytest.mark.parametrize("record_type", ["instance", "prowlarr", "submission"])
def test_wrong_master_key_stops_startup_when_encrypted_data_exists(tmp_path, record_type):
    from app.db import Database

    db_path = tmp_path / "test.db"
    first_key = tmp_path / "first.key"
    second_key = tmp_path / "second.key"
    first_key.write_text(base64.b64encode(b"a" * 32).decode())
    second_key.write_text(base64.b64encode(b"b" * 32).decode())

    create_app(Settings(db_path, first_key, (), "test-password"))
    database = Database(db_path)
    cipher = ApiKeyCipher.from_file(first_key)
    now = "2026-11-23T00:00:00+00:00"
    if record_type == "instance":
        database.insert_instance(
            {
                "instance_id": "inst-1",
                "connector_id": "radarr",
                "alias": "Movies",
                "alias_normalized": "movies",
                "base_url": "http://127.0.0.1:7878",
                "api_key_encrypted": cipher.encrypt("inst-1", "arr-secret"),
                "enabled": 1,
                "created_at": now,
                "updated_at": now,
            }
        )
    elif record_type == "prowlarr":
        database.upsert_prowlarr_settings(
            "http://127.0.0.1:9696",
            cipher.encrypt_prowlarr("prowlarr-secret"),
            ["base_url", "api_key"],
        )
    else:
        database.insert_submission_job(
            {
                "request_id": "req-1",
                "route": "direct",
                "state": "READY",
                "stage": "PUSH_RELEASE",
                "instance_id": None,
                "candidate_title": "Release.1080p",
                "release_fingerprint": "fp-1",
                "payload_encrypted": cipher.encrypt_submission("req-1", '{"version":1}'),
                "attempt_count": 0,
                "next_attempt_at": None,
                "lease_owner": None,
                "lease_expires_at": None,
                "parent_request_id": None,
                "external_reference": None,
                "last_error_code": None,
                "created_at": now,
                "updated_at": now,
            }
        )

    # Same key starts cleanly
    create_app(Settings(db_path, first_key, (), None))

    # Wrong key fails startup
    with pytest.raises(ValueError, match="decrypt existing stored data"):
        create_app(Settings(db_path, second_key, (), None))
