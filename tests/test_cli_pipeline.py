"""Сквозная цепочка CLI → HTTP-мок → SQLite → Excel."""

from pathlib import Path
from unittest.mock import MagicMock
import json

from openpyxl import load_workbook
import pytest
import requests

from leadhunter.cli import main
from leadhunter.config import Settings
from leadhunter.storage.database import Database


@pytest.fixture
def fake_api(monkeypatch: pytest.MonkeyPatch):
    calls = []
    payload = {"elements": [
        {"type": kind, "id": 42, "tags": {"name": "Салон", "shop": shop, "phone": "+7 727 000 00 00"}}
        for kind, shop in [("node", "beauty"), ("way", "hairdresser"), ("relation", "beauty")]
    ]}

    def post(session, url, **kwargs):
        calls.append((url, kwargs))
        query = kwargs["data"]["data"]
        response = MagicMock()
        response.status_code = 200
        response.headers = {"Content-Type": "application/json"}
        content = {"elements": [{"type": "area", "id": 3600000001}, *payload["elements"]]}
        response.iter_content.return_value = [json.dumps(content).encode()]
        response.__enter__.return_value = response
        return response

    monkeypatch.setattr(requests.Session, "post", post)
    monkeypatch.setattr("leadhunter.utils.http.time.sleep", lambda seconds: None)
    return calls, payload


def test_search_repeat_and_export(tmp_path: Path, fake_api, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "catalog.sqlite3"
    arguments = ["search", "--city", "Almaty", "--db", str(path)]
    assert main(arguments) == 0
    assert "новых: 3" in capsys.readouterr().out
    assert main(arguments) == 0
    assert "новых: 0; обновлено: 3" in capsys.readouterr().out
    with Database(path, readonly=True) as database:
        assert len(database.businesses()) == 3
        assert [run["status"] for run in database.runs()] == ["success", "success"]
    output = tmp_path / "leads.xlsx"
    assert main(["export", "--db", str(path), "--output", str(output)]) == 0
    workbook = load_workbook(output)
    assert workbook["Leads"].max_row == 4
    assert [workbook["Leads"].cell(row, 9).value for row in (2, 3, 4)] == ["unknown"] * 3
    workbook.close()
    calls, _ = fake_api
    assert len(calls) == 2  # По одному запросу на поиск; экспорт не обращается к сети.
    assert all(url == Settings.endpoint for url, _ in calls)
    assert main(["export", "--db", str(path), "--output", str(output)]) == 1
    assert main(["export", "--db", str(path), "--output", str(output), "--overwrite"]) == 0


def test_search_error_and_cancellation_preserve_success(
    tmp_path: Path, fake_api, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "catalog.sqlite3"
    args = ["search", "--city", "Алматы", "--db", str(path), "--retries", "0"]
    assert main(args) == 0
    with Database(path, readonly=True) as database:
        before = database.businesses()

    def fail(*args, **kwargs):
        raise requests.Timeout()

    monkeypatch.setattr(requests.Session, "post", fail)
    assert main(args) == 1
    assert "Ошибка" in capsys.readouterr().err

    def cancel(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(requests.Session, "post", cancel)
    assert main(args) == 130
    with Database(path, readonly=True) as database:
        assert database.businesses() == before
        assert [run["status"] for run in database.runs()] == ["success", "error", "interrupted"]


def test_no_businesses_is_success_but_missing_area_is_error(tmp_path: Path, fake_api, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    calls, payload = fake_api
    payload["elements"] = []
    args = ["search", "--city", "Алматы", "--db", str(tmp_path / "catalog.sqlite3")]
    assert main(args) == 0
    assert "организаций выбранной категории в ответе нет" in capsys.readouterr().out
    monkeypatch.setattr("leadhunter.sources.overpass.HttpClient.post_json", lambda *args: {"elements": []})
    assert main(args) == 1
    assert "Граница" in capsys.readouterr().err


def test_bad_record_saved_as_partial_success_and_reported(tmp_path: Path, fake_api, capsys: pytest.CaptureFixture[str]) -> None:
    _, payload = fake_api
    payload["elements"].append({"type": "node", "id": True, "tags": {"shop": "beauty"}})
    path = tmp_path / "catalog.sqlite3"
    assert main(["search", "--city", "Алматы", "--db", str(path)]) == 1
    assert "ошибок записей: 1" in capsys.readouterr().out
    with Database(path, readonly=True) as database:
        assert len(database.businesses()) == 3
        assert database.runs()[-1]["errors"] == 1


@pytest.mark.parametrize("extra", [
    ["--city", "Астана"], ["--city", "Алматы", "--limit", "0"],
    ["--city", "Алматы", "--limit", "501"], ["--city", "Алматы", "--limit", "bad"],
    ["--city", "Алматы", "--read-timeout", "nan"], ["--city", "Алматы", "--read-timeout", "181"],
    ["--city", "Алматы", "--retries", "3"], ["--city", "Алматы", "--category", "all"],
])
def test_invalid_arguments_do_not_create_db(extra: list[str], tmp_path: Path) -> None:
    path = tmp_path / "catalog.sqlite3"
    with pytest.raises(SystemExit) as result:
        main(["search", *extra, "--db", str(path)])
    assert result.value.code == 2 and not path.exists()


def test_operation_errors_are_clear(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "missing.sqlite3"
    assert main(["export", "--db", str(path), "--output", str(tmp_path / "leads.xlsx")]) == 1
    assert not path.exists()
    assert "Ошибка" in capsys.readouterr().err
    assert main(["search", "--city", "Almaty", "--db", str(path), "--endpoint", "http://localhost"]) == 1
    assert not path.exists()


def test_missing_area_after_success_does_not_replace_saved_businesses(tmp_path: Path, fake_api, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "catalog.sqlite3"
    arguments = ["search", "--city", "Almaty", "--db", str(path)]
    assert main(arguments) == 0
    with Database(path, readonly=True) as database:
        before = database.businesses()
    monkeypatch.setattr("leadhunter.sources.overpass.HttpClient.post_json", lambda *args: {"elements": []})
    assert main(arguments) == 1
    with Database(path, readonly=True) as database:
        assert database.businesses() == before
        assert database.runs()[-1]["status"] == "error"


@pytest.mark.parametrize("prior_empty_success", [False, True])
def test_empty_database_after_failed_search_does_not_export(tmp_path: Path, prior_empty_success: bool) -> None:
    from leadhunter.models import ParseResult

    path = tmp_path / "catalog.sqlite3"
    with Database(path) as database:
        if prior_empty_success:
            run = database.start_run(Settings.endpoint, "Алматы", "beauty", 30)
            database.save_result(run, 3600000001, ParseResult())
        run = database.start_run(Settings.endpoint, "Алматы", "beauty", 30)
        database.fail_run(run, "HTTP 500")
    output = tmp_path / "leads.xlsx"
    assert main(["export", "--db", str(path), "--output", str(output)]) == 1
    assert not output.exists()


def test_confirmed_empty_search_export_warns(tmp_path: Path, fake_api, capsys: pytest.CaptureFixture[str]) -> None:
    _, payload = fake_api
    payload["elements"] = []
    path, output = tmp_path / "catalog.sqlite3", tmp_path / "leads.xlsx"
    assert main(["search", "--city", "Almaty", "--db", str(path)]) == 0
    assert main(["export", "--db", str(path), "--output", str(output)]) == 0
    assert "SQLite пуста" in capsys.readouterr().err
    assert output.exists()
