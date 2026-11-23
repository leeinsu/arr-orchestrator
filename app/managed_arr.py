from __future__ import annotations

import copy
import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal

import httpx

from app.logs import redact_log_message

ConnectorId = Literal["sonarr", "radarr", "lidarr", "whisparr"]

_LOGGER = logging.getLogger("arr_orchestrator.managed_arr")
_MAX_ERROR_DETAIL_LENGTH = 240
_TEMPLATE_STRIPPED_FIELDS = frozenset(
    {
        "id",
        "path",
        "rootFolderPath",
        "qualityProfileId",
        "metadataProfileId",
        "monitored",
        "monitorNewItems",
        "addOptions",
        "statistics",
        "sizeOnDisk",
        "hasFile",
        "movieFile",
        "movieFileId",
        "added",
        "lastSearchTime",
        "dateAdded",
    }
)


def sanitize_registration_template(item: Mapping[str, object]) -> dict[str, Any]:
    return {
        key: copy.deepcopy(value)
        for key, value in item.items()
        if isinstance(key, str) and key not in _TEMPLATE_STRIPPED_FIELDS
    }


class ManagedArrError(Exception):
    pass


class ManagedArrReadError(ManagedArrError):
    pass


class ManagedArrIncompatibleError(ManagedArrError):
    pass


class ManagedArrRetryableError(ManagedArrError):
    pass


class ManagedArrRejectedError(ManagedArrError):
    def __init__(
        self,
        status_code: int,
        message: str = "The ARR service rejected the mutation.",
        detail: str | None = None,
    ):
        self.status_code = status_code
        self.detail = detail
        super().__init__(message)


class ManagedArrPolicyRejected(ManagedArrRejectedError):
    def __init__(self):
        super().__init__(200, "The ARR service rejected the release.")


class ManagedArrUnsupportedError(ManagedArrRejectedError):
    pass


class ManagedArrAmbiguousError(ManagedArrError):
    pass


@dataclass(frozen=True)
class ManagedRegistration:
    connector_id: ConnectorId
    canonical_id: int | str
    title: str
    root_folder_path: str
    quality_profile_id: int
    metadata_profile_id: int | None = None
    search_on_add: bool = False
    template: Mapping[str, object] | None = None


@dataclass(frozen=True)
class ProductContract:
    api_prefix: str
    content_path: str
    query_key: str | None
    canonical_field: str
    title_field: str
    protocol_case: Literal["lower", "title"]
    release_returns_list: bool
    download_category_field: str
    lookup_term_prefix: str


CONTRACTS: dict[ConnectorId, ProductContract] = {
    "sonarr": ProductContract(
        "/api/v3",
        "/series",
        "tvdbId",
        "tvdbId",
        "title",
        "lower",
        True,
        "tvCategory",
        "tvdb",
    ),
    "radarr": ProductContract(
        "/api/v3",
        "/movie",
        "tmdbId",
        "tmdbId",
        "title",
        "lower",
        True,
        "movieCategory",
        "tmdb",
    ),
    "lidarr": ProductContract(
        "/api/v1",
        "/artist",
        "mbId",
        "foreignArtistId",
        "artistName",
        "title",
        False,
        "musicCategory",
        "lidarr",
    ),
    "whisparr": ProductContract(
        "/api/v3",
        "/movie",
        None,
        "foreignId",
        "title",
        "lower",
        True,
        "movieCategory",
        "stash",
    ),
}


