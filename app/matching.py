from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

import httpx

from app.crypto import ApiKeyCipher
from app.db import Database
from app.instances import ApplicationError
from app.managed_arr import sanitize_registration_template
from app.search import CachedMetadataMatch, SearchService


@dataclass(frozen=True)
class MatchContract:
    parse_path: str
    lookup_path: str
    parse_term_path: tuple[str, str]
    title_field: str
    canonical_field: str
    detail_field: str


CONTRACTS = {
    "sonarr": MatchContract(
        "/api/v3/parse",
        "/api/v3/series/lookup",
        ("parsedEpisodeInfo", "seriesTitle"),
        "title",
        "tvdbId",
        "network",
    ),
    "radarr": MatchContract(
        "/api/v3/parse",
        "/api/v3/movie/lookup",
        ("parsedMovieInfo", "movieTitle"),
        "title",
        "tmdbId",
        "studio",
    ),
    "lidarr": MatchContract(
        "/api/v1/parse",
        "/api/v1/artist/lookup",
        ("parsedAlbumInfo", "artistName"),
        "artistName",
        "foreignArtistId",
        "disambiguation",
    ),
    "whisparr": MatchContract(
        "/api/v3/parse",
        "/api/v3/movie/lookup",
        ("parsedMovieInfo", "movieTitle"),
        "title",
        "foreignId",
        "studioTitle",
    ),
}


@dataclass(frozen=True)
class MetadataMatchView:
    canonical_id: str
    title: str
    year: int | None
    detail: str


class MatchingService:
    def __init__(
        self,
        database: Database,
        cipher: ApiKeyCipher,
        search: SearchService,
        transport: httpx.AsyncBaseTransport | None,
    ):
        self._database = database
        self._cipher = cipher
        self._search = search
        self._transport = transport

    async def matches(self, owner: str, candidate_id: str) -> list[dict[str, object]]:
        candidate = self._search.candidate(owner, candidate_id)
        if candidate.route != "managed" or candidate.instance_id is None:
            raise ApplicationError(
                "STATE_CONFLICT", "A direct search candidate cannot use ARR matching.", 409
            )
        row = self._database.instance(candidate.instance_id)
        if row is None:
            raise ApplicationError("NOT_FOUND", "The ARR instance does not exist.", 404)
        connector_id = str(row["connector_id"])
        states = self._database.connector_states()
        if not states[connector_id] or not bool(row["enabled"]):
            raise ApplicationError("INSTANCE_DISABLED", "The ARR instance is disabled.", 409)

        contract = CONTRACTS[connector_id]
        api_key = self._cipher.decrypt(
            candidate.instance_id, str(row["api_key_encrypted"])
        )
        title = str(candidate.payload["title"])
        parsed = await self._request(
            str(row["base_url"]), api_key, contract.parse_path, {"title": title}
        )
        payload = await self._request(
            str(row["base_url"]),
            api_key,
            contract.lookup_path,
            {"term": _lookup_term(parsed, contract, candidate.query)},
        )
        if not isinstance(payload, list):
            raise ApplicationError(
                "UPSTREAM_UNAVAILABLE", "The ARR lookup response is invalid.", 502
            )
        matched_pairs: list[tuple[MetadataMatchView, dict[str, Any]]] = []
        for item in payload:
            view = _match_view(item, contract)
            if view is not None and isinstance(item, dict):
                matched_pairs.append((view, sanitize_registration_template(item)))
        if not matched_pairs:
            self._search.allow_fallback(owner, candidate_id)
            self._database.add_audit_event(
                "MATCH_LOOKUP_EMPTY",
                "ARR_INSTANCE",
                candidate.instance_id,
                {"match_count": 0},
            )
            raise ApplicationError(
                "NO_METADATA_MATCH", "The ARR service found no metadata match.", 409
            )
        self._search.cache_matches(
            owner,
            candidate_id,
            tuple(
                CachedMetadataMatch(**asdict(view), template=template)
                for view, template in matched_pairs
            ),
        )
        self._database.add_audit_event(
            "MATCH_LOOKUP_COMPLETED",
            "ARR_INSTANCE",
            candidate.instance_id,
            {"match_count": len(matched_pairs)},
        )
        return [asdict(view) for view, _template in matched_pairs]

    async def registration_settings(self, instance_id: str) -> dict[str, object]:
        row = self._database.instance(instance_id)
        if row is None:
            raise ApplicationError("NOT_FOUND", "The ARR instance does not exist.", 404)
        connector_id = str(row["connector_id"])
        states = self._database.connector_states()
        if not states[connector_id] or not bool(row["enabled"]):
            raise ApplicationError("INSTANCE_DISABLED", "The ARR instance is disabled.", 409)

        contract = CONTRACTS[connector_id]
        api_key = self._cipher.decrypt(instance_id, str(row["api_key_encrypted"]))
        api_path = contract.parse_path.rsplit("/", 1)[0]
        root_folders = await self._request(
            str(row["base_url"]), api_key, f"{api_path}/rootfolder", {}
        )
        quality_profiles = await self._request(
            str(row["base_url"]), api_key, f"{api_path}/qualityprofile", {}
        )
        settings: dict[str, object] = {
            "root_folders": _setting_views(root_folders, "path"),
            "quality_profiles": _setting_views(quality_profiles, "name"),
        }
        if connector_id == "lidarr":
            settings["metadata_profiles"] = _setting_views(
                await self._request(
                    str(row["base_url"]), api_key, f"{api_path}/metadataprofile", {}
                ),
                "name",
            )
        return settings

    async def validate_registration_selection(
        self,
        owner: str,
        candidate_id: str,
        canonical_id: str,
        root_folder_id: int,
        quality_profile_id: int,
        metadata_profile_id: int | None,
    ) -> tuple[
        CachedMetadataMatch,
        dict[str, object],
        dict[str, object],
        dict[str, object] | None,
    ]:
        match = self._search.metadata_match(owner, candidate_id, canonical_id)
        candidate = self._search.candidate(owner, candidate_id)
        if candidate.instance_id is None:
            raise ApplicationError(
                "STATE_CONFLICT", "The candidate has no ARR instance.", 409
            )
        row = self._database.instance(candidate.instance_id)
        if row is None:
            raise ApplicationError("NOT_FOUND", "The ARR instance does not exist.", 404)
        settings = await self.registration_settings(candidate.instance_id)
        root_folder = _selected_setting(
            settings["root_folders"], root_folder_id, "root folder"
        )
        quality_profile = _selected_setting(
            settings["quality_profiles"], quality_profile_id, "quality profile"
        )
        if str(row["connector_id"]) == "lidarr":
            if metadata_profile_id is None:
                raise ApplicationError(
                    "STATE_CONFLICT", "A metadata profile must be selected for Lidarr.", 409
                )
            metadata_profile = _selected_setting(
                settings["metadata_profiles"], metadata_profile_id, "metadata profile"
            )
        elif metadata_profile_id is not None:
            raise ApplicationError(
                "STATE_CONFLICT", "The selected ARR instance does not use metadata profiles.", 409
            )
        else:
            metadata_profile = None
        return match, root_folder, quality_profile, metadata_profile

    async def _request(
        self,
        base_url: str,
        api_key: str,
        path: str,
        params: dict[str, str],
    ) -> Any:
        try:
            async with httpx.AsyncClient(
                transport=self._transport,
                follow_redirects=False,
                timeout=httpx.Timeout(10, connect=5),
            ) as client:
                response = await client.get(
                    f"{base_url}{path}",
                    headers={"X-Api-Key": api_key},
                    params=params,
                )
        except httpx.HTTPError as error:
            raise ApplicationError(
                "UPSTREAM_UNAVAILABLE", "The ARR service is unavailable.", 502
            ) from error
        if response.is_redirect or response.status_code not in {200, 204}:
            raise ApplicationError(
                "UPSTREAM_UNAVAILABLE", "The ARR request failed.", 502
            )
        if response.status_code == 204:
            return None
        try:
            return response.json()
        except ValueError as error:
            raise ApplicationError(
                "UPSTREAM_UNAVAILABLE", "The ARR response is invalid.", 502
            ) from error


