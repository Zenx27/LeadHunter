"""SQLite: идентичность OSM, происхождение полей и история загрузок."""

from dataclasses import fields
from contextlib import nullcontext
import json
import re
from pathlib import Path
import sqlite3

from leadhunter.models import Business, OUTREACH_STATUSES, ParseResult, WebsiteCheck, utc_now
from leadhunter.config import DEFAULT_PRIORITY_THRESHOLD
from leadhunter.utils.site_http import normalize_site_url

SCHEMA_VERSION = 5
VALUE_FIELDS = tuple(
    item.name for item in fields(Business)
    if item.name not in {"osm_type", "osm_id", "checked_at", "tags"}
)

SCHEMA = """
CREATE TABLE businesses (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL DEFAULT 'osm' CHECK (source = 'osm'),
    source_type TEXT NOT NULL CHECK (source_type IN ('node', 'way', 'relation')),
    source_id INTEGER NOT NULL CHECK (source_id > 0),
    city TEXT NOT NULL, category TEXT NOT NULL,
    name TEXT, address TEXT, website TEXT, phone TEXT, email TEXT, social_links TEXT,
    latitude REAL, longitude REAL,
    source_url TEXT NOT NULL,
    tags_json TEXT NOT NULL,
    field_sources_json TEXT NOT NULL,
    first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
    UNIQUE(source, source_type, source_id)
);
CREATE TABLE search_runs (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL, finished_at TEXT,
    status TEXT NOT NULL CHECK (status IN ('running', 'success', 'error', 'interrupted')),
    endpoint TEXT NOT NULL, city TEXT NOT NULL, category TEXT NOT NULL,
    requested_limit INTEGER NOT NULL, area_id INTEGER,
    found INTEGER NOT NULL DEFAULT 0, new INTEGER NOT NULL DEFAULT 0,
    updated INTEGER NOT NULL DEFAULT 0, skipped INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0, truncated INTEGER NOT NULL DEFAULT 0,
    error TEXT
);
PRAGMA user_version = 1;
"""

WEBSITE_MIGRATION = """
BEGIN IMMEDIATE;
CREATE TABLE website_checks (
    id INTEGER PRIMARY KEY,
    business_id INTEGER NOT NULL REFERENCES businesses(id),
    website_url TEXT, checked_at TEXT NOT NULL,
    outcome TEXT NOT NULL, complete INTEGER NOT NULL,
    bot_status TEXT NOT NULL CHECK(bot_status IN ('detected','not_detected','unknown')),
    booking_status TEXT NOT NULL CHECK(booking_status IN ('detected','not_detected','unknown')),
    pages_json TEXT NOT NULL, evidence_json TEXT NOT NULL, access_json TEXT NOT NULL,
    error TEXT
);
CREATE INDEX website_checks_business ON website_checks(business_id, id);
PRAGMA user_version = 2;
COMMIT;
"""


SCORING_MIGRATION = """
BEGIN IMMEDIATE;
CREATE TABLE lead_scores (
    business_id INTEGER PRIMARY KEY REFERENCES businesses(id),
    score INTEGER NOT NULL CHECK(score BETWEEN 0 AND 100),
    score_reasons TEXT NOT NULL, scored_at TEXT NOT NULL,
    insufficient_data INTEGER NOT NULL CHECK(insufficient_data IN (0,1)),
    priority_threshold INTEGER NOT NULL CHECK(priority_threshold BETWEEN 0 AND 100),
    input_fingerprint TEXT NOT NULL
);
CREATE TABLE outreach (
    business_id INTEGER PRIMARY KEY REFERENCES businesses(id),
    status TEXT NOT NULL CHECK(status IN ('new','reviewed','ready_to_contact','contacted','interested','declined','customer','do_not_contact')),
    last_contact_at TEXT, note TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL
);
PRAGMA user_version = 3;
COMMIT;
"""




