"""Миграция, история доказательств, CLI и экспорт этапа C."""

from datetime import UTC, datetime
import json
from pathlib import Path
import sqlite3

from openpyxl import load_workbook
import pytest

from leadhunter.cli import main
from leadhunter.models import CatalogBusiness, ParseResult, WebsiteCheck
from leadhunter.storage.database import Database, SCHEMA
from leadhunter.utils.site_http import SiteResponse

ORIGIN = "https://salon.example.org"


def populate(path: Path) -> int:
    with Database(path) as database:
        run_id = database.start_run("https://2gis.kz/almaty/search/beauty", "Алматы", "beauty", 30)
        database.save_result(run_id, None, ParseResult(businesses=[CatalogBusiness("2gis", "branch", 1,
            "https://2gis.kz/almaty/firm/1", "Алматы", "beauty", "2026-10-18T00:00:00+00:00", name="Салон", website=ORIGIN)], found=1))
        return database.businesses()[0]["id"]


def proof(kind="telegram_bot") -> dict:
    return {"kind": kind, "page_url": ORIGIN, "target_url": "https://t.me/our_salon_bot",
            "rule": "official_anchor_bot_context_and_username", "label": "Наш бот", "checked_at": "2026-10-18T00:00:00+00:00"}


def test_migration_from_stage_b_and_readonly_compatibility(tmp_path: Path) -> None:
    path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.executescript(SCHEMA)
    with Database(path, readonly=True) as database:
        assert database.schema_version == 1 and database.export_businesses() == []
    with Database(path) as database:
        assert database.schema_version == 5
        assert database.connection.execute("PRAGMA user_version").fetchone()[0] == 5
        assert database.connection.execute("SELECT COUNT(*) FROM website_checks").fetchone()[0] == 0
    with Database(path) as database:
        assert database.schema_version == 5  # Повторное открытие не повторяет миграцию.


def test_failed_recheck_preserves_previous_evidence_and_catalog(tmp_path: Path) -> None:
    path = tmp_path / "catalog.sqlite3"
    business_id = populate(path)
    with Database(path) as database:
        before = database.businesses()
        database.save_website_check(WebsiteCheck(business_id, ORIGIN, outcome="complete", complete=True, bot_status="detected", booking_status="not_detected", evidence=[proof()]))
        database.save_website_check(WebsiteCheck(business_id, ORIGIN, outcome="partial", error="network_Timeout"))
        assert database.businesses() == before
        checks = database.website_checks(business_id)
        assert len(checks) == 2 and checks[0]["bot_status"] == "detected"
        row = database.export_businesses()[0]
        assert row["bot_status"] == "unknown" and row["last_check_success"]
        assert row["last_check_error"] and json.loads(row["previous_evidence"])[0]["kind"] == "telegram_bot"
        output = tmp_path / "leads.xlsx"
        from leadhunter.export.excel import export_excel
        export_excel(database.export_businesses(), database.runs(), output)
    workbook = load_workbook(output)
    cells = {h.value: c for h, c in zip(workbook["Leads"][1], workbook["Leads"][2])}
    assert cells["Telegram-бот: статус"].value == "unknown"
    assert workbook["Evidence"]["I2"].value == "История"
    assert workbook["Evidence"]["D2"].hyperlink.target == "https://t.me/our_salon_bot"
    workbook.close()


def test_changed_website_needs_new_check(tmp_path: Path) -> None:
    path = tmp_path / "catalog.sqlite3"
    business_id = populate(path)
    with Database(path) as database:
        database.save_website_check(WebsiteCheck(business_id, ORIGIN, outcome="complete", complete=True, bot_status="detected", evidence=[proof()]))
        database.connection.execute("UPDATE businesses SET website=? WHERE id=?", ("https://new.example.org", business_id))
        database.connection.commit()
        row = database.export_businesses()[0]
        assert row["bot_status"] == "unknown" and row["outcome"] == "website_changed"
        assert json.loads(row["previous_evidence"])


