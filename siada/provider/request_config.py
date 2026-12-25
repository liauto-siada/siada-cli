"""Task-local endpoint credentials, process request headers, and retry options."""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from openai import AsyncOpenAI


logger = logging.getLogger("siada.provider.request_config")

_REQUEST_CREDENTIALS: ContextVar[tuple[str | None, str | None] | None] = ContextVar(
    "siada_request_credentials", default=None
)
_SDK_RETRIES: ContextVar[int | None] = ContextVar("siada_sdk_retries", default=None)
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_SDK_HEADER_CASING = {
    "authorization": "Authorization",
    "proxy-authorization": "Proxy-Authorization",
    "accept": "Accept",
    "content-type": "Content-Type",
    "content-length": "Content-Length",
    "host": "Host",
    "user-agent": "User-Agent",
    "openai-organization": "OpenAI-Organization",
    "openai-project": "OpenAI-Project",
    "x-api-key": "X-Api-Key",
    "anthropic-version": "anthropic-version",
    "anthropic-beta": "anthropic-beta",
    "x-goog-api-key": "x-goog-api-key",
}


def _coerce_header_value(raw_value: Any) -> str | None:
    if raw_value is None or isinstance(raw_value, (dict, list, tuple, set)):
        return None
    if isinstance(raw_value, bool):
        return "true" if raw_value else "false"
    return str(raw_value)


def _canonical_header_name(name: str) -> str:
    return _SDK_HEADER_CASING.get(name.lower(), name)


def _valid_header_value(text: str) -> bool:
    return text.isascii() and all(0x20 <= ord(ch) < 0x7F for ch in text)


def _normalize_extra_headers(value: Any, *, warn: bool = False) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        if warn:
            logger.warning("llm_config.extra_headers must be a mapping; ignoring invalid configuration.")
        return {}
    headers: dict[str, str] = {}
    names: dict[str, str] = {}
    for raw_name, raw_value in value.items():
        name = str(raw_name).strip()
        if not name or not _HEADER_NAME_RE.match(name):
            if warn:
                logger.warning("llm_config.extra_headers: skipping invalid header name %r.", raw_name)
            continue
        name = _canonical_header_name(name)
        text = _coerce_header_value(raw_value)
        if text is None:
            if warn:
                logger.warning("llm_config.extra_headers: skipping header %r with unsupported value.", name)
            continue
        if not text.isascii():
            if warn:
                logger.warning("llm_config.extra_headers: skipping header %r with non-ASCII value.", name)
            continue
        if not _valid_header_value(text):
            if warn:
                logger.warning("llm_config.extra_headers: skipping header %r with invalid characters.", name)
            continue
        lower = name.lower()
        previous = names.get(lower)
        if previous is not None and previous != name:
            headers.pop(previous, None)
        names[lower] = name
        headers[name] = text
    return headers


def normalize_extra_headers(value: Any, *, warn: bool = False) -> dict[str, str]:
    """Normalize a header mapping into wire-safe string pairs.

    YAML scalars such as ``X-Sticky-Key: 1`` parse as integers, while HTTP
    header values must be ASCII strings. Invalid names and values are ignored
    to prevent malformed or unencodable request headers.
    """
    return _normalize_extra_headers(value, warn=warn)


@dataclass(frozen=True)
class DefaultProviderRequestConfig:
    """Immutable process-level default-provider request settings."""

    extra_headers: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    base_url: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "extra_headers", MappingProxyType(dict(self.extra_headers)))


_DEFAULT_PROVIDER_REQUEST_CONFIG = DefaultProviderRequestConfig()


def configure_default_provider_request_config(
    *,
    extra_headers: Any = None,
    base_url: Any = None,
) -> DefaultProviderRequestConfig:
    """Capture validated default-provider headers for the current process.

    Startup entry points call this once after parsing ``llm_config`` from
    conf.yaml. Request preparation only reads this in-memory snapshot, so
    later conf.yaml edits do not change the running process.
    """
    global _DEFAULT_PROVIDER_REQUEST_CONFIG
    configured_base_url = base_url.strip() if isinstance(base_url, str) and base_url.strip() else None
    config = DefaultProviderRequestConfig(
        extra_headers=normalize_extra_headers(extra_headers, warn=True),
        base_url=configured_base_url,
    )
    _DEFAULT_PROVIDER_REQUEST_CONFIG = config
    return config


