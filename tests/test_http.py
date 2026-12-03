"""Моки HTTP: лимиты, 429/5xx, таймауты и повреждённые ответы."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
import json
from unittest.mock import Mock

import pytest
import requests

from leadhunter.config import Settings
from leadhunter.utils.http import DownloadError, HttpClient, retry_after_seconds
from leadhunter.utils.urls import public_http_url


class Response:
    def __init__(self, status=200, data=None, headers=None, body=None):
        self.status_code = status
        self.headers = {"Content-Type": "application/json", **(headers or {})}
        self.body = body if body is not None else json.dumps(data if data is not None else {"elements": []}).encode()
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True

    def iter_content(self, chunk_size):
        for index in range(0, len(self.body), chunk_size):
            yield self.body[index:index + chunk_size]


@pytest.fixture
def fake_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    delays = []
    monkeypatch.setattr("leadhunter.utils.http.time.sleep", delays.append)
    return delays


def client_with(*replies, **settings):
    session = Mock()
    session.post.side_effect = replies
    return HttpClient(replace(Settings(), **settings), session), session


def test_success_streaming_timeouts_headers_and_no_redirects(fake_sleep: list) -> None:
    response = Response(data={"elements": []})
    client, session = client_with(response, Response())
    assert client.post_json("query") == {"elements": []}
    assert response.closed
    client.post_json("second")
    assert any(2 <= delay <= 3 for delay in fake_sleep)
    kwargs = session.post.call_args.kwargs
    assert kwargs["timeout"] == (10, 90)
    assert kwargs["stream"] is True and kwargs["allow_redirects"] is False
    assert "LeadHunter" in kwargs["headers"]["User-Agent"]
    client.close()
    session.close.assert_called_once()


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_retry_transient_status_respects_retry_after(status: int, fake_sleep: list) -> None:
    first = Response(status=status, headers={"Retry-After": "12"})
    client, session = client_with(first, Response())
    assert client.post_json("query") == {"elements": []}
    assert session.post.call_count == 2 and first.closed
    assert 12 in fake_sleep


@pytest.mark.parametrize("error", [requests.Timeout(), requests.ConnectionError()])
def test_network_errors_have_finite_backoff(error: Exception, fake_sleep: list) -> None:
    client, session = client_with(error, error, error)
    with pytest.raises(DownloadError, match="исчерпаны"):
        client.post_json("query")
    assert session.post.call_count == 3
    assert 5 in fake_sleep and 10 in fake_sleep


def test_retries_disabled_and_long_retry_after_stop(fake_sleep: list) -> None:
    client, session = client_with(Response(status=429), max_retries=0)
    with pytest.raises(DownloadError):
        client.post_json("query")
    assert session.post.call_count == 1 and fake_sleep == []
    client, session = client_with(Response(status=429, headers={"Retry-After": "3600"}))
    with pytest.raises(DownloadError, match="долгого ожидания"):
        client.post_json("query")
    assert session.post.call_count == 1 and fake_sleep == []


@pytest.mark.parametrize("response", [
    Response(status=403), Response(status=302, headers={"Location": "http://127.0.0.1"}),
    Response(headers={"Content-Type": "text/html"}), Response(body=b"broken"),
    Response(data=[]), Response(data={"elements": {}}),
    Response(data={"elements": [], "remark": "runtime error: timeout"}),
])
def test_invalid_or_incomplete_response_never_retried(response: Response, fake_sleep: list) -> None:
    client, session = client_with(response)
    with pytest.raises(DownloadError):
        client.post_json("query")
    assert session.post.call_count == 1 and response.closed and fake_sleep == []


def test_response_size_is_bounded(fake_sleep: list) -> None:
    response = Response(body=b"x" * 20)
    client, _ = client_with(response, max_response_bytes=10)
    with pytest.raises(DownloadError, match="размера"):
        client.post_json("query")
    assert response.closed


def test_retry_after_date_and_bad_values() -> None:
    future = format_datetime(datetime.now(UTC) + timedelta(seconds=30), usegmt=True)
    assert 28 <= retry_after_seconds(future) <= 30
    for value in [None, "bad", "nan", "inf"]:
        assert retry_after_seconds(value) is None
    assert retry_after_seconds("-1") == 0


@pytest.mark.parametrize("value", ["javascript:alert(1)", "file:///C:/secret", "http://127.0.0.1", "http://[::1]", "http://localhost", "http://router.local", "https://u:p@example.org", "https://example.org:99999", "https://example.org\n/", "https://example.org\\path"])
def test_unsafe_hyperlinks_not_created(value: str) -> None:
    assert public_http_url(value) is None


def test_url_for_display_keeps_raw_input_elsewhere() -> None:
    assert public_http_url("salon.example.org/path") == "https://salon.example.org/path"
    assert public_http_url("https://example.org") == "https://example.org"


@pytest.mark.parametrize("settings", [
    replace(Settings(), endpoint="http://example.org"), replace(Settings(), max_retries=3),
    replace(Settings(), read_timeout=float("nan")), replace(Settings(), request_interval=0),
])
def test_invalid_client_settings_fail_before_network(settings: Settings) -> None:
    with pytest.raises(ValueError):
        HttpClient(settings)
