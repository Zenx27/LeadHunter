"""Единые проверяемые ссылки на бизнес-профили для таблицы, Excel и карточки."""

from urllib.parse import urlsplit

from leadhunter.utils.urls import public_http_url

SOCIAL_PLATFORMS = {
    "instagram": ("Instagram", "C13584", {"instagram.com", "www.instagram.com"}),
    "whatsapp": ("WhatsApp", "128C7E", {"wa.me", "api.whatsapp.com", "web.whatsapp.com", "whatsapp.com"}),
    "telegram": ("Telegram", "0088CC", {"t.me", "telegram.me", "www.t.me", "www.telegram.me"}),
    "facebook": ("Facebook", "1877F2", {"facebook.com", "www.facebook.com", "fb.com"}),
    "vk": ("VK", "0077FF", {"vk.com", "www.vk.com"}),
    "youtube": ("YouTube", "C4302B", {"youtube.com", "www.youtube.com", "youtu.be"}),
    "tiktok": ("TikTok", "252525", {"tiktok.com", "www.tiktok.com"}),
}
SOCIAL_HOSTS = {key: value[2] for key, value in SOCIAL_PLATFORMS.items()}
SOCIAL_HOSTS["vkontakte"] = SOCIAL_HOSTS["vk"]
SOCIAL_COLUMNS = tuple((key, value[0], 38) for key, value in SOCIAL_PLATFORMS.items())


def social_links(value: str | None) -> dict[str, list[str]]:
    """Разделить сети, проверить домены и сохранить несколько ссылок одной сети."""
    result = {key: [] for key in SOCIAL_PLATFORMS}
    for entry in (value or "").split("; "):
        kind, separator, raw = entry.partition(": ")
        kind = kind.casefold().strip()
        if kind == "vkontakte":
            kind = "vk"
        if not separator or kind not in result:
            continue
        url = public_http_url(raw.strip())
        if url and urlsplit(url).hostname in SOCIAL_HOSTS[kind] and url not in result[kind]:
            result[kind].append(url)
    return result


def social_values(value: str | None) -> dict[str, str]:
    """Одна ячейка на сеть, ссылки разделяются пустой строкой."""
    return {key: "\n\n".join(urls) for key, urls in social_links(value).items() if urls}


def social_columns(rows: list[dict]) -> tuple[tuple[str, str, int], ...]:
    """Ровно одна колонка для каждой сети независимо от числа профилей."""
    return SOCIAL_COLUMNS
