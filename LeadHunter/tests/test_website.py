"""Проверка сайта на подставных HTTP-ответах, без реальной сети."""

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path

import pytest

from leadhunter.discovery.detectors import inspect_html
from leadhunter.discovery.policy import SitePolicy
from leadhunter.discovery.website import WebsiteChecker
from leadhunter.utils.site_http import SiteAccessError, SiteResponse

ORIGIN = "https://salon.example.org"
ROBOT = ORIGIN + "/robots.txt"
BASE_HTML = "<h1>Официальный сайт салона красоты</h1><p>Услуги и часы работы салона.</p>"


def entry(**kwargs) -> dict:
    return {"origin": ORIGIN, "official": True, "allow_analysis": True,
            "terms_url": ORIGIN + "/terms", "reviewed_at": datetime.now(UTC).isoformat(),
            "permission_basis": "Условия получения, анализа, хранения и экспорта деловых ссылок проверены", **kwargs}


def response(url: str, content: str, status: int = 200, content_type: str = "text/html", **headers) -> SiteResponse:
    return SiteResponse(url, status, content.encode(), {"Content-Type": content_type, **headers})


class FakeFetcher:
    user_agent = "LeadHunter/0.3.0"
    interval = 3

    def __init__(self, replies: dict):
        self.replies = replies
        self.calls = []
        self.delays = []

    def fetch(self, url: str, size: int, *, delay: float = 0) -> SiteResponse:
        self.calls.append(url)
        self.delays.append(delay)
        item = self.replies[url]
        if isinstance(item, BaseException):
            raise item
        return item


def checker(html=BASE_HTML, robots="User-agent: *\nAllow: /", **kwargs):
    fetcher = FakeFetcher({ROBOT: response(ROBOT, robots, content_type="text/plain"), ORIGIN: response(ORIGIN, html), **kwargs.pop("replies", {})})
    return WebsiteChecker(SitePolicy([entry()]), fetcher, **kwargs), fetcher


def run(checker: WebsiteChecker, **business):
    return checker.check({"id": 1, "website": ORIGIN, **business})


def test_full_three_page_plan_evidence_and_ordinary_channel() -> None:
    home = BASE_HTML + '<a href="/contacts">Контакты</a><a href="/booking">Онлайн-запись</a>'
    contacts = BASE_HTML + '<a href="https://t.me/salon_channel">Наш Telegram-канал</a>'
    booking = BASE_HTML + '<a href="https://t.me/our_salon_bot?start=site">Наш Telegram-бот</a>'
    instance, fetcher = checker(home, replies={ORIGIN + "/contacts": response(ORIGIN + "/contacts", contacts), ORIGIN + "/booking": response(ORIGIN + "/booking", booking)})
    result = run(instance)
    assert result.complete and result.bot_status == result.booking_status == "detected"
    assert fetcher.calls == [ROBOT, ORIGIN, ORIGIN + "/contacts", ORIGIN + "/booking"]
    assert all(item["page_url"].startswith(ORIGIN) and item["rule"] and item["checked_at"] for item in result.evidence)
    assert any(item["kind"] == "telegram_link" for item in result.evidence)
    assert all("t.me" not in url for url in fetcher.calls)


@pytest.mark.parametrize("link,label,bot", [
    ("https://t.me/salon_channel", "Наш Telegram-канал", "not_detected"),
    ("https://t.me/our_salon_bot", "Telegram", "unknown"),
    ("https://t.me/our_salon_bot", "Канал our_salon_bot", "not_detected"),
    ("https://t.me/ordinary_user", "Пользователь", "not_detected"),
    ("https://t.me/ordinary_user", "Наш бот", "unknown"),
    ("https://t.me/our_salon_bot", "Чат-бот салона", "detected"),
    ("https://t.me/our_salon_bot", "Бот разработчика", "unknown"),
    ("https://t.me/our_salon_bot", "Пример: наш бот", "unknown"),
    ("tg://resolve?domain=our_salon_bot", "Наш бот", "detected"),
    ("https://t.me/+joinsecret", "Группа Telegram", "not_detected"),
])
def test_bot_requires_context_not_just_tme(link: str, label: str, bot: str) -> None:
    instance, _ = checker(BASE_HTML + f'<a href="{link}">{label}</a>')
    result = run(instance)
    assert result.bot_status == bot


@pytest.mark.parametrize("extra,booking", [
    ('<a href="https://wa.me/77000000000">Записаться</a>', "unknown"),
    ('<a href="tel:+77000000000">Записаться</a>', "unknown"),
    ('<a href="#popup">Записаться</a>', "unknown"),
    ('<button onclick="show()">Записаться</button>', "unknown"),
    ('<a href="https://booking.example.org/widget">Записаться онлайн</a>', "detected"),
    ('<a href="https://wa.me/77000000000">WhatsApp</a>', "not_detected"),
    ('<form action="/appointments"><input type="date"><button>Записаться</button></form>', "detected"),
])
def test_booking_is_not_communication_link(extra: str, booking: str) -> None:
    instance, fetcher = checker(BASE_HTML + extra)
    assert run(instance).booking_status == booking
    assert len(fetcher.calls) == 2  # Не отправлялись формы и не открывались внешние виджеты.