class ManagedArrClient:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None):
        self._transport = transport

    async def lookup_content(
        self,
        connector_id: ConnectorId,
        base_url: str,
        api_key: str,
        canonical_id: int | str,
    ) -> int | None:
        contract = _contract(connector_id)
        params = (
            {contract.query_key: str(canonical_id)}
            if contract.query_key is not None
            else {}
        )
        response = await self._get(
            base_url,
            api_key,
            f"{contract.api_prefix}{contract.content_path}",
            params,
        )
        try:
            payload = response.json()
        except ValueError as error:
            raise ManagedArrIncompatibleError("The ARR lookup response is invalid.") from error
        return _content_id(
            payload,
            contract.canonical_field,
            canonical_id,
            filtered_by_server=contract.query_key is not None,
        )

    async def register_content(
        self,
        base_url: str,
        api_key: str,
        registration: ManagedRegistration,
    ) -> None:
        contract = _contract(registration.connector_id)
        effective = registration
        if registration.template is None:
            template = await self._lookup_template(
                base_url, api_key, contract, registration
            )
            if template is not None:
                effective = replace(registration, template=template)
        await self._post(
            base_url,
            api_key,
            f"{contract.api_prefix}{contract.content_path}",
            registration_payload(effective),
        )

    async def _lookup_template(
        self,
        base_url: str,
        api_key: str,
        contract: ProductContract,
        registration: ManagedRegistration,
    ) -> dict[str, Any] | None:
        try:
            canonical_id = _canonical_id(
                registration.connector_id, registration.canonical_id
            )
        except ValueError:
            return None
        canonical_text = str(canonical_id)
        prefix = f"{contract.lookup_term_prefix}:"
        if registration.connector_id == "whisparr" and ":" in canonical_text:
            term = canonical_text
        else:
            term = (
                canonical_text
                if canonical_text.startswith(prefix)
                else f"{prefix}{canonical_text}"
            )
        try:
            async with _client(self._transport) as client:
                response = await client.get(
                    f"{base_url}{contract.api_prefix}{contract.content_path}/lookup",
                    headers=_headers(api_key),
                    params={"term": term},
                )
        except httpx.HTTPError:
            return None
        if response.is_redirect or response.status_code != 200:
            return None
        try:
            payload = response.json()
        except ValueError:
            return None
        if not isinstance(payload, list):
            return None
        for entry in payload:
            if not isinstance(entry, dict):
                continue
            entry_id = entry.get(contract.canonical_field)
            if isinstance(canonical_id, int):
                matched = (
                    isinstance(entry_id, int)
                    and not isinstance(entry_id, bool)
                    and entry_id == canonical_id
                )
            else:
                matched = isinstance(entry_id, str) and entry_id.strip() == canonical_id
            if matched:
                return sanitize_registration_template(entry)
        return None

    async def push_release(
        self,
        connector_id: ConnectorId,
        base_url: str,
        api_key: str,
        release: Mapping[str, object],
    ) -> None:
        contract = _contract(connector_id)
        response = await self._post(
            base_url,
            api_key,
            f"{contract.api_prefix}/release/push",
            release_payload(release, contract.protocol_case),
        )
        try:
            payload = response.json()
        except ValueError as error:
            raise ManagedArrAmbiguousError("The ARR push response is invalid.") from error
        decision = _release_decision(payload, contract.release_returns_list)
        if decision["rejected"]:
            raise ManagedArrPolicyRejected()

    async def submission_records(
        self,
        connector_id: ConnectorId,
        base_url: str,
        api_key: str,
    ) -> list[dict[str, object]]:
        prefix = _contract(connector_id).api_prefix
        query = {"page": "1", "pageSize": "100"}
        queue = await self._get(base_url, api_key, f"{prefix}/queue", query)
        history = await self._get(base_url, api_key, f"{prefix}/history", query)
        return [*_records(queue), *_records(history)]

    async def managed_download_categories(
        self,
        connector_id: ConnectorId,
        base_url: str,
        api_key: str,
    ) -> tuple[str, ...]:
        contract = _contract(connector_id)
        response = await self._get(
            base_url, api_key, f"{contract.api_prefix}/downloadclient", {}
        )
        try:
            payload = response.json()
        except ValueError as error:
            raise ManagedArrIncompatibleError(
                "The ARR download client response is invalid."
            ) from error
        if not isinstance(payload, list) or not all(
            isinstance(item, dict) for item in payload
        ):
            raise ManagedArrIncompatibleError(
                "The ARR download client response is invalid."
            )
        categories = []
        for item in payload:
            if not bool(item.get("enable")):
                continue
            fields = item.get("fields")
            if not isinstance(fields, list):
                raise ManagedArrIncompatibleError(
                    "The ARR download client response is invalid."
                )
            category = next(
                (
                    field.get("value")
                    for field in fields
                    if isinstance(field, dict)
                    and field.get("name") == contract.download_category_field
                ),
                None,
            )
            if not isinstance(category, str) or not category.strip():
                raise ManagedArrIncompatibleError(
                    "The ARR download client category is unavailable."
                )
            categories.append(category.strip())
        return tuple(categories)

    async def _get(
        self,
        base_url: str,
        api_key: str,
        path: str,
        params: dict[str, str],
    ) -> httpx.Response:
        try:
            async with _client(self._transport) as client:
                response = await client.get(
                    f"{base_url}{path}", headers=_headers(api_key), params=params
                )
        except httpx.HTTPError as error:
            raise ManagedArrReadError("The ARR lookup request failed.") from error
        if response.is_redirect or response.status_code != 200:
            raise ManagedArrReadError("The ARR lookup request failed.")
        return response

    async def _post(
        self,
        base_url: str,
        api_key: str,
        path: str,
        payload: dict[str, object],
    ) -> httpx.Response:
        try:
            async with _client(self._transport) as client:
                response = await client.post(
                    f"{base_url}{path}", headers=_headers(api_key), json=payload
                )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as error:
            raise ManagedArrRetryableError("The ARR service did not accept a connection.") from error
        except httpx.HTTPError as error:
            raise ManagedArrAmbiguousError("The ARR mutation result is unknown.") from error
        if response.is_redirect:
            raise ManagedArrAmbiguousError("The ARR mutation result is unknown.")
        if not 200 <= response.status_code < 300:
            detail = (
                _extract_error_detail(response)
                if response.status_code in {400, 409, 422}
                else None
            )
            if detail:
                _LOGGER.warning(
                    "ARR POST %s rejected with HTTP %s: %s",
                    path,
                    response.status_code,
                    detail,
                )
            else:
                _LOGGER.warning(
                    "ARR POST %s rejected with HTTP %s",
                    path,
                    response.status_code,
                )
            if response.status_code in {404, 405, 501}:
                raise ManagedArrUnsupportedError(response.status_code, detail=detail)
            raise ManagedArrRejectedError(response.status_code, detail=detail)
        return response


