from __future__ import annotations

import asyncio
import base64
import os
from ipaddress import ip_network
from pathlib import Path

import httpx
import pytest

from app.config import Settings
from app.connectors import (
    CONNECTOR_BY_ID,
    ConnectorAuthenticationError,
    verify_connector,
)
from app.crypto import ApiKeyCipher
from app.db import Database
from app.instances import InstanceService
from app.managed_arr import ManagedArrClient
from app.matching import MatchingService
from app.prowlarr import ProwlarrService
from app.search import SearchService

pytestmark = pytest.mark.skipif(
    os.environ.get("ARR_LIVE_READONLY_TESTS") != "1",
    reason="Set ARR_LIVE_READONLY_TESTS=1 to run read-only live contract tests against .env.",
)


class ReadOnlyGuardTransport(httpx.AsyncBaseTransport):
    """Hard transport guard that rejects every non-GET HTTP request."""

    def __init__(self) -> None:
        self._inner = httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method.upper() != "GET":
            raise RuntimeError(
                f"Blocked non-GET request during live read-only test: {request.method} {request.url.path}"
            )
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def _load_dotenv() -> dict[str, str]:
    env_path = Path(__file__).resolve().parent.parent / ".env"
    if not env_path.is_file():
        pytest.skip(".env is not present.")
    values: dict[str, str] = {}
    for raw_line in env_path.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _normalize_url(value: str) -> str:
    cleaned = value.strip().rstrip("/")
    return f"http://{cleaned}" if cleaned and "://" not in cleaned else cleaned


def _target(env: dict[str, str], url_key: str, api_key_name: str) -> tuple[str, str]:
    base_url = _normalize_url(env.get(url_key, ""))
    api_key = env.get(api_key_name, "").strip()
    if not base_url or not api_key:
        pytest.skip(f"Missing {url_key} or {api_key_name} in .env.")
    return base_url, api_key


@pytest.mark.parametrize(
    ("connector_id", "url_key", "api_key_name"),
    [
        ("sonarr", "SONARR_PATH", "SONARR_API_KEY"),
        ("radarr", "RADARR_PATH", "RADARR_API_KEY"),
        ("lidarr", "LIDARR_PATH", "LIDARR_API_KEY"),
        ("whisparr", "WHISPARR_3_PATH", "WHISPARR_3_API_KEY"),
        ("prowlarr", "PROWLARR_PATH", "PROWLARR_API_KEY"),
    ],
)
def test_live_connector_status_and_auth_rejection(connector_id, url_key, api_key_name):
    env = _load_dotenv()
    base_url, api_key = _target(env, url_key, api_key_name)
    spec = CONNECTOR_BY_ID[connector_id]

    async def _run() -> None:
        transport = ReadOnlyGuardTransport()
        try:
            await verify_connector(spec, base_url, api_key, transport)
            with pytest.raises(ConnectorAuthenticationError):
                await verify_connector(spec, base_url, "invalid-live-test-key", transport)
        finally:
            await transport.aclose()

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("connector_id", "url_key", "api_key_name", "sample_title", "sample_query", "missing_id"),
    [
        (
            "sonarr",
            "SONARR_PATH",
            "SONARR_API_KEY",
            "Breaking.Bad.S01E01.1080p.BluRay.x264",
            "Breaking Bad",
            999999999,
        ),
        (
            "radarr",
            "RADARR_PATH",
            "RADARR_API_KEY",
            "The.Matrix.1999.1080p.BluRay.x264",
            "The Matrix",
            999999999,
        ),
        (
            "lidarr",
            "LIDARR_PATH",
            "LIDARR_API_KEY",
            "Pink Floyd - The Dark Side of the Moon (1973) FLAC",
            "Pink Floyd",
            "00000000-0000-0000-0000-000000000000",
        ),
        (
            "whisparr",
            "WHISPARR_3_PATH",
            "WHISPARR_3_API_KEY",
            "Example.Scene.2024.1080p",
            "test",
            "00000000-0000-0000-0000-000000000000",
        ),
    ],
)
def test_live_arr_readonly_contracts(
    tmp_path, connector_id, url_key, api_key_name, sample_title, sample_query, missing_id
):
    env = _load_dotenv()
    base_url, api_key = _target(env, url_key, api_key_name)

    async def _run() -> None:
        transport = ReadOnlyGuardTransport()
        try:
            key_file = tmp_path / "master.key"
            key_file.write_text(base64.b64encode(os.urandom(32)).decode())
            settings = Settings(
                database_path=tmp_path / "live.db",
                master_key_path=key_file,
                allowed_networks=(ip_network("0.0.0.0/0"), ip_network("::/0")),
                initial_admin_password="test-password",
            )
            database = Database(settings.database_path)
            database.initialize()
            cipher = ApiKeyCipher.from_file(key_file)
            prowlarr = ProwlarrService(settings, database, cipher, transport)
            search = SearchService(database, prowlarr)
            matching = MatchingService(database, cipher, search, transport)
            instances = InstanceService(settings, database, cipher, transport)
            managed = ManagedArrClient(transport)

            view = await instances.register(
                connector_id=connector_id,
                alias=f"live-{connector_id}",
                base_url=base_url,
                api_key=api_key,
                enabled=True,
            )
            reg_settings = await matching.registration_settings(view.instance_id)
            assert reg_settings["root_folders"]
            assert reg_settings["quality_profiles"]
            if connector_id == "lidarr":
                assert reg_settings["metadata_profiles"]

            # Seed one synthetic cached candidate so MatchingService exercises live parse + lookup
            from time import monotonic

            from app.search import CachedCandidate

            search._candidates["live-cand"] = CachedCandidate(
                owner="live-session",
                route="managed",
                query=sample_query,
                instance_id=view.instance_id,
                expires_at=monotonic() + 300,
                payload={"title": sample_title},
            )
            matches = await matching.matches("live-session", "live-cand")
            assert matches
            assert matches[0]["canonical_id"]

            assert (
                await managed.lookup_content(connector_id, base_url, api_key, missing_id)
                is None
            )
            records = await managed.submission_records(connector_id, base_url, api_key)
            assert isinstance(records, list)
            categories = await managed.managed_download_categories(
                connector_id, base_url, api_key
            )
            assert categories
        finally:
            await transport.aclose()

    asyncio.run(_run())


