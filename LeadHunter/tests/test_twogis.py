"""2ГИС: публичный HTML → деловые контакты → SQLite → Excel, только моки сети."""

from dataclasses import replace
import json
import sqlite3

from openpyxl import load_workbook
import pytest

from leadhunter.cli import main
from leadhunter.models import Business, ParseResult
from leadhunter.sources.twogis import ORIGIN, TwoGisSource, parse_card, parse_search, search_url
from leadhunter.storage.database import Database, SCHEMA, SCORING_MIGRATION, WEBSITE_MIGRATION
from leadhunter.utils.http import DownloadError
from leadhunter.utils.site_http import SiteAccessError, SiteResponse

STAMP = "2026-10-18T12:00:00+00:00"
FIRM = "70000001000000001"
CARD = f"{ORIGIN}/almaty/firm/{FIRM}"


def item(identifier=FIRM):
    return {
        "id": identifier, "type": "branch", "name": "Тестовый салон",
        "address_name": "Тестовая улица, 1", "name_ex": {"extension": "салон красоты"},
        "adm_div": [{"type": "city", "name": "Алматы"}],
        "rubrics": [{"name": "Салоны красоты"}], "point": {"lat": 43.2, "lon": 76.9},
        "contact_groups": [{"contacts": [
            {"type": "phone", "value": "+7 727 000 00 00", "print_text": "+7 (727) 000-00-00"},
            {"type": "email", "value": "salon@example.org"},
            {"type": "website", "value": "salon.example.org"},
            {"type": "instagram", "url": "https://instagram.com/salon_example"},
            {"type": "whatsapp", "url": "https://wa.me/77270000000"},
            {"type": "telegram", "url": "https://t.me/salon_example"},
        ]}],
    }


def html(items, links=""):
    state = {"data": {"entity": {"profile": {i["id"]: {"data": i} for i in items}}},
             "session": {"ip": "private-session-value", "key": "not-a-real-secret"}}
    literal = json.dumps(json.dumps(state, ensure_ascii=True))
    return (f"<html><title>Салоны красоты — 2ГИС</title><h1>Салон</h1>{links}"
            f"<script>var initialState = JSON.parse({literal});</script></html>").encode()


def listing(items=None, next_page=False):
    items = items if items is not None else [item()]
    links = "".join(f'<a href="/almaty/firm/{i["id"]}">Салон</a>' for i in items)
    if next_page:
        links += f'<a href="{search_url("beauty")}/page/2">2</a>'
    return html(items, links)


class Fetcher:
    user_agent = "LeadHunter/fixture"
    interval = 3

    def __init__(self, overrides=None):
        self.calls = []
        self.responses = {
            ORIGIN + "/robots.txt": SiteResponse(ORIGIN + "/robots.txt", 200,
                b"User-agent: *\nAllow: /\n", {"Content-Type": "text/plain"}),
            search_url("beauty"): SiteResponse(search_url("beauty"), 200, listing(), {"Content-Type": "text/html"}, STAMP),
            CARD: SiteResponse(CARD, 200, html([item()]), {"Content-Type": "text/html"}, STAMP),
        }
        self.responses.update(overrides or {})

    def fetch(self, url, max_bytes, *, delay=0):
        self.calls.append((url, max_bytes, delay))
        response = self.responses[url]
        if isinstance(response, BaseException):
            raise response
        return response


def test_card_business_contacts_sources_and_no_session_data():
    row = parse_card(html([item()]), CARD, "beauty", STAMP)
    assert row.source == "2gis" and row.source_id == int(FIRM)
    assert row.source_type == "branch" and row.source_url == CARD
    assert row.phone == "+7 (727) 000-00-00" and row.email == "salon@example.org"
    assert row.website == "https://salon.example.org"
    assert "whatsapp: https://wa.me/77270000000" in row.social_links
    assert "telegram: https://t.me/salon_example" in row.social_links
    assert row.tags["contacts"][0]["value"] == "+7 727 000 00 00"
    assert "session" not in json.dumps(row.tags) and "private-session-value" not in json.dumps(row.tags)


def test_single_quoted_js_string_and_escaped_apostrophe():
    data = json.dumps({"data": {"entity": {"profile": {FIRM: {"data": item()}}}}}, ensure_ascii=False)
    data = data.replace("Тестовый салон", "Salon O'Brien")
    literal = data.replace("\\", "\\\\").replace("'", "\\'")
    body = ("<title>2GIS</title><script>var initialState = JSON.parse('" + literal + "');</script>").encode()
    assert parse_card(body, CARD, "beauty", STAMP).name == "Salon O'Brien"