@pytest.mark.parametrize("robots", ["User-agent: *\nDisallow: /", "User-agent: LeadHunter\nDisallow: /", "User-agent: *\nCrawl-delay: 120"])
def test_robots_disallow_or_excessive_delay_prevents_html(robots: str) -> None:
    instance, fetcher = checker(robots=robots)
    result = run(instance)
    assert result.bot_status == result.booking_status == "unknown"
    assert not result.complete and fetcher.calls == [ROBOT]


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
def test_robots_failure_unknown_not_not_detected(status: int) -> None:
    instance, fetcher = checker(replies={ROBOT: response(ROBOT, "", status=status)})
    result = run(instance)
    assert result.bot_status == result.booking_status == "unknown"
    assert fetcher.calls == [ROBOT]
    run(instance, id=2)
    assert fetcher.calls == [ROBOT]  # Отказ не обходится повтором для филиала.


def test_missing_robots_404_permits_reviewed_site() -> None:
    instance, fetcher = checker(replies={ROBOT: response(ROBOT, "not found", status=404)})
    assert run(instance).bot_status == "not_detected"
    assert fetcher.calls == [ROBOT, ORIGIN]


def test_robots_specific_agent_crawl_delay_and_request_rate() -> None:
    instance, fetcher = checker(robots="User-agent: OtherBot\nDisallow: /\n\nUser-agent: LeadHunter\nAllow: /\nCrawl-delay: 7\nRequest-rate: 1/10")
    assert run(instance).complete
    assert fetcher.delays[-1] == 10


def test_missing_site_and_unreviewed_terms_do_not_fetch() -> None:
    instance, fetcher = checker()
    assert run(instance, website=None).outcome == "no_website"
    assert run(instance, website="http://localhost").outcome == "blocked"
    assert run(instance, website="https://other.example.org").outcome == "policy_unknown"
    assert fetcher.calls == []


def test_partial_check_preserves_positive_but_never_claims_negative() -> None:
    home = BASE_HTML + '<a href="https://t.me/our_salon_bot">Наш бот</a><a href="/contacts">Контакты</a>'
    instance, fetcher = checker(home, robots="User-agent: *\nDisallow: /contacts")
    result = run(instance)
    assert result.bot_status == "detected" and result.booking_status == "unknown"
    assert result.error == "robots_disallowed" and not result.complete
    assert ORIGIN + "/contacts" not in fetcher.calls


@pytest.mark.parametrize("status", [403, 429, 500])
def test_html_http_error_stops_site(status: int) -> None:
    instance, fetcher = checker(replies={ORIGIN: response(ORIGIN, "error", status=status)})
    assert run(instance).bot_status == "unknown"
    before = list(fetcher.calls)
    assert run(instance, id=2).bot_status == "unknown"
    assert fetcher.calls == before


def test_redirect_path_is_checked_against_robots() -> None:
    instance, fetcher = checker(robots="User-agent: *\nDisallow: /blocked", replies={ORIGIN: response(ORIGIN, "", status=302, Location="/blocked")})
    assert run(instance).error == "robots_disallowed"
    assert fetcher.calls == [ROBOT, ORIGIN]


def test_redirect_to_local_or_other_host_is_not_followed() -> None:
    instance, fetcher = checker(replies={ORIGIN: response(ORIGIN, "", status=302, Location="http://127.0.0.1/secrets")})
    assert run(instance).error == "page_redirect_rejected"
    assert fetcher.calls == [ROBOT, ORIGIN]


def test_allowed_same_origin_redirect() -> None:
    instance, fetcher = checker(replies={ORIGIN: response(ORIGIN, "", status=301, Location="/home"), ORIGIN + "/home": response(ORIGIN + "/home", BASE_HTML)})
    result = run(instance)
    assert result.complete and result.pages[0]["url"] == ORIGIN + "/home"


@pytest.mark.parametrize("html", ["", "<title>Just a moment</title>", '<div id="app"></div>', "<title>Captcha verification</title>"])
def test_empty_captcha_or_js_shell_is_unknown(html: str) -> None:
    instance, _ = checker(html)
    assert run(instance).bot_status == "unknown"


