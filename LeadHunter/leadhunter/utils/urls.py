"""Ссылки для отображения, без DNS и без загрузки сайтов."""

import ipaddress
from urllib.parse import urlsplit, urlunsplit


def public_http_url(value: str) -> str | None:
    """Подготовить HTTP(S)-ссылку; исходное значение остаётся в базе."""
    candidate = value.strip()
    if any(ord(char) < 32 for char in candidate) or "\\" in candidate:
        return None
    if "://" not in candidate:
        candidate = "https://" + candidate
    try:
        parts = urlsplit(candidate)
        host = parts.hostname
        if (
            parts.scheme not in {"http", "https"}
            or not host
            or parts.username is not None
            or parts.password is not None
            or parts.port not in {None, 80, 443}
            or any(char.isspace() for char in host)
        ):
            return None
        try:
            if not ipaddress.ip_address(host).is_global:
                return None
        except ValueError:
            if "." not in host or host.endswith((".local", ".localhost", ".internal")):
                return None
            host.encode("idna")
        return urlunsplit(parts)
    except (ValueError, UnicodeError):
        return None
