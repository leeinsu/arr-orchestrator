from __future__ import annotations

import json
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from threading import RLock
from typing import Any, Literal

from fastapi import Request
from webauthn import (
    base64url_to_bytes,
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import bytes_to_base64url
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    AuthenticatorTransport,
    CredentialDeviceType,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from app.auth import AuthService, Session
from app.config import Settings
from app.db import Database, _now
from app.instances import ApplicationError

_CHALLENGE_TTL = timedelta(minutes=5)
_MAX_CHALLENGES = 256
_ZERO_AAGUID = "00000000-0000-0000-0000-000000000000"
_VALID_TRANSPORTS = {item.value: item for item in AuthenticatorTransport}

# Curated AAGUID hints for common passkey providers (UX display name only).
_AAGUID_NAMES: dict[str, str] = {
    "fbfc3007-154e-4ecc-8c0b-6e020557d7bd": "iCloud Keychain",
    "dd4ec289-e01d-41c9-bb89-70fa845d4bf2": "iCloud Keychain",
    "ea9b8d66-4d01-1d21-3ce4-b6b48cb575d4": "Google Password Manager",
    "adce0002-35bc-c60a-648b-0b25f1f05503": "Chrome on Mac",
    "bada5566-a7aa-401f-bd96-45619a55120d": "1Password",
    "d548826e-79b4-db40-a3d8-11116f7e8349": "Bitwarden",
    "08987058-cadc-4b81-b6e1-30de50dcbe96": "Windows Hello",
    "9ddd1817-af5a-4672-a2b9-3e3dd95000a9": "Windows Hello",
    "6028b017-b1d4-4c02-b4b3-afcdafc96bb2": "Windows Hello",
    "fd20fed4-5e5d-4d40-a1b1-6e29c92a4c78": "KeePassXC",
    "2fc0579f-8113-47ea-b116-bb5a8db9202a": "YubiKey 5",
    "fa2b99dc-9e39-4257-8f92-4a30d23c4118": "YubiKey 5",
    "ee882879-721c-4913-9775-3dfcce97072a": "YubiKey Bio",
}


@dataclass(frozen=True)
class _WebAuthnContext:
    rp_id: str
    expected_origins: tuple[str, ...]


@dataclass(frozen=True)
class _PendingChallenge:
    challenge: bytes
    rp_id: str
    expected_origins: tuple[str, ...]
    expected_user_verification: Literal["preferred", "required"]
    purpose: Literal["register", "authenticate"]
    session_id: str | None
    expires_at: datetime


class PasskeyService:
    def __init__(self, settings: Settings, database: Database, auth: AuthService):
        self._settings = settings
        self._database = database
        self._auth = auth
        self._challenges: dict[str, _PendingChallenge] = {}
        self._lock = RLock()

    def list_passkeys(self, request: Request) -> dict[str, object]:
        user_id = self._database.ensure_administrator_passkey_user_id()
        context, unsupported_reason = self._inspect_context(request)
        credentials = [
            _credential_view(row) for row in self._database.list_passkey_credentials()
        ]
        return {
            "rp_id": context.rp_id if context is not None else None,
            "user_id": user_id,
            "user_name": "admin",
            "user_display_name": "ARR Administrator",
            "supported": context is not None,
            "unsupported_reason": unsupported_reason,
            "credentials": credentials,
        }

    def begin_registration(
        self, request: Request, session_id: str
    ) -> dict[str, object]:
        context = self._require_context(request)
        user_id = self._database.ensure_administrator_passkey_user_id()
        exclude_credentials = [
            _descriptor_from_row(row)
            for row in self._database.list_passkey_credentials()
        ]
        options = generate_registration_options(
            rp_id=context.rp_id,
            rp_name=self._settings.webauthn_rp_name,
            user_name="admin",
            user_id=base64url_to_bytes(user_id),
            user_display_name="ARR Administrator",
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.REQUIRED,
                require_resident_key=True,
                user_verification=UserVerificationRequirement.PREFERRED,
            ),
            exclude_credentials=exclude_credentials,
        )
        challenge_id = self._store_challenge(
            _PendingChallenge(
                challenge=options.challenge,
                rp_id=context.rp_id,
                expected_origins=context.expected_origins,
                expected_user_verification="preferred",
                purpose="register",
                session_id=session_id,
                expires_at=datetime.now(UTC) + _CHALLENGE_TTL,
            )
        )
        return {
            "challenge_id": challenge_id,
            "public_key": json.loads(options_to_json(options)),
        }

    def finish_registration(
        self,
        session_id: str,
        challenge_id: str,
        credential: dict[str, Any],
        name: str | None = None,
    ) -> dict[str, object]:
        pending = self._consume_challenge(
            challenge_id, purpose="register", session_id=session_id
        )
        try:
            verified = verify_registration_response(
                credential=credential,
                expected_challenge=pending.challenge,
                expected_rp_id=pending.rp_id,
                expected_origin=list(pending.expected_origins),
                require_user_verification=(
                    pending.expected_user_verification == "required"
                ),
            )
        except (WebAuthnException, TypeError, ValueError) as error:
            raise ApplicationError(
                "VALIDATION_ERROR",
                "The passkey registration response could not be verified.",
                422,
            ) from error

        credential_id = bytes_to_base64url(verified.credential_id)
        public_key_b64 = bytes_to_base64url(verified.credential_public_key)
        aaguid = _normalize_aaguid(verified.aaguid)
        display_name = _resolve_passkey_name(name, aaguid)
        transports = _extract_transports(credential)
        device_type = _normalize_device_type(verified.credential_device_type)

        values = {
            "credential_id": credential_id,
            "public_key_b64": public_key_b64,
            "sign_count": int(verified.sign_count),
            "credential_device_type": device_type,
            "credential_backed_up": int(bool(verified.credential_backed_up)),
            "aaguid": aaguid,
            "name": display_name,
            "transports_json": json.dumps(transports, separators=(",", ":")),
            "created_at": _now(),
            "last_used_at": None,
        }
        try:
            row = self._database.insert_passkey_credential(values)
        except sqlite3.IntegrityError as error:
            raise ApplicationError(
                "STATE_CONFLICT", "This passkey is already registered.", 409
            ) from error
        return _credential_view(row)

    def begin_authentication(self, request: Request) -> dict[str, object]:
        context = self._require_context(request)
        options = generate_authentication_options(
            rp_id=context.rp_id,
            allow_credentials=[],
            user_verification=UserVerificationRequirement.PREFERRED,
        )
        challenge_id = self._store_challenge(
            _PendingChallenge(
                challenge=options.challenge,
                rp_id=context.rp_id,
                expected_origins=context.expected_origins,
                expected_user_verification="preferred",
                purpose="authenticate",
                session_id=None,
                expires_at=datetime.now(UTC) + _CHALLENGE_TTL,
            )
        )
        return {
            "challenge_id": challenge_id,
            "public_key": json.loads(options_to_json(options)),
        }

    def finish_authentication(
        self,
        challenge_id: str,
        credential: dict[str, Any],
        client_address: str,
    ) -> tuple[str, Session]:
        self._auth.assert_not_throttled(client_address)
        pending = self._consume_challenge(
            challenge_id, purpose="authenticate", session_id=None
        )
        raw_id = credential.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            self._auth.record_login_failure(client_address)
            raise ApplicationError(
                "INVALID_CREDENTIALS", "The passkey credential is invalid.", 401
            )

        stored = self._database.passkey_credential(raw_id.strip())
        if stored is None:
            self._auth.record_login_failure(client_address)
            raise ApplicationError(
                "PASSKEY_NOT_FOUND", "The passkey is not registered.", 404
            )

        try:
            verified = verify_authentication_response(
                credential=credential,
                expected_challenge=pending.challenge,
                expected_rp_id=pending.rp_id,
                expected_origin=list(pending.expected_origins),
                credential_public_key=base64url_to_bytes(
                    str(stored["public_key_b64"])
                ),
                credential_current_sign_count=int(stored["sign_count"]),
                require_user_verification=(
                    pending.expected_user_verification == "required"
                ),
            )
        except (WebAuthnException, TypeError, ValueError) as error:
            self._auth.record_login_failure(client_address)
            raise ApplicationError(
                "INVALID_CREDENTIALS", "Passkey verification failed.", 401
            ) from error

        self._database.update_passkey_usage(
            str(stored["credential_id"]),
            int(verified.new_sign_count),
            bool(verified.credential_backed_up),
            _now(),
        )
        return self._auth.issue_session(
            client_address, audit_event="PASSKEY_LOGIN_SUCCEEDED"
        )

    def rename_passkey(self, credential_id: str, name: str) -> dict[str, object]:
        cleaned = name.strip()
        if not cleaned or len(cleaned) > 80:
            raise ApplicationError(
                "VALIDATION_ERROR",
                "Passkey name must be between 1 and 80 characters.",
                422,
            )
        row = self._database.rename_passkey_credential(credential_id, cleaned)
        if row is None:
            raise ApplicationError("NOT_FOUND", "The passkey does not exist.", 404)
        return _credential_view(row)

    def delete_passkey(self, credential_id: str) -> None:
        if not self._database.delete_passkey_credential(credential_id):
            raise ApplicationError("NOT_FOUND", "The passkey does not exist.", 404)

    def _require_context(self, request: Request) -> _WebAuthnContext:
        context, reason = self._inspect_context(request)
        if context is None:
            raise ApplicationError(
                "WEBAUTHN_UNAVAILABLE",
                reason or "Passkeys require an HTTPS domain or localhost origin.",
                400,
            )
        return context

    def _inspect_context(
        self, request: Request
    ) -> tuple[_WebAuthnContext | None, str | None]:
        scheme = (request.url.scheme or "").casefold()
        hostname = (request.url.hostname or "").strip().rstrip(".").casefold()
        netloc = request.url.netloc
        forwarded_proto = (
            request.headers.get("x-forwarded-proto", "")
            .split(",")[0]
            .strip()
            .casefold()
        )
        if scheme == "http" and forwarded_proto == "https":
            scheme = "https"
            if netloc.endswith(":80"):
                netloc = netloc[:-3]
        if not hostname or not netloc:
            return None, "요청 도메인 정보를 확인할 수 없습니다."
        if _is_ip_address(hostname):
            return (
                None,
                "패스키는 IP 주소가 아닌 HTTPS 도메인 또는 localhost에서 사용할 수 있습니다.",
            )
        if scheme != "https" and hostname != "localhost":
            return (
                None,
                "패스키는 HTTPS 연결 또는 localhost 환경에서만 사용할 수 있습니다.",
            )
        rp_id = self._settings.webauthn_rp_id or hostname
        if hostname != rp_id and not hostname.endswith(f".{rp_id}"):
            return (
                None,
                "설정한 WebAuthn RP ID가 현재 접속 도메인과 일치하지 않습니다.",
            )
        request_origin = f"{scheme}://{netloc}"
        expected_origins = self._settings.webauthn_origins or (request_origin,)
        return _WebAuthnContext(rp_id=rp_id, expected_origins=expected_origins), None

    def _store_challenge(self, item: _PendingChallenge) -> str:
        now = datetime.now(UTC)
        challenge_id = secrets.token_urlsafe(24)
        with self._lock:
            expired = [
                key
                for key, value in self._challenges.items()
                if value.expires_at <= now
            ]
            for key in expired:
                self._challenges.pop(key, None)
            while len(self._challenges) >= _MAX_CHALLENGES:
                oldest_key = next(iter(self._challenges))
                self._challenges.pop(oldest_key, None)
            self._challenges[challenge_id] = item
        return challenge_id

    def _consume_challenge(
        self,
        challenge_id: str,
        *,
        purpose: Literal["register", "authenticate"],
        session_id: str | None,
    ) -> _PendingChallenge:
        now = datetime.now(UTC)
        with self._lock:
            pending = self._challenges.pop(challenge_id, None)
        if pending is None or pending.expires_at <= now:
            raise ApplicationError(
                "STATE_CONFLICT",
                "The passkey challenge is missing or expired.",
                409,
            )
        if pending.purpose != purpose:
            raise ApplicationError(
                "STATE_CONFLICT",
                "The passkey challenge cannot be used for this action.",
                409,
            )
        if purpose == "register" and pending.session_id != session_id:
            raise ApplicationError(
                "AUTH_REQUIRED",
                "The passkey registration challenge does not match the active session.",
                401,
            )
        return pending