def test_trailing_root_slash_is_same_website(tmp_path: Path) -> None:
    path = tmp_path / "catalog.sqlite3"
    business_id = populate(path)
    with Database(path) as database:
        database.save_website_check(WebsiteCheck(business_id, ORIGIN, outcome="complete", complete=True, bot_status="detected", evidence=[proof()]))
        database.connection.execute("UPDATE businesses SET website=? WHERE id=?", (ORIGIN + "/", business_id))
        database.connection.commit()
        assert database.export_businesses()[0]["bot_status"] == "detected"


def test_check_sites_missing_policy_no_network_and_no_osm_changes(tmp_path: Path) -> None:
    path = tmp_path / "catalog.sqlite3"
    business_id = populate(path)
    with Database(path, readonly=True) as database:
        before = database.businesses()
    assert main(["check-sites", "--db", str(path), "--policy", str(tmp_path / "missing.json")]) == 0
    with Database(path, readonly=True) as database:
        assert database.businesses() == before
        checks = database.website_checks(business_id)
        assert checks[-1]["outcome"] == "policy_unknown" and checks[-1]["bot_status"] == "unknown"


def policy_file(tmp_path: Path) -> Path:
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({"sites": [{"origin": ORIGIN, "official": True, "allow_analysis": True, "terms_url": ORIGIN + "/terms", "reviewed_at": datetime.now(UTC).isoformat(), "permission_basis": "Проверены условия анализа и принадлежность сайту организации"}]}), encoding="utf-8")
    return path


def test_cli_complete_check_and_export(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "catalog.sqlite3"
    business_id = populate(path)
    policy = policy_file(tmp_path)
    calls = []

    def fetch(self, url, size, **kwargs):
        calls.append(url)
        body, mime = (b"User-agent: *\nAllow: /", "text/plain") if url.endswith("robots.txt") else ('<h1>Салон красоты</h1><a href="https://t.me/our_salon_bot">Наш бот</a>'.encode(), "text/html")
        return SiteResponse(url, 200, body, {"Content-Type": mime})

    monkeypatch.setattr("leadhunter.utils.site_http.SiteFetcher.fetch", fetch)
    assert main(["check-sites", "--db", str(path), "--policy", str(policy), "--limit", "1"]) == 0
    assert calls == [ORIGIN + "/robots.txt", ORIGIN]
    with Database(path, readonly=True) as database:
        assert database.website_checks(business_id)[-1]["bot_status"] == "detected"
    output = tmp_path / "export.xlsx"
    assert main(["export", "--db", str(path), "--output", str(output)]) == 0
    workbook = load_workbook(output)
    cells = {h.value: c for h, c in zip(workbook["Leads"][1], workbook["Leads"][2])}
    assert cells["Telegram-бот: статус"].value == "detected"
    assert cells["Онлайн-запись: статус"].value == "not_detected"
    assert workbook["Evidence"]["I2"].value == "Текущая попытка"
    workbook.close()


def test_cli_cancel_saves_observation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "catalog.sqlite3"
    business_id = populate(path)

    def cancel(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr("leadhunter.utils.site_http.SiteFetcher.fetch", cancel)
    assert main(["check-sites", "--db", str(path), "--policy", str(policy_file(tmp_path))]) == 130
    with Database(path, readonly=True) as database:
        assert database.website_checks(business_id)[-1]["outcome"] == "interrupted"


def test_cli_missing_database_and_malformed_policy(tmp_path: Path) -> None:
    path = tmp_path / "missing.sqlite3"
    assert main(["check-sites", "--db", str(path)]) == 1 and not path.exists()
    populate(path)
    policy = tmp_path / "bad.json"
    policy.write_text("bad JSON", encoding="utf-8")
    assert main(["check-sites", "--db", str(path), "--policy", str(policy)]) == 1
    with Database(path, readonly=True) as database:
        assert database.website_checks(1) == []
