"""Отчёты без полной истории (03.12.2026): облегчённый загрузчик даёт ТЕ ЖЕ цифры.

Только синтетика. Боевое равенство проверяется отдельно, сравнением двух загрузчиков
на проде (запись в ai/STATE.md).
"""
import asyncio
from datetime import datetime, timedelta, timezone

from app.integrations.panel.reports import compute_reports
from app.integrations.panel.store import ConversationView, MemoryConversationStore, MessageView

NOW = datetime(2026, 12, 3, 9, 0, tzinfo=timezone.utc)


def _store():
    store = MemoryConversationStore()
    plan = [  # (user_id, funnel, owner, outcome, сообщения: дни назад)
        ("getvisa:1", "visa", "medina", "won", [40, 2]),
        ("getvisa:2", "visa", "eliza", "lost", [5, 4, 1]),
        ("getvisa:3", "visa", "", "", [0]),
        ("frunze_tours:4", "tours", "ademi", "", [10]),
        ("frunze_tours:5", "tours", "", "", []),            # без сообщений — даты нет
        ("getvisa:6", "visa", "medina", "", [3]),
    ]
    for uid, funnel, owner, outcome, days in plan:
        store._conv[uid] = ConversationView(
            user_id=uid, bot_id=uid.split(":")[0], funnel=funnel, assigned_to=owner,
            outcome=outcome, source="ad" if uid.endswith("1") else "",
            messages=[MessageView(sender="client", text="тест", created_at=NOW - timedelta(days=d))
                      for d in days])
    store._conv["getvisa:7"] = ConversationView(user_id="getvisa:7", funnel="visa", archived=True,
        messages=[MessageView(sender="client", text="тест", created_at=NOW)])
    return store


def test_light_loader_gives_same_report():
    store = _store()
    full = asyncio.run(store.all_conversations())
    light = asyncio.run(store.all_conversations_for_reports())
    for direction in (None, "visa", "tours"):
        assert compute_reports(light, [], now=NOW, direction=direction) == \
            compute_reports(full, [], now=NOW, direction=direction)


def test_light_loader_carries_first_message_not_history():
    light = {c.user_id: c for c in asyncio.run(_store().all_conversations_for_reports())}
    assert light["getvisa:2"].first_message_at == NOW - timedelta(days=5)
    assert light["frunze_tours:5"].first_message_at is None
    assert all(not c.messages for c in light.values())
    assert "getvisa:7" not in light                          # архив, как в полной загрузке


def test_mixed_naive_and_aware_dates():
    store = _store()
    store._conv["getvisa:2"].messages[0].created_at = (NOW - timedelta(days=6)).replace(tzinfo=None)
    full = asyncio.run(store.all_conversations())
    light = asyncio.run(store.all_conversations_for_reports())
    assert compute_reports(light, [], now=NOW) == compute_reports(full, [], now=NOW)


def test_new_leads_counted_from_first_message():
    light = asyncio.run(_store().all_conversations_for_reports())
    report = compute_reports(light, [], now=NOW, direction="visa")
    assert report == compute_reports(asyncio.run(_store().all_conversations()), [],
                                     now=NOW, direction="visa")
