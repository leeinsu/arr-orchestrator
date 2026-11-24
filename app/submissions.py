from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any
from uuid import UUID

import httpx
from cryptography.exceptions import InvalidTag

from app.connectors import CONNECTOR_BY_ID
from app.crypto import ApiKeyCipher
from app.db import Database, _now
from app.instances import ApplicationError
from app.managed_arr import (
    ManagedArrClient,
    ManagedArrIncompatibleError,
    ManagedArrReadError,
)
from app.matching import MatchingService
from app.prowlarr import ProwlarrService
from app.search import SearchService

_CONNECTOR_IDS = frozenset({"sonarr", "radarr", "lidarr", "whisparr"})
_RELEASE_REQUIRED_FIELDS = frozenset({"title", "protocol", "publishDate"})
_RELEASE_URL_FIELDS = frozenset({"downloadUrl", "magnetUrl"})
_RELEASE_TEXT_FIELDS = frozenset({"guid", "infoHash", "infoUrl", "indexer"})
_RELEASE_INTEGER_FIELDS = frozenset({"indexerId", "size", "seeders", "leechers"})
_RELEASE_FIELDS = (
    _RELEASE_REQUIRED_FIELDS
    | _RELEASE_URL_FIELDS
    | _RELEASE_TEXT_FIELDS
    | _RELEASE_INTEGER_FIELDS
)
_FALLBACK_ERROR_CODES = frozenset(
    {"ARR_POLICY_REJECTED", "RELEASE_PUSH_UNSUPPORTED"}
)


@dataclass(frozen=True)
class ManagedSubmissionPayload:
    candidate_id: str
    canonical_id: int | str
    metadata_title: str
    metadata_year: int | None
    metadata_detail: str
    root_folder_id: int
    quality_profile_id: int
    metadata_profile_id: int | None
    release: dict[str, object]


@dataclass(frozen=True)
class ReleaseSubmissionPayload:
    candidate_id: str | None
    parent_request_id: str | None
    release: dict[str, object]


