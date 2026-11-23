from __future__ import annotations

import asyncio
import base64
import socket
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.instances import ApplicationError
from app.main import create_app
from app.network import (
    PolicyTransport,
    resolve_and_validate_host,
    validate_upstream_url,
)


def _make_settings(
    tmp_path: Path,
    *,
    allowed_networks: tuple[str, ...] = ("172.18.0.0/16",),
    allowed_hosts: tuple[str, ...] = (),
) -> Settings:
    key_path = tmp_path / "master.key"
    key_path.write_text(base64.b64encode(b"k" * 32).decode(), encoding="utf-8")
    return Settings(
        database_path=tmp_path / "test.db",
        master_key_path=key_path,
        allowed_networks=tuple(ip_network(cidr) for cidr in allowed_networks),
        initial_admin_password="test-password",
        allowed_hosts=allowed_hosts,
    )


def _addrinfo_for(addresses: list[str], port: int) -> list[tuple[object, ...]]:
    entries: list[tuple[object, ...]] = []
    for raw in addresses:
        parsed = ip_address(raw)
        if parsed.version == 6:
            entries.append(
                (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (raw, port, 0, 0))
            )
        else:
            entries.append((socket.AF_INET, socket.SOCK_STREAM, 6, "", (raw, port)))
    return entries


def _login(client: TestClient) -> dict[str, str]:
    response = client.post("/api/v1/auth/login", json={"password": "test-password"})
    assert response.status_code == 200
    return {"X-CSRF-Token": response.json()["csrf_token"]}


