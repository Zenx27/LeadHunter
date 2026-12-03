"""SSRF, закрепление DNS, TLS и ограничения сетевого слоя сайтов."""

import socket
from unittest.mock import MagicMock

import pytest
import requests

from leadhunter.utils.site_http import PinnedAdapter, SiteAccessError, SiteFetcher, SiteResponse, checked_target, normalize_site_url

URL = "https://salon.example.org"


def records(*addresses):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443)) for address in addresses]


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.1", "192.168.1.1", "169.254.169.254", "0.0.0.0", "::1", "fc00::1", "fe80::1", "::ffff:127.0.0.1", "224.0.0.1"])
def test_private_dns_or_mixed_public_private_is_blocked(address: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: records("8.8.8.8", address))
    with pytest.raises(SiteAccessError, match="private_or_reserved"):
        checked_target(URL)


@pytest.mark.parametrize("url", ["file:///etc/passwd", "http://localhost.", "http://router.local.", "https://user:secret@example.org", "http://127.0.0.1", "https://example.org:8080", "https://example.org/\n"])
def test_unsafe_url_never_reaches_dns(url: str) -> None:
    with pytest.raises(SiteAccessError):
        checked_target(url)


def test_public_dns_pinned_to_ip_preserves_tls_hostname(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: records("8.8.8.8"))
    host, ip = checked_target(URL)
    adapter = PinnedAdapter("https", host, ip, 443)
    try:
        pool = adapter.get_connection_with_tls_context(None, True)
        assert pool.host == "8.8.8.8"
        assert pool.assert_hostname == "salon.example.org"
        assert pool.conn_kw["server_hostname"] == "salon.example.org"
        with pytest.raises(SiteAccessError):
            adapter.get_connection_with_tls_context(None, False)
        with pytest.raises(SiteAccessError):
            adapter.get_connection_with_tls_context(None, True, proxies={"https": "http://proxy"})
    finally:
        adapter.close()


def test_dns_error_does_not_look_like_no_bot(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args, **kwargs):
        raise socket.gaierror("DNS failed")

    monkeypatch.setattr(socket, "getaddrinfo", fail)
    with pytest.raises(SiteAccessError, match="dns_error"):
        checked_target(URL)


def mocked_session(monkeypatch, *, body=b"<html>content</html>", error=None):
    monkeypatch.setattr("leadhunter.utils.site_http.checked_target", lambda url: ("salon.example.org", "8.8.8.8"))
    session = MagicMock()
    session.__enter__.return_value = session
    response = MagicMock()
    response.__enter__.return_value = response
    response.status_code = 200
    response.headers = {"content-type": "text/html; charset=utf-8"}
    response.iter_content.return_value = [body]
    session.get.return_value = response
    if error:
        session.get.side_effect = error
    monkeypatch.setattr(requests, "Session", lambda: session)
    return session, response


def test_fetcher_disables_env_proxy_auth_cookies_and_redirects(monkeypatch: pytest.MonkeyPatch) -> None:
    session, response = mocked_session(monkeypatch)
    fetched = SiteFetcher("LeadHunter/0.3").fetch(URL, 1000)
    assert fetched.content_type == "text/html"
    assert session.trust_env is False
    arguments = session.get.call_args.kwargs
    assert arguments["allow_redirects"] is False and arguments["stream"] is True
    assert arguments["timeout"] == (5, 15)
    assert arguments["headers"]["Host"] == "salon.example.org"
    assert "Authorization" not in arguments["headers"] and "Cookie" not in arguments["headers"]
    assert session.mount.call_args.args[1].pool.host == "8.8.8.8"


def test_fetcher_size_limit_and_network_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    session, response = mocked_session(monkeypatch, body=b"x" * 100)
    with pytest.raises(SiteAccessError, match="too_large"):
        SiteFetcher("LeadHunter/0.3").fetch(URL, 10)
    response.__exit__.assert_called_once()
    mocked_session(monkeypatch, error=requests.Timeout())
    with pytest.raises(SiteAccessError, match="network_Timeout"):
        SiteFetcher("LeadHunter/0.3").fetch(URL, 1000)


def test_fetcher_total_response_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    mocked_session(monkeypatch)
    ticks = iter([0, 31, 32])
    monkeypatch.setattr("leadhunter.utils.site_http.time.monotonic", lambda: next(ticks))
    with pytest.raises(SiteAccessError, match="deadline"):
        SiteFetcher("LeadHunter/0.3").fetch(URL, 1000)


@pytest.mark.parametrize("path", ["/%2e%2e/private", "/a%2fb", "/a%5cb", "/%252e%252e/private", "/%00/private"])
def test_encoded_path_cannot_bypass_robots(path: str) -> None:
    assert normalize_site_url(URL + path) is None


def test_path_and_fragment_normalization() -> None:
    assert normalize_site_url(URL + "/a/../blocked#fragment") == URL + "/blocked"
