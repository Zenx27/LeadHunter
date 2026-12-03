"""Ограниченный поиск OSM в административной области Алматы."""

import logging
import math

from leadhunter.config import ALMATY_BOUNDARY_BBOX, CATEGORIES, Settings
from leadhunter.models import Business, ParseResult, utc_now
from leadhunter.utils.http import DownloadError, HttpClient

logger = logging.getLogger(__name__)
ALLOWED_TAGS = {
    "name", "name:ru", "name:kk", "name:en", "shop",
    "addr:full", "addr:city", "addr:street", "addr:housenumber", "addr:unit", "addr:postcode",
    "website", "contact:website", "phone", "contact:phone", "email", "contact:email",
    "contact:telegram", "telegram", "contact:instagram", "contact:facebook", "contact:vk",
}


class AreaError(DownloadError):
    """Административная область отсутствует или неоднозначна."""


def boundary_query(settings: Settings) -> str:
    """Найти максимум две подходящие области; неоднозначность — ошибка."""
    return (
        f"[out:json][timeout:{settings.query_timeout}][maxsize:67108864];\n"
        'relation["boundary"="administrative"]["admin_level"="4"]'
        f'["name:en"="Almaty"]({ALMATY_BOUNDARY_BBOX});\n'
        "map_to_area->.city; .city out tags 2;"
    )


def search_query(category: str, limit: int, settings: Settings) -> str:
    """Найти область и организации в одном запросе к одному серверу."""
    if category not in CATEGORIES or not 1 <= limit <= 500:
        raise ValueError("Неизвестная категория или лимит вне 1–500")
    shops = "|".join(CATEGORIES[category])
    return (
        boundary_query(settings) + "\n"
        f'nwr["shop"~"^({shops})$"](area.city);\n'
        f"out center {limit + 1};"
    )


def resolve_area(payload: dict) -> int:
    """Не путать отсутствие области с отсутствием организаций."""
    elements = payload.get("elements")
    if not isinstance(elements, list) or len(elements) != 1:
        raise AreaError("Граница Алматы отсутствует или неоднозначна в Overpass")
    area = elements[0]
    if not isinstance(area, dict) or area.get("type") != "area" or type(area.get("id")) is not int or area["id"] <= 0:
        raise AreaError("Повреждённый ответ с границей Алматы")
    return area["id"]


def parse_businesses(payload: dict, city: str, category: str, limit: int, checked_at: str) -> ParseResult:
    """Разобрать node/way/relation без сети, сохранив исходные разрешённые теги."""
    elements = payload.get("elements")
    if not isinstance(elements, list) or payload.get("remark"):
        raise DownloadError("Неверный или неполный ответ Overpass")
    result = ParseResult(found=min(len(elements), limit), truncated=len(elements) > limit)
    seen: set[tuple[str, int]] = set()
    for item in elements[:limit]:
        if not isinstance(item, dict):
            result.errors += 1
            continue
        kind, osm_id, raw_tags = item.get("type"), item.get("id"), item.get("tags")
        if kind not in {"node", "way", "relation"}:
            result.skipped += 1
            continue
        if type(osm_id) is not int or not 0 < osm_id <= 9223372036854775807 or not isinstance(raw_tags, dict):
            result.errors += 1
            continue
        if any(not isinstance(k, str) or not isinstance(v, str) for k, v in raw_tags.items()):
            result.errors += 1
            continue
        if raw_tags.get("shop") not in CATEGORIES[category] or (kind, osm_id) in seen:
            result.skipped += 1
            continue
        seen.add((kind, osm_id))
        tags = {k: v for k, v in raw_tags.items() if k in ALLOWED_TAGS and v.strip()}

        def first(*keys: str) -> str | None:
            return next((tags[key] for key in keys if key in tags), None)

        address = first("addr:full") or ", ".join(
            tags[key] for key in ("addr:street", "addr:housenumber", "addr:unit", "addr:postcode") if key in tags
        ) or None
        coords = item if kind == "node" else item.get("center", {})
        latitude = longitude = None
        if isinstance(coords, dict):
            lat, lon = coords.get("lat"), coords.get("lon")
            if (
                type(lat) in {int, float} and type(lon) in {int, float}
                and math.isfinite(lat) and math.isfinite(lon)
                and -90 <= lat <= 90 and -180 <= lon <= 180
            ):
                latitude, longitude = float(lat), float(lon)
        socials = {k: v for k, v in tags.items() if k in {
            "contact:telegram", "telegram", "contact:instagram", "contact:facebook", "contact:vk"
        }}
        result.businesses.append(Business(
            osm_type=kind, osm_id=osm_id, city=city, category=tags["shop"], checked_at=checked_at,
            name=first("name", "name:ru", "name:kk", "name:en"), address=address,
            website=first("contact:website", "website"), phone=first("contact:phone", "phone"),
            email=first("contact:email", "email"), social_links="; ".join(f"{k}: {v}" for k, v in socials.items()) or None,
            latitude=latitude, longitude=longitude, tags=tags,
        ))
    if result.errors:
        logger.warning("Пропущено повреждённых записей OSM: %s", result.errors)
    return result


class OverpassSource:
    """Один ограниченный запрос с подтверждением области в том же ответе."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.http = HttpClient(settings)

    def search(self, city: str, category: str, limit: int) -> tuple[int, ParseResult]:
        """Получить записи; ни один сайт организации не открывается."""
        if city != "Алматы":
            raise ValueError("MVP поддерживает только Алматы")
        payload = self.http.post_json(search_query(category, limit, self.settings))
        elements = payload.get("elements")
        if not isinstance(elements, list) or payload.get("remark"):
            raise DownloadError("Неверный или неполный ответ Overpass")
        areas = [item for item in elements if isinstance(item, dict) and item.get("type") == "area"]
        # Пустой список без area больше не считается успешным поиском.
        area_id = resolve_area({"elements": areas})
        businesses = [item for item in elements if not (isinstance(item, dict) and item.get("type") == "area")]
        return area_id, parse_businesses({"elements": businesses}, city, category, limit, utc_now())

    def close(self) -> None:
        """Закрыть сетевой клиент."""
        self.http.close()
