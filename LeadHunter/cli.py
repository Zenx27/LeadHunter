"""CLI: явный поиск OSM и отдельный локальный экспорт."""

import argparse
from collections.abc import Sequence
import logging
import math
from pathlib import Path
import sqlite3
import sys

from leadhunter import __version__
from leadhunter.config import CATEGORIES, CITY_ALIASES, DEFAULT_DATABASE, DEFAULT_EXPORT, Settings


def positive_timeout(value: str) -> float:
    """Проверить ограниченный HTTP-таймаут до начала работы."""
    try:
        number = float(value)
        if not math.isfinite(number) or not 1 <= number <= 180:
            raise ValueError
        return number
    except ValueError as exc:
        raise argparse.ArgumentTypeError("таймаут должен быть от 1 до 180 секунд") from exc


def search_limit(value: str) -> int:
    """Не разрешать случайную неограниченную выборку."""
    try:
        number = int(value)
        if not 1 <= number <= 500:
            raise ValueError
        return number
    except ValueError as exc:
        raise argparse.ArgumentTypeError("лимит должен быть целым числом от 1 до 500") from exc


def city_name(value: str) -> str:
    """Каноническое название единственного поддерживаемого города MVP."""
    try:
        return CITY_ALIASES[value.strip().casefold()]
    except KeyError as exc:
        raise argparse.ArgumentTypeError("MVP поддерживает только Алматы (Almaty)") from exc


def business_identifier(value: str) -> int:
    """Внутренний ID не ограничен размером выборки поиска."""
    try:
        number = int(value)
        if not 1 <= number <= 9223372036854775807:
            raise ValueError
        return number
    except ValueError as exc:
        raise argparse.ArgumentTypeError("нужен положительный внутренний ID SQLite") from exc


