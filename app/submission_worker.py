from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import uuid4

import httpx
from cryptography.exceptions import InvalidTag

from app.crypto import ApiKeyCipher
from app.db import Database
from app.managed_arr import (
    ConnectorId,
    ManagedArrAmbiguousError,
    ManagedArrClient,
    ManagedArrIncompatibleError,
    ManagedArrPolicyRejected,
    ManagedArrReadError,
    ManagedArrRejectedError,
    ManagedArrRetryableError,
    ManagedArrUnsupportedError,
    ManagedRegistration,
)
from app.prowlarr import (
    ProwlarrAmbiguousError,
    ProwlarrPreCallError,
    ProwlarrRejectedError,
    ProwlarrService,
)
from app.submissions import (
    ManagedSubmissionPayload,
    ReleaseSubmissionPayload,
    deserialize_payload,
    parse_managed_payload,
    parse_release_payload,
    redact_encrypted_submission_payload,
)

_MAX_ATTEMPTS = 3
_LEASE_SECONDS = 60
_IDLE_SECONDS = 1
LOGGER = logging.getLogger("arr_orchestrator.submission_worker")
_DIRECT_ROUTES = frozenset({"direct", "fallback"})
_FALLBACK_ERROR_CODES = frozenset(
    {"ARR_POLICY_REJECTED", "RELEASE_PUSH_UNSUPPORTED"}
)
_API_PREFIX = {
    "sonarr": "/api/v3",
    "radarr": "/api/v3",
    "lidarr": "/api/v1",
    "whisparr": "/api/v3",
}

Clock = Callable[[], datetime]
Sleep = Callable[[float], Awaitable[None]]


class _SettingsUnavailableError(Exception):
    pass


class _SettingsIncompatibleError(Exception):
    pass


class _StaleSettingError(Exception):
    pass


