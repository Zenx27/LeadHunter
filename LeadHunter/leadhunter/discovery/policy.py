"""Явно проверенные условия сайтов; robots.txt не заменяет разрешение."""

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from urllib.parse import urlsplit

from leadhunter.utils.urls import public_http_url


def origin_of(url: str) -> str:
    """Вернуть точный origin без неявного объединения разных доменов."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


class SitePolicy:
    """Список условий, проверенных владельцем; неизвестные сайты закрыты для анализа."""

    def __init__(self, entries: list[dict] | None = None):
        self.entries: dict[str, dict] = {}
        for entry in entries or []:
            if not isinstance(entry, dict):
                raise ValueError("Каждое правило доступа должно быть объектом JSON")
            origin = entry.get("origin", "")
            normalized = public_http_url(origin) if isinstance(origin, str) else None
            if not normalized or origin_of(normalized) != normalized or normalized != origin:
                raise ValueError("Правило origin должно быть точным HTTP(S) origin без пути")
            if origin in self.entries:
                raise ValueError("Повторяющийся origin в файле условий")
            if not isinstance(entry.get("allow_analysis"), bool) or not isinstance(entry.get("official"), bool):
                raise ValueError("В правиле нужны логические allow_analysis и official")
            for key in ("terms_url", "reviewed_at", "permission_basis"):
                if not isinstance(entry.get(key), str) or not entry[key].strip():
                    raise ValueError(f"В правиле доступа нужно поле {key}")
            if not public_http_url(entry["terms_url"]):
                raise ValueError("terms_url должен быть публичным HTTP(S) URL")
            try:
                reviewed = datetime.fromisoformat(entry["reviewed_at"])
                if reviewed.tzinfo is None:
                    raise ValueError
            except ValueError as exc:
                raise ValueError("reviewed_at должен содержать ISO дату и часовой пояс") from exc
            self.entries[origin] = dict(entry)

    @classmethod
    def load(cls, path: Path) -> "SitePolicy":
        """Отсутствие файла не разрешает обход сайтов."""
        if not path.exists():
            return cls()
        if path.stat().st_size > 1024 * 1024:
            raise ValueError("Файл условий превышает 1 МиБ")
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("sites"), list):
            raise ValueError("В файле условий нужен список sites")
        return cls(data["sites"])

    def review(self, url: str) -> dict | None:
        """Разрешить анализ только официального сайта с актуальным основанием."""
        entry = self.entries.get(origin_of(url))
        if not entry or not entry["allow_analysis"] or not entry["official"]:
            return None
        age = datetime.now(UTC) - datetime.fromisoformat(entry["reviewed_at"])
        if not timedelta(0) <= age <= timedelta(days=90):
            return None
        return dict(entry)
