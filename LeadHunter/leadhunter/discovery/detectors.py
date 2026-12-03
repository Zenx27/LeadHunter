"""Детерминированные правила по HTML, без запросов и без AI."""

import re
from urllib.parse import parse_qs, urldefrag, urljoin, urlsplit

from bs4 import BeautifulSoup

from leadhunter.discovery.policy import origin_of
from leadhunter.utils.urls import public_http_url
from leadhunter.utils.site_http import normalize_site_url

BOOKING = re.compile(r"(?:записаться|онлайн[ -]?запись|запись онлайн|бронировани|\bbook\s+(?:now|appointment)|онлайн\s+жазыл|жазылу)", re.I)
BOT = re.compile(r"\bбот(?:а|ом|е|у)?\b|\bbot\b", re.I)
CONTACT = re.compile(r"контакт|contact|байланыс", re.I)
TELEGRAM_HOSTS = {"t.me", "telegram.me", "www.t.me", "www.telegram.me"}
MESSAGE_HOSTS = TELEGRAM_HOSTS | {"wa.me", "api.whatsapp.com", "web.whatsapp.com", "whatsapp.com", "instagram.com", "www.instagram.com"}


def inspect_html(body: bytes, page_url: str, checked_at: str) -> tuple[list[dict], list[str], bool]:
    """Найти доказательства и до двух внутренних страниц (контакты, запись)."""
    soup = BeautifulSoup(body, "html.parser")
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    text = soup.get_text(" ", strip=True)
    unavailable = not text.strip() or bool(re.search(r"just a moment|access denied|verify you are human|проверка.{0,20}браузер|captcha", soup.title.get_text() if soup.title else "", re.I))
    unavailable = unavailable or (len(text) < 40 and bool(soup.select("#app, #root, #__next")))
    evidence: list[dict] = []
    # Узкое правило без имён сотрудников: только прямое утверждение в настоящем времени.
    staff = re.search(r"(?:^|[.!?]\s+|\n)В нашем салоне работают ([2-9]|[1-9][0-9]) (?:мастера|мастеров)[.!](?:\s|$)", text, re.I)
    if staff:
        evidence.append({"kind": "multiple_staff", "rule": "explicit_current_staff_count",
                         "page_url": page_url, "target_url": None, "label": staff.group(0).strip(),
                         "checked_at": checked_at})
    contacts: list[str] = []
    bookings: list[str] = []
    for anchor in soup.find_all("a", href=True):
        href = anchor["href"].strip()
        if len(href) > 4096:
            continue
        label = anchor.get_text(" ", strip=True) or anchor.get("aria-label", "") or anchor.get("title", "")
        label = label[:200]
        try:
            absolute = urljoin(page_url, href)
            parsed = urlsplit(absolute)
            host = (parsed.hostname or "").lower()
        except ValueError:
            continue
        item = {"page_url": page_url, "target_url": absolute, "label": label, "checked_at": checked_at}
        # Только общий контакт с явной подписью. Голый номер и контакт мастера не подходят.
        general_contact = re.fullmatch(r"(?:телефон|email|e-mail|почта) (?:салона|организации)|(?:позвонить|написать) в салон", label, re.I)
        phone = parsed.scheme == "tel" and re.fullmatch(r"\+?[0-9 ()-]{7,25}", parsed.path) and 7 <= len(re.sub(r"\D", "", parsed.path)) <= 15
        email = parsed.scheme == "mailto" and re.fullmatch(r"[^\s@?]+@[^\s@?]+\.[^\s@?]+", parsed.path)
        if general_contact and (phone or email) and not parsed.query:
            evidence.append({**item, "kind": "business_contact", "rule": "explicit_general_business_contact"})
        is_telegram = host in TELEGRAM_HOSTS or (parsed.scheme == "tg" and parsed.netloc == "resolve")
        if is_telegram:
            username = (parse_qs(parsed.query).get("domain", [""])[0] if parsed.scheme == "tg" else parsed.path.strip("/"))
            valid_username = bool(re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", username))
            is_bot_name = valid_username and username.lower().endswith("bot")
            channel_context = bool(re.search(r"канал|channel|групп", label, re.I))
            organization_context = bool(re.search(r"наш|салон|запис|поддержк|брони|клиент|\bour\b|booking|appointment|жазыл", label, re.I))
            unrelated = bool(re.search(r"чуж|пример|демо|разработчик|партн[её]р|vendor|developer|example|demo", label, re.I))
            staff_context = bool(re.search(r"мастер|менеджер|сотрудник|личн|private|personal", label, re.I))
            if is_bot_name and BOT.search(label) and organization_context and not channel_context and not unrelated and not staff_context:
                evidence.append({**item, "kind": "telegram_bot", "rule": "official_anchor_bot_context_and_username"})
            elif (is_bot_name or BOT.search(label)) and not channel_context:
                # Не сохраняем возможный личный профиль/чужой контакт в доказательствах.
                evidence.append({**item, "target_url": absolute if is_bot_name and not unrelated and not staff_context else None,
                                 "label": "Неподтверждённая ссылка на бота" if unrelated or staff_context else label,
                                 "kind": "ambiguous_bot", "rule": "telegram_insufficient_context"})
            elif organization_context and channel_context and not staff_context and not unrelated:
                evidence.append({**item, "kind": "telegram_link", "rule": "telegram_link_is_not_bot_proof"})
        if BOOKING.search(label):
            message_link = any(host == domain or host.endswith("." + domain) for domain in MESSAGE_HOSTS)
            contact_link = bool(CONTACT.search(parsed.path))
            negated = bool(re.search(r"недоступн|не работает|отключ|не вед[её]тся|cancel|unavailable", label, re.I))
            if public_http_url(absolute) and not message_link and not contact_link and not negated and not is_telegram and href and not href.startswith(("#", "javascript:")):
                evidence.append({**item, "kind": "online_booking", "rule": "explicit_booking_link"})
            else:
                evidence.append({**item, "target_url": None if message_link or parsed.scheme in {"tel", "mailto"} else absolute,
                                 "label": "Канал связи вместо подтверждённой веб-записи" if message_link or parsed.scheme in {"tel", "mailto"} else label,
                                 "kind": "ambiguous_booking", "rule": "booking_without_confirmed_web_flow"})
        clean = normalize_site_url(absolute)
        if clean and origin_of(clean) == origin_of(page_url) and clean != urldefrag(page_url)[0]:
            # Отбрасываем файлы и URL с параметрами, чтобы не выполнять действия/обходить календари.
            if parsed.query or re.search(r"\.(?:pdf|zip|jpe?g|png|gif|docx?|xlsx?)$", parsed.path, re.I):
                continue
            if CONTACT.search(label + " " + parsed.path) and not re.search(r"мастер|менеджер|сотрудник|личн|private|personal", label, re.I):
                contacts.append(clean)
            elif BOOKING.search(label) or re.search(r"booking|appointment|zapis", parsed.path, re.I):
                bookings.append(clean)
    for form in soup.find_all("form"):
        action = form.get("action", "")
        try:
            target = urljoin(page_url, action)
        except ValueError:
            continue
        label = " ".join(button.get_text(" ", strip=True) for button in form.find_all("button"))
        date_field = form.find("input", attrs={"type": re.compile(r"^(date|datetime-local)$", re.I)})
        if action and date_field and BOOKING.search(label) and public_http_url(target):
            target_host = (urlsplit(target).hostname or "").lower()
            if not any(target_host == host or target_host.endswith("." + host) for host in MESSAGE_HOSTS):
                evidence.append({"kind": "online_booking", "rule": "explicit_booking_form_with_date", "page_url": page_url, "target_url": target, "label": label[:200], "checked_at": checked_at})
    for button in soup.find_all("button"):
        label = button.get_text(" ", strip=True)
        if BOOKING.search(label):
            evidence.append({"kind": "ambiguous_booking", "rule": "dynamic_booking_button", "page_url": page_url, "target_url": page_url, "label": label[:200], "checked_at": checked_at})
    planned = list(dict.fromkeys(contacts))[:1] + list(dict.fromkeys(bookings))[:1]
    return evidence, list(dict.fromkeys(planned)), unavailable
