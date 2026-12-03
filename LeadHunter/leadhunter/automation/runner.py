"""Один запуск расписания: 2ГИС → SQLite → скоринг → Excel, без проверки сайтов."""

from datetime import UTC, datetime
import json
import os
from pathlib import Path
import sqlite3
import time
import uuid

from leadhunter.automation.config import ScheduleConfig
from leadhunter.automation.notify import NotificationError, notify_owner, owner_credentials
from leadhunter.config import REGIONS, region_slug
from leadhunter.export.excel import export_excel
from leadhunter.models import utc_now
from leadhunter.sources.twogis import TwoGisSource, search_url
from leadhunter.storage.database import Database
from leadhunter.search import search_batch
from leadhunter.utils.locks import process_lock


def run_pipeline(config: ScheduleConfig) -> dict:
    """Сбор выбранного региона без повторов; при ошибке остановить цепочку."""
    region = region_slug(config.city)
    source = TwoGisSource()
    result, new, updated = search_batch(config.database, config.category, config.limit, region=region, source=source)
    with Database(config.database) as database:
        if result.errors:
            raise ValueError("В ответе 2ГИС есть повреждённые записи; дальнейшие этапы не запущены")
        database.score_all(config.threshold, source="2gis")
        rows = [row for row in database.export_businesses() if row["source"] == "2gis"]
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        output = config.output_dir / f"leads_{stamp}_{uuid.uuid4().hex[:8]}.xlsx"
        export_excel(rows, [run for run in database.runs() if run["endpoint"].startswith("https://2gis.kz/")], output)
        summary = dict(total=len(rows), new=new, updated=updated,
                       priority=sum(bool(r.get("priority")) for r in rows),
                       insufficient_data=sum(bool(r.get("insufficient_data", True)) for r in rows),
                       truncated=result.truncated, output=str(output))
    if config.notify_owner and summary["new"] > 0:
        try:
            notify_owner(total=summary["total"], new=summary["new"], priority=summary["priority"])
            summary["notification"] = "sent"
        except NotificationError as exc:
            summary["notification"] = str(exc)
            summary["notification_failed"] = True
    else:
        summary["notification"] = "disabled" if not config.notify_owner else "no_new_records"
    return summary


def run_due(config: ScheduleConfig, *, now: float | None = None) -> dict:
    """Не чаще одного запуска за интервал, включая ошибки и перезапуск процесса."""
    if not config.enabled:
        return {"status": "disabled"}
    timestamp = time.time() if now is None else now
    if timestamp < config.first_run_at:
        return {"status": "not_due", "next_run_at": config.first_run_at}
    if config.notify_owner:
        owner_credentials()  # Ошибку настройки обнаруживаем до запроса к 2ГИС.
    state_path = config.database.with_name(config.database.name + ".automation.sqlite3")
    with process_lock(state_path.with_suffix(".lock")) as acquired:
        if not acquired:
            return {"status": "busy"}
        connection = sqlite3.connect(state_path, timeout=5)
        try:
            with connection:
                connection.execute("CREATE TABLE IF NOT EXISTS schedule_state (id INTEGER PRIMARY KEY CHECK(id=1), next_run_at REAL NOT NULL, last_status TEXT NOT NULL, summary TEXT NOT NULL)")
                row = connection.execute("SELECT next_run_at FROM schedule_state WHERE id=1").fetchone()
                if row and timestamp < row[0]:
                    return {"status": "not_due", "next_run_at": row[0]}
                # Фиксируется ДО запроса: авария не запускает немедленный повтор.
                next_run = timestamp + config.interval_hours * 3600
                connection.execute("INSERT INTO schedule_state VALUES (1,?,'running','{}') ON CONFLICT(id) DO UPDATE SET next_run_at=excluded.next_run_at,last_status='running',summary='{}'", (next_run,))
            try:
                summary = run_pipeline(config)
                status = "notification_error" if summary.get("notification_failed") else "success"
            except KeyboardInterrupt:
                with connection:
                    connection.execute("UPDATE schedule_state SET last_status='interrupted' WHERE id=1")
                raise
            except Exception as exc:
                # Не сохраняем сторонние URL/секреты из исключений.
                status, summary = "error", {"error_type": type(exc).__name__}
            summary.update(status=status, finished_at=utc_now(), next_run_at=next_run)
            with connection:
                connection.execute("UPDATE schedule_state SET last_status=?,summary=? WHERE id=1", (status, json.dumps(summary, ensure_ascii=False)))
            return summary
        finally:
            connection.close()


def serve(config_path: Path, *, once: bool = False, dry_run: bool = False) -> int:
    """Запустить явный процесс расписания; остановка Ctrl+C, без фоновой установки."""
    while True:
        config = ScheduleConfig.load(config_path)
        if dry_run:
            print(json.dumps({"enabled": config.enabled, "database": str(config.database),
                              "interval_hours": config.interval_hours, "limit": config.limit,
                              "notify_owner": config.notify_owner}, ensure_ascii=False))
            return 0
        result = run_due(config)
        if result["status"] not in {"not_due", "busy"} or once:
            print(json.dumps(result, ensure_ascii=False), flush=True)
        if once or result["status"] == "disabled":
            return 1 if result["status"] in {"error", "notification_error"} else 0
        if result["status"] in {"error", "notification_error"}:
            # Перегрузка/ошибка требует вмешательства, не бесконечных повторов.
            return 1
        time.sleep(30)
