from __future__ import annotations

import asyncio
import re
import socket
from collections.abc import Callable, Sequence
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from app.config import Settings
from app.instances import ApplicationError

METADATA_ADDRESSES = frozenset(
    {
        ip_address("100.100.100.200"),
        ip_address("169.254.169.254"),
        ip_address("192.0.0.192"),
        ip_address("fd00:ec2::254"),
    }
)

HOSTNAME_PATTERN = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)
MAX_HOSTNAME_LENGTH = 253

IPAddress = IPv4Address | IPv6Address
IPNetwork = IPv4Network | IPv6Network
Resolver = Callable[..., Sequence[tuple[Any, Any, Any, Any, tuple[Any, ...]]]]


def _parse_ip_literal(hostname: str) -> IPAddress | None:
    candidate = (
        hostname[1:-1]
        if hostname.startswith("[") and hostname.endswith("]")
        else hostname
    )
    if "%" in candidate:
        return None
    try:
        return ip_address(candidate)
    except ValueError:
        return None


def _format_ip_host(address: IPAddress) -> str:
    return f"[{address}]" if address.version == 6 else str(address)


def _normalized_allowed_hosts(settings: Settings) -> frozenset[str]:
    return frozenset(
        normalized
        for host in settings.allowed_hosts
        if (normalized := host.strip().rstrip(".").casefold())
    )


def validate_ip_address(
    address: IPAddress,
    allowed_networks: tuple[IPNetwork, ...],
) -> None:
    if isinstance(address, IPv6Address) and address.scope_id is not None:
        raise ApplicationError(
            "VALIDATION_ERROR", "The URL address is not allowed.", 422
        )
    effective: IPAddress = (
        address.ipv4_mapped
        if isinstance(address, IPv6Address) and address.ipv4_mapped is not None
        else address
    )
    if (
        address.is_unspecified
        or address.is_multicast
        or address.is_link_local
        or address in METADATA_ADDRESSES
        or effective.is_unspecified
        or effective.is_multicast
        or effective.is_link_local
        or effective in METADATA_ADDRESSES
    ):
        raise ApplicationError(
            "VALIDATION_ERROR", "The URL address is not allowed.", 422
        )
    if not any(
        effective.version == network.version and effective in network
        for network in allowed_networks
    ):
        raise ApplicationError(
            "VALIDATION_ERROR", "The URL address is outside allowed networks.", 422
        )


def resolve_and_validate_host(
    hostname: str,
    port: int,
    settings: Settings,
    *,
    resolver: Resolver | None = None,
) -> tuple[str, tuple[IPAddress, ...]]:
    literal = _parse_ip_literal(hostname)
    if literal is not None:
        validate_ip_address(literal, settings.allowed_networks)
        return _format_ip_host(literal), (literal,)

    normalized = hostname.rstrip(".").casefold()
    if (
        not normalized
        or len(normalized) > MAX_HOSTNAME_LENGTH
        or HOSTNAME_PATTERN.fullmatch(normalized) is None
    ):
        raise ApplicationError("VALIDATION_ERROR", "The URL host is invalid.", 422)
    if normalized not in _normalized_allowed_hosts(settings):
        raise ApplicationError("VALIDATION_ERROR", "The URL host is not allowed.", 422)

    active_resolver = socket.getaddrinfo if resolver is None else resolver
    try:
        entries = active_resolver(normalized, port, type=socket.SOCK_STREAM)
    except OSError as error:
        raise ApplicationError(
            "VALIDATION_ERROR", "The URL host could not be resolved.", 422
        ) from error

    resolved: list[IPAddress] = []
    seen: set[IPAddress] = set()
    for entry in entries:
        try:
            raw_address = entry[4][0]
            address = ip_address(raw_address)
        except (IndexError, TypeError, ValueError) as error:
            raise ApplicationError(
                "VALIDATION_ERROR",
                "The URL host resolved to an invalid address.",
                422,
            ) from error
        if address not in seen:
            seen.add(address)
            resolved.append(address)

    if not resolved:
        raise ApplicationError(
            "VALIDATION_ERROR", "The URL host could not be resolved.", 422
        )

    for address in resolved:
        validate_ip_address(address, settings.allowed_networks)

    return normalized, tuple(resolved)