class Database:
    """Одна локальная БД; операции загрузки сохраняются транзакционно."""

    def __init__(self, path: Path, *, readonly: bool = False):
        self.path = path.resolve()
        if readonly:
            self.connection = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=10)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.connection = sqlite3.connect(self.path, timeout=10)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys=ON")
        try:
            version = self.connection.execute("PRAGMA user_version").fetchone()[0]
            if version == 0 and not readonly:
                existing = self.connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
                if existing:
                    raise ValueError("Файл содержит другую БД; выберите новый путь --db")
                self.connection.executescript(SCHEMA)
                version = 1
            elif version not in {1, 2, 3, 4, SCHEMA_VERSION}:
                raise ValueError(f"Неподдерживаемая версия схемы SQLite: {version}")
            # Защита от открытия постороннего файла с тем же user_version.
            self.connection.execute("SELECT field_sources_json FROM businesses LIMIT 0")
            self.connection.execute("SELECT requested_limit FROM search_runs LIMIT 0")
            if version == 1 and not readonly:
                self.connection.executescript(WEBSITE_MIGRATION)
                version = 2
            if version == 2 and not readonly:
                self.connection.executescript(SCORING_MIGRATION)
                version = 3
            if version == 3 and not readonly:
                self._migrate_catalog()
                version = 4
            if version == 4 and not readonly:
                self._migrate_batches()
                version = 5
            self.schema_version = version
            if version >= 2:
                self.connection.execute("SELECT access_json FROM website_checks LIMIT 0")
            if version >= 3:
                self.connection.execute("SELECT input_fingerprint FROM lead_scores LIMIT 0")
                self.connection.execute("SELECT status, note FROM outreach LIMIT 0")
        except BaseException:
            self.connection.close()
            raise

    def __enter__(self) -> "Database":
        return self

    def _migrate_catalog(self) -> None:
        """Расширить источники атомарно, сохранив ID и все внешние ключи."""
        create = SCHEMA.split("CREATE TABLE search_runs", 1)[0]
        create = create.replace("CREATE TABLE businesses (", "CREATE TABLE businesses_new (")
        create = create.replace("CHECK (source = 'osm')", "CHECK (source IN ('osm', '2gis'))")
        create = create.replace(
            "CHECK (source_type IN ('node', 'way', 'relation'))",
            "CHECK ((source = 'osm' AND source_type IN ('node', 'way', 'relation')) "
            "OR (source = '2gis' AND source_type = 'branch'))",
        )
        self.connection.execute("PRAGMA foreign_keys=OFF")
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            self.connection.execute(create.strip().rstrip(";"))
            self.connection.execute("INSERT INTO businesses_new SELECT * FROM businesses")
            self.connection.execute("DROP TABLE businesses")
            self.connection.execute("ALTER TABLE businesses_new RENAME TO businesses")
            if self.connection.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("Нарушены связи SQLite при миграции источников")
            self.connection.execute("PRAGMA user_version=4")
            self.connection.commit()
        except BaseException:
            self.connection.rollback()
            raise
        finally:
            self.connection.execute("PRAGMA foreign_keys=ON")

    def __exit__(self, *args: object) -> None:
        self.connection.close()

    def _migrate_batches(self) -> None:
        """Сохранить память ID; монотонные ID защищают от действий устаревшей вкладки."""
        create = self.connection.execute("SELECT sql FROM sqlite_master WHERE name='businesses'").fetchone()[0]
        create = re.sub(r'CREATE TABLE\s+(?:"businesses"|businesses)\s*\(', 'CREATE TABLE businesses_new (', create, count=1)
        create = create.replace("id INTEGER PRIMARY KEY,", "id INTEGER PRIMARY KEY AUTOINCREMENT,", 1)
        self.connection.execute("PRAGMA foreign_keys=OFF")
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            self.connection.execute(create)
            self.connection.execute("INSERT INTO businesses_new SELECT * FROM businesses")
            self.connection.execute("DROP TABLE businesses")
            self.connection.execute("ALTER TABLE businesses_new RENAME TO businesses")
            self.connection.execute("CREATE TABLE seen_businesses (source TEXT NOT NULL, source_type TEXT NOT NULL, "
                                    "source_id INTEGER NOT NULL, first_shown_at TEXT NOT NULL, "
                                    "PRIMARY KEY(source,source_type,source_id))")
            self.connection.execute("CREATE TABLE search_progress (endpoint TEXT NOT NULL, category TEXT NOT NULL, "
                                    "next_page INTEGER NOT NULL CHECK(next_page>=1), exhausted INTEGER NOT NULL, "
                                    "PRIMARY KEY(endpoint,category))")
            self._remember_current()
            if self.connection.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("Нарушены связи SQLite при миграции результатов")
            self.connection.execute("PRAGMA user_version=5")
            self.connection.commit()
        except BaseException:
            self.connection.rollback()
            raise
        finally:
            self.connection.execute("PRAGMA foreign_keys=ON")

    def _remember_current(self) -> None:
        self.connection.execute("INSERT OR IGNORE INTO seen_businesses "
                                "SELECT source,source_type,source_id,last_seen_at FROM businesses WHERE source='2gis'")

    def _clear_current(self) -> None:
        self._remember_current()
        for table in ("website_checks", "lead_scores", "outreach", "businesses"):
            self.connection.execute(f"DELETE FROM {table}")

    def clear_results(self) -> None:
        """Удалить карточки и контакты, сохранив ID уже показанных салонов."""
        with self.connection:
            self._clear_current()

    def seen_ids(self) -> set[int]:
        """ID 2ГИС не зависят от категории, города и формулировки запроса."""
        if self.schema_version < 5:
            return {row[0] for row in self.connection.execute("SELECT source_id FROM businesses WHERE source='2gis'")}
        return {row[0] for row in self.connection.execute("SELECT source_id FROM seen_businesses WHERE source='2gis'")}

    def next_search_page(self, endpoint: str, category: str) -> int:
        row = self.connection.execute("SELECT next_page FROM search_progress WHERE endpoint=? AND category=?",
                                      (endpoint, category)).fetchone()
        return row[0] if row else 1

    def begin_search(self, endpoint: str, city: str, category: str, limit: int) -> int:
        """Каждый поиск сразу очищает таблицу, в том числе перед сетевой ошибкой."""
        with self.connection:
            self._clear_current()
            cursor = self.connection.execute(
                "INSERT INTO search_runs (started_at,status,endpoint,city,category,requested_limit) "
                "VALUES (?,'running',?,?,?,?)", (utc_now(), endpoint, city, category, limit))
        return int(cursor.lastrowid)

    def save_batch(self, run_id: int, result: ParseResult) -> tuple[int, int]:
        """Атомарно сохранить только новую порцию, память ID и позицию поиска."""
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            if self.connection.execute("SELECT 1 FROM businesses LIMIT 1").fetchone():
                raise ValueError("Текущая таблица изменилась во время поиска")
            known = self.seen_ids()
            identifiers = [b.source_id for b in result.businesses]
            if len(identifiers) != len(set(identifiers)) or any(b.source != '2gis' or b.source_id in known for b in result.businesses):
                raise ValueError("Повторяющиеся карточки отклонены; результаты не сохранены")
            saved = self.save_result(run_id, None, result, _transaction=False)
            self._remember_current()
            run = self.connection.execute("SELECT endpoint,category FROM search_runs WHERE id=?", (run_id,)).fetchone()
            if not run:
                raise ValueError("Запуск поиска не найден")
            self.connection.execute("INSERT INTO search_progress VALUES (?,?,?,?) "
                                    "ON CONFLICT(endpoint,category) DO UPDATE SET next_page=excluded.next_page,exhausted=excluded.exhausted",
                                    (run['endpoint'], run['category'], result.next_page, int(result.exhausted)))
        return saved

    def start_run(self, endpoint: str, city: str, category: str, limit: int) -> int:
        """Зафиксировать отдельную попытку загрузки, не меняя организации."""
        with self.connection:
            cursor = self.connection.execute(
                "INSERT INTO search_runs (started_at, status, endpoint, city, category, requested_limit) "
                "VALUES (?, 'running', ?, ?, ?, ?)", (utc_now(), endpoint, city, category, limit),
            )
        return int(cursor.lastrowid)

    def fail_run(self, run_id: int, error: str, *, interrupted: bool = False) -> None:
        """Хранить последнюю ошибку отдельно от истории успешных наблюдений."""
        with self.connection:
            self.connection.execute(
                "UPDATE search_runs SET status=?, finished_at=?, error=? WHERE id=?",
                ("interrupted" if interrupted else "error", utc_now(), error, run_id),
            )

    def save_result(self, run_id: int, area_id: int | None, result: ParseResult, *, _transaction: bool = True) -> tuple[int, int]:
        """Сохранить всю выборку и итог запуска атомарно; пустые поля не стирают старые."""
        new = updated = 0
        with self.connection if _transaction else nullcontext():
            for business in result.businesses:
                old = self.connection.execute(
                    "SELECT * FROM businesses WHERE source=? AND source_type=? AND source_id=?",
                    (business.source, business.source_type, business.source_id),
                ).fetchone()
                provenance = json.loads(old["field_sources_json"]) if old else {}
                tags = json.loads(old["tags_json"]) if old else {}
                tags.update(business.tags)
                values = {}
                for name in VALUE_FIELDS:
                    incoming = getattr(business, name)
                    if incoming is not None and incoming != "":
                        values[name] = incoming
                        provenance[name] = {"source_url": business.source_url, "checked_at": business.checked_at}
                    else:
                        values[name] = old[name] if old else None
                columns = (
                    "source", "source_type", "source_id", *VALUE_FIELDS, "source_url", "tags_json",
                    "field_sources_json", "first_seen_at", "last_seen_at",
                )
                parameters = (
                    business.source, business.source_type, business.source_id, *values.values(), business.source_url,
                    json.dumps(tags, ensure_ascii=False), json.dumps(provenance, ensure_ascii=False),
                    old["first_seen_at"] if old else business.checked_at, business.checked_at,
                )
                # Имена столбцов — только константы из модели; значения всегда параметры SQL.
                self.connection.execute(
                    f"INSERT INTO businesses ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)}) "
                    "ON CONFLICT(source, source_type, source_id) DO UPDATE SET "
                    + ", ".join(f"{column}=excluded.{column}" for column in columns if column != "first_seen_at"),
                    parameters,
                )
                if old:
                    updated += 1
                else:
                    new += 1
            self.connection.execute(
                "UPDATE search_runs SET status='success', finished_at=?, area_id=?, found=?, new=?, "
                "updated=?, skipped=?, errors=?, truncated=? WHERE id=?",
                (utc_now(), area_id, result.found, new, updated, result.skipped, result.errors, int(result.truncated), run_id),
            )
        return new, updated

    def businesses(self) -> list[dict]:
        """Получить детерминированный снимок каталога для экспорта."""
        return [dict(row) for row in self.connection.execute(
            "SELECT * FROM businesses ORDER BY city, category, COALESCE(name, ''), source_type, source_id"
        )]

    def runs(self) -> list[dict]:
        """Вернуть историю попыток; успешная проверка и ошибки разделены статусом."""
        return [dict(row) for row in self.connection.execute("SELECT * FROM search_runs ORDER BY id")]

    def website_candidates(self, limit: int, business_id: int | None = None, *, source: str | None = None) -> list[dict]:
        """В первую очередь проверить ещё не обработанные организации."""
        return [dict(row) for row in self.connection.execute(
            "SELECT b.* FROM businesses b WHERE (? IS NULL OR b.id=?) AND (? IS NULL OR b.source=?) "
            "ORDER BY COALESCE((SELECT MAX(c.id) FROM website_checks c WHERE c.business_id=b.id), 0), b.id LIMIT ?",
            (business_id, business_id, source, source, limit),
        )]

    def save_website_check(self, result: WebsiteCheck) -> int:
        """Добавить наблюдение; прежние подтверждения и каталог не перезаписываются."""
        with self.connection:
            cursor = self.connection.execute(
                "INSERT INTO website_checks (business_id, website_url, checked_at, outcome, complete, "
                "bot_status, booking_status, pages_json, evidence_json, access_json, error) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (result.business_id, result.website_url, result.checked_at, result.outcome, int(result.complete),
                 result.bot_status, result.booking_status, json.dumps(result.pages, ensure_ascii=False),
                 json.dumps(result.evidence, ensure_ascii=False), json.dumps(result.access, ensure_ascii=False), result.error),
            )
        return int(cursor.lastrowid)

    def website_checks(self, business_id: int) -> list[dict]:
        """История сайта, включая последние успешные наблюдения и ошибки."""
        return [dict(row) for row in self.connection.execute(
            "SELECT * FROM website_checks WHERE business_id=? ORDER BY id", (business_id,),
        )]

    def export_businesses(self) -> list[dict]:
        """Каталог с текущими статусами и отдельно датированной историей доказательств."""
        businesses = self.businesses()
        if self.schema_version < 2:
            return businesses
        for business in businesses:
            checks = self.website_checks(business["id"])
            if not checks:
                continue
            latest = checks[-1]
            business["check_id"] = latest["id"]
            business["check_complete"] = bool(latest["complete"])
            business.update({key: latest[key] for key in ("bot_status", "booking_status", "checked_at", "outcome", "error")})
            business["check_pages"] = "; ".join(page["url"] for page in json.loads(latest["pages_json"]))
            business["check_evidence"] = json.dumps(json.loads(latest["evidence_json"]), ensure_ascii=False)
            successes = [item for item in checks if item["complete"]]
            errors = [item for item in checks if item["error"]]
            business["last_check_success"] = successes[-1]["checked_at"] if successes else None
            business["last_check_error"] = errors[-1]["checked_at"] if errors else None
            old_evidence = [evidence for item in checks[:-1] for evidence in json.loads(item["evidence_json"])
                            if evidence["kind"] in {"telegram_bot", "online_booking", "business_contact", "multiple_staff"}]
            business["previous_evidence"] = json.dumps(old_evidence, ensure_ascii=False) if old_evidence else None
            if normalize_site_url(business.get("website") or "") != latest["website_url"]:
                business.update(bot_status="unknown", booking_status="unknown", outcome="website_changed", error="Сайт в каталоге изменился после проверки")
                business["previous_evidence"] = json.dumps(old_evidence + json.loads(latest["evidence_json"]), ensure_ascii=False)
                business["check_evidence"] = "[]"
        if self.schema_version >= 3:
            from leadhunter.scoring import input_fingerprint

            scores = {row["business_id"]: dict(row) for row in self.connection.execute("SELECT * FROM lead_scores")}
            outreach = {row["business_id"]: dict(row) for row in self.connection.execute("SELECT * FROM outreach")}
            for business in businesses:
                contact = outreach.get(business["id"], {})
                business.update(contact_status=contact.get("status", "new"), note=contact.get("note", ""),
                                last_contact_at=contact.get("last_contact_at"))
                score = scores.get(business["id"])
                business.update(score_state="not_scored", insufficient_data=True, priority=False)
                if score:
                    stale = score["input_fingerprint"] != input_fingerprint(business)
                    business.update(scored_at=score["scored_at"], priority_threshold=score["priority_threshold"],
                                    score_state="stale" if stale else "current")
                    if not stale:
                        business.update(score=score["score"], score_reasons=score["score_reasons"],
                                        insufficient_data=bool(score["insufficient_data"]),
                                        priority=score["score"] >= score["priority_threshold"]
                                        and not score["insufficient_data"] and contact.get("status") != "do_not_contact")
        return businesses


    def score_all(self, threshold: int = DEFAULT_PRIORITY_THRESHOLD, *, source: str | None = None) -> int:
        """Атомарно пересчитать каталог по текущим наблюдениям, без сети."""
        from leadhunter.scoring import score_business

        if isinstance(threshold, bool) or not isinstance(threshold, int) or not 0 <= threshold <= 100:
            raise ValueError("Порог приоритета должен быть целым числом от 0 до 100")
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            rows = [row for row in self.export_businesses() if source is None or row["source"] == source]
            for business in rows:
                result = score_business(business, threshold)
                self.connection.execute(
                    "INSERT INTO lead_scores VALUES (?,?,?,?,?,?,?) "
                    "ON CONFLICT(business_id) DO UPDATE SET score=excluded.score, "
                    "score_reasons=excluded.score_reasons, scored_at=excluded.scored_at, "
                    "insufficient_data=excluded.insufficient_data, priority_threshold=excluded.priority_threshold, "
                    "input_fingerprint=excluded.input_fingerprint",
                    (result["business_id"], result["score"], json.dumps(result["score_reasons"], ensure_ascii=False),
                     result["scored_at"], int(result["insufficient_data"]), threshold, result["input_fingerprint"]),
                )
        return len(rows)

    def set_outreach(self, business_id: int, status: str, *, note: str | None = None,
                     last_contact_at: str | None = None) -> None:
        """Сохранить ручной статус; пропущенные заметка и дата сохраняются."""
        from datetime import UTC, datetime

        if status not in OUTREACH_STATUSES:
            raise ValueError("Неизвестный статус контакта")
        if note is not None and len(note) > 4000:
            raise ValueError("Заметка должна содержать не более 4000 символов")
        if last_contact_at is not None:
            date = datetime.fromisoformat(last_contact_at)
            if date.tzinfo is None:
                raise ValueError("Дата контакта должна содержать часовой пояс")
            last_contact_at = date.astimezone(UTC).isoformat(timespec="seconds")
        with self.connection:
            if not self.connection.execute("SELECT 1 FROM businesses WHERE id=?", (business_id,)).fetchone():
                raise ValueError("Организация с таким ID не найдена")
            self.connection.execute(
                "INSERT INTO outreach (business_id,status,note,last_contact_at,updated_at) VALUES (?,?,COALESCE(?,''),?,?) "
                "ON CONFLICT(business_id) DO UPDATE SET status=excluded.status, "
                "note=COALESCE(?,outreach.note), last_contact_at=COALESCE(?,outreach.last_contact_at), updated_at=excluded.updated_at",
                (business_id, status, note, last_contact_at, utc_now(), note, last_contact_at),
            )
