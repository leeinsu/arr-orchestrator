from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

import httpx
from cryptography.exceptions import InvalidTag

from app.config import Settings
from app.connectors import (
    CONNECTOR_BY_ID,
    ConnectorCompatibilityError,
    verify_connector,
)
from app.crypto import ApiKeyCipher
from app.db import Database
from app.health import HealthMonitor
from app.instances import ApplicationError, validate_base_url

DEFAULT_TIMEOUT = httpx.Timeout(10, connect=5)
SEARCH_TIMEOUT = httpx.Timeout(60, connect=5)
LOGGER = logging.getLogger("arr_orchestrator.prowlarr")


@dataclass(frozen=True)
class ProwlarrView:
    configured: bool
    connector_enabled: bool
    base_url: str | None
    api_key_configured: bool
    health_state: str


@dataclass(frozen=True)
class ProwlarrApplicationView:
    application_id: int
    name: str
    implementation: str
    sync_level: str
    instance_id: str | None
    instance_label: str | None


@dataclass(frozen=True)
class ProwlarrGrabRequest:
    base_url: str
    api_key: str
    release: dict[str, object]


@dataclass(frozen=True)
class ProwlarrDownloadCategory:
    client_name: str
    category: str


class ProwlarrPreCallError(Exception):
    pass


class ProwlarrRejectedError(Exception):
    def __init__(self, status_code: int):
        self.status_code = status_code
        super().__init__(f"Prowlarr rejected the release with status {status_code}.")


class ProwlarrAmbiguousError(Exception):
    pass


