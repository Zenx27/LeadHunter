"""Настройки ограниченных ручных запросов MVP."""

from dataclasses import dataclass
from pathlib import Path

from leadhunter import __version__

DEFAULT_DATABASE = Path("data/leadhunter.sqlite3")
DEFAULT_EXPORT = Path("exports/leads.xlsx")
DEFAULT_PRIORITY_THRESHOLD = 60
CATEGORIES = {"beauty": "Салоны красоты", "hairdresser": "Парикмахерские"}
# Регион поиска — городской раздел 2ГИС, а не вся административная область.
REGIONS = {
    "almaty": "Алматы", "astana": "Астана", "shymkent": "Шымкент",
    "aktau": "Актау", "aktobe": "Актобе", "atyrau": "Атырау",
    "karaganda": "Караганда", "kokshetau": "Кокшетау", "kostanay": "Костанай",
    "kyzylorda": "Кызылорда", "pavlodar": "Павлодар", "petropavlovsk": "Петропавловск",
    "semey": "Семей", "taldykorgan": "Талдыкорган", "taraz": "Тараз",
    "turkestan": "Туркестан", "uralsk": "Уральск", "ustkam": "Усть-Каменогорск",
}
REGION_ALIASES = {alias.casefold(): slug for slug, name in REGIONS.items() for alias in (slug, name)}
REGION_ALIASES.update({"нур-султан": "astana", "nursultan": "astana", "оскемен": "ustkam", "өскемен": "ustkam"})
ATTRIBUTION = "© OpenStreetMap contributors"
OSM_COPYRIGHT = "https://www.openstreetmap.org/copyright"
ODBL_URL = "https://opendatacommons.org/licenses/odbl/1-0/"


@dataclass(frozen=True)
class Settings:
    """Идентификатор запросов к разрешённым сайтам."""

    user_agent: str = f"LeadHunter/{__version__} (local manual B2B research)"


def region_slug(value: str) -> str:
    """Принять название города или точный идентификатор раздела 2ГИС."""
    if not isinstance(value, str) or value.strip().casefold() not in REGION_ALIASES:
        raise ValueError("Выберите поддерживаемый регион 2ГИС: " + ", ".join(REGIONS.values()))
    return REGION_ALIASES[value.strip().casefold()]
