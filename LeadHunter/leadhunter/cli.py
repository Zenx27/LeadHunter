"""CLI: поиск 2ГИС по региону и отдельные локальные операции."""

import argparse
from collections.abc import Sequence
import logging
from pathlib import Path
import sqlite3
import sys

from leadhunter import __version__
from leadhunter.config import CATEGORIES, REGIONS, DEFAULT_DATABASE, DEFAULT_EXPORT, Settings, region_slug


def region_name(value: str) -> str:
    """Проверить регион до открытия базы или сетевого запроса."""
    try:
        return region_slug(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def search_limit(value: str) -> int:
    """Не разрешать случайную неограниченную выборку."""
    try:
        number = int(value)
        if not 1 <= number <= 500:
            raise ValueError
        return number
    except ValueError as exc:
        raise argparse.ArgumentTypeError("лимит должен быть целым числом от 1 до 500") from exc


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
            "Этап E: поиск 2ГИС по региону, локальная панель, расписание, SQLite и Excel. AI API и ключи не используются."
        ),
        epilog=(
            "Справка, скоринг, ручные статусы и экспорт не обращаются к сети."
        ),
    )
    parser.add_argument(
        "--version", action="version", version=f"LeadHunter {__version__}"
    )
    subparsers = parser.add_subparsers(dest="command")
    twogis = subparsers.add_parser("search-2gis", help="собрать деловые контакты с публичных страниц 2ГИС")
    twogis.add_argument("--region", "--city", type=region_name, default="almaty",
                         help="город / регион 2ГИС: название или slug, например Астана / astana")
    twogis.add_argument("--category", choices=tuple(CATEGORIES), default="beauty")
    twogis.add_argument("--query", help="поисковая фраза; по умолчанию салоны красоты / парикмахерские")
    twogis.add_argument("--limit", type=int, choices=range(1, 51), metavar="1–50", default=10)
    twogis.add_argument("--db", type=Path, default=DEFAULT_DATABASE)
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
    from leadhunter.storage.database import Database
    from leadhunter.utils.http import DownloadError

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logger = logging.getLogger(__name__)
    try:
        if args.command == "search-2gis":
            from leadhunter.search import search_batch

            result, new, _ = search_batch(args.db, args.category, args.limit, args.query, args.region)
            print(f"Новая порция: {new}; ранее показанных пропущено: {result.seen_skipped}; "
                  f"карточек проверено: {result.found}; пропущено по городу/категории: {result.skipped}.")
            if not new:
                print("В просмотренной части выдачи новых салонов не найдено. Старые результаты не возвращаются.")
            if result.truncated:
                print("Сохранена позиция для следующего поиска; выборка ограничена лимитом карточек / страниц.")
            print(f"SQLite: {args.db.resolve()}. В таблице только последняя порция. "
                  "Контакты не проверены звонками; сообщения не отправлялись.")
            return 0
        if args.command in {"score", "outreach"}:
            if not args.db.is_file():
                raise ValueError("База не найдена. Сначала выполните search-2gis или укажите --db")
            with Database(args.db) as database:
                if args.command == "score":
                    count = database.score_all(args.threshold, source="2gis")
                    rows = [row for row in database.export_businesses() if row["source"] == "2gis"]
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
                raise ValueError("База не найдена. Сначала выполните search-2gis или укажите --db")
            policy = SitePolicy.load(args.policy)
            checker = WebsiteChecker(policy, SiteFetcher(Settings.user_agent), max_pages=args.max_pages)
            total = completed = errors = unreviewed = 0
            with Database(args.db) as database:
                candidates = database.website_candidates(args.limit, args.business_id, source="2gis")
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
        from leadhunter.export.excel import export_excel

        with Database(args.db, readonly=True) as database:
            businesses = [row for row in database.export_businesses() if row["source"] == "2gis"]
            runs = [run for run in database.runs() if run["endpoint"].startswith("https://2gis.kz/")]
            if not businesses and (not runs or runs[-1]["status"] != "success"):
                raise ValueError("В базе нет организаций 2ГИС; последняя загрузка не завершилась успешно. Сначала завершите search-2gis; "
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
