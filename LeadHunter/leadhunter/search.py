"""Одна новая порция для панели, CLI и расписания; память повторов — в SQLite."""

from pathlib import Path

from leadhunter.config import REGIONS, region_slug
from leadhunter.models import ParseResult
from leadhunter.sources.twogis import TwoGisSource, search_url
from leadhunter.storage.database import Database
from leadhunter.utils.locks import process_lock


def search_batch(path: Path, category: str, limit: int, query: str | None = None,
                 region: str = "almaty", *, source: TwoGisSource | None = None) -> tuple[ParseResult, int, int]:
    """Сразу очистить таблицу, затем сохранить новую порцию и прогресс атомарно."""
    slug = region_slug(region)
    endpoint = search_url(category, query, slug)
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError("Лимит должен быть от 1 до 50")
    with process_lock(path.resolve().with_name(path.name + ".search.lock")) as acquired:
        if not acquired:
            raise ValueError("Поиск уже выполняется для этой базы. Дождитесь завершения")
        with Database(path) as database:
            run_id = database.begin_search(endpoint, REGIONS[slug], category, limit)
            try:
                client = source or TwoGisSource()
                result = client.search(category, limit, query, region=slug,
                                       excluded_ids=database.seen_ids(),
                                       start_page=database.next_search_page(endpoint, category))
                new, updated = database.save_batch(run_id, result)
            except BaseException as exc:
                database.fail_run(run_id, "Сбор прерван пользователем" if isinstance(exc, KeyboardInterrupt) else str(exc),
                                  interrupted=isinstance(exc, KeyboardInterrupt))
                raise
    return result, new, updated
