"""Опциональная локальная панель: чтение SQLite и явные действия пользователя."""

import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

from leadhunter.export.excel import export_excel
from leadhunter.config import CATEGORIES, REGIONS
from leadhunter.models import OUTREACH_STATUSES
from leadhunter.storage.database import Database
from leadhunter.utils.socials import SOCIAL_PLATFORMS, social_links
from leadhunter.presentation import result_table_html


def read_snapshot(path: Path) -> tuple[list[dict], list[dict]]:
    """Чтение панели не создаёт базу и не запускает сетевые операции."""
    if not path.is_file():
        return [], []
    with Database(path, readonly=True) as database:
        return ([row for row in database.export_businesses() if row["source"] == "2gis"],
                [run for run in database.runs() if run["endpoint"].startswith("https://2gis.kz/")])


def filter_leads(rows: list[dict], *, query: str = "", status: str = "all", priority_only: bool = False,
                 completeness: str = "all", city: str = "all") -> list[dict]:
    """Фильтры не меняют данные; неизвестные/неоценённые видимы по умолчанию."""
    selected = [row for row in rows
                if (not query or query.casefold() in str(row.get("name") or "").casefold())
                and (city == "all" or row.get("city") == city)
                and (status == "all" or row.get("contact_status", "new") == status)
                and (not priority_only or row.get("priority", False))
                and (completeness == "all" or bool(row.get("insufficient_data", True)) == (completeness == "insufficient_data"))]
    return sorted(selected, key=lambda r: (r.get("score") is None, -(r.get("score") or 0), r["id"]))


