"""Ограниченный сбор публичных HTML-карточек 2ГИС без API и исполнения JavaScript."""

import ast
import json
import math
import re
from urllib.parse import quote, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup

from leadhunter.config import REGIONS, REGION_ALIASES, Settings, region_slug
from leadhunter.models import CatalogBusiness, ParseResult
from leadhunter.utils.http import DownloadError
from leadhunter.utils.site_http import SiteAccessError, SiteFetcher, SiteResponse, normalize_site_url
from leadhunter.utils.urls import public_http_url
from leadhunter.utils.socials import SOCIAL_HOSTS

ORIGIN = "https://2gis.kz"
MAX_HTML_BYTES = 5 * 1024 * 1024
MAX_SEARCH_PAGES = 5
DEFAULT_QUERIES = {"beauty": "Салоны красоты", "hairdresser": "Парикмахерские"}
FIRM_PATH = re.compile(r"^/([a-z][a-z0-9_-]*)/firm/([1-9][0-9]{0,17})$")
PERSONAL = re.compile(r"мастер[а-я]*\b|менеджер|сотрудник|личн|personal|private", re.I)


def search_url(category: str, query: str | None = None, region: str = "almaty") -> str:
    """Создать URL выбранного городского раздела и ограниченного текстового поиска."""
    slug = region_slug(region)
    if category not in DEFAULT_QUERIES:
        raise ValueError("Неизвестная категория 2ГИС")
    text = (query if query is not None else DEFAULT_QUERIES[category]).strip()
    if not 1 <= len(text) <= 160 or any(ord(c) < 32 or c in "/\\" for c in text):
        raise ValueError("Запрос 2ГИС: от 1 до 160 символов, без слешей и управляющих символов")
    return f"{ORIGIN}/{slug}/search/{quote(text, safe='')}"


def html_document(body: bytes) -> BeautifulSoup:
    """Не принимать CAPTCHA, заглушку или чрезмерный ответ за пустой результат."""
    if len(body) > MAX_HTML_BYTES:
        raise DownloadError("2ГИС: HTML превышает лимит 5 МиБ")
    soup = BeautifulSoup(body, "html.parser")
    heading = " ".join(t.get_text(" ", strip=True) for t in soup.select("title, h1"))
    if re.search(r"captcha|access denied|verify you are human|just a moment|проверка.{0,30}(?:браузер|робот)|доступ ограничен", heading, re.I):
        raise DownloadError("2ГИС: CAPTCHA или ограничение доступа; сбор остановлен")
    return soup


def public_profiles(soup: BeautifulSoup) -> dict:
    """Разобрать только JSON, вложенный в публичный HTML; JavaScript не выполняется.

    Из всего состояния используются лишь data.entity.profile. Сессия, IP, ключи,
    отзывы и аккаунты пользователей не сохраняются и не используются.
    """
    for script in soup.find_all("script"):
        text = script.get_text()
        match = re.search(r"\bvar\s+initialState\s*=\s*JSON\.parse\(\s*", text)
        if not match:
            continue
        start = match.end()
        if start >= len(text) or text[start] not in "\"'":
            break
        delimiter = text[start]
        end = start + 1
        while end < len(text):
            if text[end] == "\\":
                end += 2
            elif text[end] == delimiter:
                break
            else:
                end += 1
        try:
            # literal_eval допускает литерал строки, но не вызовы или иной JS-код.
            literal = ast.literal_eval(text[start:end + 1])
            data = json.loads(literal)["data"]["entity"]["profile"]
            if isinstance(data, dict):
                return data
        except (ValueError, TypeError, KeyError, SyntaxError, RecursionError):
            break
    raise DownloadError("2ГИС: структура страницы изменилась или требуется JavaScript; данные не сохранены")


def parse_search(body: bytes, page_url: str, next_page: int) -> tuple[list[str], str | None]:
    """Извлечь ID карточек и ссылку следующей страницы из фактической выдачи."""
    soup = html_document(body)
    profiles = public_profiles(soup)
    cards: list[str] = []
    next_url = None
    base = re.sub(r"/page/[0-9]+$", "", page_url)
    region = urlsplit(page_url).path.split("/")[1]
    region_slug(region)
    for anchor in soup.find_all("a", href=True):
        target = urljoin(page_url, anchor["href"])
        parts = urlsplit(target)
        if parts.scheme != "https" or parts.netloc != "2gis.kz" or parts.query or parts.fragment:
            continue
        match = FIRM_PATH.fullmatch(parts.path)
        if match and match[1] == region and match[2] in profiles and target not in cards:
            cards.append(target)
        if target == f"{base}/page/{next_page}":
            next_url = target
    if not cards:
        # Нельзя выдавать поломку парсера за отсутствие организаций.
        text = soup.get_text(" ", strip=True)
        if profiles or not re.search(r"ничего не найдено|не нашли|нет результатов", text, re.I):
            raise DownloadError("2ГИС: карточки в выдаче не распознаны; проверьте страницу вручную")
    return cards, next_url