def test_dont_collect_personal_contacts_or_wrong_social_host():
    salon = item()
    salon["contact_groups"].append({"name": "Личный номер мастера", "contacts": [{"type": "phone", "value": "+7 700 111 11 11"}]})
    salon["contact_groups"][0]["contacts"].append({"type": "instagram", "url": "https://evil.example.org/salon"})
    row = parse_card(html([salon]), CARD, "beauty", STAMP)
    assert "111" not in row.phone
    assert "evil" not in row.social_links


@pytest.mark.parametrize("change", ["city", "category"])
def test_skip_other_city_and_unrelated_categories(change):
    salon = item()
    if change == "city":
        salon["adm_div"][0]["name"] = "Астана"
    else:
        salon["rubrics"] = [{"name": "Продуктовые магазины"}]
        salon["name_ex"] = {}
    assert parse_card(html([salon]), CARD, "beauty", STAMP) is None


def test_identity_mismatch_and_layout_change_are_errors():
    with pytest.raises(DownloadError, match="ID"):
        parse_card(html([item("2")]), CARD, "beauty", STAMP)
    with pytest.raises(DownloadError, match="структура"):
        parse_card(b"<html><h1>2GIS</h1><div id='app'></div></html>", CARD, "beauty", STAMP)
    with pytest.raises(DownloadError, match="CAPTCHA"):
        parse_card(b"<title>Verify you are human</title>", CARD, "beauty", STAMP)


def test_search_only_actual_links_and_exact_next_page():
    cards, next_url = parse_search(listing(next_page=True), search_url("beauty"), 2)
    assert cards == [CARD] and next_url.endswith("/page/2")
    with pytest.raises(DownloadError, match="не распознаны"):
        parse_search(html([item()]), search_url("beauty"), 2)
    empty = html([], "<p>Ничего не найдено</p>")
    assert parse_search(empty, search_url("beauty"), 2) == ([], None)


def test_source_network_order_and_limit():
    f = Fetcher()
    result = TwoGisSource(f).search("beauty", 1)
    assert result.found == len(result.businesses) == 1
    assert [call[0] for call in f.calls] == [ORIGIN + "/robots.txt", search_url("beauty"), CARD]
    assert all(call[2] >= 3 for call in f.calls[1:])
    assert result.businesses[0].checked_at == STAMP


def test_follow_search_page_and_do_not_exceed_card_budget():
    second = item("70000001000000002")
    page2 = search_url("beauty") + "/page/2"
    card2 = ORIGIN + "/almaty/firm/" + second["id"]
    f = Fetcher({
        search_url("beauty"): SiteResponse(search_url("beauty"), 200, listing(next_page=True), {"Content-Type": "text/html"}),
        page2: SiteResponse(page2, 200, listing([second]), {"Content-Type": "text/html"}),
        card2: SiteResponse(card2, 200, html([second]), {"Content-Type": "text/html"}, STAMP),
    })
    result = TwoGisSource(f).search("beauty", 2)
    assert len(result.businesses) == 2 and page2 in [c[0] for c in f.calls]
    f.calls.clear()
    result = TwoGisSource(f).search("beauty", 1)
    assert len(result.businesses) == 1 and result.truncated
    assert page2 not in [c[0] for c in f.calls]


@pytest.mark.parametrize("robots", [
    b"User-agent: *\nDisallow: /almaty/\n",
    b"User-agent: *\nCrawl-delay: 61\n",
    b"<html>CAPTCHA</html>",
])
def test_robots_stops_before_html(robots):
    u = ORIGIN + "/robots.txt"
    f = Fetcher({u: SiteResponse(u, 200, robots, {"Content-Type": "text/plain"})})
    with pytest.raises(DownloadError):
        TwoGisSource(f).search("beauty", 1)
    assert len(f.calls) == 1


@pytest.mark.parametrize("status", [301, 403, 429, 500, 503])
def test_http_errors_stop_without_retry(status):
    f = Fetcher({CARD: SiteResponse(CARD, status, b"", {"Content-Type": "text/html"})})
    with pytest.raises(DownloadError, match=f"HTTP {status}"):
        TwoGisSource(f).search("beauty", 1)
    assert len(f.calls) == 3


@pytest.mark.parametrize("failure", [SiteAccessError("network_Timeout"), SiteAccessError("response_too_large")])
def test_transport_failures_are_clear(failure):
    with pytest.raises(DownloadError, match="сбор остановлен"):
        TwoGisSource(Fetcher({CARD: failure})).search("beauty", 1)


def test_upsert_keeps_osm_separate_and_preserves_old_contact(tmp_path):
    path = tmp_path / "db.sqlite3"
    row = parse_card(html([item()]), CARD, "beauty", STAMP)
    with Database(path) as db:
        run = db.start_run("fixture", "Алматы", "beauty", 10)
        db.save_result(run, None, ParseResult(businesses=[row, Business("node", row.source_id, "Алматы", "beauty", STAMP)]))
        run = db.start_run("fixture", "Алматы", "beauty", 10)
        assert db.save_result(run, None, ParseResult(businesses=[replace(row, phone=None, email=None)])) == (0, 1)
        rows = db.export_businesses()
        assert len(rows) == 2
        saved = next(r for r in rows if r["source"] == "2gis")
        assert saved["phone"] == row.phone and saved["email"] == row.email
        assert saved.get("bot_status", "unknown") == "unknown"
        assert json.loads(saved["field_sources_json"])["phone"] == {"source_url": CARD, "checked_at": STAMP}


