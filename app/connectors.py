from __future__ import annotations

from dataclasses import dataclass

import httpx


@dataclass(frozen=True)
class ConnectorSpec:
    connector_id: str
    title: str
    supported_major: int
    status_path: str
    expected_app_name: str
    managed_categories: tuple[int, ...]
    instance_registration: bool = True
    supported_majors: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        if not self.supported_majors:
            object.__setattr__(self, "supported_majors", (self.supported_major,))


CONNECTORS = (
    ConnectorSpec("sonarr", "Sonarr", 4, "/api/v3/system/status", "Sonarr", (5000,)),
    ConnectorSpec(
        "radarr",
        "Radarr",
        7,
        "/api/v3/system/status",
        "Radarr",
        (2000,),
        supported_majors=(6, 7),
    ),
    ConnectorSpec("lidarr", "Lidarr", 3, "/api/v1/system/status", "Lidarr", (3000,)),
    ConnectorSpec("whisparr", "Whisparr", 3, "/api/v3/system/status", "Whisparr", (6000,)),
    ConnectorSpec(
        "prowlarr",
        "Prowlarr",
        3,
        "/api/v1/system/status",
        "Prowlarr",
        (),
        False,
        supported_majors=(2, 3),
    ),
)

CONNECTOR_BY_ID = {connector.connector_id: connector for connector in CONNECTORS}


async def verify_connector(
    connector: ConnectorSpec,
    base_url: str,
    api_key: str,
    transport: httpx.AsyncBaseTransport | None,
    timeout: httpx.Timeout | None = None,
) -> None:
    async with httpx.AsyncClient(
        transport=transport,
        follow_redirects=False,
        timeout=timeout or httpx.Timeout(10, connect=5),
    ) as client:
        response = await client.get(
            f"{base_url}{connector.status_path}",
            headers={"X-Api-Key": api_key},
        )
    if response.is_redirect:
        raise ConnectorCompatibilityError("Connector redirects are not accepted.")
    if response.status_code in {401, 403}:
        raise ConnectorAuthenticationError("Connector authentication failed.")
    if response.status_code != 200:
        raise ConnectorCompatibilityError("Connector status request failed.")
    try:
        payload = response.json()
        major = int(str(payload["version"]).split(".", 1)[0])
        app_name = str(payload["appName"])
    except (KeyError, TypeError, ValueError) as error:
        raise ConnectorCompatibilityError("Connector status response is invalid.") from error
    if app_name.casefold() != connector.expected_app_name.casefold():
        raise ConnectorCompatibilityError("Connector product is not compatible.")
    if major not in connector.supported_majors:
        raise ConnectorCompatibilityError("Connector major version is not compatible.")


class ConnectorCompatibilityError(Exception):
    pass


class ConnectorAuthenticationError(ConnectorCompatibilityError):
    pass

