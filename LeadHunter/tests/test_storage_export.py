"""SQLite и round-trip XLSX без сети, с проверкой доказательств и формул."""

from dataclasses import replace
import json
from pathlib import Path
import sqlite3

from openpyxl import load_workbook
import pytest

from leadhunter.export.excel import COLUMNS, export_excel
from leadhunter.models import Business, ParseResult
from leadhunter.storage.database import Database

FIRST = "2026-10-18T10:00:00+00:00"
SECOND = "2026-10-18T11:00:00+00:00"


def business(**kwargs) -> Business:
    return replace(Business(
        osm_type="node", osm_id=1, city="Алматы", category="beauty", checked_at=FIRST,
        name="Салон", website="example.org", phone="+7 (727) 123-45-67",
        tags={"name": "Салон", "phone": "+7 (727) 123-45-67"},
    ), **kwargs)


def save(database: Database, items: list[Business], **kwargs) -> tuple[int, int]:
    run = database.start_run("https://overpass-api.de/api/interpreter", "Алматы", "beauty", 100)
    return database.save_result(run, 3600000001, ParseResult(businesses=items, found=len(items), **kwargs))


def test_identity_upsert_provenance_and_missing_fields(tmp_path: Path) -> None:
    with Database(tmp_path / "catalog.sqlite3") as database:
        assert save(database, [business(), business(osm_type="way"), business(osm_type="relation")]) == (3, 0)
        assert save(database, [business(name="Новое имя", phone=None, website=None, tags={"name": "Новое имя"}, checked_at=SECOND)]) == (0, 1)
        rows = database.businesses()
        assert len(rows) == 3  # Одинаковые домены/телефоны и ID разных типов не сливаются.
        row = next(r for r in rows if r["source_type"] == "node")
        assert row["name"] == "Новое имя" and row["phone"] == "+7 (727) 123-45-67"
        assert row["website"] == "example.org"
        assert row["first_seen_at"] == FIRST and row["last_seen_at"] == SECOND
        sources = json.loads(row["field_sources_json"])
        assert sources["phone"]["checked_at"] == FIRST
        assert sources["name"]["checked_at"] == SECOND
        assert sources["name"]["source_url"].endswith("/node/1")
        assert json.loads(row["tags_json"])["phone"] == row["phone"]


def test_network_error_history_preserves_businesses(tmp_path: Path) -> None:
    with Database(tmp_path / "catalog.sqlite3") as database:
        save(database, [business()])
        before = database.businesses()
        run = database.start_run("https://overpass-api.de/api/interpreter", "Алматы", "beauty", 100)
        database.fail_run(run, "timeout")
        assert database.businesses() == before
        assert [run["status"] for run in database.runs()] == ["success", "error"]
        assert database.runs()[-1]["error"] == "timeout"


def test_failed_save_rolls_back_whole_batch(tmp_path: Path) -> None:
    with Database(tmp_path / "catalog.sqlite3") as database:
        run = database.start_run("https://example.org", "Алматы", "beauty", 100)
        with pytest.raises(sqlite3.IntegrityError):
            database.save_result(run, 1, ParseResult(businesses=[business(), business(osm_type="bad")], found=2))
        assert database.businesses() == []
        assert database.runs()[0]["status"] == "running"


def test_empty_success_does_not_delete_previous_records(tmp_path: Path) -> None:
    with Database(tmp_path / "catalog.sqlite3") as database:
        save(database, [business()])
        before = database.businesses()
        assert save(database, []) == (0, 0)
        assert database.businesses() == before
        assert database.runs()[-1]["found"] == 0


def test_readonly_export_does_not_create_missing_database(tmp_path: Path) -> None:
    path = tmp_path / "missing.sqlite3"
    with pytest.raises(sqlite3.OperationalError):
        Database(path, readonly=True)
    assert not path.exists()


def test_foreign_or_future_database_rejected(tmp_path: Path) -> None:
    path = tmp_path / "foreign.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE unrelated (id INTEGER)")
    with pytest.raises(ValueError, match="другую БД"):
        Database(path)
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA user_version = 99")
    with pytest.raises(ValueError, match="верс"):
        Database(path)


@pytest.mark.parametrize("text", ["=HYPERLINK(\"https://evil.example.org\")", "+cmd", "-1+1", "@SUM(A1)", "\t=1+1", "with\x00control"])
def test_excel_text_is_never_formula(text: str, tmp_path: Path) -> None:
    with Database(tmp_path / "catalog.sqlite3") as database:
        save(database, [business(name=text, phone=text, email=text, website="javascript:alert(1)")])
        output = tmp_path / "leads.xlsx"
        assert export_excel(database.businesses(), database.runs(), output) == 1
        assert database.businesses()[0]["name"] == text
    workbook = load_workbook(output)
    leads = workbook["Leads"]
    assert leads["A2"].value == text.replace("\x00", "")
    assert all(cell.data_type != "f" for sheet in workbook for row in sheet for cell in row)
    assert leads["E2"].hyperlink is None
    workbook.close()


def test_excel_sources_unknown_dates_and_attribution(tmp_path: Path) -> None:
    with Database(tmp_path / "catalog.sqlite3") as database:
        save(database, [business(osm_id=9007199254740993)], truncated=True)
        output = tmp_path / "leads.xlsx"
        export_excel(database.businesses(), database.runs(), output)
    workbook = load_workbook(output)
    assert workbook.sheetnames == ["Leads", "About"]
    leads = workbook["Leads"]
    assert leads.freeze_panes == "A2" and leads.auto_filter.ref == leads.dimensions
    cells = {h.value: c for h, c in zip(leads[1], leads[2])}
    assert cells["Telegram-бот: статус"].value == cells["Онлайн-запись: статус"].value == "unknown"
    assert cells["ID объекта источника"].value == "9007199254740993"
    assert cells["Ссылка на источник"].hyperlink.target.endswith("/node/9007199254740993")
    assert leads["E2"].value == "example.org"
    assert leads["E2"].hyperlink.target == "https://example.org"
    for removed in ("Широта / центр", "Долгота / центр", "Первая загрузка (UTC)",
                    "Последняя загрузка (UTC)", "Попытка проверки сайта (UTC)"):
        assert removed not in cells
    about = dict(workbook["About"].values)
    assert about["Источник"] == "© OpenStreetMap contributors"
    assert "odbl" in about["ODbL"]
    assert "больше лимита" in about["Выборка ограничена"]
    workbook.close()


def test_empty_export_and_overwrite_protection(tmp_path: Path) -> None:
    output = tmp_path / "empty.xlsx"
    assert export_excel([], [], output) == 0
    workbook = load_workbook(output)
    assert workbook["Leads"].max_row == 1
    assert workbook["Leads"].max_column == len(COLUMNS)
    workbook.close()
    before = output.read_bytes()
    with pytest.raises(FileExistsError):
        export_excel([], [], output)
    assert output.read_bytes() == before
    assert export_excel([], [], output, overwrite=True) == 0
    with pytest.raises(ValueError):
        export_excel([], [], tmp_path / "bad.csv")


def test_failed_export_keeps_existing_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    output = tmp_path / "existing.xlsx"
    output.write_bytes(b"original")

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("leadhunter.export.excel.Workbook.save", fail)
    with pytest.raises(OSError):
        export_excel([], [], output, overwrite=True)
    assert output.read_bytes() == b"original"
    assert list(tmp_path.iterdir()) == [output]
