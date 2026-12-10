"""Договоры, оплаты и задолженность для отчётов — только чтение (ночь 11.12.2026).

Закрывает три пункта списка Медины, которые отчёт до сих пор честно писал как
«не считается»: заключённые договоры, фактически полученные оплаты, задолженности.

Правила, ради которых модуль отдельный, а не строчка в `reports.compute_reports`:

* Арифметика остатка — ТОЛЬКО `service_money.balance_from_rows`, та же, что в карточке
  дела. Второй расчёт неизбежно разошёлся бы с карточкой, и руководитель увидел бы
  разные долги в двух местах.
* Видимость — `can_view_case`, как у карточки: менеджер видит в отчёте ровно те дела,
  которые может открыть.
* Деньги не складываются через валюты: итоги — по валюте договора. Курс здесь не
  выдумывается; платёж в чужой валюте без курса в остаток не входит (это уже решено
  в `balance_from_rows`) и помечается «нужен человек».
* Неизвестная сумма договора — не ноль: такие дела считаются отдельно.
* Что считать ПРОДАЖЕЙ, здесь не решается (Гриша 09.12: предоплата; решение 14.10:
  полная оплата — в коде флаг `sale_by_full_payment_enabled`). Отчёт показывает факты:
  подписано, оплачено, должны.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select

from app.domain.calendar_tasks import bishkek_now
from app.domain.models import ContactIdentity, Product, ServiceCase, ServicePayment
from app.domain.permissions import Actor
from app.domain.service_authz import can_view_case
from app.domain.service_money import CENT, balance_from_rows

WINDOWS = (("день", 1), ("неделя", 7), ("месяц", 30))
ZERO = Decimal("0.00")
# asyncpg принимает не больше 32 767 параметров в запросе: IN(...) режем пачками.
BATCH = 1000


@dataclass
class CurrencyTotals:
    agreed: Decimal = ZERO        # сумма подписанных договоров с известной суммой
    paid: Decimal = ZERO          # зачтённые оплаты минус фактические возвраты
    paid_no_amount: Decimal = ZERO  # из них — по договорам, где сумма уточняется
    debt: Decimal = ZERO          # сумма положительных остатков


@dataclass(frozen=True)
class Debtor:
    case_id: int
    phone: str
    owner: str
    direction: str
    currency: str
    agreed: Decimal
    paid: Decimal
    outstanding: Decimal
    signed_local: datetime | None   # дата подписи по Бишкеку — как в карточке дела


@dataclass
class MoneyReport:
    signed: dict[str, int] = field(default_factory=dict)        # окно → подписано договоров
    signed_total: int = 0
    with_payment: int = 0                                       # подписанные, где есть оплата
    amount_unknown: int = 0                                     # подписаны, сумма уточняется
    needs_attention: int = 0                                    # чужая валюта, переплата, возвраты
    totals: dict[str, CurrencyTotals] = field(default_factory=dict)
    debtors: list[Debtor] = field(default_factory=list)


def _chunks(values):
    values = list(values)
    for start in range(0, len(values), BATCH):
        yield values[start:start + BATCH]


def _aware(value):
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


async def load_money_report(session, *, actor: Actor, direction: str | None,
                            now: datetime | None = None) -> MoneyReport:
    now = _aware(now) or datetime.now(timezone.utc)
    query = (select(ServiceCase, Product.direction)
             .join(Product, Product.id == ServiceCase.product_id)
             .where(ServiceCase.signed_at.is_not(None)))
    if direction:
        query = query.where(Product.direction == direction)
    cases = [(case, case_direction)
             for case, case_direction in (await session.execute(query)).all()
             if can_view_case(actor, direction=case_direction, owner_login=case.owner_login)]

    report = MoneyReport(signed={label: 0 for label, _ in WINDOWS})
    if not cases:
        return report

    ids = [case.id for case, _ in cases]
    ledger: dict[int, list] = {i: [] for i in ids}
    for chunk in _chunks(ids):
        for row in (await session.execute(
                select(ServicePayment).where(ServicePayment.case_id.in_(chunk))
                .order_by(ServicePayment.id))).scalars():
            ledger[row.case_id].append(row)
    for rows in ledger.values():
        rows.sort(key=lambda row: row.id)
    phones: dict[int, str] = {}
    contact_ids = sorted({case.contact_id for case, _ in cases})
    for chunk in _chunks(contact_ids):
        for contact_id, value in (await session.execute(
                select(ContactIdentity.contact_id, ContactIdentity.normalized_value)
                .where(ContactIdentity.contact_id.in_(chunk),
                       ContactIdentity.identity_type == "phone")
                .order_by(ContactIdentity.id))).all():
            phones.setdefault(contact_id, value)

    for case, case_direction in cases:
        report.signed_total += 1
        signed_at = _aware(case.signed_at)
        for label, days in WINDOWS:
            # Дата из будущего (ошибка ввода) в прошедшие окна не попадает.
            if signed_at is not None and now - timedelta(days=days) <= signed_at <= now:
                report.signed[label] += 1
        balance = balance_from_rows(case, ledger[case.id])
        if balance.paid > 0:  # аннулированная оплата сюда не попадает — считает balance
            report.with_payment += 1
        if balance.needs_attention:
            report.needs_attention += 1
        if not balance.currency:
            # Без валюты договора оплата не зачитывается (balance_from_rows) — её
            # видно в «нужен человек», а здесь не к чему прибавить.
            report.amount_unknown += 1
            continue
        totals = report.totals.setdefault(balance.currency, CurrencyTotals())
        net_paid = (balance.paid - balance.refunded).quantize(CENT)
        totals.paid += net_paid
        if balance.agreed is None:
            # Сумма уточняется: полученные деньги считаем, долг — неизвестен, не ноль.
            report.amount_unknown += 1
            totals.paid_no_amount += net_paid
            continue
        totals.agreed += balance.agreed
        outstanding = balance.outstanding
        if outstanding is not None and outstanding > 0:
            totals.debt += outstanding
            report.debtors.append(Debtor(
                case_id=case.id, phone=phones.get(case.contact_id, ""),
                owner=case.owner_login or "", direction=case_direction or "",
                currency=balance.currency, agreed=balance.agreed, paid=net_paid,
                outstanding=outstanding,
                signed_local=bishkek_now(signed_at) if signed_at else None))

    report.debtors.sort(key=lambda d: (d.currency, -d.outstanding, d.case_id))
    return report