class ProwlarrService:
    def __init__(
        self,
        settings: Settings,
        database: Database,
        cipher: ApiKeyCipher,
        transport: httpx.AsyncBaseTransport | None = None,
        health: HealthMonitor | None = None,
    ):
        self._settings = settings
        self._database = database
        self._cipher = cipher
        self._transport = transport
        self._health = health or HealthMonitor(database, cipher, transport)

    def view(self) -> dict[str, object]:
        stored = self._database.prowlarr_settings()
        enabled = self._database.connector_states()["prowlarr"]
        return asdict(
            ProwlarrView(
                configured=stored is not None,
                connector_enabled=enabled,
                base_url=str(stored["base_url"]) if stored else None,
                api_key_configured=stored is not None,
                health_state=self._health.state("prowlarr", enabled=enabled),
            )
        )

    async def configure(self, base_url: str, api_key: str | None) -> dict[str, object]:
        stored_row = self._database.prowlarr_settings()
        stored = dict(stored_row) if stored_row else None
        if api_key is None and stored is None:
            raise ApplicationError("VALIDATION_ERROR", "The API key is required.", 422)

        safe_url = await asyncio.to_thread(validate_base_url, base_url, self._settings)
        stored_key = (
            self._cipher.decrypt_prowlarr(str(stored["api_key_encrypted"]))
            if stored
            else None
        )
        effective_key = api_key if api_key is not None else stored_key
        if not effective_key:
            raise ApplicationError("VALIDATION_ERROR", "The API key is required.", 422)
        await self._verify(safe_url, effective_key)

        changed_fields: list[str] = []
        if stored is None or safe_url != stored["base_url"]:
            changed_fields.append("base_url")
        if stored is None or effective_key != stored_key:
            changed_fields.append("api_key")
        if not changed_fields:
            return self.view()

        encrypted = (
            str(stored["api_key_encrypted"])
            if stored is not None and effective_key == stored_key
            else self._cipher.encrypt_prowlarr(effective_key)
        )
        self._database.upsert_prowlarr_settings(safe_url, encrypted, changed_fields)
        self._health.reset_prowlarr()
        return self.view()

    async def check(self) -> dict[str, str]:
        stored = self._database.prowlarr_settings()
        if stored is None:
            raise ApplicationError("STATE_CONFLICT", "Prowlarr is not configured.", 409)
        return await self._health.check_prowlarr()

    async def list_applications(self) -> list[dict[str, object]]:
        applications = await self._request("GET", "/api/v1/applications")
        if not isinstance(applications, list) or not all(
            isinstance(item, dict) for item in applications
        ):
            raise ApplicationError(
                "UPSTREAM_UNAVAILABLE", "Prowlarr returned an invalid response.", 502
            )
        return [asdict(self._application_view(item)) for item in applications]

    async def create_application(
        self,
        instance_id: str,
        sync_level: str,
        full_sync_confirmed: bool,
        *,
        existing_applications: list[dict[str, object]] | None = None,
    ) -> dict[str, object]:
        if sync_level not in {"addOnly", "fullSync"}:
            raise ApplicationError("VALIDATION_ERROR", "The sync level is invalid.", 422)
        if sync_level == "fullSync" and not full_sync_confirmed:
            raise ApplicationError(
                "VALIDATION_ERROR", "Full Sync requires confirmation.", 422
            )
        instance = self._database.instance(instance_id)
        if instance is None:
            raise ApplicationError("NOT_FOUND", "The ARR instance does not exist.", 404)
        states = self._database.connector_states()
        if not states["prowlarr"] or not states[str(instance["connector_id"])]:
            raise ApplicationError("INSTANCE_DISABLED", "A required Connector is disabled.", 409)
        if not bool(instance["enabled"]):
            raise ApplicationError("INSTANCE_DISABLED", "The ARR instance is disabled.", 409)

        applications = (
            existing_applications
            if existing_applications is not None
            else await self.list_applications()
        )
        existing = next(
            (item for item in applications if item.get("instance_id") == instance_id),
            None,
        )
        if existing is not None:
            if existing.get("sync_level") == sync_level:
                return existing
            raise ApplicationError(
                "STATE_CONFLICT",
                "A Prowlarr Application already exists for this ARR instance.",
                409,
            )

        schemas = await self._request("GET", "/api/v1/applications/schema")
        connector = CONNECTOR_BY_ID[str(instance["connector_id"])]
        schema = next(
            (
                item
                for item in schemas
                if isinstance(item, dict)
                and str(item.get("implementation", "")).casefold()
                == connector.title.casefold()
            ),
            None,
        ) if isinstance(schemas, list) else None
        if schema is None:
            raise ApplicationError(
                "API_INCOMPATIBLE", "Prowlarr lacks the required Application schema.", 422
            )

        settings = self._settings_row()
        values = {
            "prowlarrUrl": str(settings["base_url"]),
            "baseUrl": str(instance["base_url"]),
            "apiKey": self._cipher.decrypt(
                instance_id, str(instance["api_key_encrypted"])
            ),
        }
        fields = []
        for field in schema.get("fields", []):
            if not isinstance(field, dict):
                continue
            copied = dict(field)
            name = str(copied.get("name", ""))
            if name in values:
                copied["value"] = values[name]
            fields.append(copied)
        if not values.keys() <= {str(field.get("name", "")) for field in fields}:
            raise ApplicationError(
                "API_INCOMPATIBLE", "Prowlarr Application fields are incompatible.", 422
            )

        payload = dict(schema)
        payload.update(
            name=f"{connector.title} · {instance['alias']}",
            fields=fields,
            syncLevel=sync_level,
            tags=[],
        )
        created = await self._request("POST", "/api/v1/applications", payload)
        if not isinstance(created, dict) or not isinstance(created.get("id"), int):
            raise ApplicationError(
                "UPSTREAM_UNAVAILABLE", "Prowlarr returned an invalid response.", 502
            )
        application_id = int(created["id"])
        self._database.add_prowlarr_application_audit(
            "PROWLARR_APPLICATION_CREATED",
            application_id,
            {"instance_id": instance_id, "sync_level": sync_level},
        )
        return asdict(self._application_view(created))

    async def ensure_application_for_instance(
        self, instance_id: str
    ) -> dict[str, object]:
        if self._database.prowlarr_settings() is None:
            return {"status": "skipped", "reason": "prowlarr_not_configured"}
        instance = self._database.instance(instance_id)
        if instance is None:
            return {"status": "skipped", "reason": "disabled"}
        states = self._database.connector_states()
        if (
            not states["prowlarr"]
            or not states[str(instance["connector_id"])]
            or not bool(instance["enabled"])
        ):
            return {"status": "skipped", "reason": "disabled"}
        try:
            existing_applications = await self.list_applications()
            existing = next(
                (
                    item
                    for item in existing_applications
                    if item.get("instance_id") == instance_id
                ),
                None,
            )
            if existing is not None:
                return {
                    "status": "already_linked",
                    "application_id": existing["application_id"],
                }
            created = await self.create_application(
                instance_id,
                "addOnly",
                False,
                existing_applications=existing_applications,
            )
            return {
                "status": "linked",
                "application_id": created["application_id"],
            }
        except ApplicationError as error:
            LOGGER.warning(
                "Failed to link Prowlarr application for instance %s (%s): %s",
                instance_id,
                error.code,
                error.message,
            )
            return {
                "status": "failed",
                "code": error.code,
                "message": error.message,
            }
        except (AttributeError, KeyError, TypeError, ValueError):
            LOGGER.warning(
                "Failed to link Prowlarr application for instance %s: invalid upstream payload.",
                instance_id,
            )
            return {
                "status": "failed",
                "code": "UPSTREAM_UNAVAILABLE",
                "message": "Prowlarr returned an invalid response.",
            }

    async def delete_application(self, application_id: int) -> None:
        if application_id < 1:
            raise ApplicationError("VALIDATION_ERROR", "The Application ID is invalid.", 422)
        applications = await self._request("GET", "/api/v1/applications")
        application = next(
            (
                item
                for item in applications
                if isinstance(item, dict) and item.get("id") == application_id
            ),
            None,
        ) if isinstance(applications, list) else None
        if application is None:
            raise ApplicationError("NOT_FOUND", "The Prowlarr Application does not exist.", 404)
        await self._request("DELETE", f"/api/v1/applications/{application_id}")
        view = self._application_view(application)
        self._database.add_prowlarr_application_audit(
            "PROWLARR_APPLICATION_DELETED",
            application_id,
            {"instance_id": view.instance_id},
        )

    async def search_releases(
        self, query: str, category_ids: list[int], indexer_ids: list[int]
    ) -> list[dict[str, Any]]:
        result = await self._request(
            "GET",
            "/api/v1/search",
            query={
                "query": query,
                "type": "search",
                "categories": category_ids,
                "indexerIds": indexer_ids,
                "limit": 100,
                "offset": 0,
            },
            timeout=SEARCH_TIMEOUT,
        )
        if not isinstance(result, list) or not all(isinstance(item, dict) for item in result):
            raise ApplicationError(
                "UPSTREAM_UNAVAILABLE", "Prowlarr returned an invalid response.", 502
            )
        return result

    async def direct_download_categories(
        self, protocol: str
    ) -> tuple[ProwlarrDownloadCategory, ...]:
        result = await self._request("GET", "/api/v1/downloadclient")
        if not isinstance(result, list) or not all(
            isinstance(item, dict) for item in result
        ):
            raise ApplicationError(
                "UPSTREAM_UNAVAILABLE",
                "Prowlarr returned invalid download clients.",
                502,
            )
        compatible = [
            item
            for item in result
            if bool(item.get("enable"))
            and str(item.get("protocol", "")).strip().casefold() == protocol.casefold()
        ]
        if not compatible:
            raise ApplicationError(
                "DIRECT_CLIENT_UNAVAILABLE",
                "Prowlarr has no compatible enabled download client.",
                409,
            )
        categories = []
        for item in compatible:
            fields = item.get("fields")
            category = (
                next(
                    (
                        field.get("value")
                        for field in fields
                        if isinstance(field, dict) and field.get("name") == "category"
                    ),
                    None,
                )
                if isinstance(fields, list)
                else None
            )
            if not isinstance(category, str) or not category.strip():
                raise ApplicationError(
                    "DIRECT_CLIENT_UNAVAILABLE",
                    "A compatible Prowlarr download client needs a direct category.",
                    409,
                )
            client_name = str(item.get("name") or f"client {item.get('id', '?')}")
            categories.append(ProwlarrDownloadCategory(client_name, category.strip()))
        return tuple(categories)

    def prepare_grab(self, release: Mapping[str, object]) -> ProwlarrGrabRequest:
        guid = release.get("guid")
        indexer_id = release.get("indexerId")
        if not isinstance(guid, str) or not guid.strip():
            raise ValueError("The Prowlarr release GUID is invalid.")
        if (
            not isinstance(indexer_id, int)
            or isinstance(indexer_id, bool)
            or indexer_id <= 0
        ):
            raise ValueError("The Prowlarr release indexer identifier is invalid.")
        if not self._database.connector_states()["prowlarr"]:
            raise ProwlarrPreCallError("The Prowlarr Connector is disabled.")
        try:
            stored = self._settings_row()
            api_key = self._cipher.decrypt_prowlarr(
                str(stored["api_key_encrypted"])
            )
        except (ApplicationError, InvalidTag, KeyError, TypeError, ValueError) as error:
            raise ProwlarrPreCallError("Prowlarr settings are unavailable.") from error
        return ProwlarrGrabRequest(
            base_url=str(stored["base_url"]),
            api_key=api_key,
            release=dict(release),
        )

    async def grab_release(self, request: ProwlarrGrabRequest) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(
                transport=self._transport,
                follow_redirects=False,
                timeout=httpx.Timeout(30, connect=5),
            ) as client:
                response = await client.post(
                    f"{request.base_url}/api/v1/search",
                    headers={"X-Api-Key": request.api_key},
                    json=request.release,
                )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as error:
            LOGGER.warning("Prowlarr release grab unavailable before submission.")
            raise ProwlarrPreCallError("Prowlarr was unavailable before submission.") from error
        except httpx.RequestError as error:
            LOGGER.warning("Prowlarr release grab result is unknown after transport error.")
            raise ProwlarrAmbiguousError("The Prowlarr submission result is unknown.") from error
        if 400 <= response.status_code < 500:
            LOGGER.warning(
                "Prowlarr POST /api/v1/search rejected release with HTTP %s.",
                response.status_code,
            )
            raise ProwlarrRejectedError(response.status_code)
        if response.is_error or response.is_redirect:
            LOGGER.warning(
                "Prowlarr POST /api/v1/search returned ambiguous HTTP %s.",
                response.status_code,
            )
            raise ProwlarrAmbiguousError("The Prowlarr submission result is unknown.")
        if not 200 <= response.status_code < 300 or not response.content:
            LOGGER.warning(
                "Prowlarr POST /api/v1/search returned an empty or invalid acceptance (HTTP %s).",
                response.status_code,
            )
            raise ProwlarrAmbiguousError("Prowlarr returned an invalid acceptance.")
        try:
            result = response.json()
        except ValueError as error:
            LOGGER.warning("Prowlarr POST /api/v1/search returned non-JSON acceptance.")
            raise ProwlarrAmbiguousError(
                "Prowlarr returned an invalid acceptance."
            ) from error
        if not isinstance(result, dict):
            LOGGER.warning("Prowlarr POST /api/v1/search returned unexpected JSON acceptance.")
            raise ProwlarrAmbiguousError("Prowlarr returned an invalid acceptance.")
        return result

    async def history(self, indexer_id: int | None = None) -> list[dict[str, Any]]:
        if indexer_id is not None and (
            not isinstance(indexer_id, int)
            or isinstance(indexer_id, bool)
            or indexer_id <= 0
        ):
            raise ValueError("The Prowlarr indexer identifier is invalid.")
        query: dict[str, object] = {
            "page": 1,
            "pageSize": 100,
            "sortKey": "date",
            "sortDirection": "descending",
        }
        if indexer_id is not None:
            query["indexerIds"] = indexer_id
        result = await self._request("GET", "/api/v1/history", query=query)
        if not isinstance(result, dict):
            raise ApplicationError(
                "UPSTREAM_UNAVAILABLE", "Prowlarr returned invalid history.", 502
            )
        records = result.get("records")
        if not isinstance(records, list) or not all(
            isinstance(record, dict) for record in records
        ):
            raise ApplicationError(
                "UPSTREAM_UNAVAILABLE", "Prowlarr returned invalid history.", 502
            )
        return records

    def _settings_row(self) -> dict[str, Any]:
        stored = self._database.prowlarr_settings()
        if stored is None:
            raise ApplicationError("STATE_CONFLICT", "Prowlarr is not configured.", 409)
        return dict(stored)

    async def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, object] | None = None,
        query: dict[str, object] | None = None,
        timeout: httpx.Timeout | None = None,
    ) -> Any:
        stored = self._settings_row()
        request_timeout = timeout or DEFAULT_TIMEOUT
        try:
            async with httpx.AsyncClient(
                transport=self._transport, follow_redirects=False, timeout=request_timeout
            ) as client:
                response = await client.request(
                    method,
                    f"{stored['base_url']}{path}",
                    headers={
                        "X-Api-Key": self._cipher.decrypt_prowlarr(
                            str(stored["api_key_encrypted"])
                        )
                    },
                    json=payload,
                    params=query,
                )
        except httpx.TimeoutException as error:
            raise ApplicationError("UPSTREAM_TIMEOUT", "Prowlarr timed out.", 504) from error
        except httpx.RequestError as error:
            raise ApplicationError(
                "UPSTREAM_UNAVAILABLE", "Prowlarr is unavailable.", 503
            ) from error
        if response.status_code in {401, 403}:
            raise ApplicationError("AUTH_FAILED", "Prowlarr rejected authentication.", 502)
        if response.status_code == 404:
            raise ApplicationError("NOT_FOUND", "The Prowlarr resource does not exist.", 404)
        if response.is_error or response.is_redirect:
            raise ApplicationError("STATE_CONFLICT", "Prowlarr rejected the request.", 409)
        if response.status_code == 204 or not response.content:
            return None
        try:
            return response.json()
        except ValueError as error:
            raise ApplicationError(
                "UPSTREAM_UNAVAILABLE", "Prowlarr returned an invalid response.", 502
            ) from error

    def _application_view(self, application: dict[str, Any]) -> ProwlarrApplicationView:
        raw_fields = application.get("fields")
        fields = raw_fields if isinstance(raw_fields, list) else []
        base_url = next(
            (
                str(field.get("value"))
                for field in fields
                if isinstance(field, dict)
                and field.get("name") == "baseUrl"
                and field.get("value") is not None
            ),
            None,
        )
        normalized_base_url = (
            base_url.strip().rstrip("/").casefold() if base_url is not None else None
        )
        instance = next(
            (
                row
                for row in self._database.list_instances()
                if normalized_base_url is not None
                and str(row["base_url"]).strip().rstrip("/").casefold()
                == normalized_base_url
            ),
            None,
        )
        connector = CONNECTOR_BY_ID[str(instance["connector_id"])] if instance else None
        return ProwlarrApplicationView(
            application_id=int(application.get("id", 0)),
            name=str(application.get("name", "Unnamed Application")),
            implementation=str(application.get("implementation", "Unknown")),
            sync_level=str(application.get("syncLevel", "disabled")),
            instance_id=str(instance["instance_id"]) if instance else None,
            instance_label=(
                f"{connector.title} · {instance['alias']}" if instance and connector else None
            ),
        )

    async def _verify(self, base_url: str, api_key: str) -> None:
        try:
            await verify_connector(
                CONNECTOR_BY_ID["prowlarr"], base_url, api_key, self._transport
            )
        except (ConnectorCompatibilityError, httpx.HTTPError) as error:
            raise ApplicationError("API_INCOMPATIBLE", str(error), 422) from error
