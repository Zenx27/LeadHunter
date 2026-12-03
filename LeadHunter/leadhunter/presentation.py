"""Таблица с несколькими самостоятельными ссылками внутри одной ячейки."""

from html import escape

from leadhunter.utils.socials import SOCIAL_COLUMNS, SOCIAL_PLATFORMS, social_links
from leadhunter.utils.urls import public_http_url


def result_table_html(rows: list[dict]) -> str:
    """Экранировать весь внешний текст; ссылки только на проверенные HTTP(S)-адреса."""
    columns = [("id", "ID"), ("name", "Название"), ("city", "Город"),
               ("category", "Категория"), ("address", "Адрес"), ("phone", "Телефон"),
               ("email", "Email"), ("website", "Сайт"),
               *((key, label) for key, label, _ in SOCIAL_COLUMNS),
               ("source_url", "Карточка 2ГИС"), ("bot_status", "Telegram-бот"),
               ("booking_status", "Онлайн-запись"), ("score", "Рейтинг"),
               ("score_state", "Оценка"), ("contact_status", "Контакт")]
    css = ('<style>.lh-results{overflow:auto;max-height:620px}.lh-results table{border-collapse:collapse;width:100%;font:14px system-ui}'
           '.lh-results th,.lh-results td{border:1px solid #ccd4df;padding:10px;vertical-align:top;min-width:120px}'
           '.lh-results th{position:sticky;top:0;background:#244d65;color:white;text-align:left}'
           '.lh-results tbody tr:nth-child(even){background:rgba(128,128,128,.07)}'
           '.lh-results a{color:#087ac1;text-decoration:underline;overflow-wrap:anywhere}'
           '.lh-results .social{min-width:230px}</style>')

    def anchor(url: str, label: str | None = None) -> str:
        return f'<a href="{escape(url, quote=True)}" target="_blank" rel="noopener noreferrer">{escape(label or url)}</a>'

    output = [css, '<div class="lh-results"><table><thead><tr>']
    for key, label in columns:
        color = SOCIAL_PLATFORMS[key][1] if key in SOCIAL_PLATFORMS else '244D65'
        output.append(f'<th style="background:#{color}">{escape(label)}</th>')
    output.append('</tr></thead><tbody>')
    for row in rows:
        channels = social_links(row.get('social_links'))
        output.append('<tr>')
        for key, _ in columns:
            if key in channels:
                value = '<br><br>'.join(anchor(url) for url in channels[key])
                output.append(f'<td class="social">{value}</td>')
                continue
            value = row.get(key)
            if value is None and key in {'bot_status', 'booking_status'}:
                value = 'unknown'
            if key in {'website', 'source_url'} and value and (url := public_http_url(str(value))):
                text = anchor(url, 'Открыть карточку' if key == 'source_url' else None)
            else:
                text = escape(str(value)) if value is not None else ''
            output.append(f'<td>{text}</td>')
        output.append('</tr>')
    output.append('</tbody></table></div>')
    return ''.join(output)
