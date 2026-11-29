from __future__ import annotations

import os
from dataclasses import dataclass
from ipaddress import IPv4Network, IPv6Network, ip_network
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    database_path: Path
    master_key_path: Path
    allowed_networks: tuple[IPv4Network | IPv6Network, ...]
    initial_admin_password: str | None = None
    allowed_hosts: tuple[str, ...] = ()
    allow_insecure_http: bool = False
    webauthn_rp_id: str | None = None
    webauthn_rp_name: str = "ARR Orchestrator"
    webauthn_origins: tuple[str, ...] = ()

    @classmethod
    def from_environment(cls) -> Settings:
        network_text = os.environ.get("ARR_ALLOWED_NETWORKS", "")
        networks = tuple(
            ip_network(value.strip())
            for value in network_text.split(",")
            if value.strip()
        )
        host_text = os.environ.get("ARR_ALLOWED_HOSTS", "")
        hosts = tuple(
            dict.fromkeys(
                normalized
                for value in host_text.split(",")
                if (normalized := value.strip().rstrip(".").casefold())
            )
        )
        rp_id_raw = os.environ.get("ARR_WEBAUTHN_RP_ID", "").strip().rstrip(".").casefold()
        rp_name_raw = os.environ.get("ARR_WEBAUTHN_RP_NAME", "").strip()
        origins_raw = os.environ.get("ARR_WEBAUTHN_ORIGIN", "")
        origins = tuple(
            dict.fromkeys(
                normalized
                for value in origins_raw.split(",")
                if (normalized := value.strip().rstrip("/"))
            )
        )
        return cls(
            database_path=Path(os.environ.get("ARR_DATABASE_PATH", "arr-orchestrator.db")),
            master_key_path=Path(os.environ["ARR_MASTER_KEY_FILE"]),
            allowed_networks=networks,
            initial_admin_password=_load_initial_admin_password(),
            allowed_hosts=hosts,
            allow_insecure_http=_parse_bool_env("ARR_ALLOW_INSECURE_HTTP", default=False),
            webauthn_rp_id=rp_id_raw or None,
            webauthn_rp_name=rp_name_raw or "ARR Orchestrator",
            webauthn_origins=origins,
        )


def _parse_bool_env(name: str, *, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().casefold()
    if normalized in {"true", "1", "yes"}:
        return True
    if normalized in {"false", "0", "no"}:
        return False
    raise ValueError(f"{name} must be a boolean value.")


def _load_initial_admin_password() -> str | None:
    direct = os.environ.get("ARR_INITIAL_ADMIN_PASSWORD")
    file_value = os.environ.get("ARR_INITIAL_ADMIN_PASSWORD_FILE")
    if direct and file_value is not None:
        raise ValueError(
            "Set either ARR_INITIAL_ADMIN_PASSWORD or ARR_INITIAL_ADMIN_PASSWORD_FILE, not both."
        )
    if file_value is not None:
        if not file_value.strip():
            raise ValueError("The initial administrator password file path is empty.")
        try:
            password = Path(file_value).read_text(encoding="utf-8").rstrip("\r\n")
        except (OSError, UnicodeDecodeError) as error:
            raise ValueError(
                "The initial administrator password file cannot be read."
            ) from error
        if not password:
            raise ValueError("The initial administrator password file is empty.")
        return password
    return direct if direct else None