class SubmissionWorker:
    def __init__(
        self,
        database: Database,
        cipher: ApiKeyCipher,
        transport: httpx.AsyncBaseTransport | None = None,
        *,
        prowlarr: ProwlarrService | None = None,
        worker_id: str | None = None,
        clock: Clock | None = None,
        sleep: Sleep = asyncio.sleep,
    ):
        self._database = database
        self._cipher = cipher
        self._client = ManagedArrClient(transport)
        self._prowlarr = prowlarr
        self._transport = transport
        self._worker_id = worker_id or f"submission-worker-{uuid4()}"
        self._clock = clock or (lambda: datetime.now(UTC))
        self._sleep = sleep

    async def run_forever(self) -> None:
        while True:
            if not await self.run_once():
                await self._sleep(_IDLE_SECONDS)

    async def run_once(self) -> bool:
        now = self._now()
        job = self._database.lease_submission_job(
            self._worker_id,
            _timestamp(now + timedelta(seconds=_LEASE_SECONDS)),
            _timestamp(now),
        )
        if job is None:
            return False

        request_id = str(job["request_id"])
        submitting = False
        try:
            if job["route"] in _DIRECT_ROUTES:
                submitting = await self._process_direct(job)
                return True
            if job["route"] != "managed":
                self._fail_leased(job, "STATE_CONFLICT", None)
                return True

            instance = self._database.instance(str(job["instance_id"]))
            if instance is None:
                self._fail_leased(job, "NOT_FOUND", self._redacted(job))
                return True
            connector_id = _connector_id(instance["connector_id"])
            encrypted = _encrypted_payload(job["payload_encrypted"])
            payload = self._payload(request_id, encrypted, connector_id)
            redacted = redact_encrypted_submission_payload(
                self._cipher, request_id, encrypted
            )

            connector_enabled = self._database.connector_states().get(
                connector_id, False
            )
            if not connector_enabled:
                self._fail_leased(job, "CONNECTOR_DISABLED", redacted)
                return True
            if not bool(instance["enabled"]):
                self._fail_leased(job, "INSTANCE_DISABLED", redacted)
                return True

            api_key = self._cipher.decrypt(
                str(instance["instance_id"]), str(instance["api_key_encrypted"])
            )
            base_url = str(instance["base_url"])
            try:
                registration = await self._registration(
                    connector_id, base_url, api_key, payload
                )
            except _SettingsUnavailableError:
                self._retry_leased(job, "UPSTREAM_UNAVAILABLE", redacted)
                return True
            except _SettingsIncompatibleError:
                self._fail_leased(job, "API_INCOMPATIBLE", redacted)
                return True
            except _StaleSettingError:
                self._fail_leased(job, "STATE_CONFLICT", redacted)
                return True

            if job["stage"] == "ENSURE_CONTENT":
                local_id = await self._ensure_content(
                    job, connector_id, base_url, api_key, registration, redacted
                )
                if local_id is None:
                    return True
                advanced = self._database.advance_submission_job(
                    request_id, self._worker_id, local_id
                )
                if advanced is None:
                    return True
                job = advanced
            elif job["stage"] != "PUSH_RELEASE":
                self._fail_leased(job, "STATE_CONFLICT", redacted)
                return True

            began = self._database.begin_submission_push(request_id, self._worker_id)
            if began is None:
                return True
            submitting = True
            await self._push(job, connector_id, base_url, api_key, payload, redacted)
            return True
        except asyncio.CancelledError:
            if submitting:
                self._database.mark_submission_unknown(
                    request_id, self._worker_id, "SUBMISSION_UNKNOWN"
                )
            else:
                self._database.release_submission_job(request_id, self._worker_id)
            raise
        except (InvalidTag, KeyError, TypeError, ValueError):
            if submitting:
                self._database.mark_submission_unknown(
                    request_id, self._worker_id, "SUBMISSION_UNKNOWN"
                )
            else:
                self._fail_leased(job, "VALIDATION_ERROR", self._redacted(job))
            return True

    async def _process_direct(self, job: Mapping[str, Any]) -> bool:
        request_id = str(job["request_id"])
        if job["stage"] != "PUSH_RELEASE" or job["instance_id"] is not None:
            self._fail_leased(job, "STATE_CONFLICT", self._redacted(job))
            return False
        encrypted = _encrypted_payload(job["payload_encrypted"])
        payload = self._release_payload(request_id, encrypted)
        if not _release_route_matches(str(job["route"]), payload):
            self._fail_leased(job, "VALIDATION_ERROR", self._redacted(job))
            return False
        redacted = redact_encrypted_submission_payload(
            self._cipher, request_id, encrypted
        )
        if self._prowlarr is None:
            self._retry_leased(job, "UPSTREAM_UNAVAILABLE", redacted)
            return False
        try:
            request = self._prowlarr.prepare_grab(payload.release)
        except ProwlarrPreCallError:
            self._retry_leased(job, "UPSTREAM_UNAVAILABLE", redacted)
            return False

        began = self._database.begin_submission_push(request_id, self._worker_id)
        if began is None:
            return False
        try:
            await self._prowlarr.grab_release(request)
        except asyncio.CancelledError:
            self._database.mark_submission_unknown(
                request_id, self._worker_id, "SUBMISSION_UNKNOWN"
            )
            raise
        except ProwlarrPreCallError:
            self._retry_submitting(job, "UPSTREAM_UNAVAILABLE", redacted)
        except ProwlarrRejectedError as error:
            if error.status_code in {401, 403}:
                self._retry_submitting(job, "AUTH_FAILED", redacted)
            else:
                LOGGER.warning(
                    "Submission %s (%s) failed at Prowlarr with HTTP %s.",
                    request_id,
                    job["route"],
                    error.status_code,
                )
                self._database.fail_submitting_submission_job(
                    request_id, self._worker_id, "STATE_CONFLICT", redacted
                )
        except ProwlarrAmbiguousError:
            LOGGER.warning(
                "Submission %s (%s) entered SUBMISSION_UNKNOWN after Prowlarr grab.",
                request_id,
                job["route"],
            )
            self._database.mark_submission_unknown(
                request_id, self._worker_id, "SUBMISSION_UNKNOWN"
            )
        else:
            LOGGER.info(
                "Submission %s (%s) submitted to Prowlarr.",
                request_id,
                job["route"],
            )
            self._database.submit_submission_job(
                request_id, self._worker_id, redacted
            )
        return True

    async def _ensure_content(
        self,
        job: Mapping[str, Any],
        connector_id: ConnectorId,
        base_url: str,
        api_key: str,
        registration: ManagedRegistration,
        redacted: str | None,
    ) -> int | None:
        try:
            local_id = await self._client.lookup_content(
                connector_id, base_url, api_key, registration.canonical_id
            )
        except ManagedArrIncompatibleError:
            self._fail_leased(job, "API_INCOMPATIBLE", redacted)
            return None
        except ManagedArrReadError:
            self._retry_leased(job, "UPSTREAM_UNAVAILABLE", redacted)
            return None
        if local_id is not None:
            return local_id

        mutation_error: Exception | None = None
        try:
            await self._client.register_content(base_url, api_key, registration)
        except (
            ManagedArrRetryableError,
            ManagedArrRejectedError,
            ManagedArrAmbiguousError,
        ) as error:
            mutation_error = error

        try:
            local_id = await self._client.lookup_content(
                connector_id, base_url, api_key, registration.canonical_id
            )
        except ManagedArrIncompatibleError:
            self._fail_leased(job, "API_INCOMPATIBLE", redacted)
            return None
        except ManagedArrReadError:
            self._retry_leased(job, "UPSTREAM_UNAVAILABLE", redacted)
            return None
        if local_id is not None:
            return local_id
        if isinstance(mutation_error, ManagedArrRejectedError):
            if mutation_error.status_code in {401, 403}:
                self._retry_leased(job, "AUTH_FAILED", redacted)
            else:
                self._fail_leased(job, "API_INCOMPATIBLE", redacted)
            return None
        self._retry_leased(job, "UPSTREAM_UNAVAILABLE", redacted)
        return None

    async def _push(
        self,
        job: Mapping[str, Any],
        connector_id: ConnectorId,
        base_url: str,
        api_key: str,
        payload: ManagedSubmissionPayload,
        redacted: str | None,
    ) -> None:
        request_id = str(job["request_id"])
        try:
            await self._client.push_release(
                connector_id, base_url, api_key, payload.release
            )
        except ManagedArrPolicyRejected:
            LOGGER.warning(
                "Submission %s (managed/%s) rejected by ARR policy.",
                request_id,
                connector_id,
            )
            self._database.reject_submission_job(
                request_id,
                self._worker_id,
                self._terminal_payload(job, "ARR_POLICY_REJECTED", redacted),
            )
        except ManagedArrUnsupportedError:
            LOGGER.warning(
                "Submission %s (managed/%s) failed: RELEASE_PUSH_UNSUPPORTED.",
                request_id,
                connector_id,
            )
            self._database.fail_submitting_submission_job(
                request_id,
                self._worker_id,
                "RELEASE_PUSH_UNSUPPORTED",
                self._terminal_payload(job, "RELEASE_PUSH_UNSUPPORTED", redacted),
            )
        except ManagedArrRetryableError:
            self._retry_submitting(job, "UPSTREAM_UNAVAILABLE", redacted)
        except ManagedArrRejectedError as error:
            if error.status_code in {401, 403}:
                self._retry_submitting(job, "AUTH_FAILED", redacted)
            else:
                LOGGER.warning(
                    "Submission %s (managed/%s) entered SUBMISSION_UNKNOWN (HTTP %s).",
                    request_id,
                    connector_id,
                    error.status_code,
                )
                self._database.mark_submission_unknown(
                    request_id, self._worker_id, "SUBMISSION_UNKNOWN"
                )
        except ManagedArrAmbiguousError:
            LOGGER.warning(
                "Submission %s (managed/%s) entered SUBMISSION_UNKNOWN after push.",
                request_id,
                connector_id,
            )
            self._database.mark_submission_unknown(
                request_id, self._worker_id, "SUBMISSION_UNKNOWN"
            )
        else:
            LOGGER.info(
                "Submission %s (managed/%s) pushed to ARR.",
                request_id,
                connector_id,
            )
            self._database.submit_submission_job(request_id, self._worker_id, redacted)

    async def _registration(
        self,
        connector_id: ConnectorId,
        base_url: str,
        api_key: str,
        payload: ManagedSubmissionPayload,
    ) -> ManagedRegistration:
        prefix = _API_PREFIX[connector_id]
        root_folders = await self._settings(base_url, api_key, f"{prefix}/rootfolder")
        quality_profiles = await self._settings(
            base_url, api_key, f"{prefix}/qualityprofile"
        )
        root_folder = _selected(root_folders, payload.root_folder_id)
        _selected(quality_profiles, payload.quality_profile_id)
        root_path = root_folder.get("path")
        if not isinstance(root_path, str) or not root_path.strip():
            raise _SettingsIncompatibleError
        if connector_id == "lidarr":
            metadata_profiles = await self._settings(
                base_url, api_key, f"{prefix}/metadataprofile"
            )
            if payload.metadata_profile_id is None:
                raise _SettingsIncompatibleError
            _selected(metadata_profiles, payload.metadata_profile_id)
        return ManagedRegistration(
            connector_id=connector_id,
            canonical_id=payload.canonical_id,
            title=payload.metadata_title,
            root_folder_path=root_path.strip(),
            quality_profile_id=payload.quality_profile_id,
            metadata_profile_id=payload.metadata_profile_id,
            search_on_add=False,
        )

    async def _settings(
        self, base_url: str, api_key: str, path: str
    ) -> list[dict[str, object]]:
        try:
            async with httpx.AsyncClient(
                transport=self._transport,
                follow_redirects=False,
                timeout=httpx.Timeout(10, connect=5),
            ) as client:
                response = await client.get(
                    f"{base_url}{path}", headers={"X-Api-Key": api_key}
                )
        except httpx.HTTPError as error:
            raise _SettingsUnavailableError from error
        if response.is_redirect or response.status_code != 200:
            raise _SettingsUnavailableError
        try:
            value = response.json()
        except ValueError as error:
            raise _SettingsIncompatibleError from error
        if not isinstance(value, list) or not all(
            isinstance(item, dict) for item in value
        ):
            raise _SettingsIncompatibleError
        return cast(list[dict[str, object]], value)

    def _payload(
        self, request_id: str, encrypted: str, connector_id: ConnectorId
    ) -> ManagedSubmissionPayload:
        decrypted = self._cipher.decrypt_submission(request_id, encrypted)
        return parse_managed_payload(deserialize_payload(decrypted), connector_id)

    def _release_payload(
        self, request_id: str, encrypted: str
    ) -> ReleaseSubmissionPayload:
        decrypted = self._cipher.decrypt_submission(request_id, encrypted)
        return parse_release_payload(deserialize_payload(decrypted))

    def _retry_leased(
        self, job: Mapping[str, Any], error_code: str, redacted: str | None
    ) -> None:
        if int(job["attempt_count"]) >= _MAX_ATTEMPTS:
            self._fail_leased(job, error_code, redacted)
            return
        LOGGER.warning(
            "Submission %s (%s) scheduled for retry (%s, attempt %s).",
            job["request_id"],
            job["route"],
            error_code,
            job["attempt_count"],
        )
        self._database.retry_submission_job(
            str(job["request_id"]),
            self._worker_id,
            self._next_attempt(int(job["attempt_count"])),
            error_code,
        )

    def _retry_submitting(
        self, job: Mapping[str, Any], error_code: str, redacted: str | None
    ) -> None:
        request_id = str(job["request_id"])
        if int(job["attempt_count"]) >= _MAX_ATTEMPTS:
            LOGGER.warning(
                "Submission %s (%s) failed after max attempts (%s).",
                request_id,
                job["route"],
                error_code,
            )
            self._database.fail_submitting_submission_job(
                request_id, self._worker_id, error_code, redacted
            )
            return
        LOGGER.warning(
            "Submission %s (%s) scheduled for retry (%s, attempt %s).",
            request_id,
            job["route"],
            error_code,
            job["attempt_count"],
        )
        self._database.retry_submitting_submission_job(
            request_id,
            self._worker_id,
            self._next_attempt(int(job["attempt_count"])),
            error_code,
        )

    def _fail_leased(
        self,
        job: Mapping[str, Any],
        error_code: str,
        redacted: str | None,
    ) -> None:
        LOGGER.warning(
            "Submission %s (%s) failed at stage %s (%s).",
            job["request_id"],
            job["route"],
            job["stage"],
            error_code,
        )
        self._database.fail_submission_job(
            str(job["request_id"]),
            self._worker_id,
            error_code,
            self._terminal_payload(job, error_code, redacted),
        )

    def _terminal_payload(
        self, job: Mapping[str, Any], error_code: str, redacted: str | None
    ) -> str | None:
        encrypted = job["payload_encrypted"]
        if (
            job["route"] == "managed"
            and error_code in _FALLBACK_ERROR_CODES
            and isinstance(encrypted, str)
        ):
            return encrypted
        return redacted

    def _redacted(self, job: Mapping[str, Any]) -> str | None:
        encrypted = job["payload_encrypted"]
        if not isinstance(encrypted, str):
            return None
        try:
            return redact_encrypted_submission_payload(
                self._cipher, str(job["request_id"]), encrypted
            )
        except (KeyError, TypeError, ValueError):
            return None

    def _next_attempt(self, attempt_count: int) -> str:
        delay = min(5 * 2 ** (attempt_count - 1), 60)
        return _timestamp(self._now() + timedelta(seconds=delay))

    def _now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None:
            raise ValueError("The worker clock must include a time zone.")
        return value.astimezone(UTC)


def _connector_id(value: object) -> ConnectorId:
    if value not in _API_PREFIX:
        raise ValueError("The ARR connector is unsupported.")
    return cast(ConnectorId, value)


def _encrypted_payload(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("The stored submission payload is unavailable.")
    return value


def _release_route_matches(
    route: str, payload: ReleaseSubmissionPayload
) -> bool:
    if route == "direct":
        return payload.candidate_id is not None and payload.parent_request_id is None
    if route == "fallback":
        return (payload.candidate_id is None) != (payload.parent_request_id is None)
    return False


def _selected(settings: list[dict[str, object]], identifier: int) -> dict[str, object]:
    matches = [item for item in settings if item.get("id") == identifier]
    if len(matches) != 1:
        raise _StaleSettingError
    return matches[0]


def _timestamp(value: datetime) -> str:
    return value.isoformat()