def test_domain_page_budget_and_cache_across_branches() -> None:
    instance, fetcher = checker(BASE_HTML + '<a href="/contacts">Контакты</a>', replies={ORIGIN + "/contacts": response(ORIGIN + "/contacts", BASE_HTML)})
    assert run(instance).complete
    before = list(fetcher.calls)
    result = run(instance, id=2)
    assert result.complete and fetcher.calls == before
    assert any(item.get("cached_for_run") for item in result.access)
    # Другой URL того же домена не получает дополнительный бюджет сверх трёх страниц.
    fetcher.replies[ORIGIN + "/branch2"] = response(ORIGIN + "/branch2", BASE_HTML + '<a href="/booking">Онлайн-запись</a>')
    result = run(instance, id=3, website=ORIGIN + "/branch2")
    assert not result.complete and result.error == "domain_page_budget_exceeded"
    assert ORIGIN + "/booking" not in fetcher.calls


def test_interruption_records_partial_observation() -> None:
    instance, _ = checker(replies={ORIGIN: KeyboardInterrupt()})
    result = run(instance)
    assert result.outcome == "interrupted" and not result.complete
    assert result.bot_status == result.booking_status == "unknown"


def test_policy_validation_and_expiration(tmp_path: Path) -> None:
    assert SitePolicy.load(tmp_path / "missing.json").review(ORIGIN) is None
    for changes in ({"official": False}, {"allow_analysis": False}, {"reviewed_at": (datetime.now(UTC) - timedelta(days=91)).isoformat()}):
        assert SitePolicy([entry(**changes)]).review(ORIGIN) is None
    with pytest.raises(ValueError):
        SitePolicy([entry(reviewed_at="2026-10-18")])
    with pytest.raises(ValueError):
        SitePolicy([entry(origin=ORIGIN + "/path")])
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({"sites": [entry()]}, ensure_ascii=False), encoding="utf-8")
    assert SitePolicy.load(path).review(ORIGIN)


def test_malformed_href_does_not_abort_html_analysis() -> None:
    evidence, links, unavailable = inspect_html((BASE_HTML + '<a href="http://[bad">Broken</a>').encode(), ORIGIN, "2026-10-18T00:00:00+00:00")
    assert evidence == links == [] and not unavailable


def test_redirect_dot_segments_normalized_before_robots() -> None:
    instance, fetcher = checker(robots="User-agent: *\nDisallow: /blocked", replies={ORIGIN: response(ORIGIN, "", status=302, Location="/public/../blocked")})
    assert run(instance).error == "robots_disallowed"
    assert fetcher.calls == [ROBOT, ORIGIN]


def test_fractional_crawl_delay_honored() -> None:
    instance, fetcher = checker(robots="User-agent: *\nCrawl-delay: 5.5")
    assert run(instance).complete
    assert fetcher.delays[-1] == 5.5


def test_robots_html_response_is_unknown() -> None:
    instance, fetcher = checker(replies={ROBOT: response(ROBOT, "<html>Error</html>")})
    assert run(instance).error == "invalid_robots"
    assert fetcher.calls == [ROBOT]


def test_robots_redirect_cross_origin_is_rejected() -> None:
    instance, fetcher = checker(replies={ROBOT: response(ROBOT, "", status=302, Location="https://other.example.org/robots.txt")})
    assert run(instance).error == "robots_redirect_rejected"
    assert fetcher.calls == [ROBOT]


def test_website_non_html_or_timeout_never_produces_negative() -> None:
    for reply in (response(ORIGIN, "{}", content_type="application/json"), SiteAccessError("network_Timeout")):
        instance, _ = checker(replies={ORIGIN: reply})
        result = run(instance)
        assert result.bot_status == result.booking_status == "unknown"


def test_invalid_redirect_location_is_unknown() -> None:
    instance, fetcher = checker(replies={ORIGIN: response(ORIGIN, "", status=302, Location="http://[bad")})
    assert run(instance).error == "page_redirect_rejected"
    assert fetcher.calls == [ROBOT, ORIGIN]


def test_internal_booking_target_unavailable_is_ambiguous() -> None:
    instance, _ = checker(BASE_HTML + '<a href="/booking">Онлайн-запись</a>', replies={ORIGIN + "/booking": response(ORIGIN + "/booking", "not found", status=404)})
    result = run(instance)
    assert result.booking_status == "unknown" and not result.complete
    assert any(proof["rule"] == "booking_target_unavailable" for proof in result.evidence)


def test_personal_staff_contacts_are_not_retained() -> None:
    html = BASE_HTML + '<a href="https://t.me/private_person">Наш менеджер Алия</a><a href="tel:+70000000001">Записаться у мастера</a>'
    instance, fetcher = checker(html)
    result = run(instance)
    serialized = json.dumps(result.evidence, ensure_ascii=False)
    assert "private_person" not in serialized and "+70000000001" not in serialized and "Алия" not in serialized
    assert result.bot_status == "not_detected" and result.booking_status == "unknown"
