import asyncio
import base64
from datetime import UTC, datetime

import httpx
import pytest

from app.config import Settings
from app.crypto import ApiKeyCipher
from app.db import Database
from app.health import HealthMonitor


def make_monitor(tmp_path, transport):
    key_path = tmp_path / "master.key"
    key_path.write_text(base64.b64encode(b"k" * 32).decode())
    settings = Settings(
        database_path=tmp_path / "test.db",
        master_key_path=key_path,
        allowed_networks=(),
        initial_admin_password="test-password",
    )
    database = Database(settings.database_path)
    database.initialize()
    cipher = ApiKeyCipher.from_file(key_path)
    return database, cipher, HealthMonitor(database, cipher, transport)


def insert_instance(database, cipher, instance_id="radarr-1", *, enabled=True):
    now = datetime.now(UTC).isoformat()
    database.insert_instance(
        {
            "instance_id": instance_id,
            "connector_id": "radarr",
            "alias": instance_id,
            "alias_normalized": instance_id,
            "base_url": f"http://{instance_id}.test",
            "api_key_encrypted": cipher.encrypt(instance_id, "secret-key"),
            "enabled": int(enabled),
            "created_at": now,
            "updated_at": now,
        }
    )


def test_connection_threshold_and_recovery_hysteresis(tmp_path):
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        if calls <= 3:
            raise httpx.ConnectError("offline", request=request)
        return httpx.Response(200, json={"appName": "Radarr", "version": "6.1.0"})

    database, cipher, monitor = make_monitor(tmp_path, httpx.MockTransport(handler))
    insert_instance(database, cipher)

    states = [
        asyncio.run(monitor.check_instance("radarr-1"))["state"]
        for _ in range(5)
    ]

    assert states == ["UNKNOWN", "UNKNOWN", "OFFLINE", "OFFLINE", "ONLINE"]


def test_terminal_states_are_immediate_and_disabled_skips_http(tmp_path):
    responses = iter(
        [
            httpx.Response(401),
            httpx.Response(200, json={"appName": "Sonarr", "version": "4.1.0"}),
        ]
    )
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        return next(responses)

    database, cipher, monitor = make_monitor(tmp_path, httpx.MockTransport(handler))
    insert_instance(database, cipher)

    unauthorized = asyncio.run(monitor.check_instance("radarr-1"))
    incompatible = asyncio.run(monitor.check_instance("radarr-1"))
    database.set_connector_enabled("radarr", False)
    disabled = asyncio.run(monitor.check_instance("radarr-1"))

    assert unauthorized["state"] == "UNAUTHORIZED"
    assert incompatible["state"] == "INCOMPATIBLE"
    assert disabled["state"] == "DISABLED"
    assert calls == 2


def test_checks_share_target_locks_and_run_different_targets_concurrently(tmp_path):
    active = 0
    maximum = 0

    async def handler(request):
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        await asyncio.sleep(0.01)
        active -= 1
        return httpx.Response(200, json={"appName": "Radarr", "version": "6.1.0"})

    database, cipher, monitor = make_monitor(tmp_path, httpx.MockTransport(handler))
    insert_instance(database, cipher)

    async def check_same_target():
        await asyncio.gather(
            monitor.run_once(),
            monitor.check_instance("radarr-1"),
        )

    asyncio.run(check_same_target())
    assert maximum == 1

    insert_instance(database, cipher, "radarr-2")
    maximum = 0
    asyncio.run(monitor.run_once())
    assert maximum == 2


def test_monitor_waits_sixty_seconds_before_each_cycle(tmp_path):
    delays = []

    class StopMonitor(Exception):
        pass

    async def stop_after_delay(delay):
        delays.append(delay)
        raise StopMonitor

    database, cipher, _ = make_monitor(tmp_path, httpx.MockTransport(lambda request: None))
    monitor = HealthMonitor(database, cipher, sleep=stop_after_delay)

    with pytest.raises(StopMonitor):
        asyncio.run(monitor.run_forever())

    assert delays == [60]
