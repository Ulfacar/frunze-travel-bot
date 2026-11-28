"""Помощник CRM, этап 1 «спроси систему» — только чтение.

ТЗ: docs/task-crm-assistant-stage1.md. Менеджер спрашивает обычным языком, помощник
отвечает данными панели и ссылкой на экран. Ничего не меняет, клиенту не пишет.

Доступ: рантайм-тумблер `assistant_enabled` (общий) И `assistant_enabled:<логин>`
(пилот по людям). Полный админ видит помощника при общем тумблере — для проверки.
"""
from __future__ import annotations

import time

FLAG = "assistant_enabled"
_TTL = 30.0
_cache: dict[str, tuple[float, bool]] = {}


async def allowed(manager: dict | None) -> bool:
    """Можно ли этому человеку открыть помощника. Сбой чтения флага → нет."""
    if not manager:
        return False
    login = str(manager.get("login") or "").strip().lower()
    if not login:
        return False
    now = time.monotonic()
    hit = _cache.get(login)
    if hit and now - hit[0] < _TTL:
        return hit[1]
    try:
        from app.admin.router import _manager_bot_scope
        from app.config import settings
        from app.core import flags
        on = await flags.get_flag(FLAG, settings.assistant_enabled)
        if on and _manager_bot_scope(manager) is not None:
            on = await flags.get_flag(f"{FLAG}:{login}", False)
    except Exception:  # noqa: BLE001 — помощник не должен ронять панель
        on = False
    _cache[login] = (now, bool(on))
    return bool(on)


def reset_cache() -> None:
    _cache.clear()