def test_settings_from_environment_parses_allowed_hosts(tmp_path, monkeypatch):
    key_path = tmp_path / "master.key"
    key_path.write_text(base64.b64encode(b"m" * 32).decode(), encoding="utf-8")
    monkeypatch.setenv("ARR_DATABASE_PATH", str(tmp_path / "env.db"))
    monkeypatch.setenv("ARR_MASTER_KEY_FILE", str(key_path))
    monkeypatch.setenv("ARR_ALLOWED_NETWORKS", "172.18.0.0/16")
    monkeypatch.delenv("ARR_INITIAL_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("ARR_INITIAL_ADMIN_PASSWORD_FILE", raising=False)
    monkeypatch.delenv("ARR_ALLOWED_HOSTS", raising=False)

    empty_settings = Settings.from_environment()
    assert empty_settings.allowed_hosts == ()

    monkeypatch.setenv(
        "ARR_ALLOWED_HOSTS",
        " Sonarr , radarr. , ,  . , LIDARR.. , whisparr3 , PROWLARR , radarr ",
    )
    parsed = Settings.from_environment()
    assert parsed.allowed_hosts == (
        "sonarr",
        "radarr",
        "lidarr",
        "whisparr3",
        "prowlarr",
    )


@pytest.mark.parametrize(
    ("hostname", "port", "raw_url", "expected_url"),
    [
        ("sonarr", 8989, "http://sonarr:8989/", "http://sonarr:8989"),
        ("radarr", 7878, "http://Radarr.:7878/", "http://radarr:7878"),
        ("lidarr", 8686, "http://lidarr:8686", "http://lidarr:8686"),
        ("whisparr3", 6969, "http://whisparr3:6969/", "http://whisparr3:6969"),
        ("prowlarr", 9696, "https://prowlarr:9696", "https://prowlarr:9696"),
    ],
)
def test_allows_docker_compose_hostnames_in_allowlist_and_networks(
    tmp_path, hostname, port, raw_url, expected_url
):
    settings = _make_settings(
        tmp_path,
        allowed_networks=("172.18.0.0/16",),
        allowed_hosts=("sonarr", "radarr", "lidarr", "whisparr3", "prowlarr"),
    )
    calls: list[tuple[str, int, int]] = []

    def fake_resolver(host: str, target_port: int, *, type: int = 0):
        calls.append((host, target_port, type))
        return _addrinfo_for(["172.18.0.5"], target_port)

    normalized_url = validate_upstream_url(raw_url, settings, resolver=fake_resolver)
    assert normalized_url == expected_url
    assert calls == [(hostname, port, socket.SOCK_STREAM)]

    resolved_host, resolved_ips = resolve_and_validate_host(
        hostname, port, settings, resolver=fake_resolver
    )
    assert resolved_host == hostname
    assert resolved_ips == (IPv4Address("172.18.0.5"),)


@pytest.mark.parametrize(
    "hostname",
    [
        "localhost",
        "evil.example",
        "radarr.internal",
        "-leading-hyphen",
        "trailing-hyphen-",
        "under_score",
        "a" * 64,
        ".".join(["a" * 50] * 6),
    ],
)
def test_rejects_unlisted_or_invalid_hostnames_without_calling_resolver(
    tmp_path, hostname
):
    settings = _make_settings(
        tmp_path,
        allowed_networks=("172.18.0.0/16",),
        allowed_hosts=("radarr", "prowlarr"),
    )

    def forbidden_resolver(*args, **kwargs):
        raise AssertionError("DNS resolver must not be called for unlisted hosts.")

    with pytest.raises(ApplicationError) as exc_info:
        validate_upstream_url(
            f"http://{hostname}:7878", settings, resolver=forbidden_resolver
        )

    assert exc_info.value.code == "VALIDATION_ERROR"
    assert exc_info.value.status_code == 422


@pytest.mark.parametrize(
    ("allowed_networks", "resolved_addresses"),
    [
        (("0.0.0.0/0", "::/0"), ["169.254.169.254"]),
        (("0.0.0.0/0", "::/0"), ["100.100.100.200"]),
        (("0.0.0.0/0", "::/0"), ["192.0.0.192"]),
        (("0.0.0.0/0", "::/0"), ["fd00:ec2::254"]),
        (("0.0.0.0/0", "::/0"), ["169.254.1.10"]),
        (("0.0.0.0/0", "::/0"), ["fe80::1"]),
        (("0.0.0.0/0", "::/0"), ["::ffff:169.254.169.254"]),
        (("0.0.0.0/0", "::/0"), ["0.0.0.0"]),
        (("0.0.0.0/0", "::/0"), ["224.0.0.1"]),
        (("172.18.0.0/16",), ["93.184.216.34"]),
        (("172.18.0.0/16",), ["172.18.0.5", "93.184.216.34"]),
        (("172.18.0.0/16",), ["172.18.0.5", "169.254.169.254"]),
        (("172.18.0.0/16",), []),
    ],
)
def test_rejects_allowlisted_hostname_resolving_to_disallowed_or_mixed_ips(
    tmp_path, allowed_networks, resolved_addresses
):
    settings = _make_settings(
        tmp_path,
        allowed_networks=allowed_networks,
        allowed_hosts=("radarr",),
    )

    def fake_resolver(host: str, port: int, *, type: int = 0):
        return _addrinfo_for(resolved_addresses, port)

    with pytest.raises(ApplicationError) as exc_info:
        validate_upstream_url("http://radarr:7878", settings, resolver=fake_resolver)

    assert exc_info.value.code == "VALIDATION_ERROR"
    assert exc_info.value.status_code == 422


def test_rejects_allowlisted_hostname_on_dns_oserror(tmp_path):
    settings = _make_settings(
        tmp_path,
        allowed_networks=("172.18.0.0/16",),
        allowed_hosts=("radarr",),
    )

    def failing_resolver(host: str, port: int, *, type: int = 0):
        raise socket.gaierror("Name or service not known")

    with pytest.raises(ApplicationError) as exc_info:
        validate_upstream_url("http://radarr:7878", settings, resolver=failing_resolver)

    assert exc_info.value.code == "VALIDATION_ERROR"
    assert exc_info.value.status_code == 422


def test_policy_transport_pins_ip_preserves_host_sets_sni_and_closes_inner(tmp_path):
    settings = _make_settings(
        tmp_path,
        allowed_networks=("172.18.0.0/16", "fd00:1234::/64"),
        allowed_hosts=("radarr", "sonarr"),
    )
    observed: list[httpx.Request] = []
    closed = False

    class RecordingTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            observed.append(request)
            return httpx.Response(200, json={"ok": True})

        async def aclose(self) -> None:
            nonlocal closed
            closed = True

    def fake_resolver(host: str, port: int, *, type: int = 0):
        if host == "sonarr":
            return _addrinfo_for(["fd00:1234::5"], port)
        return _addrinfo_for(["172.18.0.5"], port)

    transport = PolicyTransport(
        settings, inner=RecordingTransport(), resolver=fake_resolver
    )

    async def _run() -> None:
        async with httpx.AsyncClient(transport=transport) as client:
            await client.get("http://radarr:7878/api/v3/system/status")
            await client.get("http://radarr:80/api/v3/system/status")
            await client.get("https://radarr:8443/api/v3/system/status")
            await client.get("https://radarr/api/v3/system/status")
            await client.get("https://172.18.0.5:8443/api/v3/system/status")
            await client.get("http://sonarr:8989/api/v3/system/status")
        assert closed is False
        await transport.shutdown()

    asyncio.run(_run())

    assert closed is True
    assert len(observed) == 6

    # HTTP with non-default port
    assert str(observed[0].url) == "http://172.18.0.5:7878/api/v3/system/status"
    assert observed[0].headers["host"] == "radarr:7878"
    assert "sni_hostname" not in observed[0].extensions

    # HTTP with explicit default port strips :80 from URL and Host
    assert str(observed[1].url) == "http://172.18.0.5/api/v3/system/status"
    assert observed[1].headers["host"] == "radarr"
    assert "sni_hostname" not in observed[1].extensions

    # HTTPS with DNS hostname and non-default port sets sni_hostname, Connection: close, and preserves Host
    assert str(observed[2].url) == "https://172.18.0.5:8443/api/v3/system/status"
    assert observed[2].headers["host"] == "radarr:8443"
    assert observed[2].headers["connection"] == "close"
    assert observed[2].extensions["sni_hostname"] == "radarr"

    # HTTPS with DNS hostname and default port
    assert str(observed[3].url) == "https://172.18.0.5/api/v3/system/status"
    assert observed[3].headers["host"] == "radarr"
    assert observed[3].headers["connection"] == "close"
    assert observed[3].extensions["sni_hostname"] == "radarr"

    # HTTPS with IP literal does not set sni_hostname
    assert str(observed[4].url) == "https://172.18.0.5:8443/api/v3/system/status"
    assert observed[4].headers["host"] == "172.18.0.5:8443"
    assert "sni_hostname" not in observed[4].extensions

    # IPv6 resolved address is bracketed in pinned URL
    assert str(observed[5].url) == "http://[fd00:1234::5]:8989/api/v3/system/status"
    assert observed[5].headers["host"] == "sonarr:8989"
    assert IPv6Address(observed[5].url.host) == IPv6Address("fd00:1234::5")


def test_policy_transport_blocks_runtime_dns_rebinding(tmp_path):
    settings = _make_settings(
        tmp_path,
        allowed_networks=("172.18.0.0/16",),
        allowed_hosts=("radarr",),
    )
    observed: list[httpx.Request] = []
    answers = iter([["172.18.0.5"], ["169.254.169.254"]])

    def rebinding_resolver(host: str, port: int, *, type: int = 0):
        return _addrinfo_for(next(answers), port)

    def handler(request: httpx.Request) -> httpx.Response:
        observed.append(request)
        return httpx.Response(200, json={"appName": "Radarr", "version": "6.0.1"})

    transport = PolicyTransport(
        settings,
        inner=httpx.MockTransport(handler),
        resolver=rebinding_resolver,
    )

    async def _run() -> None:
        async with httpx.AsyncClient(transport=transport) as client:
            first = await client.get("http://radarr:7878/api/v3/system/status")
            assert first.status_code == 200
            with pytest.raises(
                httpx.ConnectError,
                match="The upstream destination is blocked by URL policy.",
            ):
                await client.get("http://radarr:7878/api/v3/system/status")

    asyncio.run(_run())

    assert len(observed) == 1
    assert str(observed[0].url) == "http://172.18.0.5:7878/api/v3/system/status"
    assert observed[0].headers["host"] == "radarr:7878"


def test_end_to_end_api_registration_of_radarr_and_prowlarr_with_allowed_hosts(
    tmp_path, monkeypatch
):
    key_path = tmp_path / "master.key"
    key_path.write_text(base64.b64encode(b"z" * 32).decode(), encoding="utf-8")
    monkeypatch.setenv("ARR_DATABASE_PATH", str(tmp_path / "e2e.db"))
    monkeypatch.setenv("ARR_MASTER_KEY_FILE", str(key_path))
    monkeypatch.setenv("ARR_ALLOWED_NETWORKS", "172.18.0.0/16")
    monkeypatch.setenv("ARR_ALLOWED_HOSTS", "radarr,prowlarr")
    monkeypatch.setenv("ARR_INITIAL_ADMIN_PASSWORD", "test-password")
    monkeypatch.delenv("ARR_INITIAL_ADMIN_PASSWORD_FILE", raising=False)

    settings = Settings.from_environment()
    host_map = {
        "radarr": "172.18.0.5",
        "prowlarr": "172.18.0.6",
    }

    def fake_getaddrinfo(host: str, port: int, *args, **kwargs):
        if host not in host_map:
            raise socket.gaierror(f"Unexpected host lookup: {host}")
        return _addrinfo_for([host_map[host]], int(port))

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)

    observed: list[httpx.Request] = []

    def upstream_handler(request: httpx.Request) -> httpx.Response:
        observed.append(request)
        if request.url.port == 7878:
            return httpx.Response(200, json={"appName": "Radarr", "version": "6.0.1"})
        if request.url.port == 9696:
            return httpx.Response(200, json={"appName": "Prowlarr", "version": "2.1.0"})
        return httpx.Response(404)

    transport = PolicyTransport(settings, inner=httpx.MockTransport(upstream_handler))
    app = create_app(
        settings,
        transport=transport,
        start_submission_worker=False,
        start_health_monitor=False,
    )

    with TestClient(app, base_url="https://testserver") as client:
        headers = _login(client)

        radarr_response = client.post(
            "/api/v1/instances",
            json={
                "connector_id": "radarr",
                "alias": "Movies",
                "base_url": "http://radarr:7878",
                "api_key": "radarr-secret",
                "enabled": True,
            },
            headers=headers,
        )
        prowlarr_response = client.put(
            "/api/v1/prowlarr",
            json={
                "base_url": "http://prowlarr:9696",
                "api_key": "prowlarr-secret",
            },
            headers=headers,
        )
        blocked_response = client.post(
            "/api/v1/instances",
            json={
                "connector_id": "sonarr",
                "alias": "Unlisted",
                "base_url": "http://sonarr:8989",
                "api_key": "sonarr-secret",
                "enabled": True,
            },
            headers=headers,
        )

    assert radarr_response.status_code == 201
    assert radarr_response.json()["base_url"] == "http://radarr:7878"

    assert prowlarr_response.status_code == 200
    assert prowlarr_response.json()["base_url"] == "http://prowlarr:9696"

    assert blocked_response.status_code == 422
    assert blocked_response.json()["code"] == "VALIDATION_ERROR"

    assert len(observed) == 2
    assert str(observed[0].url) == "http://172.18.0.5:7878/api/v3/system/status"
    assert observed[0].headers["host"] == "radarr:7878"
    assert str(observed[1].url) == "http://172.18.0.6:9696/api/v1/system/status"
    assert observed[1].headers["host"] == "prowlarr:9696"


