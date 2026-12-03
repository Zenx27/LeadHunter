"""Безопасный HTTP для недоверенных URL организаций; сеть отделена от анализа."""

from dataclasses import dataclass, field
from collections.abc import Mapping
import ipaddress
import re
import socket
import time
from urllib.parse import urldefrag, unquote, urlsplit, urljoin

import requests
from requests.adapters import HTTPAdapter
from urllib3 import HTTPConnectionPool, HTTPSConnectionPool

from leadhunter.utils.urls import public_http_url
from leadhunter.models import utc_now


class SiteAccessError(Exception):
    """Сайт не проверен; нельзя выставлять not_detected."""


def normalize_site_url(value: str) -> str | None:
    """Использовать для robots тот же нормализованный путь, что отправит requests."""
    if not isinstance(value, str) or len(value) > 4096:
        return None
    candidate = public_http_url(value)
    if candidate is None:
        return None
    try:
        prepared = requests.Request("GET", urldefrag(candidate)[0]).prepare().url
        parts = urlsplit(prepared)
        if re.search(r"%(?:2f|5c|25)", parts.path, re.I):
            return None
        if any(piece in {".", ".."} for piece in unquote(parts.path).split("/")):
            return None
        if any(ord(c) < 32 for c in unquote(parts.path)):
            return None
        # Отсутствующий путь и / эквивалентны, сохраним краткий корневой URL.
        if parts.path == "/":
            prepared = prepared.replace(parts.netloc + "/", parts.netloc, 1)
        return prepared
    except (requests.RequestException, ValueError):
        return None


def redirect_url(base: str, location: str) -> str | None:
    """Повреждённый Location означает неизвестный результат, а не сбой всей команды."""
    try:
        return normalize_site_url(urljoin(base, location))
    except (ValueError, TypeError):
        return None


def checked_target(url: str) -> tuple[str, str]:
    """Проверить URL и все DNS-адреса; вернуть host и закреплённый публичный IP."""
    if normalize_site_url(url) != url:
        raise SiteAccessError("unsafe_url")
    parts = urlsplit(url)
    try:
        host = (parts.hostname or "").rstrip(".").encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise SiteAccessError("invalid_hostname") from exc
    if not host or host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".home", ".lan")):
        raise SiteAccessError("unsafe_host")
    try:
        records = socket.getaddrinfo(host, parts.port or (443 if parts.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except OSError as exc:
        raise SiteAccessError("dns_error") from exc
    addresses = []
    for _, _, _, _, address in records:
        try:
            ip = ipaddress.ip_address(address[0])
        except ValueError as exc:
            raise SiteAccessError("invalid_dns_address") from exc
        if not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            raise SiteAccessError("private_or_reserved_address")
        addresses.append(str(ip))
    if not addresses:
        raise SiteAccessError("dns_empty")
    return host, addresses[0]


class PinnedAdapter(HTTPAdapter):
    """Соединение с проверенным IP, с исходными Host, TLS SNI и проверкой сертификата."""

    def __init__(self, scheme: str, host: str, ip: str, port: int):
        super().__init__(max_retries=0)
        self.pool = (
            HTTPSConnectionPool(ip, port, server_hostname=host, assert_hostname=host, maxsize=1)
            if scheme == "https" else HTTPConnectionPool(ip, port, maxsize=1)
        )

    def get_connection_with_tls_context(self, request, verify, proxies=None, cert=None):
        if proxies or verify is not True:
            raise SiteAccessError("proxy_not_allowed")
        return self.pool

    def close(self) -> None:
        self.pool.close()
        super().close()


@dataclass(frozen=True)
class SiteResponse:
    """Ограниченный ответ; исходный HTML не сохраняется в базе."""

    url: str
    status: int
    body: bytes
    headers: Mapping[str, str]
    fetched_at: str = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        object.__setattr__(self, "headers", requests.structures.CaseInsensitiveDict(self.headers))

    @property
    def content_type(self) -> str:
        return self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()


class SiteFetcher:
    """Только GET, без cookies, авторизации, proxy, автоматических редиректов/повторов."""

    def __init__(self, user_agent: str, *, interval: float = 3, timeout: tuple[float, float] = (5, 15)):
        self.user_agent = user_agent
        self.interval = interval
        self.timeout = timeout
        self._last_finished: float | None = None

    def fetch(self, url: str, max_bytes: int, *, delay: float = 0) -> SiteResponse:
        """Скачать ограниченный ответ, закрепив публичный IP до TCP-соединения."""
        host, ip = checked_target(url)
        if self._last_finished is not None:
            time.sleep(max(0, max(self.interval, delay) - (time.monotonic() - self._last_finished)))
        parts = urlsplit(url)
        port = parts.port or (443 if parts.scheme == "https" else 80)
        try:
            with requests.Session() as session:
                session.trust_env = False
                session.mount(parts.scheme + "://", PinnedAdapter(parts.scheme, host, ip, port))
                host_header = f"[{host}]" if ":" in host else host
                if parts.port is not None:
                    host_header += f":{port}"
                started = time.monotonic()
                with session.get(url, headers={"Host": host_header, "User-Agent": self.user_agent, "Accept": "text/html,application/xhtml+xml,text/plain"}, timeout=self.timeout, stream=True, allow_redirects=False) as response:
                    headers = dict(response.headers)
                    body = bytearray()
                    for chunk in response.iter_content(chunk_size=16384):
                        if len(body) + len(chunk) > max_bytes:
                            raise SiteAccessError("response_too_large")
                        if time.monotonic() - started > 30:
                            raise SiteAccessError("response_deadline")
                        body.extend(chunk)
                    return SiteResponse(url, response.status_code, bytes(body), headers)
        except requests.RequestException as exc:
            raise SiteAccessError(f"network_{type(exc).__name__}") from exc
        finally:
            self._last_finished = time.monotonic()