def run_action(arguments: list[str]) -> tuple[int, str]:
    """CLI в отдельном процессе: без shell и глобального перенаправления stdout сессий UI."""
    try:
        result = subprocess.run([sys.executable, "-m", "leadhunter", *arguments],
                                capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=600, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        return result.returncode, (result.stdout + result.stderr)[-20_000:]
    except subprocess.TimeoutExpired:
        return 1, "Операция остановлена по лимиту 10 минут. Проверьте историю: незавершённый запуск мог остаться running."


def excel_bytes(rows: list[dict], runs: list[dict]) -> bytes:
    """Подготовить скачивание существующим экспортёром, без перезаписи файлов пользователя."""
    with tempfile.TemporaryDirectory(prefix="leadhunter-ui-") as folder:
        path = Path(folder) / "leads.xlsx"
        export_excel(rows, runs, path)
        return path.read_bytes()


def main() -> None:
    """Открыть панель; сторонний UI-пакет импортируется только при её запуске."""
    import streamlit as st

    st.set_page_config(page_title="LeadHunter", layout="wide")
    st.title("LeadHunter")
    st.caption("Локальная проверка потенциальных клиентов · без AI API")
    database_path = Path(os.environ.get("LEADHUNTER_UI_DATABASE", "data/leadhunter.sqlite3")).resolve()
    st.sidebar.caption("База данных")
    st.sidebar.code(str(database_path), language=None)
    st.sidebar.button("Обновить")
    if "action_result" in st.session_state:
        code, message = st.session_state.pop("action_result")
        if code == 0:
            st.success("Действие выполнено")
        else:
            st.error("Действие завершилось с ошибкой или неполными данными")
        st.code(message, language=None)

    def execute(arguments: list[str]) -> None:
        with st.spinner("Выполняется…"):
            st.session_state["action_result"] = run_action(arguments)
        if arguments[0] == 'search-2gis':
            for key in ('result_query', 'result_city', 'result_status', 'result_completeness', 'result_priority'):
                st.session_state.pop(key, None)
        st.rerun()

    with st.expander("Поиск организаций и контактов в 2ГИС"):
        with st.form("search_2gis"):
            twogis_region = st.selectbox("Регион поиска", list(REGIONS), format_func=REGIONS.__getitem__)
            st.caption("Поиск в выбранном городе. Пауза между запросами — минимум 3 секунды; "
                       "при запрете или CAPTCHA сбор прекращается.")
            st.caption("Каждый поиск заменяет таблицу новой порцией. Уже показанные салоны пропускаются, в том числе после перезапуска.")
            twogis_category = st.selectbox("Категория 2ГИС", list(CATEGORIES), format_func=CATEGORIES.__getitem__)
            twogis_query = st.text_input("Поисковая фраза 2ГИС (необязательно)", max_chars=160,
                                        help="Пустое поле: салоны красоты или парикмахерские по выбранной категории")
            twogis_limit = st.number_input("Лимит карточек 2ГИС", min_value=1, max_value=50, value=10)
            if st.form_submit_button("Найти в 2ГИС и сохранить контакты"):
                arguments = ["search-2gis", "--category", twogis_category, "--limit", str(twogis_limit),
                             "--region", twogis_region, "--db", str(database_path)]
                if twogis_query.strip():
                    arguments.extend(["--query", twogis_query.strip()])
                execute(arguments)
    try:
        rows, runs = read_snapshot(database_path)
    except (OSError, ValueError, sqlite3.Error) as exc:
        st.error(f"Не удалось прочитать базу: {exc}")
        return
    a, b, c = st.columns(3)
    a.metric("Организаций", len(rows))
    b.metric("Приоритет ручной проверки", sum(bool(r.get("priority")) for r in rows))
    c.metric("Недостаточно данных", sum(bool(r.get("insufficient_data", True)) for r in rows))
    st.info("unknown — неизвестно. not_detected — признак не найден на проверенных страницах. Это не доказательство отсутствия. Рейтинг не является вероятностью покупки.")
    if not rows:
        st.info("Текущая порция пуста. Выберите регион и нажмите поиск: ранее показанные салоны повторно не выдаются.")
        if runs:
            st.dataframe(runs, hide_index=True)
        return
    with st.form("score"):
        threshold = st.number_input("Порог приоритета", min_value=0, max_value=100, value=60)
        if st.form_submit_button("Пересчитать рейтинг"):
            execute(["score", "--db", str(database_path), "--threshold", str(threshold)])
    query = st.text_input("Название содержит", key='result_query')
    city_filter = st.selectbox("Город в таблице", ["all", *sorted({row["city"] for row in rows})],
                              format_func=lambda value: "Все города" if value == "all" else value, key='result_city')
    status = st.selectbox("Фильтр статуса контакта", ["all", *OUTREACH_STATUSES], key='result_status')
    completeness = st.selectbox("Полнота данных", ["all", "insufficient_data", "complete"], key='result_completeness')
    priority = st.checkbox("Только приоритетные", key='result_priority')
    selected = filter_leads(rows, query=query, status=status, priority_only=priority,
                            completeness=completeness, city=city_filter)
    st.caption(f"Показано {len(selected)} из {len(rows)}. Фильтры не удаляют записи.")
    st.html(result_table_html(selected))
    # Не кешируем файл между снимками: скачивание всегда соответствует текущим фильтрам.
    if st.button("Подготовить Excel по фильтру"):
        st.download_button("Скачать Excel", excel_bytes(selected, runs), file_name="leads.xlsx",
                           mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    if selected:
        by_id = {row["id"]: row for row in selected}
        chosen = st.selectbox("Организация для проверки", list(by_id),
                              format_func=lambda key: f"{key} — {by_id[key].get('name') or 'Без названия'}")
        row = by_id[chosen]
        st.caption("Контакты получены из каталога. Доступность номера и принадлежность аккаунта вручную ещё не подтверждены.")
        st.text(f"Телефон: {row.get('phone') or 'не указан'}\nEmail: {row.get('email') or 'не указан'}")
        from leadhunter.utils.urls import public_http_url
        for label, value in (("Открыть карточку источника", row.get("source_url")), ("Открыть сайт", row.get("website"))):
            link = public_http_url(value or "")
            if link:
                st.link_button(label, link)
        for key, links in social_links(row.get("social_links")).items():
            for index, link in enumerate(links, 1):
                label = SOCIAL_PLATFORMS[key][0]
                suffix = f" {index}" if len(links) > 1 else ""
                st.link_button(f"Открыть {label}{suffix}", link)
        with st.expander("Факты, источники и причины рейтинга"):
            hidden = {"latitude", "longitude", "first_seen_at", "last_seen_at", "checked_at"}
            st.json({key: value for key, value in row.items() if key not in hidden})
        with st.form(f"outreach_{chosen}"):
            new_status = st.selectbox("Статус контакта", OUTREACH_STATUSES,
                                      index=OUTREACH_STATUSES.index(row.get("contact_status", "new")))
            note = st.text_area("Заметка без персональных данных", value=row.get("note", ""), max_chars=4000)
            date = st.text_input("Дата фактического контакта (ISO с часовым поясом, необязательно)",
                                 value=row.get("last_contact_at") or "")
            if st.form_submit_button("Сохранить статус и заметку"):
                try:
                    with Database(database_path) as database:
                        database.set_outreach(chosen, new_status, note=note, last_contact_at=date or None)
                    st.session_state["action_result"] = (0, "Статус сохранён в SQLite. Сообщения не отправлялись.")
                    st.rerun()
                except (ValueError, OSError, sqlite3.Error) as exc:
                    st.error(str(exc))
        with st.expander("Отдельная проверка сайта выбранной организации"):
            with st.form(f"site_{chosen}"):
                policy = st.text_input("Файл проверенных условий сайтов", value="data/site-policy.json")
                consent = st.checkbox("Запустить разрешённую проверку сайта", key=f"site_consent_{chosen}")
                st.caption("Только при подтверждённых условиях и robots.txt; до 3 страниц. Формы записи не отправляются.")
                if st.form_submit_button("Проверить сайт"):
                    if consent:
                        execute(["check-sites", "--db", str(database_path), "--business-id", str(chosen), "--policy", policy])
                    else:
                        st.warning("Отметьте разрешение отдельной проверки сайта")
    with st.expander("История поиска"):
        st.dataframe(runs, hide_index=True)
    st.caption("Источник: 2ГИС. Ручные статусы сохраняются в SQLite. Изменения Excel не импортируются.")


if __name__ == "__main__":
    main()