def test_live_prowlarr_readonly_contracts_and_search(tmp_path):
    env = _load_dotenv()
    p_url, p_key = _target(env, "PROWLARR_PATH", "PROWLARR_API_KEY")
    r_url, r_key = _target(env, "RADARR_PATH", "RADARR_API_KEY")

    async def _run() -> None:
        transport = ReadOnlyGuardTransport()
        try:
            key_file = tmp_path / "master.key"
            key_file.write_text(base64.b64encode(os.urandom(32)).decode())
            settings = Settings(
                database_path=tmp_path / "live-prowlarr.db",
                master_key_path=key_file,
                allowed_networks=(ip_network("0.0.0.0/0"), ip_network("::/0")),
                initial_admin_password="test-password",
            )
            database = Database(settings.database_path)
            database.initialize()
            cipher = ApiKeyCipher.from_file(key_file)
            prowlarr = ProwlarrService(settings, database, cipher, transport)
            search = SearchService(database, prowlarr)
            matching = MatchingService(database, cipher, search, transport)
            instances = InstanceService(settings, database, cipher, transport)

            await prowlarr.configure(p_url, p_key)
            apps = await prowlarr.list_applications()
            assert isinstance(apps, list)
            history = await prowlarr.history()
            assert isinstance(history, list)
            torrent_cats = await prowlarr.direct_download_categories("torrent")
            assert torrent_cats

            radarr = await instances.register(
                connector_id="radarr",
                alias="live-radarr",
                base_url=r_url,
                api_key=r_key,
                enabled=True,
            )
            managed_results = await search.managed(
                "live-session", radarr.instance_id, "matrix", []
            )
            assert managed_results
            assert "downloadUrl" not in managed_results[0]
            assert "magnetUrl" not in managed_results[0]

            matches = await matching.matches(
                "live-session", str(managed_results[0]["candidate_id"])
            )
            assert matches
        finally:
            await transport.aclose()

    asyncio.run(_run())
