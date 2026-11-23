from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

import httpx
from cryptography.exceptions import InvalidTag

from app.connectors import (
    CONNECTOR_BY_ID,
    ConnectorAuthenticationError,
    ConnectorCompatibilityError,
    verify_connector,
)
from app.crypto import ApiKeyCipher
from app.db import Database, _now

HealthState = Literal[
    "UNKNOWN",
    "ONLINE",
    "OFFLINE",
    "UNAUTHORIZED",
    "INCOMPATIBLE",
    "DISABLED",
]


@dataclass
class _HealthStatus:
    state: HealthState = "UNKNOWN"
    failures: int = 0
    recoveries: int = 0
    checked_at: str | None = None


class HealthMonitor:
    def __init__(
        self,
        database: Database,
        cipher: ApiKeyCipher,
        transport: httpx.AsyncBaseTransport | None = None,
        *,
        interval: float = 60,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self._database = database
        self._cipher = cipher
        self._transport = transport
        self._interval = interval
        self._sleep = sleep
        self._statuses: dict[str, _HealthStatus] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def state(self, target: str, *, enabled: bool = True) -> HealthState:
        if not enabled:
            return "DISABLED"
        return self._statuses.get(target, _HealthStatus()).state

    def reset_instance(self, instance_id: str) -> None:
        self._statuses.pop(self._instance_target(instance_id), None)

    def reset_prowlarr(self) -> None:
        self._statuses.pop("prowlarr", None)

    def reset_connector(self, connector_id: str) -> None:
        if connector_id == "prowlarr":
            self.reset_prowlarr()
            return
        for row in self._database.list_instances():
            if str(row["connector_id"]) == connector_id:
                self.reset_instance(str(row["instance_id"]))

    async def check_instance(self, instance_id: str) -> dict[str, str]:
        row = self._database.instance(instance_id)
        if row is None:
            raise KeyError(instance_id)
        stored = dict(row)
        connector_id = str(stored["connector_id"])
        enabled = bool(stored["enabled"]) and self._database.connector_states()[
            connector_id
        ]
        target = self._instance_target(instance_id)
        if not enabled:
            return self._disabled(target, instance_id=instance_id)
        return await self._probe(
            target,
            connector_id,
            str(stored["base_url"]),
            lambda: self._cipher.decrypt(
                instance_id, str(stored["api_key_encrypted"])
            ),
            instance_id=instance_id,
        )

    async def check_prowlarr(self) -> dict[str, str]:
        stored = self._database.prowlarr_settings()
        if stored is None:
            raise KeyError("prowlarr")
        if not self._database.connector_states()["prowlarr"]:
            return self._disabled("prowlarr")
        return await self._probe(
            "prowlarr",
            "prowlarr",
            str(stored["base_url"]),
            lambda: self._cipher.decrypt_prowlarr(str(stored["api_key_encrypted"])),
        )

    async def run_once(self) -> None:
        checks = []
        states = self._database.connector_states()
        if self._database.prowlarr_settings() is not None and states["prowlarr"]:
            checks.append(self.check_prowlarr())
        checks.extend(
            self.check_instance(str(row["instance_id"]))
            for row in self._database.list_instances()
            if bool(row["enabled"]) and states[str(row["connector_id"])]
        )
        if checks:
            await asyncio.gather(*checks)

    async def run_forever(self) -> None:
        while True:
            await self._sleep(self._interval)
            await self.run_once()

    async def _probe(
        self,
        target: str,
        connector_id: str,
        base_url: str,
        api_key: Callable[[], str],
        *,
        instance_id: str | None = None,
    ) -> dict[str, str]:
        lock = self._locks.setdefault(target, asyncio.Lock())
        async with lock:
            status = self._statuses.setdefault(target, _HealthStatus())
            try:
                await verify_connector(
                    CONNECTOR_BY_ID[connector_id],
                    base_url,
                    api_key(),
                    self._transport,
                    timeout=httpx.Timeout(3),
                )
            except ConnectorAuthenticationError:
                status.state = "UNAUTHORIZED"
                status.failures = 0
                status.recoveries = 0
            except (ConnectorCompatibilityError, InvalidTag, KeyError, TypeError, ValueError):
                status.state = "INCOMPATIBLE"
                status.failures = 0
                status.recoveries = 0
            except httpx.HTTPError:
                status.failures += 1
                status.recoveries = 0
                if status.failures >= 3:
                    status.state = "OFFLINE"
            else:
                status.failures = 0
                if status.state == "OFFLINE":
                    status.recoveries += 1
                    if status.recoveries >= 2:
                        status.state = "ONLINE"
                        status.recoveries = 0
                else:
                    status.state = "ONLINE"
                    status.recoveries = 0
            status.checked_at = _now()
            return self._result(status, instance_id)

    def _disabled(
        self, target: str, *, instance_id: str | None = None
    ) -> dict[str, str]:
        status = self._statuses.setdefault(target, _HealthStatus())
        status.state = "DISABLED"
        status.failures = 0
        status.recoveries = 0
        status.checked_at = _now()
        return self._result(status, instance_id)

    @staticmethod
    def _result(
        status: _HealthStatus, instance_id: str | None = None
    ) -> dict[str, str]:
        result = {"state": status.state, "checked_at": str(status.checked_at)}
        if instance_id is not None:
            result["instance_id"] = instance_id
        return result

    @staticmethod
    def _instance_target(instance_id: str) -> str:
        return f"instance:{instance_id}"
