from __future__ import annotations

import logging
from typing import cast

import httpx

from app.crypto import ApiKeyCipher
from app.db import Database
from app.instances import ApplicationError
from app.managed_arr import (
    ConnectorId,
    ManagedArrAmbiguousError,
    ManagedArrClient,
    ManagedArrIncompatibleError,
    ManagedArrReadError,
    ManagedArrRejectedError,
    ManagedArrRetryableError,
    ManagedArrUnsupportedError,
    ManagedRegistration,
)
from app.matching import MatchingService
from app.search import SearchService

_CONNECTOR_IDS = frozenset({"sonarr", "radarr", "lidarr", "whisparr"})
_LOGGER = logging.getLogger("arr_orchestrator.registrations")


class RegistrationService:
    def __init__(
        self,
        database: Database,
        cipher: ApiKeyCipher,
        search: SearchService,
        matching: MatchingService,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._database = database
        self._cipher = cipher
        self._search = search
        self._matching = matching
        self._managed_arr = ManagedArrClient(transport)

    async def confirm(
        self,
        owner: str,
        candidate_id: str,
        canonical_id: str,
        root_folder_id: int,
        quality_profile_id: int,
        metadata_profile_id: int | None = None,
        search_on_add: bool = False,
    ) -> None:
        candidate = self._search.candidate(owner, candidate_id)
        if candidate.route != "managed" or candidate.instance_id is None:
            raise ApplicationError(
                "STATE_CONFLICT",
                "A direct search candidate cannot use ARR registration.",
                409,
            )
        match, root_folder, _quality_profile, _metadata_profile = (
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

        connector_id = _connector_id(instance["connector_id"])
        registration = ManagedRegistration(
            connector_id=connector_id,
            canonical_id=_canonical_id(match.canonical_id, connector_id),
            title=match.title,
            root_folder_path=str(root_folder["path"]),
            quality_profile_id=quality_profile_id,
            metadata_profile_id=metadata_profile_id,
            search_on_add=search_on_add,
            template=match.template or None,
        )
        base_url = str(instance["base_url"])
        api_key = self._cipher.decrypt(
            candidate.instance_id, str(instance["api_key_encrypted"])
        )
        existing = await self._lookup(connector_id, base_url, api_key, registration)
        if existing is not None:
            _LOGGER.info(
                "ARR content already registered for connector=%s instance=%s",
                connector_id,
                candidate.instance_id,
            )
            self._database.add_audit_event(
                "ARR_CONTENT_ALREADY_REGISTERED",
                "ARR_INSTANCE",
                candidate.instance_id,
                {"connector_id": connector_id, "search_on_add": search_on_add},
            )
            raise ApplicationError(
                "ALREADY_REGISTERED", "The canonical content already exists.", 409
            )

        try:
            await self._managed_arr.register_content(base_url, api_key, registration)
        except (
            ManagedArrAmbiguousError,
            ManagedArrRejectedError,
            ManagedArrRetryableError,
        ) as error:
            try:
                reconciled = await self._managed_arr.lookup_content(
                    connector_id, base_url, api_key, registration.canonical_id
                )
            except (ManagedArrIncompatibleError, ManagedArrReadError) as lookup_error:
                raise ApplicationError(
                    "UPSTREAM_UNAVAILABLE",
                    "The ARR registration result cannot be verified.",
                    502,
                ) from lookup_error
            if reconciled is None:
                if isinstance(error, ManagedArrRejectedError):
                    if error.detail:
                        _LOGGER.warning(
                            "ARR content registration rejected for connector=%s instance=%s status=%s: %s",
                            connector_id,
                            candidate.instance_id,
                            error.status_code,
                            error.detail,
                        )
                    else:
                        _LOGGER.warning(
                            "ARR content registration rejected for connector=%s instance=%s status=%s",
                            connector_id,
                            candidate.instance_id,
                            error.status_code,
                        )
                raise _mutation_error(error) from error
        _LOGGER.info(
            "ARR content registered for connector=%s instance=%s search_on_add=%s",
            connector_id,
            candidate.instance_id,
            search_on_add,
        )
        self._database.add_audit_event(
            "ARR_CONTENT_REGISTERED",
            "ARR_INSTANCE",
            candidate.instance_id,
            {"connector_id": connector_id, "search_on_add": search_on_add},
        )

    async def _lookup(
        self,
        connector_id: ConnectorId,
        base_url: str,
        api_key: str,
        registration: ManagedRegistration,
    ) -> int | None:
        try:
            return await self._managed_arr.lookup_content(
                connector_id, base_url, api_key, registration.canonical_id
            )
        except ManagedArrIncompatibleError as error:
            raise ApplicationError(
                "API_INCOMPATIBLE", "The ARR lookup response is incompatible.", 502
            ) from error
        except ManagedArrReadError as error:
            raise ApplicationError(
                "UPSTREAM_UNAVAILABLE", "The ARR service is unavailable.", 502
            ) from error


def _connector_id(value: object) -> ConnectorId:
    if value not in _CONNECTOR_IDS:
        raise ApplicationError(
            "API_INCOMPATIBLE", "The ARR Connector is unsupported.", 502
        )
    return cast(ConnectorId, value)


def _canonical_id(value: str, connector_id: ConnectorId) -> int | str:
    if connector_id in {"lidarr", "whisparr"}:
        cleaned = value.strip()
        if not cleaned:
            raise ApplicationError(
                "API_INCOMPATIBLE", "The ARR canonical identifier is invalid.", 502
            )
        return cleaned
    try:
        identifier = int(value)
    except ValueError as error:
        raise ApplicationError(
            "API_INCOMPATIBLE", "The ARR canonical identifier is invalid.", 502
        ) from error
    if identifier <= 0:
        raise ApplicationError(
            "API_INCOMPATIBLE", "The ARR canonical identifier is invalid.", 502
        )
    return identifier


def _mutation_error(error: Exception) -> ApplicationError:
    if isinstance(error, ManagedArrAmbiguousError):
        return ApplicationError(
            "SUBMISSION_UNKNOWN", "The ARR registration result is unknown.", 502
        )
    if isinstance(error, ManagedArrRetryableError):
        return ApplicationError(
            "UPSTREAM_UNAVAILABLE", "The ARR service is unavailable.", 502
        )
    if isinstance(error, ManagedArrUnsupportedError):
        return ApplicationError(
            "API_INCOMPATIBLE", "The ARR registration endpoint is unsupported.", 502
        )
    if isinstance(error, ManagedArrRejectedError) and error.status_code in {401, 403}:
        return ApplicationError("AUTH_FAILED", "ARR rejected authentication.", 502)
    if isinstance(error, ManagedArrRejectedError) and error.detail:
        return ApplicationError(
            "API_INCOMPATIBLE",
            f"The ARR service rejected the registration: {error.detail}",
            502,
        )
    return ApplicationError(
        "API_INCOMPATIBLE", "The ARR service rejected the registration.", 502
    )