def _string(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def parse_card(body: bytes, page_url: str, category: str, checked_at: str,
               region: str = "almaty") -> CatalogBusiness | None:
    """Извлечь только выбранный филиал; не брать контакты соседних карточек и отзывов."""
    parts = urlsplit(page_url)
    match = FIRM_PATH.fullmatch(parts.path)
    slug = region_slug(region)
    if not match or match[1] != slug or parts.scheme != "https" or parts.netloc != "2gis.kz" or parts.query or parts.fragment:
        raise DownloadError("2ГИС: неверный адрес карточки")
    profiles = public_profiles(html_document(body))
    profile = profiles.get(match[2])
    item = profile.get("data") if isinstance(profile, dict) else None
    if not isinstance(item, dict) or str(item.get("id")) != match[2]:
        raise DownloadError("2ГИС: ID карточки не совпал с адресом")
    if item.get("type") != "branch" or not _string(item.get("name")):
        raise DownloadError("2ГИС: карточка организации повреждена")
    divisions = item.get("adm_div", [])
    if not isinstance(divisions, list) or not any(
        isinstance(d, dict) and d.get("type") == "city"
        and REGION_ALIASES.get(str(d.get("name", "")).casefold()) == slug for d in divisions
    ):
        return None
    rubrics = item.get("rubrics", [])
    if not isinstance(rubrics, list):
        raise DownloadError("2ГИС: повреждены категории карточки")
    rubric_names = [r["name"] for r in rubrics if isinstance(r, dict) and _string(r.get("name"))]
    extension = item.get("name_ex", {})
    labels = " ".join(rubric_names + [extension.get("extension", "") if isinstance(extension, dict) else ""])
    if category == "hairdresser":
        relevant = re.search(r"парикмахер|барбер|barber", labels, re.I)
    else:
        relevant = re.search(r"красот|парикмахер|барбер|ногт|маникюр|педикюр|бров|ресниц|космет|spa|спа", labels, re.I)
    if not relevant:
        return None
    phones: list[str] = []
    emails: list[str] = []
    websites: list[str] = []
    socials: list[str] = []
    originals: list[dict] = []
    groups = item.get("contact_groups", [])
    if not isinstance(groups, list):
        raise DownloadError("2ГИС: повреждены группы контактов")
    for group in groups:
        if not isinstance(group, dict) or PERSONAL.search(str(group.get("name", "")) + str(group.get("comment", ""))):
            continue
        contacts = group.get("contacts", [])
        if not isinstance(contacts, list):
            raise DownloadError("2ГИС: повреждён список контактов")
        for contact in contacts:
            if not isinstance(contact, dict) or PERSONAL.search(str(contact.get("comment", ""))):
                continue
            kind, value = contact.get("type"), _string(contact.get("value"))
            accepted = False
            if kind == "phone" and value and re.fullmatch(r"\+?[0-9 ()-]{7,30}", value):
                if 7 <= len(re.sub(r"\D", "", value)) <= 15:
                    printed = _string(contact.get("print_text")) or value
                    phones.append(printed if re.fullmatch(r"\+?[0-9 ()-]{7,30}", printed)
                                  and re.sub(r"\D", "", printed) == re.sub(r"\D", "", value) else value)
                    accepted = True
            elif kind == "email" and value and re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value):
                emails.append(value)
                accepted = True
            elif kind in {"website", "site", "web"}:
                link = public_http_url(_string(contact.get("url")) or value or "")
                if link and urlsplit(link).hostname not in {h for hosts in SOCIAL_HOSTS.values() for h in hosts}:
                    websites.append(link)
                    accepted = True
            elif isinstance(kind, str) and kind in SOCIAL_HOSTS:
                link = public_http_url(_string(contact.get("url")) or value or "")
                if link and urlsplit(link).hostname in SOCIAL_HOSTS[kind]:
                    socials.append(f"{kind}: {link}")
                    accepted = True
            if accepted:
                originals.append({k: v for k, v in contact.items() if k in {"type", "value", "url", "print_text"} and isinstance(v, str)})
    point = item.get("point", {})
    lat = point.get("lat") if isinstance(point, dict) else None
    lon = point.get("lon") if isinstance(point, dict) else None
    coordinates = (type(lat) in {int, float} and type(lon) in {int, float}
                   and math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180)
    return CatalogBusiness(
        source="2gis", source_type="branch", source_id=int(match[2]), source_url=page_url,
        city=REGIONS[slug], category=category, checked_at=checked_at, name=item["name"],
        address=_string(item.get("address_name")), website=next(iter(websites), None),
        phone="; ".join(dict.fromkeys(phones)) or None, email="; ".join(dict.fromkeys(emails)) or None,
        social_links="; ".join(dict.fromkeys(socials)) or None,
        latitude=float(lat) if coordinates else None, longitude=float(lon) if coordinates else None,
        tags={"rubrics": rubric_names, "contacts": originals, "websites": list(dict.fromkeys(websites)),
              "permission_basis": "Владелец подтвердил разрешение на сбор и хранение данных сайта 2ГИС 2026-10-18"},
    )