def validate_upstream_url(
    base_url: str,
    settings: Settings,
    *,
    resolver: Resolver | None = None,
) -> str:
    try:
        parsed = urlsplit(base_url.strip())
        port = parsed.port
    except ValueError as error:
        raise ApplicationError("VALIDATION_ERROR", "The URL is invalid.", 422) from error
    if parsed.scheme not in {"http", "https"}:
        raise ApplicationError("VALIDATION_ERROR", "The URL scheme is not allowed.", 422)
    if (
        parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
        or parsed.query
        or parsed.fragment
    ):
        raise ApplicationError("VALIDATION_ERROR", "The URL must contain only an origin.", 422)
    if parsed.path not in {"", "/"} or not parsed.hostname:
        raise ApplicationError("VALIDATION_ERROR", "The URL must contain only an origin.", 422)
    if port is not None and not (1 <= port <= 65535):
        raise ApplicationError("VALIDATION_ERROR", "The URL is invalid.", 422)

    default_port = 443 if parsed.scheme == "https" else 80
    effective_port = port if port is not None else default_port
    host, _ = resolve_and_validate_host(
        parsed.hostname, effective_port, settings, resolver=resolver
    )
    authority = f"{host}:{port}" if port is not None else host
    return urlunsplit((parsed.scheme, authority, "", "", ""))


class PolicyTransport(httpx.AsyncBaseTransport):
    def __init__(
        self,
        settings: Settings,
        inner: httpx.AsyncBaseTransport | None = None,
        resolver: Resolver | None = None,
    ) -> None:
        self._settings = settings
        self._inner = inner if inner is not None else httpx.AsyncHTTPTransport()
        self._resolver = resolver

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        scheme = request.url.scheme.lower()
        raw_host = request.url.host
        if scheme not in {"http", "https"} or not raw_host:
            raise httpx.ConnectError(
                "The upstream destination is blocked by URL policy.",
                request=request,
            )

        default_port = 443 if scheme == "https" else 80
        explicit_port = request.url.port
        effective_port = explicit_port if explicit_port is not None else default_port
        if not (1 <= effective_port <= 65535):
            raise httpx.ConnectError(
                "The upstream destination is blocked by URL policy.",
                request=request,
            )

        is_dns_hostname = _parse_ip_literal(raw_host) is None
        try:
            if is_dns_hostname:
                original_host, resolved_ips = await asyncio.to_thread(
                    resolve_and_validate_host,
                    raw_host,
                    effective_port,
                    self._settings,
                    resolver=self._resolver,
                )
            else:
                original_host, resolved_ips = resolve_and_validate_host(
                    raw_host,
                    effective_port,
                    self._settings,
                    resolver=self._resolver,
                )
        except ApplicationError as error:
            raise httpx.ConnectError(
                "The upstream destination is blocked by URL policy.",
                request=request,
            ) from error

        pinned_host = _format_ip_host(resolved_ips[0])
        pinned_url = request.url.copy_with(host=pinned_host)

        headers = request.headers.copy()
        host_header = (
            f"{original_host}:{explicit_port}"
            if explicit_port is not None and explicit_port != default_port
            else original_host
        )
        headers["host"] = host_header

        extensions = dict(request.extensions)
        if scheme == "https" and is_dns_hostname:
            extensions["sni_hostname"] = original_host
            headers["connection"] = "close"

        pinned_request = httpx.Request(
            method=request.method,
            url=pinned_url,
            headers=headers,
            stream=request.stream,
            extensions=extensions,
        )
        return await self._inner.handle_async_request(pinned_request)

    async def aclose(self) -> None:
        # Shared across short-lived httpx.AsyncClient instances; call shutdown() on app stop.
        return

    async def shutdown(self) -> None:
        await self._inner.aclose()