def _is_ip_address(hostname: str) -> bool:
    try:
        ip_address(hostname)
        return True
    except ValueError:
        return False


def _normalize_aaguid(value: str | None) -> str:
    if not isinstance(value, str) or not value.strip():
        return _ZERO_AAGUID
    return value.strip().casefold()


def _resolve_passkey_name(supplied_name: str | None, aaguid: str) -> str:
    if isinstance(supplied_name, str) and supplied_name.strip():
        return supplied_name.strip()[:80]
    if aaguid != _ZERO_AAGUID and aaguid in _AAGUID_NAMES:
        return _AAGUID_NAMES[aaguid]
    return "패스키"


def _normalize_device_type(device_type: CredentialDeviceType | str) -> str:
    value = device_type.value if isinstance(device_type, CredentialDeviceType) else str(device_type)
    if value in {"multi_device", "multiDevice"}:
        return "multiDevice"
    return "singleDevice"


def _extract_transports(credential: dict[str, Any]) -> list[str]:
    response = credential.get("response")
    if not isinstance(response, dict):
        return []
    raw_transports = response.get("transports")
    if not isinstance(raw_transports, list):
        return []
    return [
        value
        for value in raw_transports
        if isinstance(value, str) and value in _VALID_TRANSPORTS
    ]


def _descriptor_from_row(row: sqlite3.Row) -> PublicKeyCredentialDescriptor:
    raw_transports = json.loads(str(row["transports_json"]))
    transports = [
        _VALID_TRANSPORTS[item]
        for item in raw_transports
        if isinstance(item, str) and item in _VALID_TRANSPORTS
    ]
    return PublicKeyCredentialDescriptor(
        id=base64url_to_bytes(str(row["credential_id"])),
        transports=transports or None,
    )


def _credential_view(row: sqlite3.Row) -> dict[str, object]:
    transports = json.loads(str(row["transports_json"]))
    return {
        "id": str(row["credential_id"]),
        "name": str(row["name"]),
        "aaguid": str(row["aaguid"]),
        "credential_device_type": str(row["credential_device_type"]),
        "credential_backed_up": bool(row["credential_backed_up"]),
        "transports": transports if isinstance(transports, list) else [],
        "created_at": str(row["created_at"]),
        "last_used_at": (
            str(row["last_used_at"]) if row["last_used_at"] is not None else None
        ),
    }