def test_create_app_instantiates_and_closes_owned_policy_transport(
    tmp_path, monkeypatch
):
    settings = _make_settings(
        tmp_path,
        allowed_networks=("172.18.0.0/16",),
        allowed_hosts=("radarr",),
    )
    created: list[PolicyTransport] = []
    shutdown_count = 0
    original_shutdown = PolicyTransport.shutdown

    class TrackingPolicyTransport(PolicyTransport):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created.append(self)

        async def shutdown(self) -> None:
            nonlocal shutdown_count
            shutdown_count += 1
            await original_shutdown(self)

    monkeypatch.setattr("app.main.PolicyTransport", TrackingPolicyTransport)

    app = create_app(
        settings,
        start_submission_worker=False,
        start_health_monitor=False,
    )
    assert len(created) == 1
    assert shutdown_count == 0

    with TestClient(app, base_url="https://testserver") as client:
        assert client.get("/healthz").status_code == 200
        assert app.state.health_monitor._transport is created[0]
        assert app.state.submission_worker._transport is created[0]

    assert shutdown_count == 1


@pytest.mark.parametrize(
    "scoped_url",
    [
        "http://[fd00:ec2::254%eth0]:80",
        "http://[fd00:ec2::254%25eth0]:80",
    ],
)
def test_scoped_ipv6_metadata_addresses_are_rejected(tmp_path, scoped_url):
    from ipaddress import ip_network

    from app.network import validate_ip_address

    settings = _make_settings(
        tmp_path,
        allowed_networks=("fd00::/8", "::/0"),
        allowed_hosts=("radarr",),
    )

    with pytest.raises(ApplicationError) as exc_info:
        validate_upstream_url(scoped_url, settings)
    assert exc_info.value.code == "VALIDATION_ERROR"

    with pytest.raises(ApplicationError) as ip_exc:
        validate_ip_address(IPv6Address("fd00:ec2::254%eth0"), (ip_network("fd00::/8"),))
    assert ip_exc.value.code == "VALIDATION_ERROR"

    transport = PolicyTransport(
        settings,
        inner=httpx.MockTransport(lambda req: httpx.Response(200)),
    )

    async def _run() -> None:
        async with httpx.AsyncClient(transport=transport) as client:
            with pytest.raises(
                httpx.ConnectError,
                match="The upstream destination is blocked by URL policy.",
            ):
                await client.get(f"{scoped_url}/api/v3/system/status")
        await transport.shutdown()

    asyncio.run(_run())