class SubmissionService:
    def __init__(
        self,
        database: Database,
        cipher: ApiKeyCipher,
        search: SearchService,
        matching: MatchingService,
        prowlarr: ProwlarrService,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._database = database
        self._cipher = cipher
        self._search = search
        self._matching = matching
        self._prowlarr = prowlarr
        self._managed_arr = ManagedArrClient(transport)

    async def confirm_managed(
        self,
        owner: str,
        request_id: str,
        candidate_id: str,
        canonical_id: str,
        root_folder_id: int,
        quality_profile_id: int,
        metadata_profile_id: int | None = None,
    ) -> dict[str, object]:
        confirmation = (
            candidate_id,
            canonical_id,
            root_folder_id,
            quality_profile_id,
            metadata_profile_id,
        )
        existing = self._database.submission_job(request_id)
        if existing is not None:
            return self._replay(existing, confirmation)

        candidate = self._search.candidate(owner, candidate_id)
        if candidate.route != "managed" or candidate.instance_id is None:
            raise ApplicationError(
                "STATE_CONFLICT",
                "A direct search candidate cannot use managed confirmation.",
                409,
            )
        match, _root_folder, _quality_profile, _metadata_profile = (
            await self._matching.validate_registration_selection(
                owner,
                candidate_id,
                canonical_id,
                root_folder_id,
                quality_profile_id,
                metadata_profile_id,
            )
        )
        instance = self._database.instance(candidate.instance_id)
        if instance is None:
            raise ApplicationError("NOT_FOUND", "The ARR instance does not exist.", 404)

        payload = build_managed_payload(
            candidate_id=candidate_id,
            canonical_id=canonical_id,
            root_folder_id=root_folder_id,
            quality_profile_id=quality_profile_id,
            metadata_profile_id=metadata_profile_id,
            metadata_match=asdict(match),
            release=candidate.payload,
        )
        now = _now()
        values = {
            "request_id": request_id,
            "route": "managed",
            "state": "READY",
            "stage": "ENSURE_CONTENT",
            "instance_id": candidate.instance_id,
            "candidate_title": str(candidate.payload["title"]),
            "release_fingerprint": release_fingerprint(
                str(instance["connector_id"]),
                candidate.instance_id,
                candidate.payload,
            ),
            "payload_encrypted": self._cipher.encrypt_submission(
                request_id, serialize_payload(payload)
            ),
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
        try:
            row = self._database.insert_submission_job(values)
        except sqlite3.IntegrityError as error:
            raced = self._database.submission_job(request_id)
            if raced is None:
                raise ApplicationError(
                    "STATE_CONFLICT", "The submission could not be queued.", 409
                ) from error
            return self._replay(raced, confirmation)
        return _safe_view(row)

    async def confirm_direct(
        self, owner: str, request_id: str, candidate_id: str
    ) -> dict[str, object]:
        existing = self._database.submission_job(request_id)
        if existing is not None:
            return self._replay_release(existing, "direct", candidate_id, None)
        candidate = self._search.candidate(owner, candidate_id)
        if candidate.route != "direct":
            raise ApplicationError(
                "STATE_CONFLICT",
                "A managed search candidate cannot use direct confirmation.",
                409,
            )
        await self._validate_direct_release(candidate.payload)
        return self._queue_release(
            request_id, "direct", candidate_id, None, candidate.payload
        )

    async def confirm_fallback(
        self,
        owner: str,
        request_id: str,
        candidate_id: str | None,
        parent_request_id: str | None,
    ) -> dict[str, object]:
        if (candidate_id is None) == (parent_request_id is None):
            raise ApplicationError(
                "VALIDATION_ERROR",
                "Supply one fallback source.",
                422,
            )
        existing = self._database.submission_job(request_id)
        if existing is not None:
            return self._replay_release(
                existing, "fallback", candidate_id, parent_request_id
            )
        if candidate_id is not None:
            candidate = self._search.candidate(owner, candidate_id)
            if candidate.route != "managed" or not candidate.fallback_allowed:
                raise ApplicationError(
                    "STATE_CONFLICT",
                    "The candidate has no fallback entitlement.",
                    409,
                )
            await self._validate_direct_release(candidate.payload)
            return self._queue_release(
                request_id, "fallback", candidate_id, None, candidate.payload
            )
        return await self._queue_stored_fallback(request_id, str(parent_request_id))

    def list(self) -> list[dict[str, object]]:
        return [_safe_view(row) for row in self._database.list_submission_jobs()]

    def get(self, request_id: str) -> dict[str, object]:
        row = self._database.submission_job(request_id)
        if row is None:
            raise ApplicationError("NOT_FOUND", "The submission does not exist.", 404)
        return _safe_view(row)

    def cancel(self, request_id: str) -> dict[str, object]:
        row = self._required_job(request_id)
        redacted = self._redacted(row)
        resolved = self._database.cancel_submission_job(request_id, redacted)
        if resolved is None:
            raise ApplicationError(
                "STATE_CONFLICT", "The submission cannot be cancelled.", 409
            )
        return _safe_view(resolved)

    def mark_submitted(self, request_id: str) -> dict[str, object]:
        row = self._required_job(request_id)
        redacted = self._redacted(row)
        resolved = self._database.manually_submit_submission_job(
            request_id, redacted
        )
        if resolved is None:
            raise ApplicationError(
                "STATE_CONFLICT",
                "Only an unknown submission can be marked as submitted.",
                409,
            )
        return _safe_view(resolved)

    async def reconcile(self, request_id: str) -> dict[str, object]:
        row = self._required_job(request_id)
        if row["state"] != "SUBMISSION_UNKNOWN":
            raise ApplicationError(
                "STATE_CONFLICT", "Only an unknown submission can be reconciled.", 409
            )
        encrypted = row["payload_encrypted"]
        if not isinstance(encrypted, str):
            raise ApplicationError(
                "STATE_CONFLICT", "The submission payload is unavailable.", 409
            )
        try:
            clear_payload = deserialize_payload(
                self._cipher.decrypt_submission(request_id, encrypted)
            )
            if row["route"] == "managed":
                instance_id = str(row["instance_id"])
                instance = self._database.instance(instance_id)
                if instance is None:
                    raise TypeError("The ARR instance is unavailable.")
                connector_id = str(instance["connector_id"])
                payload = parse_managed_payload(clear_payload, connector_id)
                api_key = self._cipher.decrypt(
                    instance_id, str(instance["api_key_encrypted"])
                )
                try:
                    records = await self._managed_arr.submission_records(
                        connector_id, str(instance["base_url"]), api_key
                    )
                except (ManagedArrIncompatibleError, ManagedArrReadError) as error:
                    raise ApplicationError(
                        "UPSTREAM_UNAVAILABLE",
                        "The ARR queue and history are unavailable.",
                        502,
                    ) from error
                matched = any(
                    _arr_record_matches(
                        str(row["release_fingerprint"]), payload.release, record
                    )
                    for record in records
                )
            elif row["route"] in {"direct", "fallback"}:
                payload = parse_release_payload(clear_payload)
                indexer_id = payload.release["indexerId"]
                if not isinstance(indexer_id, int):
                    raise TypeError("The release indexer is unavailable.")
                history = await self._prowlarr.history(indexer_id)
                matched = any(
                    _history_matches(payload.release, record) for record in history
                )
            else:
                raise TypeError("The submission route is invalid.")
        except ApplicationError:
            raise
        except (InvalidTag, KeyError, TypeError, ValueError) as error:
            raise ApplicationError(
                "STATE_CONFLICT", "The submission lacks reconciliation evidence.", 409
            ) from error
        if matched:
            resolved = self._database.manually_submit_submission_job(
                request_id, self._redacted(row)
            )
            if resolved is not None:
                return _safe_view(resolved)
        return _safe_view(self._required_job(request_id))

    def resubmit(
        self,
        request_id: str,
        new_request_id: str,
        duplicate_risk_confirmed: bool,
    ) -> dict[str, object]:
        if not duplicate_risk_confirmed:
            raise ApplicationError(
                "DUPLICATE_RISK_CONFIRMATION_REQUIRED",
                "Confirm the duplicate risk before resubmission.",
                409,
            )
        source = self._required_job(request_id)
        if source["state"] != "SUBMISSION_UNKNOWN":
            raise ApplicationError(
                "STATE_CONFLICT", "Only an unknown submission can be resubmitted.", 409
            )
        if self._database.submission_job(new_request_id) is not None:
            raise ApplicationError(
                "STATE_CONFLICT",
                "The request identifier belongs to another submission.",
                409,
            )
        encrypted = source["payload_encrypted"]
        if not isinstance(encrypted, str):
            raise ApplicationError(
                "STATE_CONFLICT", "The submission payload is unavailable.", 409
            )
        try:
            serialized = self._cipher.decrypt_submission(request_id, encrypted)
            payload = deserialize_payload(serialized)
            _validated_release(payload["release"], allow_extra=True)
        except (InvalidTag, KeyError, TypeError, ValueError) as error:
            raise ApplicationError(
                "STATE_CONFLICT", "The submission payload is unavailable.", 409
            ) from error
        now = _now()
        values = {
            "request_id": new_request_id,
            "route": source["route"],
            "state": "READY",
            "stage": source["stage"],
            "instance_id": source["instance_id"],
            "candidate_title": source["candidate_title"],
            "release_fingerprint": source["release_fingerprint"],
            "payload_encrypted": self._cipher.encrypt_submission(
                new_request_id, serialized
            ),
            "attempt_count": 0,
            "next_attempt_at": None,
            "lease_owner": None,
            "lease_expires_at": None,
            "parent_request_id": request_id,
            "external_reference": source["external_reference"],
            "last_error_code": None,
            "created_at": now,
            "updated_at": now,
        }
        try:
            row = self._database.insert_submission_job(values)
        except sqlite3.IntegrityError as error:
            raise ApplicationError(
                "STATE_CONFLICT", "The submission could not be queued.", 409
            ) from error
        return _safe_view(row)

    def _queue_release(
        self,
        request_id: str,
        route: str,
        candidate_id: str,
        parent_request_id: str | None,
        release: Mapping[str, Any],
    ) -> dict[str, object]:
        payload = build_release_payload(candidate_id, parent_request_id, release)
        values = self._release_values(
            request_id, route, parent_request_id, payload, release
        )
        try:
            row = self._database.insert_submission_job(values)
        except sqlite3.IntegrityError as error:
            raced = self._database.submission_job(request_id)
            if raced is None:
                raise ApplicationError(
                    "STATE_CONFLICT", "The submission could not be queued.", 409
                ) from error
            return self._replay_release(
                raced, route, candidate_id, parent_request_id
            )
        return _safe_view(row)

    async def _queue_stored_fallback(
        self, request_id: str, parent_request_id: str
    ) -> dict[str, object]:
        parent = self._required_job(parent_request_id)
        if (
            parent["route"] != "managed"
            or parent["state"] != "FAILED"
            or parent["last_error_code"] not in _FALLBACK_ERROR_CODES
        ):
            raise ApplicationError(
                "STATE_CONFLICT", "The managed failure cannot use fallback.", 409
            )
        encrypted = parent["payload_encrypted"]
        if not isinstance(encrypted, str):
            raise ApplicationError(
                "STATE_CONFLICT", "The managed failure payload is unavailable.", 409
            )
        try:
            parent_payload = deserialize_payload(
                self._cipher.decrypt_submission(parent_request_id, encrypted)
            )
            release = _validated_release(parent_payload["release"], allow_extra=True)
        except (InvalidTag, KeyError, TypeError, ValueError) as error:
            raise ApplicationError(
                "STATE_CONFLICT", "The managed failure payload is unavailable.", 409
            ) from error
        await self._validate_direct_release(release)
        payload = build_release_payload(None, parent_request_id, release)
        values = self._release_values(
            request_id, "fallback", parent_request_id, payload, release
        )
        redacted = self._redacted(parent)
        try:
            row = self._database.insert_fallback_submission_job(
                values,
                parent_request_id,
                redacted,
                _FALLBACK_ERROR_CODES,
            )
        except sqlite3.IntegrityError as error:
            raced = self._database.submission_job(request_id)
            if raced is None:
                raise ApplicationError(
                    "STATE_CONFLICT", "The submission could not be queued.", 409
                ) from error
            return self._replay_release(raced, "fallback", None, parent_request_id)
        if row is None:
            raise ApplicationError(
                "STATE_CONFLICT", "The managed failure cannot use fallback.", 409
            )
        return _safe_view(row)

    async def _validate_direct_release(self, release: Mapping[str, Any]) -> None:
        protocol = release.get("protocol")
        if not isinstance(protocol, str) or protocol.casefold() not in {
            "torrent",
            "usenet",
        }:
            raise ApplicationError(
                "DIRECT_CLIENT_UNAVAILABLE",
                "The release protocol has no compatible download client.",
                409,
            )
        direct_categories = await self._prowlarr.direct_download_categories(protocol)
        for listed_instance in self._database.list_instances():
            instance = self._database.instance(str(listed_instance["instance_id"]))
            if instance is None:
                raise ApplicationError(
                    "STATE_CONFLICT",
                    "An ARR instance configuration is unavailable.",
                    409,
                )
            connector_id = str(instance["connector_id"])
            try:
                managed_categories = await self._managed_arr.managed_download_categories(
                    connector_id,
                    str(instance["base_url"]),
                    self._cipher.decrypt(
                        str(instance["instance_id"]),
                        str(instance["api_key_encrypted"]),
                    ),
                )
            except (InvalidTag, KeyError, TypeError, ValueError) as error:
                raise ApplicationError(
                    "STATE_CONFLICT",
                    "An ARR instance configuration is unavailable.",
                    409,
                ) from error
            except ManagedArrReadError as error:
                raise ApplicationError(
                    "UPSTREAM_UNAVAILABLE",
                    "An ARR download client is unavailable.",
                    503,
                ) from error
            except ManagedArrIncompatibleError as error:
                raise ApplicationError(
                    "API_INCOMPATIBLE",
                    "An ARR download client response is incompatible.",
                    422,
                ) from error
            normalized_managed = {
                value.strip().casefold() for value in managed_categories
            }
            conflicting_client = next(
                (
                    item
                    for item in direct_categories
                    if item.category.strip().casefold() in normalized_managed
                ),
                None,
            )
            if conflicting_client is not None:
                connector = CONNECTOR_BY_ID[connector_id]
                raise ApplicationError(
                    "DIRECT_CATEGORY_CONFLICT",
                    f"Prowlarr · {conflicting_client.client_name} conflicts with "
                    f"{connector.title} · {instance['alias']}.",
                    409,
                )

    def _release_values(
        self,
        request_id: str,
        route: str,
        parent_request_id: str | None,
        payload: Mapping[str, object],
        release: Mapping[str, Any],
    ) -> dict[str, object]:
        now = _now()
        return {
            "request_id": request_id,
            "route": route,
            "state": "READY",
            "stage": "PUSH_RELEASE",
            "instance_id": None,
            "candidate_title": str(release["title"]),
            "release_fingerprint": release_fingerprint("prowlarr", "", release),
            "payload_encrypted": self._cipher.encrypt_submission(
                request_id, serialize_payload(payload)
            ),
            "attempt_count": 0,
            "next_attempt_at": None,
            "lease_owner": None,
            "lease_expires_at": None,
            "parent_request_id": parent_request_id,
            "external_reference": None,
            "last_error_code": None,
            "created_at": now,
            "updated_at": now,
        }

    def _required_job(self, request_id: str) -> sqlite3.Row:
        row = self._database.submission_job(request_id)
        if row is None:
            raise ApplicationError("NOT_FOUND", "The submission does not exist.", 404)
        return row

    def _redacted(self, row: sqlite3.Row) -> str | None:
        encrypted = row["payload_encrypted"]
        if not isinstance(encrypted, str):
            return None
        return redact_encrypted_submission_payload(
            self._cipher, str(row["request_id"]), encrypted
        )

    def _replay(
        self,
        row: sqlite3.Row,
        expected: tuple[str, str, int, int, int | None],
    ) -> dict[str, object]:
        encrypted = row["payload_encrypted"]
        try:
            if not isinstance(encrypted, str):
                raise TypeError("The stored submission payload is unavailable.")
            payload = deserialize_payload(
                self._cipher.decrypt_submission(str(row["request_id"]), encrypted)
            )
            matches = confirmation_tuple(payload) == expected
        except (InvalidTag, KeyError, TypeError, ValueError):
            matches = False
        if not matches:
            raise ApplicationError(
                "STATE_CONFLICT",
                "The request identifier belongs to a different submission.",
                409,
            )
        return _safe_view(row)

    def _replay_release(
        self,
        row: sqlite3.Row,
        route: str,
        candidate_id: str | None,
        parent_request_id: str | None,
    ) -> dict[str, object]:
        encrypted = row["payload_encrypted"]
        try:
            if row["route"] != route or not isinstance(encrypted, str):
                raise TypeError("The stored submission payload is unavailable.")
            payload = deserialize_payload(
                self._cipher.decrypt_submission(str(row["request_id"]), encrypted)
            )
            confirmation = _require_mapping(payload["confirmation"], "confirmation")
            matches = (
                confirmation.get("candidate_id") == candidate_id
                and confirmation.get("parent_request_id") == parent_request_id
            )
        except (InvalidTag, KeyError, TypeError, ValueError):
            matches = False
        if not matches:
            raise ApplicationError(
                "STATE_CONFLICT",
                "The request identifier belongs to a different submission.",
                409,
            )
        return _safe_view(row)


def _safe_view(row: sqlite3.Row) -> dict[str, object]:
    return {
        "request_id": row["request_id"],
        "route": row["route"],
        "state": row["state"],
        "stage": row["stage"],
        "instance_id": row["instance_id"],
        "candidate_title": row["candidate_title"],
        "attempt_count": row["attempt_count"],
        "last_error_code": row["last_error_code"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_managed_payload(
    *,
    candidate_id: str,
    canonical_id: str,
    root_folder_id: int,
    quality_profile_id: int,
    metadata_profile_id: int | None = None,
    metadata_match: Mapping[str, object],
    release: Mapping[str, Any],
) -> dict[str, object]:
    return {
        "version": 1,
        "confirmation": {
            "candidate_id": candidate_id,
            "canonical_id": canonical_id,
            "root_folder_id": root_folder_id,
            "quality_profile_id": quality_profile_id,
            "metadata_profile_id": metadata_profile_id,
        },
        "metadata_match": {
            "canonical_id": metadata_match["canonical_id"],
            "title": metadata_match["title"],
            "year": metadata_match["year"],
            "detail": metadata_match["detail"],
        },
        "registration": {
            "root_folder_id": root_folder_id,
            "quality_profile_id": quality_profile_id,
            "metadata_profile_id": metadata_profile_id,
            "search_on_add": False,
        },
        "release": {
            name: release[name]
            for name in _RELEASE_FIELDS
            if name in release and release[name] is not None
        },
    }


def build_release_payload(
    candidate_id: str | None,
    parent_request_id: str | None,
    release: Mapping[str, Any],
) -> dict[str, object]:
    return {
        "version": 1,
        "confirmation": {
            "candidate_id": candidate_id,
            "parent_request_id": parent_request_id,
        },
        "release": dict(release),
    }


def parse_release_payload(payload: Mapping[str, object]) -> ReleaseSubmissionPayload:
    _require_fields(payload, {"version", "confirmation", "release"})
    if payload["version"] != 1:
        raise ValueError("The submission payload version is invalid.")
    confirmation = _require_mapping(payload["confirmation"], "confirmation")
    _require_fields(confirmation, {"candidate_id", "parent_request_id"})
    candidate_id = confirmation["candidate_id"]
    parent_request_id = confirmation["parent_request_id"]
    if candidate_id is not None:
        candidate_id = _nonempty_string(candidate_id, "candidate identifier")
    if parent_request_id is not None:
        parent_request_id = _nonempty_string(parent_request_id, "parent request identifier")
    if (candidate_id is None) == (parent_request_id is None):
        raise ValueError("The submission confirmation source is invalid.")
    return ReleaseSubmissionPayload(
        candidate_id=candidate_id,
        parent_request_id=parent_request_id,
        release=_validated_release(payload["release"], allow_extra=True),
    )


def serialize_payload(payload: Mapping[str, object]) -> str:
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def deserialize_payload(payload: str) -> dict[str, Any]:
    value = json.loads(payload)
    if not isinstance(value, dict):
        raise TypeError("The submission payload is invalid.")
    return value


def confirmation_tuple(
    payload: Mapping[str, Any],
) -> tuple[object, object, object, object, object]:
    confirmation = payload.get("confirmation")
    if not isinstance(confirmation, dict):
        raise TypeError("The submission confirmation is invalid.")
    return (
        confirmation.get("candidate_id"),
        confirmation.get("canonical_id"),
        confirmation.get("root_folder_id"),
        confirmation.get("quality_profile_id"),
        confirmation.get("metadata_profile_id"),
    )


def parse_managed_payload(
    payload: Mapping[str, object], connector_id: str
) -> ManagedSubmissionPayload:
    if connector_id not in _CONNECTOR_IDS:
        raise ValueError("The submission Connector is invalid.")
    _require_fields(
        payload,
        {"version", "confirmation", "metadata_match", "registration", "release"},
    )
    if payload["version"] != 1:
        raise ValueError("The submission payload version is invalid.")

    profile_required = connector_id == "lidarr"
    confirmation = _require_mapping(payload["confirmation"], "confirmation")
    _require_fields(
        confirmation,
        {
            "candidate_id",
            "canonical_id",
            "root_folder_id",
            "quality_profile_id",
            *({"metadata_profile_id"} if profile_required else set()),
        },
        {"metadata_profile_id"} if not profile_required else set(),
    )
    candidate_id = _nonempty_string(confirmation["candidate_id"], "candidate identifier")
    raw_canonical_id = _nonempty_string(
        confirmation["canonical_id"], "canonical identifier"
    )
    canonical_id = _canonical_id(raw_canonical_id, connector_id)
    root_folder_id = _positive_integer(confirmation["root_folder_id"], "root folder")
    quality_profile_id = _positive_integer(
        confirmation["quality_profile_id"], "quality profile"
    )
    metadata_profile_id = _metadata_profile_id(confirmation, profile_required)

    metadata_match = _require_mapping(payload["metadata_match"], "metadata match")
    _require_fields(metadata_match, {"canonical_id", "title", "year", "detail"})
    if metadata_match["canonical_id"] != raw_canonical_id:
        raise ValueError("The metadata canonical identifier is invalid.")
    metadata_title = _nonempty_string(metadata_match["title"], "metadata title")
    metadata_year = _optional_positive_integer(metadata_match["year"], "metadata year")
    metadata_detail = _string(metadata_match["detail"])
    if not isinstance(metadata_match["detail"], str):
        raise TypeError("The metadata detail is invalid.")

    registration = _require_mapping(payload["registration"], "registration")
    _require_fields(
        registration,
        {
            "root_folder_id",
            "quality_profile_id",
            "search_on_add",
            *({"metadata_profile_id"} if profile_required else set()),
        },
        {"metadata_profile_id"} if not profile_required else set(),
    )
    if _positive_integer(registration["root_folder_id"], "root folder") != root_folder_id:
        raise ValueError("The registration root folder is invalid.")
    if (
        _positive_integer(registration["quality_profile_id"], "quality profile")
        != quality_profile_id
    ):
        raise ValueError("The registration quality profile is invalid.")
    if registration["search_on_add"] is not False:
        raise ValueError("The registration search setting is invalid.")
    if _metadata_profile_id(registration, profile_required) != metadata_profile_id:
        raise ValueError("The registration metadata profile is invalid.")

    release = _validated_release(payload["release"])
    return ManagedSubmissionPayload(
        candidate_id=candidate_id,
        canonical_id=canonical_id,
        metadata_title=metadata_title,
        metadata_year=metadata_year,
        metadata_detail=metadata_detail,
        root_folder_id=root_folder_id,
        quality_profile_id=quality_profile_id,
        metadata_profile_id=metadata_profile_id,
        release=release,
    )


def redact_managed_payload(payload: Mapping[str, object]) -> dict[str, object]:
    redacted = dict(payload)
    release = _require_mapping(redacted.get("release"), "release")
    redacted["release"] = {
        name: value for name, value in release.items() if name not in _RELEASE_URL_FIELDS
    }
    return redacted


def redact_encrypted_submission_payload(
    cipher: ApiKeyCipher, request_id: str, encrypted_payload: str
) -> str | None:
    try:
        decrypted = cipher.decrypt_submission(request_id, encrypted_payload)
    except (InvalidTag, KeyError, TypeError, ValueError):
        return None
    return cipher.encrypt_submission(
        request_id, serialize_payload(redact_managed_payload(deserialize_payload(decrypted)))
    )


def _require_mapping(value: object, name: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise TypeError(f"The submission {name} is invalid.")
    return value


def _require_fields(
    value: Mapping[str, object], required: set[str] | frozenset[str], optional: set[str] | frozenset[str] = frozenset()
) -> None:
    if not required <= value.keys() or not value.keys() <= required | optional:
        raise ValueError("The submission payload fields are invalid.")


def _nonempty_string(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"The {name} is invalid.")
    return value


def _positive_integer(value: object, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"The {name} is invalid.")
    return value


def _optional_positive_integer(value: object, name: str) -> int | None:
    if value is None:
        return None
    return _positive_integer(value, name)


def _canonical_id(value: str, connector_id: str) -> int | str:
    if connector_id == "lidarr":
        try:
            return str(UUID(value))
        except ValueError as error:
            raise ValueError("The Lidarr canonical identifier is invalid.") from error
    if connector_id == "whisparr":
        return _nonempty_string(value, "Whisparr canonical identifier").strip()
    if not value.isdecimal() or int(value) <= 0:
        raise ValueError("The ARR canonical identifier is invalid.")
    return int(value)


def _metadata_profile_id(
    value: Mapping[str, object], profile_required: bool
) -> int | None:
    profile_id = value.get("metadata_profile_id")
    if profile_required:
        return _positive_integer(profile_id, "metadata profile")
    if profile_id is not None:
        raise ValueError("The metadata profile is invalid.")
    return None


def _validated_release(
    value: object, *, allow_extra: bool = False
) -> dict[str, object]:
    release = _require_mapping(value, "release")
    if allow_extra:
        if not _RELEASE_REQUIRED_FIELDS <= release.keys():
            raise ValueError("The submission payload fields are invalid.")
    else:
        _require_fields(
            release,
            _RELEASE_REQUIRED_FIELDS,
            _RELEASE_FIELDS - _RELEASE_REQUIRED_FIELDS,
        )
    title = _nonempty_string(release["title"], "release title")
    protocol = release["protocol"]
    if protocol not in {"torrent", "usenet"}:
        raise ValueError("The release protocol is invalid.")
    publish_date = _nonempty_string(release["publishDate"], "release publish date")
    urls = {
        name: _nonempty_string(release[name], name)
        for name in _RELEASE_URL_FIELDS & release.keys()
        if release[name] is not None
    }
    if not urls:
        raise ValueError("The release has no usable URL.")
    result: dict[str, object] = dict(release) if allow_extra else {}
    result.update({
        "title": title,
        "protocol": protocol,
        "publishDate": publish_date,
        **urls,
    })
    for name in _RELEASE_TEXT_FIELDS & release.keys():
        if release[name] is None:
            continue
        result[name] = _nonempty_string(release[name], name)
    for name in _RELEASE_INTEGER_FIELDS & release.keys():
        number = release[name]
        if number is None:
            continue
        if not isinstance(number, int) or isinstance(number, bool) or number < 0:
            raise ValueError(f"The release {name} is invalid.")
        result[name] = number
    return result


def release_fingerprint(
    connector_id: str,
    instance_id: str,
    release: Mapping[str, Any],
) -> str:
    normalized = {
        "connector_id": connector_id.strip(),
        "instance_id": instance_id.strip(),
        "guid": _string(release.get("guid")),
        "indexer_id": _nonnegative_int(release.get("indexerId")),
        "protocol": _string(release.get("protocol")),
        "title": _string(release.get("title")),
        "size": _nonnegative_int(release.get("size")),
        "publish_date": _string(release.get("publishDate")),
    }
    digest = hashlib.sha256(serialize_payload(normalized).encode()).hexdigest()
    return f"sha256:{digest}"


def _string(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _nonnegative_int(value: object) -> int:
    valid = isinstance(value, int) and not isinstance(value, bool) and value >= 0
    return value if valid else 0


def _history_matches(release: Mapping[str, object], record: object) -> bool:
    if not isinstance(record, Mapping) or record.get("successful") is not True:
        return False
    data = record.get("data")
    mappings = (record, data) if isinstance(data, Mapping) else (record,)
    if not any(item.get("indexerId") == release.get("indexerId") for item in mappings):
        return False
    for field in ("guid", "infoHash"):
        expected = release.get(field)
        if isinstance(expected, str) and expected:
            return any(item.get(field) == expected for item in mappings)
    return False


def _arr_record_matches(
    fingerprint: str,
    release: Mapping[str, object],
    record: object,
) -> bool:
    if not isinstance(record, Mapping):
        return False
    data = record.get("data")
    mappings = (record, data) if isinstance(data, Mapping) else (record,)
    if any(item.get("releaseFingerprint") == fingerprint for item in mappings):
        return True
    expected = {
        _normalized_identifier(release.get("guid")),
        _normalized_identifier(release.get("infoHash")),
    } - {""}
    actual = {
        _normalized_identifier(item.get(field))
        for item in mappings
        for field in ("guid", "infoHash", "downloadId")
    } - {""}
    return bool(expected & actual)


def _normalized_identifier(value: object) -> str:
    return value.strip().casefold() if isinstance(value, str) else ""
