"""Сетевая логика Overpass: последовательные запросы и конечные повторы."""

from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
import json
import logging
import math
import time

import requests

from leadhunter.config import Settings
from leadhunter.utils.urls import public_http_url

logger = logging.getLogger(__name__)


class DownloadError(Exception):
    """Загрузка не завершена; частичные данные не должны сохраняться."""


def retry_after_seconds(value: str | None) -> float | None:
    """Разобрать Retry-After в секундах либо в формате HTTP-date."""
    if not value:
        return None
    try:
        delay = float(value)
        return max(0, delay) if math.isfinite(delay) else None
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=UTC)
            return max(0, (date - datetime.now(UTC)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return None


class HttpClient:
    """Клиент только явно настроенного Overpass endpoint, без редиректов."""

    def __init__(self, settings: Settings, session: requests.Session | None = None):
        endpoint = public_http_url(settings.endpoint)
        if endpoint != settings.endpoint or not endpoint.startswith("https://"):
            raise ValueError("Overpass endpoint должен быть публичным HTTPS URL")
        if not 0 <= settings.max_retries <= 2:
            raise ValueError("Допускается не более 2 повторов")
        for value in (
            settings.connect_timeout, settings.read_timeout, settings.request_interval,
            settings.backoff_seconds, settings.max_retry_wait, settings.query_timeout,
            settings.max_response_bytes,
        ):
            if not math.isfinite(value) or value <= 0:
                raise ValueError("Таймауты, интервалы и лимиты должны быть положительными")
        if not settings.user_agent.strip() or any(c in settings.user_agent for c in "\r\n"):
            raise ValueError("Некорректный User-Agent")
        self.settings = settings
        self.session = session or requests.Session()
        self._last_finished: float | None = None

    def close(self) -> None:
        """Освободить HTTP-соединения."""
        self.session.close()

    def post_json(self, query: str) -> dict:
        """Получить ограниченный JSON; ошибки и частичные ответы отклоняются."""
        settings = self.settings
        for attempt in range(settings.max_retries + 1):
            if self._last_finished is not None:
                time.sleep(max(0, settings.request_interval - (time.monotonic() - self._last_finished)))
            delay = settings.backoff_seconds * (2 ** attempt)
            try:
                with self.session.post(
                    settings.endpoint,
                    data={"data": query},
                    headers={"User-Agent": settings.user_agent, "Accept": "application/json"},
                    timeout=(settings.connect_timeout, settings.read_timeout),
                    stream=True,
                    allow_redirects=False,
                ) as response:
                    status = response.status_code
                    if status == 429 or status in {500, 502, 503, 504}:
                        retry_after = retry_after_seconds(response.headers.get("Retry-After"))
                        if retry_after is not None:
                            delay = max(delay, retry_after)
                        reason = f"Overpass HTTP {status}: ошибка сервиса"
                    elif status != 200:
                        raise DownloadError(f"Overpass HTTP {status}; загрузка остановлена")
                    else:
                        content_type = response.headers.get("Content-Type", "").split(";")[0].strip()
                        if content_type != "application/json":
                            raise DownloadError("Overpass вернул не JSON; загрузка остановлена")
                        body = bytearray()
                        for chunk in response.iter_content(chunk_size=65536):
                            body.extend(chunk)
                            if len(body) > settings.max_response_bytes:
                                raise DownloadError("Ответ Overpass превышает лимит размера")
                        try:
                            data = json.loads(body)
                        except (ValueError, UnicodeError) as exc:
                            raise DownloadError("Повреждённый JSON Overpass") from exc
                        if not isinstance(data, dict) or not isinstance(data.get("elements"), list):
                            raise DownloadError("Неверная структура JSON Overpass")
                        if data.get("remark"):
                            raise DownloadError("Overpass сообщил об ошибке/неполном ответе; данные не сохранены")
                        return data
            except (requests.Timeout, requests.ConnectionError) as exc:
                reason = f"Ошибка соединения Overpass ({type(exc).__name__})"
            except requests.RequestException as exc:
                raise DownloadError(f"Ошибка HTTP Overpass ({type(exc).__name__})") from exc
            finally:
                self._last_finished = time.monotonic()
            if attempt >= settings.max_retries:
                raise DownloadError(f"{reason}; повторы исчерпаны")
            if delay > settings.max_retry_wait:
                raise DownloadError(f"{reason}; Retry-After требует долгого ожидания, повторите позже")
            logger.warning("%s; повтор %s/%s через %.0f с", reason, attempt + 1, settings.max_retries, delay)
            time.sleep(delay)
        raise AssertionError("Недостижимое состояние")
