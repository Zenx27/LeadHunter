"""Excel: каталог, объяснимые оценки, ручные статусы и атрибуция."""

from datetime import UTC, datetime
import json
from pathlib import Path
import re
import tempfile

from openpyxl import Workbook
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from leadhunter.config import ATTRIBUTION, ODBL_URL, OSM_COPYRIGHT
from leadhunter.models import DetectionStatus, OUTREACH_STATUSES, utc_now
from leadhunter.utils.urls import public_http_url
from leadhunter.utils.socials import SOCIAL_COLUMNS, SOCIAL_PLATFORMS, social_columns, social_values, social_links

CONTACT_COLUMNS = (
    ("name", "Название", 28), ("city", "Город", 16), ("category", "Категория", 20),
    ("address", "Адрес", 36), ("website", "Сайт (из каталога)", 36),
    ("phone", "Телефон бизнеса (из каталога)", 28), ("email", "Email бизнеса (из каталога)", 32),
)
DETAIL_COLUMNS = (
    ("bot_status", "Telegram-бот: статус", 24), ("booking_status", "Онлайн-запись: статус", 24),
    ("source", "Источник", 14), ("source_type", "Тип объекта источника", 14), ("source_id", "ID объекта источника", 18),
    ("source_url", "Ссылка на источник", 44), ("outcome", "Результат проверки сайта", 26),
    ("check_pages", "Проверенные страницы", 50), ("error", "Причина неизвестности / ошибка", 40),
    ("last_check_success", "Полная проверка (UTC)", 26), ("last_check_error", "Ошибка проверки (UTC)", 26),
    ("id", "ID организации", 18), ("score", "Рейтинг (0–100)", 18),
    ("score_reasons", "Причины рейтинга", 72),
    ("insufficient_data", "Полнота данных / требуется проверка", 32),
    ("score_state", "Состояние оценки", 24), ("scored_at", "Дата оценки (UTC)", 24),
    ("priority_threshold", "Порог приоритета", 20), ("priority", "Приоритет ручной проверки", 28),
    ("contact_status", "Статус контакта", 24), ("last_contact_at", "Последний контакт (UTC)", 26),
    ("note", "Заметка", 48), ("evidence_url", "Ссылка на доказательства", 44),
    ("site_contacts", "Деловые контакты с сайта", 40),

)
COLUMNS = CONTACT_COLUMNS + SOCIAL_COLUMNS + DETAIL_COLUMNS
ILLEGAL_XML = re.compile(r"[\x00-\x08\x0b-\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def set_text(cell, value: str) -> None:
    """Внешний текст всегда строка, включая =, +, -, @; оригинал хранится в SQLite."""
    cell.value = ILLEGAL_XML.sub("", value)[:32767]
    cell.data_type = "s"


def export_excel(businesses: list[dict], runs: list[dict], output: Path, *, overwrite: bool = False) -> int:
    """Атомарно сохранить Leads и About; существующий файл требует --overwrite."""
    if output.suffix.lower() != ".xlsx":
        raise ValueError("Выходной файл должен иметь расширение .xlsx")
    if output.exists() and not overwrite:
        raise FileExistsError("Файл уже существует; выберите другой путь или --overwrite")
    # Не меняем входные записи; без оценки строки остаются видимыми в конце.
    businesses = sorted(businesses, key=lambda row: (row.get("score") is None,
                        -(row.get("score") or 0), row.get("name") or "", row.get("id") or 0))
    platforms = social_columns(businesses)
    columns = CONTACT_COLUMNS + platforms + DETAIL_COLUMNS
    social_keys = {key for key, _, _ in platforms}
    grid = Border(left=Side(style="thin", color="D9E2F3"), right=Side(style="thin", color="D9E2F3"),
                  bottom=Side(style="thin", color="D9E2F3"))
    workbook = Workbook()
    leads = workbook.active
    leads.title = "Leads"
    leads.append([header for _, header, _ in columns])
    for row_index, business in enumerate(businesses, start=2):
        business = dict(business)
        business.update(social_values(business.get("social_links")))
        proofs = json.loads(business.get("check_evidence") or "[]")
        business["evidence_url"] = next((p["page_url"] for p in proofs if p.get("page_url")), None)
        business["site_contacts"] = "; ".join(dict.fromkeys(p["target_url"] for p in proofs
            if p.get("kind") == "business_contact" and p.get("target_url")))
        business["score_reasons"] = "\n".join(
            f"+{r['points']}: {r['description']} ({r['source_url']}; {r['checked_at']})"
            for r in json.loads(business.get("score_reasons") or "[]"))
        business["insufficient_data"] = "insufficient_data" if business.get("insufficient_data", True) else "Проверки выполнены"
        business.setdefault("contact_status", "new")
        business.setdefault("score_state", "not_scored")
        business["priority"] = "Да" if business.get("priority") else "Нет"
        for column_index, (key, _, _) in enumerate(columns, start=1):
            cell = leads.cell(row_index, column_index)
            value = business.get(key)
            if key in {"bot_status", "booking_status"}:
                value = business.get(key, DetectionStatus.UNKNOWN.value)
            if key in {"source_id", "id"} and value is not None:
                value = str(value)
            if key in {"last_check_success", "last_check_error", "scored_at", "last_contact_at"} and value:
                cell.value = datetime.fromisoformat(value).astimezone(UTC).replace(tzinfo=None)
                cell.number_format = "yyyy-mm-dd hh:mm:ss"
            elif isinstance(value, str):
                set_text(cell, value)
                if key in {"website", "source_url", "evidence_url"} or key in social_keys:
                    link = public_http_url(value)
                    if link:
                        cell.hyperlink = link
                        cell.style = "Hyperlink"
                        cell.font = Font(name="Calibri", size=11, color="0563C1", underline="single")
            else:
                cell.value = value
            cell.border = grid
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            if key == "contact_status" and value == "do_not_contact":
                cell.fill = PatternFill("solid", fgColor="F8D7DA")
            elif key == "priority" and value == "Да":
                cell.fill = PatternFill("solid", fgColor="D9EAD3")
        reason_lines = sum(max(1, (len(line) + 59) // 60) for line in business["score_reasons"].splitlines())
        link_lines = max((sum(max(1, (len(url) + 35) // 36) for url in links) + max(0, len(links) - 1)
                          for links in social_links(business.get('social_links')).values()), default=1)
        leads.row_dimensions[row_index].height = min(409, max(60, 15 * reason_lines + 12, 18 * link_lines + 12))
    for index, (key, _, width) in enumerate(columns, start=1):
        leads.column_dimensions[get_column_letter(index)].width = width
    for cell, (key, _, _) in zip(leads[1], columns):
        cell.font = Font(bold=True, color="FFFFFF")
        platform = key.split("_", 1)[0]
        cell.fill = PatternFill("solid", fgColor=SOCIAL_PLATFORMS[platform][1] if platform in SOCIAL_PLATFORMS else "244D65")
        cell.border = grid
        cell.alignment = Alignment(wrap_text=True, vertical="center")
    leads.row_dimensions[1].height = 36
    leads.freeze_panes = "A2"
    leads.auto_filter.ref = leads.dimensions

    if businesses:
        status_column = get_column_letter(next(i for i, c in enumerate(columns, 1) if c[0] == "contact_status"))
        validation = DataValidation(type="list", formula1='"' + ",".join(OUTREACH_STATUSES) + '"', allow_blank=False)
        validation.errorTitle = "Неизвестный статус"
        validation.error = "Выберите статус из списка. Для сохранения в SQLite используйте outreach."
        validation.showErrorMessage = True
        validation.errorStyle = "stop"
        leads.add_data_validation(validation)
        validation.add(f"{status_column}2:{status_column}{len(businesses)+1}")
    about = workbook.create_sheet("About")
    successful = [run for run in runs if run["status"] == "success"]
    latest = successful[-1] if successful else None
    latest_error = next((run for run in reversed(runs) if run["status"] in {"error", "interrupted"}), None)
    has_twogis = not businesses or any(row.get("source") == "2gis" for row in businesses)
    has_osm = any(row.get("source") == "osm" for row in businesses)
    entries = [
        ("LeadHunter", "Этап D: объяснимый приоритет ручной проверки 0–100, не вероятность покупки."),
        ("Дата экспорта (UTC)", utc_now()),
        ("Правила рейтинга", "Запись not_detected +25; бот not_detected +20; явный общий контакт на сайте +20; разрешённый полностью проверенный сайт +10; явное число мастеров +15; категория beauty/hairdresser +10. Без доказательства 0."),
        ("Приоритет", "Рейтинг >= сохранённого порога (по умолчанию 60), проверки выполнены, статус не do_not_contact. Веса — гипотезы для ручной проверки."),
        ("Полнота оценки", "insufficient_data: ключевые проверки неполные или unknown. stale: входные данные изменились, баллы скрыты до score. not_scored: score ещё не запускался. Все строки сохраняются."),
        ("Ручные статусы", "SQLite — основное хранилище. Используйте outreach --business-id ID --status СТАТУС. Изменения Excel не импортируются; повторный экспорт использует SQLite. Дата контакта задаётся вручную, сообщения не отправляются."),
        ("Организаций", len(businesses)),
        ("Города", ", ".join(sorted({row["city"] for row in businesses}))),
        ("Категории", ", ".join(sorted({row["category"] for row in businesses}))),
        ("Источник", ("2ГИС; " + ATTRIBUTION if has_osm else "2ГИС") if has_twogis else ATTRIBUTION),
        ("Условия и атрибуция", OSM_COPYRIGHT if has_osm or not has_twogis else "https://2gis.kz"),
        ("ODbL", ODBL_URL if has_osm or not has_twogis else "Не применяется к данным 2ГИС"),
        ("2ГИС", "Публичные карточки сайта; владелец подтвердил разрешение на сбор и хранение 2026-10-18. "
         "ID филиала и ссылка сохранены. Доступность контактов и работа бизнеса не подтверждены. "
         "Условия 2ГИС оцениваются отдельно от ODbL." if has_twogis else "Не использовался в этой выгрузке"),
        ("Распространение базы", "Перед распространением отдельно оцените условия каждого источника; ODbL относится только к данным OSM."),
        ("Метод поиска", "Текстовая выдача выбранного городского раздела 2ГИС: до 5 страниц поиска и до 50 карточек за запуск. Карточки других городов пропускаются. Разные филиалы автоматически не объединяются."),
        ("Соцсети", "Одна колонка на сеть; несколько URL разделены пустой строкой внутри ячейки. Excel допускает одну гиперссылку на ячейку: при нескольких URL отдельные клики доступны на листе SocialLinks. Пустое поле не доказывает отсутствие аккаунта."),
        ("Полнота", "Каталоги могут быть неполными и неточными. Выборка ограничена лимитом; база может содержать устаревшие объекты."),
        ("unknown", "Неизвестно: нет сайта, не проверены условия, запрещён доступ, проверка неполная или признаки спорные. Ссылки Telegram из OSM не классифицируются как боты."),
        ("not_detected", "Подтверждающие признаки не обнаружены только в просмотренных запланированных страницах. Не означает, что бота или записи нет."),
        ("detected", "На разрешённом официальном сайте найден признак по указанному правилу. Ссылка и время — в Evidence, если есть доказательства. Работоспособность сервиса записи не проверялась отправкой форм."),
        ("История сайта", "Текущие статусы относятся к последней попытке. Прежние доказательства сохраняются отдельно как история и не подтверждают текущее состояние сайта."),
        ("Время данных", "Дата загрузки — наблюдение каталога, не проверка сайта или актуальности контактов. Для сохранённых старых полей используйте field_sources_json в SQLite."),
        ("Исходные значения", "Исходные деловые контакты доступны в tags_json SQLite. Ссылки не проверялись. Координаты OSM way/relation — центр ограничивающего прямоугольника."),
        ("Безопасность текста", "Внешние строки записаны как текст. Недопустимые XML-символы удалены из Excel; длинные строки ограничены 32767 символами. Исходные значения доступны в SQLite."),
        ("Последняя успешная загрузка (UTC)", latest["finished_at"] if latest else "Нет"),
        ("Endpoint последней загрузки", latest["endpoint"] if latest else ""),
        ("Лимит последней загрузки", latest["requested_limit"] if latest else ""),
        ("Выборка ограничена", "Да: результатов больше лимита" if latest and latest["truncated"] else "Нет в последней успешной загрузке"),
        ("Ошибок записей в последней загрузке", latest["errors"] if latest else ""),
        ("Последняя ошибка загрузки (UTC)", latest_error["finished_at"] if latest_error else "Нет"),
        ("Ошибка", latest_error["error"] if latest_error else ""),
    ]
    for index, (label, value) in enumerate(entries, start=1):
        set_text(about.cell(index, 1), label)
        if isinstance(value, str):
            set_text(about.cell(index, 2), value)
        else:
            about.cell(index, 2, value)
        about.cell(index, 1).font = Font(bold=True)
        for cell in about[index]:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
        about.row_dimensions[index].height = max(30, 16 * (len(str(value)) // 85 + 1))
    for row in about.iter_rows():
        if row[1].value in {OSM_COPYRIGHT, ODBL_URL}:
            row[1].hyperlink = row[1].value
            row[1].style = "Hyperlink"
    about.column_dimensions["A"].width = 40
    about.column_dimensions["B"].width = 105
    about.freeze_panes = "B2"
    if any(len(links) > 1 for row in businesses for links in social_links(row.get('social_links')).values()):
        links_sheet = workbook.create_sheet('SocialLinks')
        links_sheet.append(['ID организации', 'Название', 'Соцсеть', 'Ссылка'])
        for row in businesses:
            for kind, urls in social_links(row.get('social_links')).items():
                for url in urls:
                    links_sheet.append([None] * 4)
                    for cell, value in zip(links_sheet[links_sheet.max_row],
                                           (str(row.get('id', '')), row.get('name') or '', SOCIAL_PLATFORMS[kind][0], url)):
                        set_text(cell, value)
                        cell.alignment = Alignment(vertical='top', wrap_text=True)
                    target = links_sheet.cell(links_sheet.max_row, 4)
                    target.hyperlink = url
                    target.font = Font(name='Calibri', size=11, color='0563C1', underline='single')
        for cell in links_sheet[1]:
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = PatternFill('solid', fgColor='244D65')
        for index, width in enumerate((20, 32, 18, 75), 1):
            links_sheet.column_dimensions[get_column_letter(index)].width = width
        links_sheet.freeze_panes = 'A2'
        links_sheet.auto_filter.ref = links_sheet.dimensions
    evidence_rows = []
    for business in businesses:
        for key, scope in (("check_evidence", "Текущая попытка"), ("previous_evidence", "История")):
            for proof in json.loads(business.get(key) or "[]"):
                evidence_rows.append((business.get("name"), business["source_url"], proof["kind"],
                                      proof.get("target_url"), proof["page_url"], proof["rule"],
                                      proof.get("label"), proof["checked_at"], scope))
    if evidence_rows:
        evidence = workbook.create_sheet("Evidence")
        evidence.append(["Название", "Источник организации", "Признак", "Ссылка на признак", "Страница-источник", "Правило", "Текст ссылки", "Время (UTC)", "Актуальность"])
        for row in evidence_rows:
            evidence.append([None] * 9)
            for cell, value in zip(evidence[evidence.max_row], row):
                if cell.column == 8 and value:
                    cell.value = datetime.fromisoformat(value).astimezone(UTC).replace(tzinfo=None)
                    cell.number_format = "yyyy-mm-dd hh:mm:ss"
                elif isinstance(value, str):
                    set_text(cell, value)
                    if cell.column in {2, 4, 5} and public_http_url(value):
                        cell.hyperlink = public_http_url(value)
                        cell.style = "Hyperlink"
                cell.alignment = Alignment(wrap_text=True, vertical="top")
            evidence.row_dimensions[evidence.max_row].height = 60
        for index, width in enumerate((28, 44, 24, 48, 48, 48, 32, 28, 24), start=1):
            evidence.column_dimensions[get_column_letter(index)].width = width
        for cell in evidence[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="244D65")
        evidence.freeze_panes = "A2"
        evidence.auto_filter.ref = evidence.dimensions
    output.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=output.parent, suffix=".xlsx", delete=False) as temp:
            temp_path = Path(temp.name)
        workbook.save(temp_path)
        if output.exists() and not overwrite:
            raise FileExistsError("Файл появился во время экспорта; используйте другой путь")
        temp_path.replace(output)
    finally:
        workbook.close()
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return len(businesses)