def _match_view(item: object, contract: MatchContract) -> MetadataMatchView | None:
    if not isinstance(item, dict):
        return None
    canonical_id = item.get(contract.canonical_field)
    title = item.get(contract.title_field)
    has_string_id = isinstance(canonical_id, str) and bool(canonical_id.strip())
    has_numeric_id = (
        isinstance(canonical_id, int)
        and not isinstance(canonical_id, bool)
        and canonical_id > 0
    )
    if (
        not (has_string_id or has_numeric_id)
        or not isinstance(title, str)
        or not title.strip()
    ):
        return None
    year = item.get("year")
    safe_year = (
        year
        if isinstance(year, int) and not isinstance(year, bool) and year > 0
        else None
    )
    detail = item.get(contract.detail_field)
    return MetadataMatchView(
        canonical_id=str(canonical_id),
        title=title,
        year=safe_year,
        detail=detail if isinstance(detail, str) else "",
    )


def _lookup_term(payload: object, contract: MatchContract, fallback: str) -> str:
    parent = payload
    for field in contract.parse_term_path:
        if not isinstance(parent, dict):
            return fallback
        parent = parent.get(field)
    return parent.strip() if isinstance(parent, str) and parent.strip() else fallback


def _setting_views(payload: object, label: str) -> list[dict[str, object]]:
    if not isinstance(payload, list):
        raise ApplicationError(
            "UPSTREAM_UNAVAILABLE", "The ARR settings response is invalid.", 502
        )
    views: list[dict[str, object]] = []
    for item in payload:
        if not isinstance(item, dict):
            raise ApplicationError(
                "UPSTREAM_UNAVAILABLE", "The ARR settings response is invalid.", 502
            )
        identifier = item.get("id")
        value = item.get(label)
        if (
            not isinstance(identifier, int)
            or isinstance(identifier, bool)
            or identifier <= 0
            or not isinstance(value, str)
            or not value.strip()
        ):
            raise ApplicationError(
                "UPSTREAM_UNAVAILABLE", "The ARR settings response is invalid.", 502
            )
        views.append({"id": identifier, label: value})
    return views


def _selected_setting(
    settings: object, identifier: int, setting_name: str
) -> dict[str, object]:
    if isinstance(settings, list):
        for setting in settings:
            if isinstance(setting, dict) and setting.get("id") == identifier:
                return setting
    raise ApplicationError(
        "STATE_CONFLICT", f"The selected {setting_name} is no longer available.", 409
    )
