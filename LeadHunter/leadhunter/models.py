"""Данные каталога и отдельные наблюдения официальных сайтов."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum


class DetectionStatus(StrEnum):
    """Не обнаружен не означает доказанное отсутствие."""

    DETECTED = "detected"
    NOT_DETECTED = "not_detected"
    UNKNOWN = "unknown"


def utc_now() -> str:
    """Вернуть время события в UTC в формате ISO 8601."""
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass(frozen=True)
class Business:
    """Совместимость с архивом прежних OSM-наблюдений; сетевого загрузчика больше нет."""

    osm_type: str
    osm_id: int
    city: str
    category: str
    checked_at: str
    name: str | None = None
    address: str | None = None
    website: str | None = None
    phone: str | None = None
    email: str | None = None
    social_links: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    tags: dict[str, str] = field(default_factory=dict)

    @property
    def source_url(self) -> str:
        """Проверяемая ссылка на исходный объект."""
        return f"https://www.openstreetmap.org/{self.osm_type}/{self.osm_id}"

    @property
    def source(self) -> str:
        return "osm"

    @property
    def source_type(self) -> str:
        return self.osm_type

    @property
    def source_id(self) -> int:
        return self.osm_id


@dataclass(frozen=True)
class CatalogBusiness:
    """Деловые сведения отдельного филиала из дополнительного каталога."""

    source: str
    source_type: str
    source_id: int
    source_url: str
    city: str
    category: str
    checked_at: str
    name: str | None = None
    address: str | None = None
    website: str | None = None
    phone: str | None = None
    email: str | None = None
    social_links: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    tags: dict = field(default_factory=dict)


@dataclass
class ParseResult:
    """Счётчики выбранных объектов, пропусков и повреждённых записей."""

    businesses: list[Business | CatalogBusiness] = field(default_factory=list)
    found: int = 0
    skipped: int = 0
    errors: int = 0
    truncated: bool = False
    next_page: int = 1
    exhausted: bool = False
    seen_skipped: int = 0


@dataclass
class WebsiteCheck:
    """Одна попытка проверки; история прежних доказательств не заменяется."""

    business_id: int
    website_url: str | None
    checked_at: str = field(default_factory=utc_now)
    outcome: str = "unknown"
    complete: bool = False
    bot_status: str = DetectionStatus.UNKNOWN.value
    booking_status: str = DetectionStatus.UNKNOWN.value
    pages: list[dict] = field(default_factory=list)
    evidence: list[dict] = field(default_factory=list)
    access: list[dict] = field(default_factory=list)
    error: str | None = None


OUTREACH_STATUSES = ('new', 'reviewed', 'ready_to_contact', 'contacted', 'interested',
                     'declined', 'customer', 'do_not_contact')
