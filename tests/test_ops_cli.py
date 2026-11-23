from __future__ import annotations

import base64
import json
import re
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidTag
from fastapi.testclient import TestClient

from app.backup import backup_database
from app.config import Settings
from app.crypto import ApiKeyCipher
from app.db import Database
from app.main import create_app
from app.rotate_key import rotate_master_key

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKUP_NAME_PATTERN = re.compile(r"^arr-orchestrator-\d{8}T\d{6}\d{6}Z\.db$")


def _write_key(path: Path, raw_byte: bytes) -> Path:
    path.write_text(base64.b64encode(raw_byte * 32).decode(), encoding="utf-8")
    return path


def _seed_encrypted_database(
    tmp_path: Path, key_path: Path
) -> tuple[Path, dict[str, str]]:
    db_path = tmp_path / "arr-orchestrator.db"
    create_app(Settings(db_path, key_path, (), "bootstrap-password"))
    database = Database(db_path)
    cipher = ApiKeyCipher.from_file(key_path)
    now = "2026-11-23T00:00:00+00:00"

    secrets_map = {
        "inst-1": "radarr-secret-key-1",
        "inst-2": "sonarr-secret-key-2",
        "prowlarr": "prowlarr-secret-key",
        "req-1": '{"version":1,"download_url":"https://indexer.example/dl/1"}',
        "req-2": '{"version":1,"magnet_url":"magnet:?xt=urn:btih:abcdef"}',
    }

    database.insert_instance(
        {
            "instance_id": "inst-1",
            "connector_id": "radarr",
            "alias": "Movies",
            "alias_normalized": "movies",
            "base_url": "http://127.0.0.1:7878",
            "api_key_encrypted": cipher.encrypt("inst-1", secrets_map["inst-1"]),
            "enabled": 1,
            "created_at": now,
            "updated_at": now,
        }
    )
    database.insert_instance(
        {
            "instance_id": "inst-2",
            "connector_id": "sonarr",
            "alias": "Series",
            "alias_normalized": "series",
            "base_url": "http://127.0.0.1:8989",
            "api_key_encrypted": cipher.encrypt("inst-2", secrets_map["inst-2"]),
            "enabled": 1,
            "created_at": now,
            "updated_at": now,
        }
    )
    database.upsert_prowlarr_settings(
        "http://127.0.0.1:9696",
        cipher.encrypt_prowlarr(secrets_map["prowlarr"]),
        ["base_url", "api_key"],
    )
    for request_id, payload_encrypted, state in (
        ("req-1", cipher.encrypt_submission("req-1", secrets_map["req-1"]), "READY"),
        (
            "req-2",
            cipher.encrypt_submission("req-2", secrets_map["req-2"]),
            "SUBMISSION_UNKNOWN",
        ),
        ("req-cleared", None, "SUBMITTED"),
    ):
        database.insert_submission_job(
            {
                "request_id": request_id,
                "route": "direct",
                "state": state,
                "stage": "PUSH_RELEASE",
                "instance_id": None,
                "candidate_title": f"Release.{request_id}",
                "release_fingerprint": f"fp-{request_id}",
                "payload_encrypted": payload_encrypted,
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

    return db_path, secrets_map


def test_backup_database_creates_private_verified_copy_and_prunes_retention(tmp_path):
    key_path = _write_key(tmp_path / "master.key", b"a")
    db_path, secrets_map = _seed_encrypted_database(tmp_path, key_path)
    backup_dir = tmp_path / "backups"

    unrelated = tmp_path / "keep.txt"
    backup_path = backup_database(db_path, backup_dir)

    assert stat.S_IMODE(backup_dir.stat().st_mode) == 0o700
    assert BACKUP_NAME_PATTERN.fullmatch(backup_path.name) is not None
    assert stat.S_IMODE(backup_path.stat().st_mode) == 0o600
    assert not unrelated.exists()

    # Keep an unrelated file inside backup_dir to verify pruning only removes backup files
    note_file = backup_dir / "README.txt"
    note_file.write_text("keep", encoding="utf-8")

    # Verify backup integrity and full data restoration
    restored_path = tmp_path / "restored.db"
    restored_path.write_bytes(backup_path.read_bytes())
    with sqlite3.connect(restored_path) as connection:
        integrity = connection.execute("PRAGMA integrity_check").fetchone()
    assert integrity == ("ok",)

    create_app(Settings(restored_path, key_path, (), None))
    cipher = ApiKeyCipher.from_file(key_path)
    restored_db = Database(restored_path)
    assert (
        cipher.decrypt("inst-1", restored_db.instance("inst-1")["api_key_encrypted"])
        == secrets_map["inst-1"]
    )
    assert (
        cipher.decrypt_prowlarr(restored_db.prowlarr_settings()["api_key_encrypted"])
        == secrets_map["prowlarr"]
    )
    assert (
        cipher.decrypt_submission(
            "req-1", restored_db.submission_job("req-1")["payload_encrypted"]
        )
        == secrets_map["req-1"]
    )

    # Create 9 more backups (10 total) and verify retention keeps the newest 7
    created = [backup_path]
    for _ in range(9):
        created.append(backup_database(db_path, backup_dir, retain=7))

    remaining = sorted(p.name for p in backup_dir.glob("arr-orchestrator-*.db"))
    assert len(remaining) == 7
    assert remaining == sorted(p.name for p in created[-7:])
    assert note_file.is_file()


def test_backup_database_rejects_missing_database_and_invalid_retain(tmp_path):
    backup_dir = tmp_path / "backups"
    missing_db = tmp_path / "missing.db"
    with pytest.raises(ValueError, match="database"):
        backup_database(missing_db, backup_dir)

    existing_db = tmp_path / "exists.db"
    sqlite3.connect(existing_db).close()
    for bad_retain in (0, -3, False):
        with pytest.raises(ValueError, match="retention"):
            backup_database(existing_db, backup_dir, retain=bad_retain)


def test_rotate_master_key_end_to_end_across_all_encrypted_tables(tmp_path):
    old_key = _write_key(tmp_path / "old.key", b"a")
    new_key = _write_key(tmp_path / "new.key", b"b")
    db_path, secrets_map = _seed_encrypted_database(tmp_path, old_key)
    backup_dir = tmp_path / "rotation-backups"

    database = Database(db_path)
    before_inst_1 = database.instance("inst-1")["api_key_encrypted"]
    before_prowlarr = database.prowlarr_settings()["api_key_encrypted"]
    before_sub_1 = database.submission_job("req-1")["payload_encrypted"]

    counts = rotate_master_key(db_path, old_key, new_key, backup_dir)

    assert counts == {"instances": 2, "prowlarr": 1, "submissions": 2}

    backups = list(backup_dir.glob("arr-orchestrator-*.db"))
    assert len(backups) == 1
    assert stat.S_IMODE(backups[0].stat().st_mode) == 0o600
    # Pre-rotation backup must still decrypt with the old key
    create_app(Settings(backups[0], old_key, (), None))

    # Startup must succeed with the new key and fail with the old key
    create_app(Settings(db_path, new_key, (), None))
    with pytest.raises(ValueError, match="decrypt existing stored data"):
        create_app(Settings(db_path, old_key, (), None))

    new_cipher = ApiKeyCipher.from_file(new_key)
    after_inst_1 = database.instance("inst-1")["api_key_encrypted"]
    after_inst_2 = database.instance("inst-2")["api_key_encrypted"]
    after_prowlarr = database.prowlarr_settings()["api_key_encrypted"]
    after_sub_1 = database.submission_job("req-1")["payload_encrypted"]
    after_sub_2 = database.submission_job("req-2")["payload_encrypted"]

    assert after_inst_1 != before_inst_1
    assert after_prowlarr != before_prowlarr
    assert after_sub_1 != before_sub_1
    assert new_cipher.decrypt("inst-1", after_inst_1) == secrets_map["inst-1"]
    assert new_cipher.decrypt("inst-2", after_inst_2) == secrets_map["inst-2"]
    assert new_cipher.decrypt_prowlarr(after_prowlarr) == secrets_map["prowlarr"]
    assert new_cipher.decrypt_submission("req-1", after_sub_1) == secrets_map["req-1"]
    assert new_cipher.decrypt_submission("req-2", after_sub_2) == secrets_map["req-2"]
    assert database.submission_job("req-cleared")["payload_encrypted"] is None

    with sqlite3.connect(db_path) as connection:
        connection.row_factory = sqlite3.Row
        audit_rows = connection.execute(
            "SELECT event_type, target_type, target_id, outcome, safe_details_json "
            "FROM audit_events WHERE event_type = 'MASTER_KEY_ROTATED'"
        ).fetchall()

    assert len(audit_rows) == 1
    audit = audit_rows[0]
    assert audit["target_type"] == "SYSTEM"
    assert audit["target_id"] == "master_key"
    assert audit["outcome"] == "SUCCEEDED"
    assert json.loads(audit["safe_details_json"]) == {
        "instances": 2,
        "prowlarr": 1,
        "submissions": 2,
    }
    for secret in secrets_map.values():
        assert secret not in audit["safe_details_json"]


def test_rotate_master_key_rejects_invalid_inputs(tmp_path):
    old_key = _write_key(tmp_path / "old.key", b"a")
    duplicate_key = _write_key(tmp_path / "dup.key", b"a")
    new_key = _write_key(tmp_path / "new.key", b"b")
    bad_key = tmp_path / "bad.key"
    bad_key.write_text("not-valid-base64", encoding="utf-8")
    backup_dir = tmp_path / "backups"

    with pytest.raises(ValueError, match="database"):
        rotate_master_key(tmp_path / "missing.db", old_key, new_key, backup_dir)

    db_path, _ = _seed_encrypted_database(tmp_path, old_key)
    with pytest.raises(ValueError, match="different"):
        rotate_master_key(db_path, old_key, duplicate_key, backup_dir)
    with pytest.raises(ValueError, match="master key"):
        rotate_master_key(db_path, bad_key, new_key, backup_dir)
    with pytest.raises(ValueError, match="master key"):
        rotate_master_key(db_path, old_key, tmp_path / "missing.key", backup_dir)


@pytest.mark.parametrize("failure_mode", ["invalid_tag", "plaintext_mismatch"])
def test_rotate_master_key_rolls_back_on_mid_rotation_verification_failure(
    tmp_path, monkeypatch, failure_mode
):
    old_key = _write_key(tmp_path / "old.key", b"a")
    new_key = _write_key(tmp_path / "new.key", b"b")
    db_path, secrets_map = _seed_encrypted_database(tmp_path, old_key)
    backup_dir = tmp_path / "backups"

    original_decrypt_submission = ApiKeyCipher.decrypt_submission
    call_count = {"count": 0}

    def failing_decrypt_submission(
        self: ApiKeyCipher, request_id: str, envelope_text: str
    ) -> str:
        call_count["count"] += 1
        # Calls 1..2 decrypt the two submission rows with old_cipher; fail on call 3 during verification
        if call_count["count"] == 3:
            if failure_mode == "invalid_tag":
                raise InvalidTag("simulated verification failure")
            return '{"version":1,"tampered":true}'
        return original_decrypt_submission(self, request_id, envelope_text)

    monkeypatch.setattr(ApiKeyCipher, "decrypt_submission", failing_decrypt_submission)

    with pytest.raises(ValueError, match="verification failed"):
        rotate_master_key(db_path, old_key, new_key, backup_dir)

    monkeypatch.undo()

    # Every table must still decrypt with the old key and fail with the new key
    create_app(Settings(db_path, old_key, (), None))
    with pytest.raises(ValueError, match="decrypt existing stored data"):
        create_app(Settings(db_path, new_key, (), None))

    old_cipher = ApiKeyCipher.from_file(old_key)
    database = Database(db_path)
    assert (
        old_cipher.decrypt("inst-1", database.instance("inst-1")["api_key_encrypted"])
        == secrets_map["inst-1"]
    )
    assert (
        old_cipher.decrypt("inst-2", database.instance("inst-2")["api_key_encrypted"])
        == secrets_map["inst-2"]
    )
    assert (
        old_cipher.decrypt_prowlarr(database.prowlarr_settings()["api_key_encrypted"])
        == secrets_map["prowlarr"]
    )
    assert (
        old_cipher.decrypt_submission(
            "req-1", database.submission_job("req-1")["payload_encrypted"]
        )
        == secrets_map["req-1"]
    )
    assert (
        old_cipher.decrypt_submission(
            "req-2", database.submission_job("req-2")["payload_encrypted"]
        )
        == secrets_map["req-2"]
    )

    with sqlite3.connect(db_path) as connection:
        audit_count = connection.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type = 'MASTER_KEY_ROTATED'"
        ).fetchone()[0]
    assert audit_count == 0


def test_backup_and_rotate_key_cli_entrypoints_via_subprocess(tmp_path):
    old_key = _write_key(tmp_path / "old.key", b"c")
    new_key = _write_key(tmp_path / "new.key", b"d")
    db_path, secrets_map = _seed_encrypted_database(tmp_path, old_key)
    backup_dir = tmp_path / "cli-backups"

    backup_result = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.backup",
            "--database",
            str(db_path),
            "--backup-dir",
            str(backup_dir),
            "--retain",
            "2",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    created_backup = Path(backup_result.stdout.strip())
    assert created_backup.is_file()
    assert created_backup.parent == backup_dir
    assert stat.S_IMODE(created_backup.stat().st_mode) == 0o600

    rotate_backup_dir = tmp_path / "cli-rotate-backups"
    rotate_result = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.rotate_key",
            "--database",
            str(db_path),
            "--old-key-file",
            str(old_key),
            "--new-key-file",
            str(new_key),
            "--backup-dir",
            str(rotate_backup_dir),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "instances=2" in rotate_result.stdout
    assert "prowlarr=1" in rotate_result.stdout
    assert "submissions=2" in rotate_result.stdout
    for secret in secrets_map.values():
        assert secret not in rotate_result.stdout
        assert secret not in rotate_result.stderr

    assert len(list(rotate_backup_dir.glob("arr-orchestrator-*.db"))) == 1
    create_app(Settings(db_path, new_key, (), None))
    with pytest.raises(ValueError, match="decrypt existing stored data"):
        create_app(Settings(db_path, old_key, (), None))


def test_initial_admin_password_file_bootstrap_and_validation(tmp_path, monkeypatch):
    key_path = _write_key(tmp_path / "master.key", b"e")
    db_path = tmp_path / "bootstrap.db"
    password_file = tmp_path / "admin-password.secret"
    password_file.write_text("  file-bootstrap-secret  \r\n", encoding="utf-8")

    monkeypatch.setenv("ARR_DATABASE_PATH", str(db_path))
    monkeypatch.setenv("ARR_MASTER_KEY_FILE", str(key_path))
    monkeypatch.delenv("ARR_INITIAL_ADMIN_PASSWORD", raising=False)
    monkeypatch.setenv("ARR_INITIAL_ADMIN_PASSWORD_FILE", str(password_file))

    settings = Settings.from_environment()
    assert settings.initial_admin_password == "  file-bootstrap-secret  "

    app = create_app(settings)
    with TestClient(app, base_url="https://testserver") as client:
        response = client.post(
            "/api/v1/auth/login", json={"password": "  file-bootstrap-secret  "}
        )
        assert response.status_code == 200

    # Empty direct variable does not conflict with password file
    monkeypatch.setenv("ARR_INITIAL_ADMIN_PASSWORD", "")
    assert (
        Settings.from_environment().initial_admin_password
        == "  file-bootstrap-secret  "
    )

    # Dual non-empty variables must be rejected
    monkeypatch.setenv("ARR_INITIAL_ADMIN_PASSWORD", "inline-secret")
    with pytest.raises(ValueError, match="ARR_INITIAL_ADMIN_PASSWORD_FILE"):
        Settings.from_environment()

    # Missing file must be rejected
    monkeypatch.delenv("ARR_INITIAL_ADMIN_PASSWORD", raising=False)
    monkeypatch.setenv(
        "ARR_INITIAL_ADMIN_PASSWORD_FILE", str(tmp_path / "missing.secret")
    )
    with pytest.raises(ValueError, match="password file"):
        Settings.from_environment()

    # Empty (newline-only) file must be rejected
    empty_file = tmp_path / "empty.secret"
    empty_file.write_text("\r\n", encoding="utf-8")
    monkeypatch.setenv("ARR_INITIAL_ADMIN_PASSWORD_FILE", str(empty_file))
    with pytest.raises(ValueError, match="empty"):
        Settings.from_environment()

    # Empty ARR_INITIAL_ADMIN_PASSWORD_FILE env var must be rejected
    monkeypatch.setenv("ARR_INITIAL_ADMIN_PASSWORD_FILE", "")
    with pytest.raises(ValueError, match="empty"):
        Settings.from_environment()

    # Inline password plus empty ARR_INITIAL_ADMIN_PASSWORD_FILE must fail dual-source check
    monkeypatch.setenv("ARR_INITIAL_ADMIN_PASSWORD", "inline-secret")
    with pytest.raises(ValueError, match="ARR_INITIAL_ADMIN_PASSWORD_FILE"):
        Settings.from_environment()


def test_backup_pruning_ignores_manual_files_and_symlinks(tmp_path):
    key_path = _write_key(tmp_path / "master.key", b"f")
    db_path, _ = _seed_encrypted_database(tmp_path, key_path)
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(mode=0o700)

    manual_file = backup_dir / "arr-orchestrator-0-baseline.db"
    manual_file.write_bytes(b"manual-backup")
    symlink_target = tmp_path / "external.db"
    symlink_target.write_bytes(b"symlink-target")
    symlink_backup = backup_dir / "arr-orchestrator-20200101T000000000000Z.db"
    symlink_backup.symlink_to(symlink_target)

    created = [backup_database(db_path, backup_dir, retain=2) for _ in range(3)]

    assert manual_file.is_file()
    assert symlink_backup.is_symlink()
    assert not created[0].exists()
    assert created[1].is_file()
    assert created[2].is_file()
