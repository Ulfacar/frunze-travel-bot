"""CRM продаж: вкладка «Сегодня» (screens.md §2) — часть без денег и без сопровождения.

Отдаёт: плитки (пул, контакты на сегодня, просроченные), пул (старые сверху, «ждёт N мин»,
красный после 15 минут), «Связаться сегодня» (по времени, просроченные помечены), «Нет времени
следующего контакта», «Касания» (клиент замолчал: на сегодня и просроченные) и «Дни рождения клиентов».

Не отдаёт (ждут своих шагов): план офиса, возвраты и остатки к оплате (деньги, шаг 3), шаги
сопровождения (после продажи), готовые тексты касаний и поздравления (шаблонов в спеке нет).

Видимость — как у доски: менеджер видит пул и свои заявки, учредитель и админ — все.
Границы дня — по Бишкеку (UTC+6, без летнего времени).
"""
from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.crm_sales import service as S
from app.domain.models import Request, SalesRequest

BISHKEK = timezone(timedelta(hours=6))
log = logging.getLogger(__name__)

_DMY = re.compile(r"^\s*(\d{1,2})[./-](\d{1,2})(?:[./-](\d{2}|\d{4}))?\s*$")
_ISO = re.compile(r"^\s*(\d{4})-(\d{1,2})-(\d{1,2})\s*$")


def birthday_md(value) -> tuple[int, int] | None:
    """День и месяц из свободного поля «День рождения»: ДД.ММ[.ГГГГ], ДД/ММ, ДД-ММ или ГГГГ-ММ-ДД.

    Нераспознанное (и несуществующая дата) — None: такую заявку просто не показываем в блоке.
    """
    if not isinstance(value, str):
        return None
    m = _ISO.match(value)
    if m:
        d, mo = int(m.group(3)), int(m.group(2))
    else:
        m = _DMY.match(value)
        if not m:
            return None
        d, mo = int(m.group(1)), int(m.group(2))
    try:
        date(2000, mo, d)          # високосный год: 29.02 допустимо
    except ValueError:
        return None
    return d, mo


def _is_birthday(md: tuple[int, int], today: date) -> bool:
    d, mo = md
    if (d, mo) == (today.day, today.month):
        return True
    # 29 февраля в невисокосный год поздравляем 28-го
    if (d, mo) == (29, 2) and (today.month, today.day) == (2, 28):
        try:
            date(today.year, 2, 29)
        except ValueError:
            return True
    return False


def _t(value: str | None) -> datetime:
    """Ключ сортировки по моменту времени, а не по строке (смещения в ISO могут различаться)."""
    return datetime.fromisoformat(value).astimezone(timezone.utc) if value else datetime.min.replace(tzinfo=timezone.utc)


def _row(sr: SalesRequest, **extra) -> dict:
    f = sr.fields or {}
    return {"ft": sr.ft_number, "product": sr.product, "stage": sr.sales_stage, "owner": sr.owner_login,
            "office": sr.owner_office, "name": f.get("name", ""), "destination": f.get("destination", ""),
            **extra}


UPCOMING = timedelta(minutes=15)


async def today(session: AsyncSession, actor: S.SalesActor, *, office: str = "",
                now: datetime | None = None) -> dict:
    now = S._aware(now) or S._now()
    local = now.astimezone(BISHKEK)
    day = local.date()
    day_start = datetime.combine(day, datetime.min.time(), BISHKEK).astimezone(timezone.utc)
    day_end = datetime.combine(day + timedelta(days=1), datetime.min.time(), BISHKEK).astimezone(timezone.utc)

    stmt = (select(SalesRequest, Request.contact_id).join(Request, Request.id == SalesRequest.request_id)
            .where(Request.status != S.REFUSED, Request.closed_at.is_(None), SalesRequest.deleted_at.is_(None)))
    if not actor.full:
        stmt = stmt.where(or_(SalesRequest.owner_login.is_(None), SalesRequest.owner_login == actor.login))
    rows = (await session.execute(stmt.order_by(SalesRequest.request_id))).all()

    pool, contacts, no_contact, touches, birthdays, upcoming = [], [], [], [], [], []
    greeted: set[int] = set()
    for sr, contact_id in rows:
        if sr.owner_login is None:
            entered = S._aware(sr.pool_entered_at) or now
            waited = max(0, int((now - entered).total_seconds() // 60))
            pool.append(_row(sr, pool_entered_at=S._iso(entered), waiting_minutes=waited,
                             late=now - entered > S.POOL_ANSWER, created_by=sr.created_by or ""))
            continue
        # Фильтр офиса относится к заявкам в работе; у заявки в пуле офиса ещё нет.
        if office and sr.owner_office != office:
            continue
        nxt = S._aware(sr.next_contact_at)
        # «Скоро»: для уведомления за 10 минут — через границу суток тоже (контакт в 00:05 виден в 23:55)
        if nxt is not None and now <= nxt < now + UPCOMING:
            upcoming.append(_row(sr, next_contact_at=S._iso(nxt)))
        if nxt is None:
            no_contact.append(_row(sr, stage_entered_at=S._iso(sr.stage_entered_at)))
        elif nxt < day_end:
            contacts.append(_row(sr, next_contact_at=S._iso(nxt), overdue=nxt < now))
        for t in (sr.touches if isinstance(sr.touches, list) else []):
            try:
                if t.get("done") is not None:
                    continue
                due = S._aware(datetime.fromisoformat(t["due"]))
                n, title = int(t["n"]), str(t["title"])
            except (AttributeError, KeyError, TypeError, ValueError):
                # Одна битая запись не должна ронять вкладку всем (особенно учредителю).
                log.warning("crm_sales today: skip malformed touch ft=%s", sr.ft_number)
                continue
            if due < day_end:
                touches.append(_row(sr, n=n, title=title, due=S._iso(due), overdue=due < now))
        md = birthday_md((sr.fields or {}).get("birthday"))
        if md and _is_birthday(md, day) and contact_id not in greeted:
            greeted.add(contact_id)       # у клиента может быть несколько заявок — поздравить один раз
            birthdays.append(_row(sr, birthday=(sr.fields or {}).get("birthday")))

    pool.sort(key=lambda x: (_t(x["pool_entered_at"]), x["ft"]))
    contacts.sort(key=lambda x: (_t(x["next_contact_at"]), x["ft"]))
    touches.sort(key=lambda x: (_t(x["due"]), x["ft"], x["n"]))
    no_contact.sort(key=lambda x: (_t(x["stage_entered_at"]), x["ft"]))
    upcoming.sort(key=lambda x: (_t(x["next_contact_at"]), x["ft"]))
    return {
        "date": day.isoformat(), "now": S._iso(now), "upcoming": upcoming,
        "tiles": {"pool": len(pool), "pool_late": any(x["late"] for x in pool),
                  # «на сегодня» — весь бишкекский день (утренний просроченный тоже); «просрочено» —
                  # всё раньше «сейчас», включая прошлые дни. Ревью Codex 15.12, P2.
                  "contacts_today": sum(1 for x in contacts if _t(x["next_contact_at"]) >= day_start),
                  "contacts_overdue": sum(1 for x in contacts if x["overdue"]), "touches": len(touches)},
        "pool": pool, "contacts": contacts, "no_next_contact": no_contact, "touches": touches,
        "birthdays": birthdays,
    }
