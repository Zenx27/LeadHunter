"""Одно необязательное уведомление владельцу; контакты лидов не принимаются."""

import json
import os
import re

import requests


class NotificationError(Exception):
    """Безопасная ошибка без URL с токеном или тела ответа сервера."""


def owner_credentials() -> tuple[str, int]:
    """Получить секрет из окружения; допускается только числовой ID личного чата."""
    token = os.environ.get("LEADHUNTER_TELEGRAM_TOKEN", "")
    owner = os.environ.get("LEADHUNTER_OWNER_CHAT_ID", "")
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]{20,200}", token):
        raise NotificationError("Не задан корректный LEADHUNTER_TELEGRAM_TOKEN")
    if not re.fullmatch(r"[1-9][0-9]{0,15}", owner):
        raise NotificationError("LEADHUNTER_OWNER_CHAT_ID: нужен положительный ID личного чата владельца")
    return token, int(owner)


def _request(session: requests.Session, token: str, method: str, payload: dict) -> dict:
    try:
        with session.post(f"https://api.telegram.org/bot{token}/{method}", json=payload,
                          timeout=(5, 15), allow_redirects=False, stream=True) as response:
            if response.status_code != 200:
                raise NotificationError(f"Telegram HTTP {response.status_code}; автоматического повтора нет")
            body = bytearray()
            for chunk in response.iter_content(4096):
                body.extend(chunk)
                if len(body) > 65_536:
                    raise NotificationError("Ответ Telegram превысил лимит")
            data = json.loads(body)
            if not isinstance(data, dict) or data.get("ok") is not True or not isinstance(data.get("result"), dict):
                raise NotificationError("Некорректный ответ Telegram")
            return data["result"]
    except (requests.RequestException, ValueError) as exc:
        # requests включает URL с токеном в исключения: не показываем его и не сохраняем.
        raise NotificationError("Ошибка соединения или ответа Telegram; автоматического повтора нет") from None


def notify_owner(*, total: int, new: int, priority: int) -> None:
    """Проверить личный чат и отправить только агрегированные счётчики, без контактов."""
    token, owner = owner_credentials()
    with requests.Session() as session:
        session.trust_env = False
        chat = _request(session, token, "getChat", {"chat_id": owner})
        if chat.get("type") != "private" or chat.get("id") != owner:
            raise NotificationError("Уведомления разрешены только в указанный личный чат владельца")
        _request(session, token, "sendMessage", {
            "chat_id": owner,
            "text": f"LeadHunter: поиск завершён. Новых записей: {new}. Всего: {total}. "
                    f"Приоритетных для ручной проверки: {priority}. Рейтинг не является вероятностью покупки.",
            "disable_notification": True,
            "protect_content": True,
        })