def registration_payload(registration: ManagedRegistration) -> dict[str, object]:
    contract = _contract(registration.connector_id)
    title = _required_string(registration.title, "The content title is required.")
    root_folder_path = _required_string(
        registration.root_folder_path, "The root folder path is required."
    )
    quality_profile_id = _positive_integer(
        registration.quality_profile_id, "The quality profile identifier is invalid."
    )
    canonical_id = _canonical_id(registration.connector_id, registration.canonical_id)
    base: dict[str, object] = (
        sanitize_registration_template(registration.template)
        if registration.template is not None
        else {}
    )
    base.update(
        {
            contract.title_field: title,
            contract.canonical_field: canonical_id,
            "rootFolderPath": root_folder_path,
            "qualityProfileId": quality_profile_id,
            "monitored": True,
        }
    )
    if registration.connector_id == "radarr":
        base["minimumAvailability"] = "released"
        base["addOptions"] = {
            "monitor": "movieOnly",
            "searchForMovie": registration.search_on_add,
            "addMethod": "manual",
        }
        return base
    if registration.connector_id == "whisparr":
        base["addOptions"] = {
            "searchForMovie": registration.search_on_add,
            "addMethod": "manual",
        }
        return base
    base["monitorNewItems"] = "all"
    if registration.connector_id == "lidarr":
        if registration.metadata_profile_id is None:
            raise ValueError("The metadata profile identifier is required for Lidarr.")
        base["metadataProfileId"] = _positive_integer(
            registration.metadata_profile_id, "The metadata profile identifier is invalid."
        )
        base["addOptions"] = {
            "monitor": "all",
            "searchForMissingAlbums": registration.search_on_add,
        }
        return base
    base["addOptions"] = {
        "monitor": "all",
        "searchForMissingEpisodes": registration.search_on_add,
        "searchForCutoffUnmetEpisodes": False,
    }
    return base


def release_payload(
    release: Mapping[str, object], protocol_case: Literal["lower", "title"]
) -> dict[str, object]:
    protocol = _required_string(release.get("protocol"), "The release protocol is required.").lower()
    if protocol not in {"torrent", "usenet"}:
        raise ValueError("The release protocol is invalid.")
    payload: dict[str, object] = {
        "title": _required_string(release.get("title"), "The release title is required."),
        "protocol": protocol.title() if protocol_case == "title" else protocol,
        "publishDate": _required_string(
            release.get("publishDate"), "The release publish date is required."
        ),
    }
    for field in ("guid", "downloadUrl", "magnetUrl", "infoUrl", "indexer"):
        value = release.get(field)
        if isinstance(value, str) and value.strip():
            payload[field] = value.strip()
    if not any(field in payload for field in ("downloadUrl", "magnetUrl")):
        raise ValueError("A release URL is required.")
    for field in ("indexerId", "size", "seeders", "leechers"):
        value = release.get(field)
        if _is_nonnegative_integer(value):
            payload[field] = value
    return payload


def _client(transport: httpx.AsyncBaseTransport | None) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=transport,
        follow_redirects=False,
        timeout=httpx.Timeout(10, connect=5),
    )


def _headers(api_key: str) -> dict[str, str]:
    return {"X-Api-Key": api_key}


