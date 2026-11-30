"""Shared manager → bot-scope resolution.

Single source of truth for which bot ids a manager may see. Lives in core so both
the admin panel (`app/admin/router.py`) and scheduler jobs (`calendar_brief`) reuse
the same logic without importing the admin router. `None` means unrestricted (admin).
"""
from __future__ import annotations

BOT_SCOPE_BY_MANAGER: dict[str, set[str]] = {
    "ademi": {"frunze_tours", "frunze_tours_tg"},
    "адеми": {"frunze_tours", "frunze_tours_tg"},
    # Сезим уволилась 07.2026; её WhatsApp-номер (frunze_tours_sezim) ведёт Айсина.
    # Логин sezim оставлен в карте, чтобы старые записи владения не потеряли смысл.
    "sezim": {"frunze_tours_sezim"},
    "сезим": {"frunze_tours_sezim"},
    "aisina": {"frunze_tours_sezim", "frunze_tours_tg"},
    "айсина": {"frunze_tours_sezim", "frunze_tours_tg"},
    # Диля — третий туровый номер +996551660009 (Wappi Frunze-travel3), с 30.11.2026.
    "dilya": {"frunze_tours_dilya", "frunze_tours_tg"},
    "диля": {"frunze_tours_dilya", "frunze_tours_tg"},
    "medina": {"getvisa", "getvisa_tg"},
    "медина": {"getvisa", "getvisa_tg"},
    "eliza": {"getvisa", "getvisa_tg"},
    "элиза": {"getvisa", "getvisa_tg"},
    "getvisa": {"getvisa", "getvisa_tg"},
    # Гриша — заказчик визового направления и ведущий пилота 27.10. Решение Алана 21.10:
    # основной вход у него МЕНЕДЖЕРСКИЙ, чтобы он оценивал ровно то, что видят Медина и
    # Элиза, а не админский экран. Полные права — на отдельной учётке `grisha-admin`.
    "grisha": {"getvisa", "getvisa_tg"},
    "гриша": {"getvisa", "getvisa_tg"},
    # Ответ заказчика 2.4 от 05.11.2026: сводку пилота видят Гриша, Даулет и Марсель.
    # Даулет — владелец бизнеса и заказчик по турам, своего направления виз у него нет.
    "daulet": {"frunze_tours", "frunze_tours_sezim", "frunze_tours_dilya", "frunze_tours_tg"},
    "даулет": {"frunze_tours", "frunze_tours_sezim", "frunze_tours_dilya", "frunze_tours_tg"},
    # Марсель отвечает за кыргызские (въездные) визы вместе с Элизой — уточнение
    # владельца 05.11.2026. Медина ведёт выездные. Маршрутизация лидов по этому
    # разделению — отдельная задача класса B, здесь только доступ к панели.
    "marsel": {"getvisa", "getvisa_tg"},
    "марсель": {"getvisa", "getvisa_tg"},
    # Общий вход руководителей (Гриша, Даулет, Марсель) — их просьба 30.11.2026, решение
    # Алана: видит визы и туры, отвечает клиентам; НЕ полный админ (тумблеров, передачи
    # клиентов, учёток нет — это `grisha-admin`). Личные grisha/daulet/marsel снимаются
    # из MANAGERS в prod.env; строки выше оставлены, как sezim, ради старых записей.
    "rukovodstvo": {"getvisa", "getvisa_tg", "frunze_tours", "frunze_tours_sezim",
                    "frunze_tours_dilya", "frunze_tours_tg"},
    # Служебный вход для автоматических проверок (замеры, сверка экранов после выката).
    # Отдельный логин, чтобы записи в `audit_log` не выглядели как работа живых людей.
    "svc-check": {"getvisa", "getvisa_tg"},
}


def bot_scope_for(manager: dict | None, *, admin_user: str = "", strict: bool = False) -> set[str] | None:
    """Return the set of bot ids visible to this manager; None = unrestricted admin."""
    if not manager:
        return set()
    if manager.get("admin"):
        return None
    login = str(manager.get("login") or "").strip().lower()
    if strict:
        return BOT_SCOPE_BY_MANAGER.get(login) or set()
    name = str(manager.get("name") or "").strip().lower()
    admin_login = str(admin_user or "").strip().lower()
    if login in {"admin", "administrator", admin_login} or "админ" in name:
        return None
    return BOT_SCOPE_BY_MANAGER.get(login) or BOT_SCOPE_BY_MANAGER.get(name) or set()


def conversation_in_scope(bot_id: str, user_id: str, scope: set[str] | None) -> bool:
    """Whether a conversation (bot_id / user_id 'bot:phone') is inside a bot scope."""
    if scope is None:
        return True
    if not scope:
        return False
    return (bot_id or "") in scope or any(
        (user_id or "").startswith(f"{allowed}:") for allowed in scope)