def build_parser() -> argparse.ArgumentParser:
    """Создать парсер аргументов текущего этапа разработки."""
    parser = argparse.ArgumentParser(
        prog="leadhunter",
        description=(
            "LeadHunter — локальный поиск потенциальных B2B-клиентов в Казахстане. "
            "Этап E: локальная панель, расписание, OpenStreetMap, SQLite и Excel. AI API и ключи не используются."
        ),
        epilog=(
            "Справка, скоринг, ручные статусы и экспорт не обращаются к сети."
        ),
    )
    parser.add_argument(
        "--version", action="version", version=f"LeadHunter {__version__}"
    )
    subparsers = parser.add_subparsers(dest="command")
    search = subparsers.add_parser("search", help="загрузить ограниченную выборку OSM")
    search.add_argument("--city", type=city_name, required=True, help="Алматы или Almaty")
    search.add_argument("--category", choices=tuple(CATEGORIES), default="beauty", help="beauty: салоны и парикмахерские")
    search.add_argument("--limit", type=search_limit, default=30, help="1–500 объектов; по умолчанию 30")
    search.add_argument("--db", type=Path, default=DEFAULT_DATABASE, help="путь SQLite")
    search.add_argument("--endpoint", default=Settings.endpoint, help="Overpass HTTPS URL; переключение только вручную")
    search.add_argument("--user-agent", default=Settings.user_agent, help="идентификатор проекта; можно добавить публичный URL для связи")
    search.add_argument("--connect-timeout", type=positive_timeout, default=10)
    search.add_argument("--read-timeout", type=positive_timeout, default=90)
    search.add_argument("--retries", type=int, choices=(0, 1, 2), default=2, help="число повторов; 0 — остановиться при первой ошибке")
    export = subparsers.add_parser("export", help="экспортировать SQLite в Excel без сети")
    export.add_argument("--db", type=Path, default=DEFAULT_DATABASE)
    export.add_argument("--output", type=Path, default=DEFAULT_EXPORT)
    export.add_argument("--overwrite", action="store_true", help="разрешить замену существующего Excel")
    sites = subparsers.add_parser("check-sites", help="проверить разрешённые официальные сайты из SQLite")
    sites.add_argument("--db", type=Path, default=DEFAULT_DATABASE)
    sites.add_argument("--limit", type=search_limit, default=30)
    sites.add_argument("--business-id", type=business_identifier, help="проверить одну организацию по внутреннему ID")
    sites.add_argument("--max-pages", type=int, choices=(1, 2, 3), default=3)
    sites.add_argument("--policy", type=Path, default=Path("data/site-policy.json"), help="проверенные условия и официальный статус сайтов")
    from leadhunter.scoring import DEFAULT_PRIORITY_THRESHOLD
    from leadhunter.models import OUTREACH_STATUSES

    score = subparsers.add_parser("score", help="пересчитать объяснимый рейтинг без сети")
    score.add_argument("--db", type=Path, default=DEFAULT_DATABASE)
    score.add_argument("--threshold", type=int, choices=range(101), default=DEFAULT_PRIORITY_THRESHOLD, metavar="0–100")
    outreach = subparsers.add_parser("outreach", help="сохранить ручной статус, ничего не отправляя")
    outreach.add_argument("--db", type=Path, default=DEFAULT_DATABASE)
    outreach.add_argument("--business-id", type=business_identifier, required=True)
    outreach.add_argument("--status", choices=OUTREACH_STATUSES, required=True)
    outreach.add_argument("--note", help="заметка до 4000 символов; без личных данных")
    outreach.add_argument("--last-contact-at", help="фактическая дата ISO 8601 с часовым поясом")
    ui = subparsers.add_parser("ui", help="открыть локальную панель (нужен пакет .[ui])")
    ui.add_argument("--db", type=Path, default=DEFAULT_DATABASE)
    ui.add_argument("--port", type=int, default=8501)
    schedule = subparsers.add_parser("schedule", help="явно запустить локальное расписание")
    schedule.add_argument("--config", type=Path, default=Path("data/automation.json"))
    schedule.add_argument("--once", action="store_true", help="одна проверка срока запуска и выход")
    schedule.add_argument("--dry-run", action="store_true", help="проверить настройки без сети и записи")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Выполнить команду: 0 — успех, 1 — ошибка операции, 2 — ввод, 130 — отмена."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    if args.command == "ui":
        import importlib.util
        import os
        import subprocess

        if not 1024 <= args.port <= 65535:
            print("Ошибка: порт должен быть от 1024 до 65535", file=sys.stderr)
            return 2
        if importlib.util.find_spec("streamlit") is None:
            print('Панель не установлена. Выполните через Python вашего окружения: -m pip install ".[ui]"', file=sys.stderr)
            return 1
        script = Path(__file__).with_name("dashboard.py")
        try:
            return subprocess.call([sys.executable, "-m", "streamlit", "run", str(script),
                                    "--server.address=127.0.0.1", f"--server.port={args.port}",
                                    "--server.headless=true", "--browser.gatherUsageStats=false"],
                                   env={**os.environ, "LEADHUNTER_UI_DATABASE": str(args.db.resolve())})
        except KeyboardInterrupt:
            return 130
    if args.command == "schedule":
        from leadhunter.automation.runner import serve
        from leadhunter.automation.notify import NotificationError

        try:
            return serve(args.config, once=args.once, dry_run=args.dry_run)
        except KeyboardInterrupt:
            print("Расписание остановлено. Новые запросы не запускаются.")
            return 130
        except (ValueError, OSError, sqlite3.Error, NotificationError) as exc:
            print(f"Ошибка расписания: {exc}", file=sys.stderr)
            return 1
    # Ленивые импорты: справка и версия доступны без загрузки внешних зависимостей.
    from leadhunter.sources.overpass import OverpassSource
    from leadhunter.storage.database import Database
    from leadhunter.utils.http import DownloadError

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logger = logging.getLogger(__name__)
    try:
        if args.command in {"score", "outreach"}:
            if not args.db.is_file():
                raise ValueError("База не найдена. Сначала выполните search или укажите --db")
            with Database(args.db) as database:
                if args.command == "score":
                    count = database.score_all(args.threshold)
                    rows = database.export_businesses()
                    print(f"Оценено: {count}; недостаточно данных: {sum(row['insufficient_data'] for row in rows)}; "
                          f"приоритетных для ручной проверки: {sum(row['priority'] for row in rows)}. "
                          "Рейтинг не является вероятностью покупки.")
                else:
                    database.set_outreach(args.business_id, args.status, note=args.note, last_contact_at=args.last_contact_at)
                    print(f"ID {args.business_id}: статус {args.status} сохранён. Сообщения не отправлялись.")
            return 0
        if args.command == "check-sites":
            from leadhunter.discovery.policy import SitePolicy
            from leadhunter.discovery.website import WebsiteChecker
            from leadhunter.utils.site_http import SiteFetcher

            if not args.db.is_file():
                raise ValueError("База не найдена. Сначала выполните search или укажите --db")
            policy = SitePolicy.load(args.policy)
            checker = WebsiteChecker(policy, SiteFetcher(Settings.user_agent), max_pages=args.max_pages)
            total = completed = errors = unreviewed = 0
            with Database(args.db) as database:
                candidates = database.website_candidates(args.limit, args.business_id)
                if args.business_id and not candidates:
                    raise ValueError("Организация с таким ID не найдена")
                for business in candidates:
                    result = checker.check(business)
                    database.save_website_check(result)
                    total += 1
                    completed += int(result.complete)
                    errors += int(result.outcome == "partial")
                    unreviewed += int(result.outcome == "policy_unknown")
                    print(f"ID {business['id']}: {result.outcome}; бот={result.bot_status}; запись={result.booking_status}; "
                          f"причина={result.error or 'нет'}")
                    if result.outcome == "interrupted":
                        return 130
            print(f"Наблюдений: {total}; полных проверок: {completed}; неполных/ошибок: {errors}; "
                  f"условия не проверены: {unreviewed}. История сохранена в SQLite.")
            if unreviewed:
                print(f"Проверьте условия и официальный статус сайтов; заполните {args.policy}. "
                      "До этого HTML этих сайтов не загружается.")
            return 1 if errors else 0
        if args.command == "search":
            settings = Settings(
                endpoint=args.endpoint, user_agent=args.user_agent, connect_timeout=args.connect_timeout,
                read_timeout=args.read_timeout, max_retries=args.retries,
            )
            source = OverpassSource(settings)
            try:
                with Database(args.db) as database:
                    run_id = database.start_run(settings.endpoint, args.city, args.category, args.limit)
                    logger.info("Загрузка OSM: %s, %s, limit=%s, endpoint=%s", args.city, args.category, args.limit, settings.endpoint)
                    try:
                        area_id, result = source.search(args.city, args.category, args.limit)
                        new, updated = database.save_result(run_id, area_id, result)
                    except KeyboardInterrupt:
                        database.fail_run(run_id, "Загрузка прервана пользователем", interrupted=True)
                        raise
                    except (DownloadError, ValueError, OSError, sqlite3.Error) as exc:
                        database.fail_run(run_id, str(exc))
                        raise
                    print(
                        f"Найдено в выборке: {result.found}; новых: {new}; обновлено: {updated}; "
                        f"пропущено: {result.skipped}; ошибок записей: {result.errors}."
                    )
                    if result.truncated:
                        print("Результатов больше лимита; выборка неполная. Автоматической догрузки нет.")
                    elif result.found == 0:
                        print("Область подтверждена в том же ответе, но организаций выбранной категории в ответе нет. "
                              "Это результат данного источника; полнота его данных не подтверждена.")
                    print(f"SQLite: {args.db.resolve()}. Новая проверка сайтов не запускалась; используйте check-sites.")
                    return 1 if result.errors else 0
            finally:
                source.close()
        from leadhunter.export.excel import export_excel

        with Database(args.db, readonly=True) as database:
            businesses, runs = database.export_businesses(), database.runs()
            if not businesses and (not runs or runs[-1]["status"] != "success"):
                raise ValueError("В базе нет организаций; последняя загрузка не завершилась успешно. Сначала завершите search; "
                                 "Excel после ошибки загрузки не создаётся.")
            if not businesses:
                print("Внимание: выбранная SQLite пуста — Excel будет без организаций. "
                      "Проверьте результат поиска и путь --db.", file=sys.stderr)
            count = export_excel(businesses, runs, args.output, overwrite=args.overwrite)
        print(f"Экспортировано: {count}. Excel: {args.output.resolve()}")
        return 0
    except KeyboardInterrupt:
        print("Операция прервана пользователем.", file=sys.stderr)
        return 130
    except (DownloadError, ValueError, OSError, sqlite3.Error) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1