def get_default_provider_request_config() -> DefaultProviderRequestConfig:
    """Return the immutable startup request config for the default provider."""
    return _DEFAULT_PROVIDER_REQUEST_CONFIG


def reset_default_provider_request_config() -> None:
    """Clear process-level request config (primarily for isolated tests)."""
    global _DEFAULT_PROVIDER_REQUEST_CONFIG
    _DEFAULT_PROVIDER_REQUEST_CONFIG = DefaultProviderRequestConfig()


def _normalize_endpoint(endpoint: str | None) -> tuple[str, str, int, str] | None:
    if not isinstance(endpoint, str) or not endpoint.strip():
        return None
    try:
        parsed = urlsplit(endpoint.strip())
        port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    path = (parsed.path or "/").rstrip("/") or "/"
    return scheme, parsed.hostname.lower(), port, path


def same_endpoint(left: str | None, right: str | None) -> bool:
    """Return whether two endpoint URLs normalize to the same target."""
    return _normalize_endpoint(left) == _normalize_endpoint(right)


def _endpoints_match(configured: str, actual: str | None) -> bool:
    configured_key = _normalize_endpoint(configured)
    return configured_key is not None and configured_key == _normalize_endpoint(actual)


def resolve_default_extra_headers(endpoint: str | None) -> dict[str, str]:
    """Return process-default headers applicable to one request endpoint.

    Request-scoped endpoints and credential sets are independent and never
    inherit the process headers. When startup config named a ``base_url``,
    headers apply only to that normalized endpoint (preserving host, port,
    and gateway path). Without a configured base_url they bind to the
    protocol's normally resolved default endpoint.
    """
    if _REQUEST_CREDENTIALS.get() is not None:
        return {}
    process_config = _DEFAULT_PROVIDER_REQUEST_CONFIG
    if not process_config.extra_headers:
        return {}
    if process_config.base_url is not None and not _endpoints_match(process_config.base_url, endpoint):
        return {}
    return dict(process_config.extra_headers)


def merge_default_openai_headers(
    client: AsyncOpenAI, request_headers: Mapping[str, Any] | None
) -> Mapping[str, Any] | None:
    """Apply startup headers with HTTP name matching and preserve SDK omit values."""
    configured = resolve_default_extra_headers(str(client.base_url))
    if not configured:
        return request_headers

    # OpenAI merges dictionaries before constructing case-insensitive HTTP headers.
    sdk_names = {name.lower(): name for name in client.default_headers}
    merged = {sdk_names.get(name.lower(), name): value for name, value in configured.items()}
    configured_names = {name.lower(): name for name in merged}
    for name, value in (request_headers or {}).items():
        merged[configured_names.get(name.lower(), name)] = value
    return merged


def sdk_retries(default: int | None = None) -> int | None:
    override = _SDK_RETRIES.get()
    return default if override is None else override


@contextmanager
def sdk_retry_scope(retries: int | None) -> Iterator[None]:
    if retries is not None and (type(retries) is not int or retries < 0):
        raise ValueError("num_retries must be a nonnegative integer")
    token = _SDK_RETRIES.set(retries)
    try:
        yield
    finally:
        _SDK_RETRIES.reset(token)


def get_default_credentials() -> tuple[str | None, str | None]:
    """Resolve request overrides without changing process-wide credentials."""
    base_url = os.getenv("BASE_URL") or None
    api_key = os.getenv("API_KEY") or None
    override = _REQUEST_CREDENTIALS.get()
    if override is not None:
        base_url = override[0] if override[0] is not None else base_url
        api_key = override[1] if override[1] is not None else api_key
    return base_url, api_key


def has_request_credentials() -> bool:
    """Distinguish independent endpoints from normal runtime reconfiguration."""
    return _REQUEST_CREDENTIALS.get() is not None


@contextmanager
def default_credentials_scope(
    *, base_url: str | None = None, api_key: str | None = None
) -> Iterator[None]:
    """Borrow provider-owned clients for one task's independent endpoint."""
    token = _REQUEST_CREDENTIALS.set((base_url, api_key))
    try:
        yield
    finally:
        _REQUEST_CREDENTIALS.reset(token)