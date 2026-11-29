from dataclasses import dataclass
from urllib.parse import quote

from app.config import Settings, settings


class InvalidPath(ValueError):
    """The path part of a proxy request cannot be forwarded safely."""


@dataclass(frozen=True)
class Service:
    name: str
    url: str  # base URL, no trailing slash
    timeout: float  # seconds


def build_services(config: Settings) -> dict[str, Service]:
    """Turn the validated settings into the registry the proxy routes by."""
    return {
        name: Service(
            name=name,
            url=entry.url,
            timeout=entry.timeout if entry.timeout is not None else config.downstream_timeout,
        )
        for name, entry in config.services.items()
    }


# Maps the {service} part of /api/v1/proxy/{service}/{path} to a Service.
# Names that are not registered return 404.
SERVICES = build_services(settings)


def build_target_url(service: Service, path: str) -> str:
    """Join the service URL and the client's path, without letting the path escape.

    Starlette has already decoded the path once, so "%2e%2e" arrives here as "..".
    Forwarding that would let a client climb out of a service's URL prefix
    (http://host/api/v2/../admin), so dot segments are refused. Everything else
    is percent-encoded again, so a decoded "?" or "#" stays part of the path
    instead of starting a query string or fragment.
    """
    if any(ord(char) < 0x20 or ord(char) == 0x7F or char == "\\" for char in path):
        raise InvalidPath("control characters or backslash in path")
    if any(segment in (".", "..") for segment in path.split("/")):
        raise InvalidPath("dot segments in path")
    return f"{service.url}/{quote(path, safe='/')}"
