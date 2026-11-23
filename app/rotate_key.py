from __future__ import annotations

import argparse
import base64
import hmac
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from cryptography.exceptions import InvalidTag

from app.backup import backup_database
from app.crypto import ApiKeyCipher


def rotate_master_key(
    database_path: Path,
    old_key_path: Path,
    new_key_path: Path,
    backup_dir: Path,
) -> dict[str, int]:
    if not database_path.is_file():
        raise ValueError("The database does not exist.")

    old_cipher, old_key_bytes = _load_master_key(old_key_path)
    new_cipher, new_key_bytes = _load_master_key(new_key_path)
    if hmac.compare_digest(old_key_bytes, new_key_bytes):
        raise ValueError("The old and new master keys must be different.")

    backup_database(database_path, backup_dir)

    with closing(sqlite3.connect(database_path, isolation_level=None)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA busy_timeout = 5000")

        connection.execute("BEGIN IMMEDIATE")
        try:
            instance_rows = connection.execute(
                "SELECT instance_id, api_key_encrypted FROM arr_instances"
            ).fetchall()
            prowlarr_row = connection.execute(
                "SELECT api_key_encrypted FROM prowlarr_settings WHERE settings_id = 1"
            ).fetchone()
            submission_rows = connection.execute(
                "SELECT request_id, payload_encrypted FROM submission_jobs "
                "WHERE payload_encrypted IS NOT NULL"
            ).fetchall()

            try:
                decrypted_instances = [
                    (
                        str(row["instance_id"]),
                        old_cipher.decrypt(
                            str(row["instance_id"]), str(row["api_key_encrypted"])
                        ),
                    )
                    for row in instance_rows
                ]
                decrypted_prowlarr = (
                    old_cipher.decrypt_prowlarr(str(prowlarr_row["api_key_encrypted"]))
                    if prowlarr_row is not None
                    else None
                )
                decrypted_submissions = [
                    (
                        str(row["request_id"]),
                        old_cipher.decrypt_submission(
                            str(row["request_id"]), str(row["payload_encrypted"])
                        ),
                    )
                    for row in submission_rows
                ]
            except (InvalidTag, KeyError, TypeError, ValueError) as error:
                raise ValueError(
                    "The old master key cannot decrypt existing stored data."
                ) from error

            now = datetime.now(UTC).isoformat()
            counts = {
                "instances": len(decrypted_instances),
                "prowlarr": 1 if decrypted_prowlarr is not None else 0,
                "submissions": len(decrypted_submissions),
            }

            for instance_id, plaintext in decrypted_instances:
                new_envelope = new_cipher.encrypt(instance_id, plaintext)
                cursor = connection.execute(
                    "UPDATE arr_instances SET api_key_encrypted = ?, updated_at = ? "
                    "WHERE instance_id = ?",
                    (new_envelope, now, instance_id),
                )
                if cursor.rowcount != 1:
                    raise ValueError(
                        "An ARR instance row could not be updated during rotation."
                    )

            if decrypted_prowlarr is not None:
                new_envelope = new_cipher.encrypt_prowlarr(decrypted_prowlarr)
                cursor = connection.execute(
                    "UPDATE prowlarr_settings SET api_key_encrypted = ?, updated_at = ? "
                    "WHERE settings_id = 1",
                    (new_envelope, now),
                )
                if cursor.rowcount != 1:
                    raise ValueError(
                        "The Prowlarr settings row could not be updated during rotation."
                    )

            for request_id, plaintext in decrypted_submissions:
                new_envelope = new_cipher.encrypt_submission(request_id, plaintext)
                cursor = connection.execute(
                    "UPDATE submission_jobs SET payload_encrypted = ?, updated_at = ? "
                    "WHERE request_id = ?",
                    (new_envelope, now, request_id),
                )
                if cursor.rowcount != 1:
                    raise ValueError(
                        "A submission job row could not be updated during rotation."
                    )

            _verify_rotated_rows(
                connection,
                new_cipher,
                decrypted_instances,
                decrypted_prowlarr,
                decrypted_submissions,
            )

            connection.execute(
                """
                INSERT INTO audit_events(
                    event_id, event_type, request_id, target_type, target_id,
                    outcome, safe_details_json, created_at
                ) VALUES(?, 'MASTER_KEY_ROTATED', NULL, 'SYSTEM', 'master_key', 'SUCCEEDED', ?, ?)
                """,
                (
                    str(uuid4()),
                    json.dumps(counts, separators=(",", ":"), sort_keys=True),
                    now,
                ),
            )
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise

    return counts


def _load_master_key(path: Path) -> tuple[ApiKeyCipher, bytes]:
    try:
        key_bytes = base64.b64decode(path.read_text().strip(), validate=True)
    except (OSError, ValueError) as error:
        raise ValueError("The master key file is invalid.") from error
    return ApiKeyCipher(key_bytes), key_bytes


def _verify_rotated_rows(
    connection: sqlite3.Connection,
    new_cipher: ApiKeyCipher,
    decrypted_instances: list[tuple[str, str]],
    decrypted_prowlarr: str | None,
    decrypted_submissions: list[tuple[str, str]],
) -> None:
    try:
        for instance_id, expected in decrypted_instances:
            row = connection.execute(
                "SELECT api_key_encrypted FROM arr_instances WHERE instance_id = ?",
                (instance_id,),
            ).fetchone()
            if (
                row is None
                or new_cipher.decrypt(instance_id, str(row["api_key_encrypted"]))
                != expected
            ):
                raise ValueError("Rotated ARR instance verification failed.")

        if decrypted_prowlarr is not None:
            row = connection.execute(
                "SELECT api_key_encrypted FROM prowlarr_settings WHERE settings_id = 1"
            ).fetchone()
            if (
                row is None
                or new_cipher.decrypt_prowlarr(str(row["api_key_encrypted"]))
                != decrypted_prowlarr
            ):
                raise ValueError("Rotated Prowlarr verification failed.")

        for request_id, expected in decrypted_submissions:
            row = connection.execute(
                "SELECT payload_encrypted FROM submission_jobs WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if (
                row is None
                or row["payload_encrypted"] is None
                or new_cipher.decrypt_submission(
                    request_id, str(row["payload_encrypted"])
                )
                != expected
            ):
                raise ValueError("Rotated submission verification failed.")
    except (InvalidTag, KeyError, TypeError, ValueError) as error:
        raise ValueError("Rotated envelope verification failed.") from error


def main() -> None:
    parser = argparse.ArgumentParser(description="Rotate the application master key.")
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--old-key-file", type=Path, required=True)
    parser.add_argument("--new-key-file", type=Path, required=True)
    parser.add_argument("--backup-dir", type=Path, required=True)
    arguments = parser.parse_args()
    counts = rotate_master_key(
        arguments.database,
        arguments.old_key_file,
        arguments.new_key_file,
        arguments.backup_dir,
    )
    print(
        "Rotated master key "
        f"(instances={counts['instances']}, "
        f"prowlarr={counts['prowlarr']}, "
        f"submissions={counts['submissions']})."
    )


if __name__ == "__main__":
    main()
