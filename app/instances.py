from __future__ import annotations

import sqlite3
from dataclasses import asdict, dataclass
from ipaddress import IPv4Address, IPv6Address, ip_address
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import httpx

from app.config import Settings
from app.connectors import (
    CONNECTOR_BY_ID,
    CONNECTORS,
    ConnectorCompatibilityError,
    verify_connector,
)
from app.crypto import ApiKeyCipher
from app.db import Database, _now
from app.health import HealthMonitor

METADATA_ADDRESSES = {
    ip_address("100.100.100.200"),
    ip_address("169.254.169.254"),
    ip_address("192.0.0.192"),
    ip_address("fd00:ec2::254"),
}


@dataclass(frozen=True)
class InstanceView:
    instance_id: str
    connector_id: str
    alias: str
    label: str
    base_url: str
    enabled: bool


class ApplicationError(Exception):
    def __init__(self, code: str, message: str, status_code: int):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class InstanceService:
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

    def list_connectors(self) -> list[dict[str, object]]:
        states = self._database.connector_states()
        return [
            {
                "connector_id": connector.connector_id,
                "title": connector.title,
                "supported_major": connector.supported_major,
                "enabled": states[connector.connector_id],
                "instance_registration": connector.instance_registration,
            }
            for connector in CONNECTORS
        ]

    def list_instances(self) -> list[InstanceView]:
        return [self._view(dict(row)) for row in self._database.list_instances()]

    async def check(self, instance_id: str) -> dict[str, str]:
        row = self._database.instance(instance_id)
        if row is None:
            raise ApplicationError("NOT_FOUND", "The ARR instance does not exist.", 404)
        return await self._health.check_instance(instance_id)

    def set_connector_enabled(self, connector_id: str, enabled: bool) -> dict[str, object]:
        connector = CONNECTOR_BY_ID.get(connector_id)
        if connector is None:
            raise ApplicationError("NOT_FOUND", "The Connector does not exist.", 404)
        if not self._database.set_connector_enabled(connector_id, enabled):
            raise ApplicationError("NOT_FOUND", "The Connector does not exist.", 404)
        self._health.reset_connector(connector_id)
        return next(
            item for item in self.list_connectors() if item["connector_id"] == connector_id
        )

    async def register(
        self,
        connector_id: str,
        alias: str,
        base_url: str,
        api_key: str,
        enabled: bool,
    ) -> InstanceView:
        connector = CONNECTOR_BY_ID.get(connector_id)
        states = self._database.connector_states()
        if connector is None or not connector.instance_registration:
            raise ApplicationError("STATE_CONFLICT", "This Connector cannot register ARR instances.", 409)
        if not states[connector_id]:
            raise ApplicationError("INSTANCE_DISABLED", "This Connector is disabled.", 409)
        clean_alias = alias.strip()
        if not clean_alias or not api_key:
            raise ApplicationError("VALIDATION_ERROR", "Alias and API key are required.", 422)
        safe_url = validate_base_url(base_url, self._settings)
        try:
            await verify_connector(connector, safe_url, api_key, self._transport)
        except (ConnectorCompatibilityError, httpx.HTTPError) as error:
            raise ApplicationError("API_INCOMPATIBLE", str(error), 422) from error

        instance_id = str(uuid4())
        now = _now()
        values = {
            "instance_id": instance_id,
            "connector_id": connector_id,
            "alias": clean_alias,
            "alias_normalized": clean_alias.casefold(),
            "base_url": safe_url,
            "api_key_encrypted": self._cipher.encrypt(instance_id, api_key),
            "enabled": int(enabled),
            "created_at": now,
            "updated_at": now,
        }
        try:
            self._database.insert_instance(values)
        except sqlite3.IntegrityError as error:
            raise ApplicationError("STATE_CONFLICT", "This alias already exists for the Connector.", 409) from error
        return self._view(values)

    async def update(
        self, instance_id: str, supplied: dict[str, object]
    ) -> InstanceView:
        stored_row = self._database.instance(instance_id)
        if stored_row is None:
            raise ApplicationError("NOT_FOUND", "The ARR instance does not exist.", 404)
        stored = dict(stored_row)
        changes: dict[str, object] = {}
        changed_fields: list[str] = []

        if "alias" in supplied:
            clean_alias = str(supplied["alias"]).strip()
            if clean_alias != stored["alias"]:
                changes.update(alias=clean_alias, alias_normalized=clean_alias.casefold())
                changed_fields.append("alias")

        effective_url = str(stored["base_url"])
        if "base_url" in supplied:
            effective_url = validate_base_url(str(supplied["base_url"]), self._settings)
            if effective_url != stored["base_url"]:
                changes["base_url"] = effective_url
                changed_fields.append("base_url")

        supplied_key = supplied.get("api_key")
        must_verify = "api_key" in supplied or "base_url" in changed_fields
        if must_verify:
            stored_key = self._cipher.decrypt(
                instance_id, str(stored["api_key_encrypted"])
            )
            api_key = str(supplied_key) if "api_key" in supplied else stored_key
            connector = CONNECTOR_BY_ID[str(stored["connector_id"])]
            try:
                await verify_connector(connector, effective_url, api_key, self._transport)
            except (ConnectorCompatibilityError, httpx.HTTPError) as error:
                raise ApplicationError("API_INCOMPATIBLE", str(error), 422) from error
            if "api_key" in supplied and api_key != stored_key:
                changes["api_key_encrypted"] = self._cipher.encrypt(instance_id, api_key)
                changed_fields.append("api_key")

        if "enabled" in supplied and bool(supplied["enabled"]) != bool(stored["enabled"]):
            changes["enabled"] = int(bool(supplied["enabled"]))
            changed_fields.append("enabled")

        if not changes:
            return self._view(stored)
        try:
            updated = self._database.update_instance(instance_id, changes, changed_fields)
        except sqlite3.IntegrityError as error:
            raise ApplicationError(
                "STATE_CONFLICT", "This alias already exists for the Connector.", 409
            ) from error
        if not updated:
            raise ApplicationError("NOT_FOUND", "The ARR instance does not exist.", 404)
        if {"base_url", "api_key", "enabled"} & set(changed_fields):
            self._health.reset_instance(instance_id)
        return self._view(dict(updated))

    def delete(self, instance_id: str) -> None:
        try:
            deleted = self._database.delete_instance(instance_id)
        except sqlite3.IntegrityError as error:
            raise ApplicationError(
                "STATE_CONFLICT", "The ARR instance is still in use.", 409
            ) from error
        if not deleted:
            raise ApplicationError("NOT_FOUND", "The ARR instance does not exist.", 404)
        self._health.reset_instance(instance_id)

    @staticmethod
    def _view(values: dict[str, object]) -> InstanceView:
        connector = CONNECTOR_BY_ID[str(values["connector_id"])]
        return InstanceView(
            instance_id=str(values["instance_id"]),
            connector_id=connector.connector_id,
            alias=str(values["alias"]),
            label=f"{connector.title} · {values['alias']}",
            base_url=str(values["base_url"]),
            enabled=bool(values["enabled"]),
        )


