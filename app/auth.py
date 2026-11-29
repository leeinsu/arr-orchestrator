from __future__ import annotations

import hmac
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import RLock
from uuid import uuid4

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from fastapi import Request

from app.db import Database
from app.instances import ApplicationError

SESSION_COOKIE = "arr_session"
SESSION_LIFETIME = timedelta(hours=12)
FAILURE_WINDOW = timedelta(minutes=10)
FAILURE_LIMIT = 5
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


@dataclass(frozen=True)
class Session:
    csrf_token: str
    expires_at: datetime
    auth_revision: int


class AuthService:
    def __init__(self, database: Database, initial_password: str | None):
        self._database = database
        self._hasher = PasswordHasher()
        # shortcut: session state is process-local, use shared storage before adding multiple workers.
        self._sessions: dict[str, Session] = {}
        self._failures: dict[str, list[datetime]] = {}
        self._lock = RLock()
        self._bootstrap(initial_password)

    def _bootstrap(self, initial_password: str | None) -> None:
        if self._database.administrator() is not None:
            return
        if not initial_password:
            raise ValueError("ARR_INITIAL_ADMIN_PASSWORD is required for initial setup.")
        self._database.create_administrator(self._hasher.hash(initial_password))

    def assert_not_throttled(self, client_address: str) -> None:
        now = datetime.now(UTC)
        with self._lock:
            failures = self._recent_failures(client_address, now)
            if len(failures) >= FAILURE_LIMIT:
                raise ApplicationError(
                    "LOGIN_THROTTLED", "Too many login attempts. Try again later.", 429
                )

    def record_login_failure(self, client_address: str) -> None:
        now = datetime.now(UTC)
        self._database.add_auth_audit_event(
            str(uuid4()), "LOGIN_FAILED", client_address
        )
        with self._lock:
            failures = self._recent_failures(client_address, now)
            failures.append(now)
            self._failures[client_address] = failures
            throttled = len(failures) >= FAILURE_LIMIT
        if throttled:
            raise ApplicationError(
                "LOGIN_THROTTLED", "Too many login attempts. Try again later.", 429
            )

    def issue_session(
        self, client_address: str, *, audit_event: str | None = None
    ) -> tuple[str, Session]:
        now = datetime.now(UTC)
        administrator = self._database.administrator()
        if administrator is None:
            raise ApplicationError(
                "AUTH_REQUIRED", "Administrator login is required.", 401
            )
        session_id = secrets.token_urlsafe(32)
        session = Session(
            csrf_token=secrets.token_urlsafe(32),
            expires_at=now + SESSION_LIFETIME,
            auth_revision=int(administrator["auth_revision"]),
        )
        with self._lock:
            self._failures.pop(client_address, None)
            self._sessions[session_id] = session
        self._database.add_auth_audit_event(
            str(uuid4()), "LOGIN_SUCCEEDED", client_address
        )
        if audit_event is not None:
            self._database.add_audit_event(
                audit_event,
                "ADMIN",
                "admin",
                {"client_address": client_address},
            )
        return session_id, session

    def login(self, password: str, client_address: str) -> tuple[str, Session]:
        self.assert_not_throttled(client_address)

        administrator = self._database.administrator()
        valid = False
        if administrator is not None:
            try:
                valid = self._hasher.verify(administrator["password_hash"], password)
            except (InvalidHashError, VerifyMismatchError):
                valid = False

        if not valid:
            self.record_login_failure(client_address)
            raise ApplicationError(
                "INVALID_CREDENTIALS", "The administrator password is incorrect.", 401
            )

        return self.issue_session(client_address)

    def authenticate(self, request: Request) -> Session:
        session_id = request.cookies.get(SESSION_COOKIE)
        now = datetime.now(UTC)
        with self._lock:
            session = self._sessions.get(session_id or "")
            if session is not None and session.expires_at <= now:
                self._sessions.pop(session_id or "", None)
                session = None
        administrator = self._database.administrator()
        if (
            session is None
            or administrator is None
            or session.auth_revision != int(administrator["auth_revision"])
        ):
            raise ApplicationError("AUTH_REQUIRED", "Administrator login is required.", 401)
        if request.method not in SAFE_METHODS:
            supplied = request.headers.get("X-CSRF-Token", "")
            if not hmac.compare_digest(supplied, session.csrf_token):
                raise ApplicationError("CSRF_REJECTED", "The CSRF token is invalid.", 403)
        request.state.auth_session = session
        return session

    def logout(self, request: Request) -> None:
        session_id = request.cookies.get(SESSION_COOKIE, "")
        with self._lock:
            self._sessions.pop(session_id, None)

    def change_password(
        self,
        request: Request,
        current_password: str,
        new_password: str,
        confirm_password: str,
    ) -> tuple[str, Session]:
        if not new_password or len(new_password) < 8:
            raise ApplicationError(
                "VALIDATION_ERROR",
                "The new administrator password must be at least 8 characters.",
                422,
            )
        if new_password != confirm_password:
            raise ApplicationError(
                "VALIDATION_ERROR",
                "The password confirmation does not match.",
                422,
            )

        now = datetime.now(UTC)
        client_address = request.client.host if request.client else "unknown"
        with self._lock:
            failures = self._recent_failures(client_address, now)
            if len(failures) >= FAILURE_LIMIT:
                raise ApplicationError(
                    "LOGIN_THROTTLED",
                    "Too many password attempts. Try again later.",
                    429,
                )

        administrator = self._database.administrator()
        valid = False
        if administrator is not None:
            try:
                valid = self._hasher.verify(
                    administrator["password_hash"], current_password
                )
            except (InvalidHashError, VerifyMismatchError):
                valid = False

        if not valid:
            self._database.add_audit_event(
                "PASSWORD_CHANGE_FAILED",
                "ADMIN",
                "admin",
                {},
                outcome="FAILED",
            )
            with self._lock:
                failures = self._recent_failures(client_address, now)
                failures.append(now)
                self._failures[client_address] = failures
                throttled = len(failures) >= FAILURE_LIMIT
            if throttled:
                raise ApplicationError(
                    "LOGIN_THROTTLED",
                    "Too many password attempts. Try again later.",
                    429,
                )
            raise ApplicationError(
                "INVALID_CREDENTIALS",
                "The current administrator password is incorrect.",
                401,
            )

        new_hash = self._hasher.hash(new_password)
        self._database.replace_administrator_password(
            new_hash, event_type="PASSWORD_CHANGED"
        )
        updated_administrator = self._database.administrator()
        if updated_administrator is None:
            raise ApplicationError(
                "AUTH_REQUIRED", "Administrator login is required.", 401
            )

        session_id = secrets.token_urlsafe(32)
        session = Session(
            csrf_token=secrets.token_urlsafe(32),
            expires_at=now + SESSION_LIFETIME,
            auth_revision=int(updated_administrator["auth_revision"]),
        )
        with self._lock:
            self._failures.pop(client_address, None)
            self._sessions.clear()
            self._sessions[session_id] = session
        request.state.auth_session = session
        return session_id, session

    def _recent_failures(self, client_address: str, now: datetime) -> list[datetime]:
        cutoff = now - FAILURE_WINDOW
        return [value for value in self._failures.get(client_address, []) if value > cutoff]