def test_v3_migration_preserves_checks_scores_outreach_and_foreign_keys(tmp_path):
    path = tmp_path / "v3.sqlite3"
    with sqlite3.connect(path) as c:
        c.executescript(SCHEMA + WEBSITE_MIGRATION + SCORING_MIGRATION)
    # Подготовить v3 через сохранённую схему без автоматической миграции.
    with Database(path, readonly=True) as db:
        assert db.schema_version == 3
    with sqlite3.connect(path) as c:
        c.execute("INSERT INTO businesses (id,source_type,source_id,city,category,source_url,tags_json,field_sources_json,first_seen_at,last_seen_at) VALUES (7,'node',1,'Алматы','beauty','https://www.openstreetmap.org/node/1','{}','{}',?,?)", (STAMP, STAMP))
        c.execute("INSERT INTO outreach VALUES (7,'do_not_contact',NULL,'Сохранить заметку',?)", (STAMP,))
        c.execute("INSERT INTO lead_scores VALUES (7,10,'[]',?,1,60,'fingerprint')", (STAMP,))
        c.execute("INSERT INTO website_checks (business_id,checked_at,outcome,complete,bot_status,booking_status,pages_json,evidence_json,access_json) VALUES (7,?,'no_website',0,'unknown','unknown','[]','[]','[]')", (STAMP,))
    with Database(path) as db:
        assert db.schema_version == 5
        saved = db.export_businesses()[0]
        assert saved["id"] == 7 and saved["contact_status"] == "do_not_contact"
        assert saved["note"] == "Сохранить заметку"
        assert len(db.website_checks(7)) == 1
        assert db.connection.execute("SELECT count(*) FROM lead_scores").fetchone()[0] == 1
        assert db.connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert not db.connection.execute("PRAGMA foreign_key_check").fetchall()


def test_cli_network_mock_repeat_export_and_failures(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("leadhunter.sources.twogis.SiteFetcher", lambda *a, **k: Fetcher())
    path = tmp_path / "db.sqlite3"
    args = ["search-2gis", "--limit", "1", "--db", str(path)]
    assert main(args) == 0
    output = tmp_path / "leads.xlsx"
    assert main(["export", "--db", str(path), "--output", str(output)]) == 0
    wb = load_workbook(output)
    assert wb["Leads"]["F2"].value == "+7 (727) 000-00-00"
    cells = {h.value: c for h, c in zip(wb["Leads"][1], wb["Leads"][2])}
    assert cells["Источник"].value == "2gis"
    assert cells["Ссылка на источник"].hyperlink.target == CARD
    assert cells["Instagram"].hyperlink.target == "https://instagram.com/salon_example"
    assert cells["WhatsApp"].hyperlink.target == "https://wa.me/77270000000"
    about = dict(wb["About"].values)
    assert about["Источник"] == "2ГИС"
    assert "Не применяется" in about["ODbL"]
    wb.close()
    assert main(args) == 0
    with Database(path, readonly=True) as db:
        assert not db.businesses() and db.seen_ids() == {int(FIRM)}
    for failure, expected in ((SiteAccessError("network_Timeout"), 1), (KeyboardInterrupt(), 130)):
        # Новый ID нужен, чтобы исключение проверялось после пропуска старого.
        other = item('70000001000000002')
        other_card = CARD.replace(FIRM, other['id'])
        fake = Fetcher({search_url('beauty'): SiteResponse(search_url('beauty'), 200, listing([other]), {'Content-Type': 'text/html'}),
                        other_card: failure})
        monkeypatch.setattr("leadhunter.sources.twogis.SiteFetcher", lambda *a, **k: fake)
        assert main(args) == expected
    with Database(path, readonly=True) as db:
        assert not db.businesses() and db.seen_ids() == {int(FIRM)}
        assert [r["status"] for r in db.runs()] == ["success", "success", "error", "interrupted"]


@pytest.mark.parametrize("args", [["--limit", "0"], ["--limit", "51"], ["--limit", "abc"]])
def test_invalid_limits_before_network(args, tmp_path):
    path = tmp_path / "db.sqlite3"
    with pytest.raises(SystemExit):
        main(["search-2gis", "--db", str(path), *args])
    assert not path.exists()


def test_invalid_query_before_database(tmp_path):
    path = tmp_path / "db.sqlite3"
    assert main(["search-2gis", "--query", "a/b", "--db", str(path)]) == 1
    assert not path.exists()