class TwoGisSource:
    """Последовательные публичные GET: robots, до 5 страниц поиска, до 50 карточек."""

    def __init__(self, fetcher: SiteFetcher | None = None):
        self.fetcher = fetcher or SiteFetcher(Settings.user_agent)
        self._robots: RobotFileParser | None = None
        self._delay = self.fetcher.interval

    def _load_robots(self) -> None:
        url = ORIGIN + "/robots.txt"
        for attempt in range(3):
            response = self.fetcher.fetch(url, 512 * 1024)
            if response.status in {301, 302, 303, 307, 308}:
                target = normalize_site_url(urljoin(url, response.headers.get("Location", "")))
                if not target or urlsplit(target).netloc != "2gis.kz" or not target.startswith(ORIGIN + "/") or attempt == 2:
                    raise DownloadError("2ГИС: недопустимый редирект robots.txt")
                url = target
                continue
            parser = RobotFileParser(ORIGIN + "/robots.txt")
            if response.status in {404, 410}:
                parser.parse(["User-agent: *", "Allow: /"])
            elif response.status == 200 and response.content_type in {"text/plain", ""}:
                text = response.body.decode("utf-8-sig", errors="replace")
                if text.lstrip().startswith("<"):
                    raise DownloadError("2ГИС: некорректный robots.txt")
                parser.parse(text.splitlines())
                advertised = [float(v) for v in re.findall(r"^\s*crawl-delay\s*:\s*(\d+(?:\.\d+)?)\s*(?:#.*)?$", text, re.I | re.M)]
                self._delay = max([self._delay, *advertised])
            else:
                raise DownloadError(f"2ГИС: robots.txt HTTP {response.status}; сбор остановлен")
            self._delay = max(self._delay, parser.crawl_delay(self.fetcher.user_agent) or 0)
            rate = parser.request_rate(self.fetcher.user_agent)
            if rate and rate.requests > 0:
                self._delay = max(self._delay, rate.seconds / rate.requests)
            if self._delay > 60:
                raise DownloadError("2ГИС: robots.txt требует ожидания более 60 секунд; сбор остановлен")
            self._robots = parser
            return
        raise DownloadError("2ГИС: robots.txt недоступен")

    def _page(self, url: str, region: str = "almaty") -> SiteResponse:
        if normalize_site_url(url) != url or not url.startswith(f"{ORIGIN}/{region_slug(region)}/"):
            raise DownloadError("2ГИС: недопустимый URL страницы")
        if not self._robots or not self._robots.can_fetch(self.fetcher.user_agent, url):
            raise DownloadError("2ГИС: robots.txt запрещает страницу; сбор остановлен")
        response = self.fetcher.fetch(url, MAX_HTML_BYTES, delay=self._delay)
        if response.status != 200:
            raise DownloadError(f"2ГИС: HTTP {response.status}; сбор остановлен без повторов. Повторите позже")
        if response.content_type not in {"text/html", "application/xhtml+xml"}:
            raise DownloadError("2ГИС: вместо HTML получен другой ответ")
        return response

    def search(self, category: str, limit: int = 10, query: str | None = None,
               region: str = "almaty", *, excluded_ids: set[int] | None = None,
               start_page: int = 1) -> ParseResult:
        """Новая порция: показанные ID пропускаются до загрузки карточек."""
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("Лимит 2ГИС должен быть от 1 до 50")
        if type(start_page) is not int or start_page < 1:
            raise ValueError("Номер страницы должен быть положительным целым")
        slug = region_slug(region)
        base = search_url(category, query, slug)
        url = base if start_page == 1 else f"{base}/page/{start_page}"
        result = ParseResult(next_page=start_page)
        blocked = excluded_ids or set()
        visited: set[int] = set()
        try:
            self._load_robots()
            for page in range(start_page, start_page + MAX_SEARCH_PAGES):
                listing = self._page(url, slug)
                cards, next_url = parse_search(listing.body, url, page + 1)
                for card in cards:
                    identifier = int(FIRM_PATH.fullmatch(urlsplit(card).path)[2])
                    if identifier in visited:
                        continue
                    visited.add(identifier)
                    if identifier in blocked:
                        result.seen_skipped += 1
                        continue
                    if len(result.businesses) >= limit or result.found >= 50:
                        result.truncated = True
                        result.next_page = page
                        return result
                    result.found += 1
                    response = self._page(card, slug)
                    business = parse_card(response.body, card, category, response.fetched_at, slug)
                    if business:
                        result.businesses.append(business)
                    else:
                        result.skipped += 1
                if not next_url:
                    result.next_page = 1
                    result.exhausted = True
                    return result
                result.next_page = page + 1
                if len(result.businesses) >= limit or result.found >= 50 or page == start_page + MAX_SEARCH_PAGES - 1:
                    result.truncated = True
                    return result
                url = next_url
        except SiteAccessError as exc:
            raise DownloadError(f"2ГИС: {exc}; сбор остановлен") from exc
        return result
