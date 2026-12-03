"""Объяснимый предварительный приоритет; никакой сети или AI."""

import hashlib
import json

from leadhunter.models import utc_now
from leadhunter.config import DEFAULT_PRIORITY_THRESHOLD

RULE_VERSION = 1


def input_fingerprint(business: dict) -> str:
    """Связать оценку с конкретным снимком каталога и проверки сайта."""
    keys = ("category", "website", "phone", "email", "field_sources_json",
            "check_id", "bot_status", "booking_status", "check_complete",
            "outcome", "check_evidence", "check_pages")
    payload = {key: business.get(key) for key in keys}
    payload["rule_version"] = RULE_VERSION
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def score_business(business: dict, threshold: int = DEFAULT_PRIORITY_THRESHOLD) -> dict:
    """Начислить баллы только за подтверждённые входы; вернуть основания."""
    if isinstance(threshold, bool) or not isinstance(threshold, int) or not 0 <= threshold <= 100:
        raise ValueError("Порог приоритета должен быть целым числом от 0 до 100")
    reasons = []
    complete = bool(business.get("check_complete")) and business.get("outcome") == "complete"
    evidence = json.loads(business.get("check_evidence") or "[]")
    pages = business.get("check_pages") or ""
    checked_at = business.get("checked_at")

    def add(rule: str, points: int, description: str, source: str, when: str) -> None:
        reasons.append(dict(rule=rule, points=points, description=description,
                            source_url=source, checked_at=when))

    for key, points, label in (("booking_status", 25, "Онлайн-запись"), ("bot_status", 20, "Telegram-бот")):
        if complete and pages and business.get(key) == "not_detected":
            add(key + "_not_detected", points, label + " не обнаружен(а) на проверенных страницах",
                pages, checked_at)
    # Контакт из каталога сам по себе не подтверждает принадлежность общему каналу.
    # Баллы даёт явная ссылка с деловым контекстом на проверенном сайте.
    for kind, points, label in (("business_contact", 20, "Общий деловой контакт на официальном сайте"),
                                ("multiple_staff", 15, "На сайте явно указано несколько мастеров")):
        proof = next((item for item in evidence if item.get("kind") == kind
                      and item.get("page_url") and item.get("checked_at") and item.get("rule")), None)
        if proof:
            add(kind, points, label, proof["page_url"], proof["checked_at"])
    if complete and pages:
        add("official_website", 10, "Официальный сайт разрешён и проверен", pages, checked_at)
    sources = json.loads(business.get("field_sources_json") or "{}")
    category_source = sources.get("category", {})
    if business.get("category") in {"beauty", "hairdresser"} and category_source.get("source_url") and category_source.get("checked_at"):
        add("appointment_segment", 10, "Категория обычно предполагает предварительную запись",
            category_source["source_url"], category_source["checked_at"])
    insufficient = not complete or not pages or any(
        business.get(key, "unknown") == "unknown" for key in ("bot_status", "booking_status")
    )
    score = sum(reason["points"] for reason in reasons)
    return dict(business_id=business["id"], score=score, score_reasons=reasons,
                scored_at=utc_now(), insufficient_data=bool(insufficient),
                priority_threshold=threshold, input_fingerprint=input_fingerprint(business))
