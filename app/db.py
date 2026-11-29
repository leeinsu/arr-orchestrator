from __future__ import annotations

import base64
import json
import re
import secrets
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.connectors import CONNECTORS


class Database:
    def __init__(self, path: Path):
        self.path = path

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    def initialize(self) -> None:
        migrations_dir = Path(__file__).resolve().parent.parent / "migrations"
        migrations: dict[int, Path] = {}
        for path in migrations_dir.glob("*.sql"):
            match = re.fullmatch(r"(\d{4})_[a-z0-9_]+\.sql", path.name)
            if match is None:
                raise ValueError(f"Invalid migration name: {path.name}")
            version = int(match.group(1))
            if version in migrations:
                raise ValueError(f"Duplicate migration version: {version}")
            migrations[version] = path

        now = _now()
        with self.connect() as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                "version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
            )
            applied = {
                row["version"]
                for row in connection.execute("SELECT version FROM schema_migrations")
            }
            for version, path in sorted(migrations.items()):
                if version in applied:
                    continue
                script = (
                    "BEGIN IMMEDIATE;\n"
                    f"{path.read_text()}\n"
                    "INSERT INTO schema_migrations(version, applied_at) "
                    f"VALUES({version}, '{now}');\n"
                    "COMMIT;"
                )
                connection.executescript(script)
            connection.executemany(
                "INSERT OR IGNORE INTO connector_settings(connector_id, enabled, updated_at) VALUES(?, 1, ?)",
                ((connector.connector_id, now) for connector in CONNECTORS),
            )

    def administrator(self) -> sqlite3.Row | None:
        with self.connect() as connection:
            return connection.execute(
                "SELECT password_hash, auth_revision FROM administrators WHERE administrator_id = 1"
            ).fetchone()

    def create_administrator(self, password_hash: str) -> None:
        now = _now()
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO administrators(
                    administrator_id, password_hash, auth_revision, created_at, updated_at
                ) VALUES(1, ?, 1, ?, ?)
                """,
                (password_hash, now, now),
            )

    def replace_administrator_password(
        self, password_hash: str, *, event_type: str = "PASSWORD_RESET"
    ) -> None:
        if event_type not in {"PASSWORD_RESET", "PASSWORD_CHANGED"}:
            raise ValueError("The password audit event type is invalid.")
        with self.connect() as connection:
            cursor = connection.execute(
                """
                UPDATE administrators
                SET password_hash = ?, auth_revision = auth_revision + 1, updated_at = ?
                WHERE administrator_id = 1
                """,
                (password_hash, _now()),
            )
            if cursor.rowcount != 1:
                raise ValueError("The administrator does not exist.")
            self._add_audit_event(
                connection,
                event_type,
                "ADMIN",
                "admin",
                {},
            )

    def add_auth_audit_event(self, event_id: str, event_type: str, client_address: str) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO auth_audit_events(event_id, event_type, client_address, created_at)
                VALUES(?, ?, ?, ?)
                """,
                (event_id, event_type, client_address, _now()),
            )

    def ensure_administrator_passkey_user_id(self) -> str:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT passkey_user_id FROM administrators WHERE administrator_id = 1"
            ).fetchone()
            if row is None:
                raise ValueError("The administrator does not exist.")
            existing = row["passkey_user_id"]
            if isinstance(existing, str) and existing:
                return existing
            generated = (
                base64.urlsafe_b64encode(secrets.token_bytes(32))
                .rstrip(b"=")
                .decode("ascii")
            )
            connection.execute(
                """
                UPDATE administrators
                SET passkey_user_id = ?, updated_at = ?
                WHERE administrator_id = 1
                """,
                (generated, _now()),
            )
            return generated

    def list_passkey_credentials(self) -> list[sqlite3.Row]:
        with self.connect() as connection:
            return connection.execute(
                """
                SELECT credential_id, public_key_b64, sign_count,
                       credential_device_type, credential_backed_up,
                       aaguid, name, transports_json, created_at, last_used_at
                FROM passkey_credentials
                WHERE administrator_id = 1
                ORDER BY created_at DESC, credential_id
                """
            ).fetchall()

    def passkey_credential(self, credential_id: str) -> sqlite3.Row | None:
        with self.connect() as connection:
            return connection.execute(
                """
                SELECT credential_id, public_key_b64, sign_count,
                       credential_device_type, credential_backed_up,
                       aaguid, name, transports_json, created_at, last_used_at
                FROM passkey_credentials
                WHERE administrator_id = 1 AND credential_id = ?
                """,
                (credential_id,),
            ).fetchone()

    def insert_passkey_credential(self, values: dict[str, Any]) -> sqlite3.Row:
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO passkey_credentials(
                    credential_id, administrator_id, public_key_b64, sign_count,
                    credential_device_type, credential_backed_up, aaguid, name,
                    transports_json, created_at, last_used_at
                ) VALUES(
                    :credential_id, 1, :public_key_b64, :sign_count,
                    :credential_device_type, :credential_backed_up, :aaguid, :name,
                    :transports_json, :created_at, :last_used_at
                )
                """,
                values,
            )
            self._add_audit_event(
                connection,
                "PASSKEY_REGISTERED",
                "ADMIN",
                str(values["credential_id"]),
                {"name": str(values["name"])},
            )
            return connection.execute(
                """
                SELECT credential_id, public_key_b64, sign_count,
                       credential_device_type, credential_backed_up,
                       aaguid, name, transports_json, created_at, last_used_at
                FROM passkey_credentials
                WHERE credential_id = ?
                """,
                (values["credential_id"],),
            ).fetchone()

    def update_passkey_usage(
        self,
        credential_id: str,
        sign_count: int,
        backed_up: bool,
        last_used_at: str,
    ) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE passkey_credentials
                SET sign_count = ?, credential_backed_up = ?, last_used_at = ?
                WHERE administrator_id = 1 AND credential_id = ?
                """,
                (sign_count, int(backed_up), last_used_at, credential_id),
            )

    def rename_passkey_credential(
        self, credential_id: str, name: str
    ) -> sqlite3.Row | None:
        with self.connect() as connection:
            cursor = connection.execute(
                """
                UPDATE passkey_credentials
                SET name = ?
                WHERE administrator_id = 1 AND credential_id = ?
                """,
                (name, credential_id),
            )
            if cursor.rowcount != 1:
                return None
            self._add_audit_event(
                connection,
                "PASSKEY_RENAMED",
                "ADMIN",
                credential_id,
                {"name": name},
            )
            return connection.execute(
                """
                SELECT credential_id, public_key_b64, sign_count,
                       credential_device_type, credential_backed_up,
                       aaguid, name, transports_json, created_at, last_used_at
                FROM passkey_credentials
                WHERE administrator_id = 1 AND credential_id = ?
                """,
                (credential_id,),
            ).fetchone()

    def delete_passkey_credential(self, credential_id: str) -> bool:
        with self.connect() as connection:
            cursor = connection.execute(
                """
                DELETE FROM passkey_credentials
                WHERE administrator_id = 1 AND credential_id = ?
                """,
                (credential_id,),
            )
            if cursor.rowcount != 1:
                return False
            self._add_audit_event(
                connection,
                "PASSKEY_DELETED",
                "ADMIN",
                credential_id,
                {},
            )
            return True

    def connector_states(self) -> dict[str, bool]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT connector_id, enabled FROM connector_settings"
            ).fetchall()
        return {row["connector_id"]: bool(row["enabled"]) for row in rows}

    def insert_instance(self, values: dict[str, Any]) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO arr_instances(
                    instance_id, connector_id, alias, alias_normalized, base_url,
                    api_key_encrypted, enabled, created_at, updated_at
                ) VALUES(
                    :instance_id, :connector_id, :alias, :alias_normalized, :base_url,
                    :api_key_encrypted, :enabled, :created_at, :updated_at
                )
                """,
                values,
            )
            self._add_audit_event(
                connection,
                "ARR_INSTANCE_CREATED",
                "ARR_INSTANCE",
                str(values["instance_id"]),
                {"changed_fields": ["alias", "base_url", "api_key", "enabled"]},
            )

    def list_instances(self) -> list[sqlite3.Row]:
        with self.connect() as connection:
            return connection.execute(
                """
                SELECT instance_id, connector_id, alias, base_url, enabled
                FROM arr_instances
                ORDER BY created_at, instance_id
                """
            ).fetchall()

    def instance(self, instance_id: str) -> sqlite3.Row | None:
        with self.connect() as connection:
            return connection.execute(
                "SELECT * FROM arr_instances WHERE instance_id = ?", (instance_id,)
            ).fetchone()

    def submission_job(self, request_id: str) -> sqlite3.Row | None:
        with self.connect() as connection:
            return connection.execute(
                "SELECT * FROM submission_jobs WHERE request_id = ?", (request_id,)
            ).fetchone()

    def list_submission_jobs(self) -> list[sqlite3.Row]:
        with self.connect() as connection:
            return connection.execute(
                "SELECT * FROM submission_jobs ORDER BY created_at DESC, request_id"
            ).fetchall()

    def insert_submission_job(self, values: dict[str, Any]) -> sqlite3.Row:
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO submission_jobs(
                    request_id, route, state, stage, instance_id, candidate_title,
                    release_fingerprint, payload_encrypted, attempt_count,
                    next_attempt_at, lease_owner, lease_expires_at, parent_request_id,
                    external_reference, last_error_code, created_at, updated_at
                ) VALUES(
                    :request_id, :route, :state, :stage, :instance_id, :candidate_title,
                    :release_fingerprint, :payload_encrypted, :attempt_count,
                    :next_attempt_at, :lease_owner, :lease_expires_at, :parent_request_id,
                    :external_reference, :last_error_code, :created_at, :updated_at
                )
                """,
                values,
            )
            self._add_audit_event(
                connection,
                (
                    "MANAGED_SUBMISSION_QUEUED"
                    if values["route"] == "managed"
                    else "SUBMISSION_QUEUED"
                ),
                "ARR_INSTANCE" if values["instance_id"] else "PROWLARR",
                str(values["instance_id"] or "1"),
                {"route": values["route"], "state": "READY"},
                request_id=str(values["request_id"]),
            )
            return connection.execute(
                "SELECT * FROM submission_jobs WHERE request_id = ?",
                (values["request_id"],),
            ).fetchone()

    def insert_fallback_submission_job(
        self,
        values: dict[str, Any],
        parent_request_id: str,
        parent_payload_encrypted: str | None,
        allowed_error_codes: frozenset[str],
    ) -> sqlite3.Row | None:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            parent = connection.execute(
                "SELECT state, last_error_code FROM submission_jobs WHERE request_id = ?",
                (parent_request_id,),
            ).fetchone()
            if (
                parent is None
                or parent["state"] != "FAILED"
                or parent["last_error_code"] not in allowed_error_codes
            ):
                return None
            connection.execute(
                """
                INSERT INTO submission_jobs(
                    request_id, route, state, stage, instance_id, candidate_title,
                    release_fingerprint, payload_encrypted, attempt_count,
                    next_attempt_at, lease_owner, lease_expires_at, parent_request_id,
                    external_reference, last_error_code, created_at, updated_at
                ) VALUES(
                    :request_id, :route, :state, :stage, :instance_id, :candidate_title,
                    :release_fingerprint, :payload_encrypted, :attempt_count,
                    :next_attempt_at, :lease_owner, :lease_expires_at, :parent_request_id,
                    :external_reference, :last_error_code, :created_at, :updated_at
                )
                """,
                values,
            )
            connection.execute(
                "UPDATE submission_jobs SET payload_encrypted = ?, updated_at = ? "
                "WHERE request_id = ?",
                (parent_payload_encrypted, _now(), parent_request_id),
            )
            self._add_audit_event(
                connection,
                "SUBMISSION_QUEUED",
                "PROWLARR",
                "1",
                {"route": "fallback", "state": "READY"},
                request_id=str(values["request_id"]),
            )
            return connection.execute(
                "SELECT * FROM submission_jobs WHERE request_id = ?",
                (values["request_id"],),
            ).fetchone()

    def cancel_submission_job(
        self, request_id: str, payload_encrypted: str | None
    ) -> sqlite3.Row | None:
        return self._resolve_submission_job(
            request_id,
            frozenset({"READY", "RETRY_WAIT", "SUBMISSION_UNKNOWN"}),
            "CANCELLED",
            payload_encrypted,
            "SUBMISSION_CANCELLED",
        )

    def manually_submit_submission_job(
        self, request_id: str, payload_encrypted: str | None
    ) -> sqlite3.Row | None:
        return self._resolve_submission_job(
            request_id,
            frozenset({"SUBMISSION_UNKNOWN"}),
            "SUBMITTED",
            payload_encrypted,
            "SUBMISSION_MANUALLY_MARKED_SUBMITTED",
        )

    def _resolve_submission_job(
        self,
        request_id: str,
        eligible_states: frozenset[str],
        state: str,
        payload_encrypted: str | None,
        event_type: str,
    ) -> sqlite3.Row | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT route, instance_id, stage, attempt_count FROM submission_jobs "
                "WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if row is None:
                return None
            placeholders = ",".join("?" for _ in eligible_states)
            cursor = connection.execute(
                f"UPDATE submission_jobs SET state = ?, payload_encrypted = ?, "
                "next_attempt_at = NULL, lease_owner = NULL, lease_expires_at = NULL, "
                "updated_at = ? WHERE request_id = ? "
                f"AND state IN ({placeholders})",
                (state, payload_encrypted, _now(), request_id, *eligible_states),
            )
            if cursor.rowcount != 1:
                return None
            self._add_audit_event(
                connection,
                event_type,
                "ARR_INSTANCE" if row["instance_id"] else "PROWLARR",
                str(row["instance_id"] or "1"),
                _submission_details(state, str(row["stage"]), int(row["attempt_count"])),
                request_id=request_id,
            )
            return connection.execute(
                "SELECT * FROM submission_jobs WHERE request_id = ?", (request_id,)
            ).fetchone()

    def recover_submission_jobs(self, now: str | None = None) -> dict[str, int]:
        recovered_at = now or _now()
        with self.connect() as connection:
            expired = connection.execute(
                """
                SELECT request_id, instance_id, stage, attempt_count FROM submission_jobs
                WHERE state = 'LEASED' AND lease_expires_at <= ?
                """,
                (recovered_at,),
            ).fetchall()
            interrupted = connection.execute(
                """
                SELECT request_id, instance_id, stage, attempt_count FROM submission_jobs
                WHERE state = 'SUBMITTING'
                """
            ).fetchall()
            connection.execute(
                """
                UPDATE submission_jobs
                SET state = 'READY', lease_owner = NULL, lease_expires_at = NULL,
                    next_attempt_at = NULL, updated_at = ?
                WHERE state = 'LEASED' AND lease_expires_at <= ?
                """,
                (recovered_at, recovered_at),
            )
            connection.execute(
                """
                UPDATE submission_jobs
                SET state = 'SUBMISSION_UNKNOWN', lease_owner = NULL,
                    lease_expires_at = NULL, next_attempt_at = NULL, updated_at = ?
                WHERE state = 'SUBMITTING'
                """,
                (recovered_at,),
            )
            for row in expired:
                target_type, target_id = _submission_target(row["instance_id"])
                self._add_audit_event(
                    connection,
                    "SUBMISSION_LEASE_RECOVERED",
                    target_type,
                    target_id,
                    _submission_details("READY", str(row["stage"]), int(row["attempt_count"])),
                    request_id=str(row["request_id"]),
                )
            for row in interrupted:
                target_type, target_id = _submission_target(row["instance_id"])
                self._add_audit_event(
                    connection,
                    "SUBMISSION_INTERRUPTED",
                    target_type,
                    target_id,
                    _submission_details(
                        "SUBMISSION_UNKNOWN", str(row["stage"]), int(row["attempt_count"])
                    ),
                    request_id=str(row["request_id"]),
                )
        return {"leased": len(expired), "submitting": len(interrupted)}

    def lease_submission_job(
        self,
        worker_id: str,
        lease_expires_at: str,
        now: str | None = None,
    ) -> sqlite3.Row | None:
        if not worker_id.strip() or not lease_expires_at.strip():
            raise ValueError("The lease requires a worker and expiry time.")
        leased_at = now or _now()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            expired = connection.execute(
                """
                SELECT request_id, instance_id, stage, attempt_count FROM submission_jobs
                WHERE state = 'LEASED' AND lease_expires_at <= ?
                """,
                (leased_at,),
            ).fetchall()
            connection.execute(
                """
                UPDATE submission_jobs
                SET state = 'READY', lease_owner = NULL, lease_expires_at = NULL,
                    next_attempt_at = NULL, updated_at = ?
                WHERE state = 'LEASED' AND lease_expires_at <= ?
                """,
                (leased_at, leased_at),
            )
            for expired_row in expired:
                target_type, target_id = _submission_target(expired_row["instance_id"])
                self._add_audit_event(
                    connection,
                    "SUBMISSION_LEASE_RECOVERED",
                    target_type,
                    target_id,
                    _submission_details(
                        "READY",
                        str(expired_row["stage"]),
                        int(expired_row["attempt_count"]),
                    ),
                    request_id=str(expired_row["request_id"]),
                )
            row = connection.execute(
                """
                SELECT * FROM submission_jobs
                WHERE attempt_count < 3
                  AND (
                    state = 'READY'
                    OR (state = 'RETRY_WAIT' AND next_attempt_at <= ?)
                  )
                ORDER BY created_at, request_id
                LIMIT 1
                """,
                (leased_at,),
            ).fetchone()
            if row is None:
                return None
            cursor = connection.execute(
                """
                UPDATE submission_jobs
                SET state = 'LEASED', lease_owner = ?, lease_expires_at = ?,
                    next_attempt_at = NULL, attempt_count = attempt_count + 1,
                    updated_at = ?
                WHERE request_id = ? AND state = ? AND attempt_count < 3
                """,
                (
                    worker_id,
                    lease_expires_at,
                    leased_at,
                    row["request_id"],
                    row["state"],
                ),
            )
            if cursor.rowcount != 1:
                return None
            target_type, target_id = _submission_target(row["instance_id"])
            self._add_audit_event(
                connection,
                "SUBMISSION_LEASED",
                target_type,
                target_id,
                _submission_details(
                    "LEASED", str(row["stage"]), int(row["attempt_count"]) + 1
                ),
                request_id=str(row["request_id"]),
            )
            return connection.execute(
                "SELECT * FROM submission_jobs WHERE request_id = ?",
                (row["request_id"],),
            ).fetchone()

    def advance_submission_job(
        self, request_id: str, worker_id: str, external_reference: int
    ) -> sqlite3.Row | None:
        if external_reference <= 0:
            raise ValueError("The ARR content identifier must be positive.")
        return self._transition_owned_submission_job(
            request_id,
            worker_id,
            "LEASED",
            "ENSURE_CONTENT",
            {
                "stage": "PUSH_RELEASE",
                "external_reference": str(external_reference),
                "last_error_code": None,
            },
            "SUBMISSION_CONTENT_READY",
        )

    def release_submission_job(
        self, request_id: str, worker_id: str
    ) -> sqlite3.Row | None:
        if not request_id.strip() or not worker_id.strip():
            raise ValueError("The release requires a request and worker.")
        with self.connect() as connection:
            row = connection.execute(
                "SELECT instance_id, stage, attempt_count FROM submission_jobs WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if row is None:
                return None
            cursor = connection.execute(
                """
                UPDATE submission_jobs
                SET state = 'READY', attempt_count = MAX(attempt_count - 1, 0),
                    next_attempt_at = NULL, lease_owner = NULL, lease_expires_at = NULL,
                    updated_at = ?
                WHERE request_id = ? AND state = 'LEASED' AND lease_owner = ?
                """,
                (_now(), request_id, worker_id),
            )
            if cursor.rowcount != 1:
                return None
            target_type, target_id = _submission_target(row["instance_id"])
            self._add_audit_event(
                connection,
                "SUBMISSION_LEASE_RELEASED",
                target_type,
                target_id,
                _submission_details(
                    "READY", str(row["stage"]), max(int(row["attempt_count"]) - 1, 0)
                ),
                request_id=request_id,
            )
            return connection.execute(
                "SELECT * FROM submission_jobs WHERE request_id = ?", (request_id,)
            ).fetchone()

    def retry_submission_job(
        self,
        request_id: str,
        worker_id: str,
        next_attempt_at: str,
        error_code: str,
    ) -> sqlite3.Row | None:
        if not _is_future_time(next_attempt_at) or not error_code.strip():
            raise ValueError("The retry requires a time and error code.")
        return self._transition_owned_submission_job(
            request_id,
            worker_id,
            "LEASED",
            None,
            {
                "state": "RETRY_WAIT",
                "next_attempt_at": next_attempt_at,
                "lease_owner": None,
                "lease_expires_at": None,
                "last_error_code": error_code,
            },
            "SUBMISSION_RETRY_SCHEDULED",
        )

    def retry_submitting_submission_job(
        self,
        request_id: str,
        worker_id: str,
        next_attempt_at: str,
        error_code: str,
    ) -> sqlite3.Row | None:
        if not _is_future_time(next_attempt_at) or not error_code.strip():
            raise ValueError("The retry requires a time and error code.")
        return self._transition_owned_submission_job(
            request_id,
            worker_id,
            "SUBMITTING",
            "PUSH_RELEASE",
            {
                "state": "RETRY_WAIT",
                "next_attempt_at": next_attempt_at,
                "lease_owner": None,
                "lease_expires_at": None,
                "last_error_code": error_code,
            },
            "SUBMISSION_RETRY_SCHEDULED",
        )

    def fail_submission_job(
        self,
        request_id: str,
        worker_id: str,
        error_code: str,
        payload_encrypted: str | None,
    ) -> sqlite3.Row | None:
        if not error_code.strip():
            raise ValueError("The failure requires an error code.")
        return self._transition_owned_submission_job(
            request_id,
            worker_id,
            "LEASED",
            None,
            {
                "state": "FAILED",
                "next_attempt_at": None,
                "lease_owner": None,
                "lease_expires_at": None,
                "last_error_code": error_code,
                "payload_encrypted": payload_encrypted,
            },
            "SUBMISSION_FAILED",
        )

    def begin_submission_push(
        self, request_id: str, worker_id: str
    ) -> sqlite3.Row | None:
        return self._transition_owned_submission_job(
            request_id,
            worker_id,
            "LEASED",
            "PUSH_RELEASE",
            {"state": "SUBMITTING", "next_attempt_at": None},
            "SUBMISSION_SUBMITTING",
        )

    def submit_submission_job(
        self, request_id: str, worker_id: str, payload_encrypted: str | None
    ) -> sqlite3.Row | None:
        return self._finish_submission_job(
            request_id,
            worker_id,
            "SUBMITTED",
            None,
            payload_encrypted,
            "SUBMISSION_SUBMITTED",
        )

    def reject_submission_job(
        self, request_id: str, worker_id: str, payload_encrypted: str | None
    ) -> sqlite3.Row | None:
        return self._finish_submission_job(
            request_id,
            worker_id,
            "FAILED",
            "ARR_POLICY_REJECTED",
            payload_encrypted,
            "SUBMISSION_REJECTED",
        )

    def fail_submitting_submission_job(
        self,
        request_id: str,
        worker_id: str,
        error_code: str,
        payload_encrypted: str | None,
    ) -> sqlite3.Row | None:
        if not error_code.strip():
            raise ValueError("The failure requires an error code.")
        return self._transition_owned_submission_job(
            request_id,
            worker_id,
            "SUBMITTING",
            "PUSH_RELEASE",
            {
                "state": "FAILED",
                "next_attempt_at": None,
                "lease_owner": None,
                "lease_expires_at": None,
                "last_error_code": error_code,
                "payload_encrypted": payload_encrypted,
            },
            "SUBMISSION_FAILED",
        )

    def mark_submission_unknown(
        self, request_id: str, worker_id: str, error_code: str
    ) -> sqlite3.Row | None:
        if not error_code.strip():
            raise ValueError("The unknown result requires an error code.")
        return self._transition_owned_submission_job(
            request_id,
            worker_id,
            "SUBMITTING",
            "PUSH_RELEASE",
            {
                "state": "SUBMISSION_UNKNOWN",
                "next_attempt_at": None,
                "lease_owner": None,
                "lease_expires_at": None,
                "last_error_code": error_code,
            },
            "SUBMISSION_UNKNOWN",
        )

    def _finish_submission_job(
        self,
        request_id: str,
        worker_id: str,
        state: str,
        error_code: str | None,
        payload_encrypted: str | None,
        event_type: str,
    ) -> sqlite3.Row | None:
        return self._transition_owned_submission_job(
            request_id,
            worker_id,
            "SUBMITTING",
            "PUSH_RELEASE",
            {
                "state": state,
                "next_attempt_at": None,
                "lease_owner": None,
                "lease_expires_at": None,
                "last_error_code": error_code,
                "payload_encrypted": payload_encrypted,
            },
            event_type,
        )

    def _transition_owned_submission_job(
        self,
        request_id: str,
        worker_id: str,
        expected_state: str,
        expected_stage: str | None,
        changes: dict[str, Any],
        event_type: str,
    ) -> sqlite3.Row | None:
        if not request_id.strip() or not worker_id.strip():
            raise ValueError("The transition requires a request and worker.")
        where_stage = "AND stage = :expected_stage" if expected_stage else ""
        values = {
            **changes,
            "request_id": request_id,
            "worker_id": worker_id,
            "expected_state": expected_state,
            "expected_stage": expected_stage,
            "updated_at": _now(),
        }
        assignments = ", ".join(f"{name} = :{name}" for name in changes)
        with self.connect() as connection:
            row = connection.execute(
                "SELECT instance_id, stage, attempt_count FROM submission_jobs WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if row is None:
                return None
            cursor = connection.execute(
                f"UPDATE submission_jobs SET {assignments}, updated_at = :updated_at "
                "WHERE request_id = :request_id AND state = :expected_state "
                "AND lease_owner = :worker_id "
                f"{where_stage}",
                values,
            )
            if cursor.rowcount != 1:
                return None
            target_type, target_id = _submission_target(row["instance_id"])
            self._add_audit_event(
                connection,
                event_type,
                target_type,
                target_id,
                _submission_details(
                    str(changes.get("state", expected_state)),
                    str(changes.get("stage", row["stage"])),
                    int(row["attempt_count"]),
                    changes.get("last_error_code"),
                ),
                request_id=request_id,
            )
            return connection.execute(
                "SELECT * FROM submission_jobs WHERE request_id = ?", (request_id,)
            ).fetchone()

    def set_connector_enabled(self, connector_id: str, enabled: bool) -> bool:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT enabled FROM connector_settings WHERE connector_id = ?",
                (connector_id,),
            ).fetchone()
            if row is None:
                return False
            previous = bool(row["enabled"])
            if previous == enabled:
                return True
            connection.execute(
                "UPDATE connector_settings SET enabled = ?, updated_at = ? WHERE connector_id = ?",
                (int(enabled), _now(), connector_id),
            )
            self._add_audit_event(
                connection,
                "CONNECTOR_ENABLED_CHANGED",
                "CONNECTOR",
                connector_id,
                {"old_enabled": previous, "new_enabled": enabled},
            )
            return True

    def update_instance(
        self, instance_id: str, changes: dict[str, Any], changed_fields: list[str]
    ) -> sqlite3.Row | None:
        columns = {
            "alias",
            "alias_normalized",
            "base_url",
            "api_key_encrypted",
            "enabled",
        }
        if not changes or not changes.keys() <= columns:
            raise ValueError("The instance update contains invalid columns.")
        assignments = ", ".join(f"{name} = :{name}" for name in changes)
        values = {**changes, "instance_id": instance_id, "updated_at": _now()}
        with self.connect() as connection:
            cursor = connection.execute(
                f"UPDATE arr_instances SET {assignments}, updated_at = :updated_at "
                "WHERE instance_id = :instance_id",
                values,
            )
            if cursor.rowcount != 1:
                return None
            self._add_audit_event(
                connection,
                "ARR_INSTANCE_UPDATED",
                "ARR_INSTANCE",
                instance_id,
                {"changed_fields": changed_fields},
            )
            return connection.execute(
                "SELECT * FROM arr_instances WHERE instance_id = ?", (instance_id,)
            ).fetchone()

    def delete_instance(self, instance_id: str) -> bool:
        with self.connect() as connection:
            cursor = connection.execute(
                "DELETE FROM arr_instances WHERE instance_id = ?", (instance_id,)
            )
            if cursor.rowcount != 1:
                return False
            self._add_audit_event(
                connection,
                "ARR_INSTANCE_DELETED",
                "ARR_INSTANCE",
                instance_id,
                {},
            )
            return True

    def prowlarr_settings(self) -> sqlite3.Row | None:
        with self.connect() as connection:
            return connection.execute(
                "SELECT * FROM prowlarr_settings WHERE settings_id = 1"
            ).fetchone()

    def upsert_prowlarr_settings(
        self,
        base_url: str,
        api_key_encrypted: str,
        changed_fields: list[str],
    ) -> sqlite3.Row:
        now = _now()
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO prowlarr_settings(
                    settings_id, base_url, api_key_encrypted, updated_at
                ) VALUES(1, ?, ?, ?)
                ON CONFLICT(settings_id) DO UPDATE SET
                    base_url = excluded.base_url,
                    api_key_encrypted = excluded.api_key_encrypted,
                    updated_at = excluded.updated_at
                """,
                (base_url, api_key_encrypted, now),
            )
            self._add_audit_event(
                connection,
                "PROWLARR_CONFIGURATION_CHANGED",
                "PROWLARR",
                "1",
                {"changed_fields": sorted(changed_fields)},
            )
            return connection.execute(
                "SELECT * FROM prowlarr_settings WHERE settings_id = 1"
            ).fetchone()

    def add_prowlarr_application_audit(
        self, event_type: str, application_id: int, safe_details: dict[str, Any]
    ) -> None:
        with self.connect() as connection:
            self._add_audit_event(
                connection,
                event_type,
                "PROWLARR_APPLICATION",
                str(application_id),
                safe_details,
            )

    def encrypted_records(
        self,
    ) -> tuple[list[tuple[str, str]], str | None, list[tuple[str, str]]]:
        with self.connect() as connection:
            instances = [
                (str(row["instance_id"]), str(row["api_key_encrypted"]))
                for row in connection.execute(
                    "SELECT instance_id, api_key_encrypted FROM arr_instances"
                ).fetchall()
            ]
            prowlarr = connection.execute(
                "SELECT api_key_encrypted FROM prowlarr_settings WHERE settings_id = 1"
            ).fetchone()
            submissions = [
                (str(row["request_id"]), str(row["payload_encrypted"]))
                for row in connection.execute(
                    "SELECT request_id, payload_encrypted FROM submission_jobs "
                    "WHERE payload_encrypted IS NOT NULL"
                ).fetchall()
            ]
        return (
            instances,
            str(prowlarr["api_key_encrypted"]) if prowlarr is not None else None,
            submissions,
        )

    def add_audit_event(
        self,
        event_type: str,
        target_type: str,
        target_id: str,
        safe_details: dict[str, Any],
        *,
        request_id: str | None = None,
        outcome: str = "SUCCEEDED",
    ) -> None:
        with self.connect() as connection:
            self._add_audit_event(
                connection,
                event_type,
                target_type,
                target_id,
                safe_details,
                request_id=request_id,
                outcome=outcome,
            )

    def list_audit_events(self, limit: int = 100) -> list[dict[str, object]]:
        if limit < 1:
            raise ValueError("The audit event limit must be positive.")
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT
                    event_id,
                    event_type,
                    request_id,
                    target_type,
                    target_id,
                    outcome,
                    safe_details_json,
                    NULL AS client_address,
                    created_at
                FROM audit_events
                UNION ALL
                SELECT
                    event_id,
                    event_type,
                    NULL AS request_id,
                    'ADMIN' AS target_type,
                    'admin' AS target_id,
                    CASE
                        WHEN event_type = 'LOGIN_SUCCEEDED' THEN 'SUCCEEDED'
                        ELSE 'FAILED'
                    END AS outcome,
                    NULL AS safe_details_json,
                    client_address,
                    created_at
                FROM auth_audit_events
                ORDER BY created_at DESC, event_id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        events: list[dict[str, object]] = []
        for row in rows:
            if row["safe_details_json"] is not None:
                parsed = json.loads(str(row["safe_details_json"]))
                safe_details: dict[str, object] = (
                    parsed if isinstance(parsed, dict) else {}
                )
            else:
                safe_details = {"client_address": str(row["client_address"])}
            events.append(
                {
                    "event_id": str(row["event_id"]),
                    "event_type": str(row["event_type"]),
                    "request_id": (
                        str(row["request_id"])
                        if row["request_id"] is not None
                        else None
                    ),
                    "target_type": (
                        str(row["target_type"])
                        if row["target_type"] is not None
                        else None
                    ),
                    "target_id": (
                        str(row["target_id"]) if row["target_id"] is not None else None
                    ),
                    "outcome": str(row["outcome"]),
                    "safe_details": safe_details,
                    "created_at": str(row["created_at"]),
                }
            )
        return events

    @staticmethod
    def _add_audit_event(
        connection: sqlite3.Connection,
        event_type: str,
        target_type: str,
        target_id: str,
        safe_details: dict[str, Any],
        request_id: str | None = None,
        outcome: str = "SUCCEEDED",
    ) -> None:
        connection.execute(
            """
            INSERT INTO audit_events(
                event_id, event_type, request_id, target_type, target_id,
                outcome, safe_details_json, created_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(uuid4()),
                event_type,
                request_id,
                target_type,
                target_id,
                outcome,
                json.dumps(safe_details, separators=(",", ":"), sort_keys=True),
                _now(),
            ),
        )


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _submission_target(instance_id: Any) -> tuple[str, str]:
    if instance_id:
        return "ARR_INSTANCE", str(instance_id)
    return "PROWLARR", "1"


def _submission_details(
    state: str, stage: str, attempt_count: int, error_code: Any = None
) -> dict[str, Any]:
    details: dict[str, Any] = {
        "attempt_count": attempt_count,
        "stage": stage,
        "state": state,
    }
    if error_code is not None:
        details["error_code"] = error_code
    return details


def _is_future_time(value: str) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return datetime.fromisoformat(value) > datetime.now(UTC)
    except ValueError:
        return False

