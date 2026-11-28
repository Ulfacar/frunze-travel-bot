"""Сверка: доходят ли до базы реплики менеджеров с телефона (только чтение).

Для выборки визовых диалогов берём переписку из Wappi и ищем исходящие (fromMe),
которых нет в нашей базе ни по provider_msg_id, ни по ключу wappi:<id>, ни по тексту.
Печатаем только числа. Ничего не пишет.
"""
import asyncio
import random
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone, timedelta

from sqlalchemy import select, text

from app.channels.wappi import WappiAdapter, message_time
from app.config import settings
from app.integrations.crm.db import ConvMessage, Conversation, get_sessionmaker

SAMPLE = int(sys.argv[1]) if len(sys.argv) > 1 else 40
FROM = datetime(2026, 11, 12, tzinfo=timezone.utc)
TO = datetime(2026, 11, 29, tzinfo=timezone.utc)
BISHKEK = timedelta(hours=6)


def day(ts: int) -> str:
    return (datetime.fromtimestamp(ts, tz=timezone.utc) + BISHKEK).strftime("%m-%d %a")


async def main():
    bot = next(b for b in settings.bots if b.id == "getvisa")
    adapter = WappiAdapter(bot=bot)
    sm = get_sessionmaker()
    async with sm() as s:
        ids = (await s.execute(text(
            "select distinct c.id from conversations c join messages m on m.conversation_id=c.id "
            "where c.bot_id='getvisa' and m.sender='client' and m.created_at between :a and :b"),
            {"a": FROM, "b": TO})).scalars().all()
    random.Random(29).shuffle(ids)
    ids = ids[:SAMPLE]
    stats = Counter()
    missing_by_day = Counter()
    present_by_day = Counter()
    reason = Counter()
    convs_with_missing = 0
    for cid in ids:
        async with sm() as s:
            conv = await s.get(Conversation, cid)
            rows = (await s.execute(select(ConvMessage).where(ConvMessage.conversation_id == cid))).scalars().all()
        known_ids = {r.provider_msg_id for r in rows if r.provider_msg_id}
        known_ids |= {r.idempotency_key.split("wappi:", 1)[1] for r in rows
                      if r.idempotency_key and r.idempotency_key.startswith("wappi:")}
        known_text = {(r.text or "").strip(): r.sender for r in rows if r.sender in ("bot", "manager")}
        id_sender = {r.provider_msg_id: r.sender for r in rows if r.provider_msg_id}
        id_sender.update({r.idempotency_key.split("wappi:", 1)[1]: r.sender for r in rows
                          if r.idempotency_key and r.idempotency_key.startswith("wappi:")})
        client_times = sorted(int(r.created_at.timestamp()) for r in rows if r.sender == "client" and r.created_at)
        phone = (conv.phone or conv.user_id or "").split(":")[-1]
        try:
            raw = await adapter.fetch_chat_messages(phone)
        except Exception as e:  # noqa: BLE001
            stats["wappi_error"] += 1
            continue
        stats["convs"] += 1
        had = False
        for m in raw:
            if not (m.get("fromMe") or m.get("from_me") or m.get("is_me")):
                continue
            ts = message_time(m)
            if ts < int(FROM.timestamp()) or ts > int(TO.timestamp()):
                continue
            mid = str(m.get("id") or "")
            body = str(m.get("body") or "").strip()
            is_text = m.get("type") == "chat"
            if mid in known_ids or (is_text and body in known_text):
                who = id_sender.get(mid) or known_text.get(body, "?")
                present_by_day[(day(ts), who)] += 1
                stats["out_present_" + who] += 1
                continue
            stats["out_missing"] += 1
            missing_by_day[day(ts)] += 1
            had = True
            if not is_text:
                reason["не текст (медиа/документ/голос) — синк берёт только текст"] += 1
            elif any(t > ts for t in client_times):
                reason["клиент написал ПОСЛЕ — синк берёт только новее последнего сообщения"] += 1
            elif conv.stage not in ("manager", "manager_handoff"):
                reason[f"стадия «{conv.stage}» — синк смотрит только стадии у человека"] += 1
            else:
                reason["прочее (последним клиент, стадия у человека — синк ещё не дошёл?)"] += 1
        convs_with_missing += had
    print("выборка диалогов:", len(ids), dict(stats))
    print("диалогов, где есть пропущенные исходящие:", convs_with_missing)
    print("причины пропуска:")
    for k, v in reason.most_common():
        print(f"  {v:4d}  {k}")
    print("по дням:")
    print("  день        бот  менеджер  нет_в_базе")
    days = sorted(set(missing_by_day) | {d for d, _ in present_by_day})
    for d in days:
        print(f"  {d}  {present_by_day[(d, 'bot')]:4d}  {present_by_day[(d, 'manager')]:8d}  {missing_by_day[d]:10d}")


asyncio.run(main())