def test_policy_transport_concurrent_clients_do_not_abort_inflight_requests(tmp_path):
    settings = _make_settings(
        tmp_path,
        allowed_networks=("127.0.0.0/8",),
        allowed_hosts=("arr-local",),
    )

    async def _run() -> None:
        async def handle_client(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            try:
                request_line = await reader.readline()
                while True:
                    header_line = await reader.readline()
                    if not header_line or header_line == b"\r\n":
                        break
                if b"/slow" in request_line:
                    await asyncio.sleep(0.2)
                body = b'{"ok":true}'
                writer.write(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\n".encode()
                    + b"Connection: close\r\n\r\n"
                    + body
                )
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        transport = PolicyTransport(
            settings,
            resolver=lambda host, p, *, type=0: _addrinfo_for(["127.0.0.1"], p),
        )
        try:
            async def fetch(path: str) -> int:
                async with httpx.AsyncClient(transport=transport) as client:
                    response = await client.get(f"http://arr-local:{port}{path}")
                    return response.status_code

            slow_status, fast_status = await asyncio.gather(
                fetch("/slow"),
                fetch("/fast"),
            )
            assert slow_status == 200
            assert fast_status == 200
        finally:
            await transport.shutdown()
            server.close()
            await server.wait_closed()

    asyncio.run(_run())
