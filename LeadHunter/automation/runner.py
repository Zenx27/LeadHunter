"""Один запуск расписания: OSM → SQLite → скоринг → Excel, без проверки сайтов."""

from contextlib import contextmanager
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import sqlite3
import time
import uuid

from leadhunter.automation.config import ScheduleConfig
from leadhunter.automation.notify import NotificationError, notify_owner, owner_credentials
from leadhunter.config import Settings
from leadhunter.export.excel import export_excel
from leadhunter.models import utc_now
from leadhunter.sources.overpass import OverpassSource
from leadhunter.storage.database import Database


@contextmanager
def process_lock(path: Path):
    """ОС освобождает блокировку при выходе/аварии; файл не удаляется во избежание гонки."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if path.stat().st_size == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def run_pipeline(config: ScheduleConfig) -> dict:
    """Повторно использовать ограниченный Overpass-транспорт; при ошибке остановить цепочку."""
    settings = Settings(max_retries=0)
    source = OverpassSource(settings)
    try:
        with Database(config.database) as database:
            run_id = database.start_run(settings.endpoint, config.city, config.category, config.limit)
            try:
                area_id, result = source.search(config.city, config.category, config.limit)
                new, updated = database.save_result(run_id, area_id, result)
            except BaseException as exc:
                database.fail_run(run_id, "interrupted" if isinstance(exc, KeyboardInterrupt) else type(exc).__name__,
                                  interrupted=isinstance(exc, KeyboardInterrupt))
                raise
            if result.errors:
                raise ValueError("В ответе OSM есть повреждённые записи; дальнейшие этапы не запущены")
            database.score_all(config.threshold)
            rows = database.export_businesses()
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            output = config.output_dir / f"leads_{stamp}_{uuid.uuid4().hex[:8]}.xlsx"
            export_excel(rows, database.runs(), output)
            summary = dict(total=len(rows), new=new, updated=updated,
                           priority=sum(bool(r.get("priority")) for r in rows),
                           insufficient_data=sum(bool(r.get("insufficient_data", True)) for r in rows),
                           truncated=result.truncated, output=str(output))
    finally:
        source.close()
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
        owner_credentials()  # Ошибку настройки обнаруживаем до запроса к OSM.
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
