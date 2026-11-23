from __future__ import annotations

import secrets
import time
from dataclasses import asdict, dataclass, field, replace
from threading import RLock
from typing import Any, Literal

from app.connectors import CONNECTOR_BY_ID
from app.db import Database
from app.instances import ApplicationError
from app.prowlarr import ProwlarrService

CANDIDATE_LIFETIME_SECONDS = 15 * 60


@dataclass(frozen=True)
class CandidateView:
    candidate_id: str
    title: str
    indexer: str
    protocol: str
    size: int
    publish_time: str
    seeders: int | None
    leechers: int | None


@dataclass(frozen=True)
class CachedMetadataMatch:
    canonical_id: str
    title: str
    year: int | None
    detail: str
    template: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CachedCandidate:
    owner: str
    route: Literal["managed", "direct"]
    query: str
    instance_id: str | None
    expires_at: float
    payload: dict[str, Any]
    matches: tuple[CachedMetadataMatch, ...] = ()
    fallback_allowed: bool = False


class SearchService:
    def __init__(self, database: Database, prowlarr: ProwlarrService):
        self._database = database
        self._prowlarr = prowlarr
        self._candidates: dict[str, CachedCandidate] = {}
        self._lock = RLock()

    async def managed(
        self, owner: str, instance_id: str, query: str, indexer_ids: list[int]
    ) -> list[dict[str, object]]:
        instance = self._database.instance(instance_id)
        if instance is None:
            raise ApplicationError("NOT_FOUND", "The ARR instance does not exist.", 404)
        connector = CONNECTOR_BY_ID[str(instance["connector_id"])]
        states = self._database.connector_states()
        if not states["prowlarr"] or not states[connector.connector_id]:
            raise ApplicationError("CONNECTOR_DISABLED", "A required Connector is disabled.", 409)
        if not bool(instance["enabled"]):
            raise ApplicationError("INSTANCE_DISABLED", "The ARR instance is disabled.", 409)
        return await self._search(
            owner,
            "managed",
            query,
            list(connector.managed_categories),
            indexer_ids,
            instance_id,
        )

    async def direct(
        self,
        owner: str,
        query: str,
        category_ids: list[int],
        indexer_ids: list[int],
    ) -> list[dict[str, object]]:
        if not self._database.connector_states()["prowlarr"]:
            raise ApplicationError("CONNECTOR_DISABLED", "The Prowlarr Connector is disabled.", 409)
        return await self._search(
            owner, "direct", query, category_ids, indexer_ids, None
        )

    def candidate(self, owner: str, candidate_id: str) -> CachedCandidate:
        with self._lock:
            candidate = self._candidates.get(candidate_id)
            invalid = (
                candidate is None
                or candidate.owner != owner
                or candidate.expires_at <= time.monotonic()
            )
            if invalid:
                self._candidates.pop(candidate_id, None)
                raise ApplicationError("CANDIDATE_EXPIRED", "The candidate expired.", 410)
            return candidate

    def cache_matches(
        self,
        owner: str,
        candidate_id: str,
        matches: tuple[CachedMetadataMatch, ...],
    ) -> None:
        with self._lock:
            candidate = self.candidate(owner, candidate_id)
            if candidate.route != "managed":
                raise ApplicationError(
                    "STATE_CONFLICT",
                    "A direct search candidate cannot use ARR matching.",
                    409,
                )
            self._candidates[candidate_id] = replace(
                candidate, matches=matches, fallback_allowed=False
            )

    def allow_fallback(self, owner: str, candidate_id: str) -> None:
        with self._lock:
            candidate = self.candidate(owner, candidate_id)
            if candidate.route != "managed":
                raise ApplicationError(
                    "STATE_CONFLICT",
                    "A direct search candidate cannot use fallback.",
                    409,
                )
            self._candidates[candidate_id] = replace(
                candidate, fallback_allowed=True
            )

    def reject_matches(self, owner: str, candidate_id: str) -> dict[str, object]:
        with self._lock:
            candidate = self.candidate(owner, candidate_id)
            if candidate.route != "managed" or not candidate.matches:
                raise ApplicationError(
                    "STATE_CONFLICT",
                    "The candidate has no metadata matches to reject.",
                    409,
                )
            self._candidates[candidate_id] = replace(
                candidate, matches=(), fallback_allowed=True
            )
        self._database.add_audit_event(
            "MATCH_REJECTED",
            "ARR_INSTANCE",
            str(candidate.instance_id or ""),
            {"route": candidate.route},
        )
        return {"candidate_id": candidate_id, "fallback_allowed": True}

    def metadata_match(
        self, owner: str, candidate_id: str, canonical_id: str
    ) -> CachedMetadataMatch:
        candidate = self.candidate(owner, candidate_id)
        if candidate.route != "managed":
            raise ApplicationError(
                "STATE_CONFLICT",
                "A direct search candidate cannot use managed confirmation.",
                409,
            )
        for match in candidate.matches:
            if match.canonical_id == canonical_id:
                return match
        raise ApplicationError(
            "STATE_CONFLICT", "The metadata match is not available for this candidate.", 409
        )

    async def _search(
        self,
        owner: str,
        route: Literal["managed", "direct"],
        query: str,
        category_ids: list[int],
        indexer_ids: list[int],
        instance_id: str | None,
    ) -> list[dict[str, object]]:
        releases = await self._prowlarr.search_releases(query, category_ids, indexer_ids)
        expires_at = time.monotonic() + CANDIDATE_LIFETIME_SECONDS
        views: list[dict[str, object]] = []
        cached: dict[str, CachedCandidate] = {}
        for release in releases:
            view = _candidate_view(release)
            candidate_id = secrets.token_urlsafe(24)
            views.append(asdict(CandidateView(candidate_id=candidate_id, **view)))
            cached[candidate_id] = CachedCandidate(
                owner=owner,
                route=route,
                query=query,
                instance_id=instance_id,
                expires_at=expires_at,
                payload=release,
            )
        with self._lock:
            now = time.monotonic()
            self._candidates = {
                key: value
                for key, value in self._candidates.items()
                if value.expires_at > now
            }
            self._candidates.update(cached)
        self._database.add_audit_event(
            "SEARCH_EXECUTED",
            "ARR_INSTANCE" if instance_id else "PROWLARR",
            instance_id or "1",
            {
                "route": route,
                "query_length": len(query),
                "category_count": len(category_ids),
                "indexer_count": len(indexer_ids),
                "result_count": len(views),
            },
        )
        return views


def _candidate_view(release: dict[str, Any]) -> dict[str, object]:
    title = release.get("title")
    if not isinstance(title, str) or not title.strip():
        raise ApplicationError(
            "UPSTREAM_UNAVAILABLE", "Prowlarr returned an invalid release.", 502
        )
    protocol = release.get("protocol")
    if protocol not in {"unknown", "usenet", "torrent"}:
        protocol = "unknown"
    return {
        "title": title,
        "indexer": str(release.get("indexer") or "Unknown indexer"),
        "protocol": protocol,
        "size": _nonnegative_int(release.get("size")),
        "publish_time": str(release.get("publishDate") or ""),
        "seeders": _optional_int(release.get("seeders")),
        "leechers": _optional_int(release.get("leechers")),
    }


def _nonnegative_int(value: object) -> int:
    valid = isinstance(value, int) and not isinstance(value, bool) and value >= 0
    return value if valid else 0


def _optional_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None