def view_dict(view: InstanceView) -> dict[str, object]:
    return asdict(view)


def validate_base_url(base_url: str, settings: Settings) -> str:
    try:
        parsed = urlsplit(base_url.strip())
        port = parsed.port
    except ValueError as error:
        raise ApplicationError("VALIDATION_ERROR", "The URL is invalid.", 422) from error
    if parsed.scheme not in {"http", "https"}:
        raise ApplicationError("VALIDATION_ERROR", "The URL scheme is not allowed.", 422)
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ApplicationError("VALIDATION_ERROR", "The URL must contain only an origin.", 422)
    if parsed.path not in {"", "/"} or not parsed.hostname:
        raise ApplicationError("VALIDATION_ERROR", "The URL must contain only an origin.", 422)
    try:
        # shortcut: hostnames are excluded, add address-pinned transport before enabling DNS names.
        address: IPv4Address | IPv6Address = ip_address(parsed.hostname)
    except ValueError as error:
        raise ApplicationError("VALIDATION_ERROR", "The URL host must be an IP address.", 422) from error
    if (
        address.is_unspecified
        or address.is_multicast
        or address.is_link_local
        or address in METADATA_ADDRESSES
    ):
        raise ApplicationError("VALIDATION_ERROR", "The URL address is not allowed.", 422)
    if not any(address in network for network in settings.allowed_networks):
        raise ApplicationError("VALIDATION_ERROR", "The URL address is outside allowed networks.", 422)
    host = f"[{address}]" if address.version == 6 else str(address)
    authority = f"{host}:{port}" if port else host
    return urlunsplit((parsed.scheme, authority, "", "", ""))

