"""Явные настройки расписания без секретов и неявных сетевых действий."""

from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path

from leadhunter.config import CATEGORIES, CITY_ALIASES


@dataclass(frozen=True)
class ScheduleConfig:
    """Один ограниченный поиск не чаще раза в сутки; пути абсолютные."""

    enabled: bool
    database: Path
    output_dir: Path
    interval_hours: int = 24
    city: str = "Алматы"
    category: str = "beauty"
    limit: int = 30
    threshold: int = 60
    notify_owner: bool = False
    first_run_at: float = 0

    @classmethod
    def load(cls, path: Path) -> "ScheduleConfig":
        """Прочитать JSON; относительные пути отсчитываются от файла настроек."""
        raw = path.read_text(encoding="utf-8-sig")
        if len(raw) > 16_384:
            raise ValueError("Слишком большой файл расписания")
        data = json.loads(raw)
        allowed = {"enabled", "database", "output_dir", "interval_hours", "city", "category",
                   "limit", "threshold", "notify_owner", "first_run_at"}
        if not isinstance(data, dict) or set(data) - allowed:
            raise ValueError("Неизвестные поля расписания; секреты задаются только переменными окружения")
        for key in ("enabled", "notify_owner"):
            if type(data.get(key, False)) is not bool:
                raise ValueError(f"{key} должен быть true или false")
        for key, default, low, high in (("interval_hours", 24, 24, 720), ("limit", 30, 1, 100),
                                        ("threshold", 60, 0, 100)):
            value = data.get(key, default)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"{key}: требуется целое число {low}–{high}")
        city = data.get("city", "Алматы")
        category = data.get("category", "beauty")
        if not isinstance(city, str) or city.casefold() not in CITY_ALIASES:
            raise ValueError("Расписание MVP поддерживает только Алматы")
        if not isinstance(category, str) or category not in CATEGORIES:
            raise ValueError("Неизвестная категория")
        paths = {}
        for key in ("database", "output_dir"):
            value = data.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"Укажите {key}")
            paths[key] = (path.resolve().parent / value).resolve()
        first = data.get("first_run_at")
        timestamp = 0
        if first is not None:
            if not isinstance(first, str):
                raise ValueError("first_run_at: нужна дата ISO 8601 с часовым поясом")
            date = datetime.fromisoformat(first)
            if date.tzinfo is None:
                raise ValueError("first_run_at должен содержать часовой пояс")
            timestamp = date.timestamp()
        return cls(enabled=data.get("enabled", False), **paths,
                   interval_hours=data.get("interval_hours", 24), city=CITY_ALIASES[city.casefold()],
                   category=category, limit=data.get("limit", 30), threshold=data.get("threshold", 60),
                   notify_owner=data.get("notify_owner", False), first_run_at=timestamp)
