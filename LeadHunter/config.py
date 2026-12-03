"""Настройки ограниченных ручных запросов MVP."""

from dataclasses import dataclass
from pathlib import Path

from leadhunter import __version__

DEFAULT_DATABASE = Path("data/leadhunter.sqlite3")
DEFAULT_EXPORT = Path("exports/leads_almaty.xlsx")
DEFAULT_PRIORITY_THRESHOLD = 60
CATEGORIES = {"beauty": ("beauty", "hairdresser"), "hairdresser": ("hairdresser",)}
CITY_ALIASES = {"алматы": "Алматы", "almaty": "Алматы"}
# Ограничивает поиск административной границы, а не поиск организаций.
ALMATY_BOUNDARY_BBOX = "42,76,44,78"
ATTRIBUTION = "© OpenStreetMap contributors"
OSM_COPYRIGHT = "https://www.openstreetmap.org/copyright"
ODBL_URL = "https://opendatacommons.org/licenses/odbl/1-0/"


@dataclass(frozen=True)
class Settings:
    """Лимиты одной последовательной загрузки, без переключения серверов."""

    # Публичный OSM Overpass, не закрытый каталог VK Maps. Политика: OSM Wiki / Overpass_API.
    endpoint: str = "https://maps.mail.ru/osm/tools/overpass/api/interpreter"
    user_agent: str = f"LeadHunter/{__version__} (local manual B2B research)"
    connect_timeout: float = 10
    read_timeout: float = 90
    query_timeout: int = 45
    max_response_bytes: int = 10 * 1024 * 1024
    max_retries: int = 2
    request_interval: float = 3
    backoff_seconds: float = 5
    max_retry_wait: float = 60