def _contract(connector_id: ConnectorId) -> ProductContract:
    try:
        return CONTRACTS[connector_id]
    except KeyError as error:
        raise ValueError("The ARR connector is unsupported.") from error


def _content_id(
    payload: object,
    canonical_field: str,
    canonical_id: int | str,
    *,
    filtered_by_server: bool = True,
) -> int | None:
    if not isinstance(payload, list):
        raise ManagedArrIncompatibleError("The ARR lookup response is invalid.")
    if not payload:
        return None
    if filtered_by_server:
        if len(payload) != 1 or not isinstance(payload[0], dict):
            raise ManagedArrIncompatibleError("The ARR lookup response is ambiguous.")
        item = payload[0]
        if item.get(canonical_field) != canonical_id:
            raise ManagedArrIncompatibleError("The ARR lookup response does not match.")
    else:
        if not all(isinstance(entry, dict) for entry in payload):
            raise ManagedArrIncompatibleError("The ARR lookup response is invalid.")
        matches = [entry for entry in payload if entry.get(canonical_field) == canonical_id]
        if not matches:
            return None
        if len(matches) != 1:
            raise ManagedArrIncompatibleError("The ARR lookup response is ambiguous.")
        item = matches[0]
    content_id = item.get("id")
    if not _is_positive_integer(content_id):
        raise ManagedArrIncompatibleError("The ARR content identifier is invalid.")
    return content_id


def _release_decision(payload: object, returns_list: bool) -> dict[str, object]:
    if returns_list:
        if not isinstance(payload, list) or len(payload) != 1:
            raise ManagedArrAmbiguousError("The ARR push response is ambiguous.")
        payload = payload[0]
    if not isinstance(payload, dict) or not isinstance(payload.get("rejected"), bool):
        raise ManagedArrAmbiguousError("The ARR push response is invalid.")
    return payload


def _records(response: httpx.Response) -> list[dict[str, object]]:
    try:
        payload = response.json()
    except ValueError as error:
        raise ManagedArrIncompatibleError("The ARR queue response is invalid.") from error
    records = payload.get("records") if isinstance(payload, dict) else None
    if not isinstance(records, list) or not all(isinstance(item, dict) for item in records):
        raise ManagedArrIncompatibleError("The ARR queue response is invalid.")
    return records


def _canonical_id(connector_id: ConnectorId, value: int | str) -> int | str:
    if connector_id == "lidarr":
        return _required_string(value, "The MusicBrainz identifier is required.")
    if connector_id == "whisparr":
        return _required_string(value, "The Whisparr foreign identifier is required.")
    return _positive_integer(value, "The metadata identifier is invalid.")


def _required_string(value: object, message: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(message)
    return value.strip()


def _positive_integer(value: object, message: str) -> int:
    if not _is_positive_integer(value):
        raise ValueError(message)
    return value


def _is_positive_integer(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _is_nonnegative_integer(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _extract_error_detail(response: httpx.Response) -> str | None:
    try:
        payload = response.json()
    except ValueError:
        text = response.text.strip()
        if not text or text.startswith("<"):
            return None
        return _clean_detail(text)
    parts: list[str] = []
    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict):
                message = item.get("errorMessage") or item.get("message")
                prop = item.get("propertyName")
                if isinstance(message, str) and message.strip():
                    if isinstance(prop, str) and prop.strip():
                        parts.append(f"{prop.strip()}: {message.strip()}")
                    else:
                        parts.append(message.strip())
            elif isinstance(item, str) and item.strip():
                parts.append(item.strip())
    elif isinstance(payload, dict):
        for key in ("message", "errorMessage", "error", "title"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                parts.append(value.strip())
                break
        errors = payload.get("errors")
        if isinstance(errors, dict):
            for field_name, field_errors in errors.items():
                if isinstance(field_errors, list):
                    for err in field_errors:
                        if isinstance(err, str) and err.strip():
                            parts.append(f"{field_name}: {err.strip()}")
                elif isinstance(field_errors, str) and field_errors.strip():
                    parts.append(f"{field_name}: {field_errors.strip()}")
    if not parts:
        return None
    return _clean_detail("; ".join(parts))


def _clean_detail(raw: str) -> str | None:
    collapsed = " ".join(raw.split())
    if not collapsed:
        return None
    redacted = redact_log_message(collapsed)
    if len(redacted) > _MAX_ERROR_DETAIL_LENGTH:
        return f"{redacted[: _MAX_ERROR_DETAIL_LENGTH - 3]}..."
    return redacted
