"""Отчёт «Договоры и деньги» (ночь 11.12.2026): синтетика, номера 99650049xxxx.

Главное, что проверяется: долг в отчёте считается той же арифметикой, что карточка
дела (`balance_from_rows`), видимость — как у карточки, валюты не смешиваются,
неизвестная сумма — не ноль, и при выключенном флаге страница отчётов прежняя.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.domain.models import DomainBase
from app.domain.permissions import Actor
from app.integrations.panel.report_money import load_money_report

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
ADMIN = Actor(manager_id="test_admin", is_full_admin=True)
VISA_MANAGER = Actor(manager_id="test_manager", allowed_directions=frozenset({"visa"}))


def _case(i, *, product=1, owner="test_manager", amount="100.00", currency="USD",
          signed_days_ago=1, signed=True, keep_currency=False):
    return {"id": i, "contact_id": i, "product_id": product, "workflow_version_id": 1,
            "owner_login": owner, "stage": "S1",
            "agreed_amount": Decimal(amount) if amount is not None else None,
            "currency": currency if (amount is not None or keep_currency) else None,
            "amount_unknown_reason": None if amount is not None else "уточняется",
            "signed_at": (NOW - timedelta(days=signed_days_ago)) if signed else None,
            "revision": 1, "created_at": NOW, "updated_at": NOW}


def _pay(i, case_id, amount, *, kind="payment", currency="USD", corrects=None):
    return {"id": i, "case_id": case_id, "kind": kind, "amount": Decimal(amount),
            "currency": currency, "idempotency_key": f"k{i}", "recorded_by": "test_manager",
            "corrects_id": corrects}


def load(cases, payments=(), *, actor=ADMIN, direction=None):
    async def run():
        engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(DomainBase.metadata.create_all)
                t = DomainBase.metadata.tables
                await conn.execute(insert(t["products"]), [
                    {"id": 1, "code": "visa-test", "name": "Виза", "direction": "visa"},
                    {"id": 2, "code": "tour-test", "name": "Тур", "direction": "tours"}])
                ids = [c["id"] for c in cases]
                if ids:
                    await conn.execute(insert(t["contacts"]), [{"id": i} for i in ids])
                    await conn.execute(insert(t["contact_identities"]), [
                        {"contact_id": i, "identity_type": "phone",
                         "normalized_value": f"99650049{i:04d}"} for i in ids])
                    await conn.execute(insert(t["service_cases"]), list(cases))
                if payments:
                    await conn.execute(insert(t["service_payments"]), list(payments))
            async with async_sessionmaker(engine)() as session:
                return await load_money_report(session, actor=actor, direction=direction, now=NOW)
        finally:
            await engine.dispose()
    return asyncio.run(run())


def test_empty_database_is_zero_not_error():
    r = load([])
    assert r.signed_total == 0 and r.totals == {} and r.debtors == []


def test_partial_payment_makes_a_debtor():
    r = load([_case(1, amount="1000.00")], [_pay(1, 1, "400.00")])
    usd = r.totals["USD"]
    assert (usd.agreed, usd.paid, usd.debt) == (Decimal("1000.00"), Decimal("400.00"),
                                                 Decimal("600.00"))
    assert [d.outstanding for d in r.debtors] == [Decimal("600.00")]
    assert r.debtors[0].phone == "996500490001"
    assert r.with_payment == 1


def test_fully_paid_is_not_a_debtor():
    r = load([_case(1, amount="250.00")], [_pay(1, 1, "250.00")])
    assert r.totals["USD"].debt == Decimal("0.00") and r.debtors == []


def test_voided_payment_does_not_count_as_paid():
    """Аннулированная оплата — записи не было: долг полный, «с оплатой» — нет."""
    r = load([_case(1, amount="300.00")],
             [_pay(1, 1, "300.00"), _pay(2, 1, "300.00", kind="void", corrects=1)])
    assert r.totals["USD"].debt == Decimal("300.00")
    assert r.with_payment == 0


def test_currencies_are_never_added_together():
    r = load([_case(1, amount="100.00", currency="USD"),
              _case(2, amount="90.00", currency="EUR")])
    assert set(r.totals) == {"USD", "EUR"}
    assert r.totals["USD"].agreed == Decimal("100.00")
    assert r.totals["EUR"].agreed == Decimal("90.00")


def test_foreign_currency_payment_without_rate_needs_a_human():
    r = load([_case(1, amount="100.00", currency="USD")], [_pay(1, 1, "8700.00", currency="KGS")])
    assert r.totals["USD"].debt == Decimal("100.00")      # не зачтено без курса
    assert r.needs_attention == 1


def test_unknown_amount_is_not_zero():
    r = load([_case(1, amount=None)])
    assert r.amount_unknown == 1 and r.totals == {} and r.debtors == []


def test_unsigned_case_is_not_a_contract():
    r = load([_case(1, signed=False)])
    assert r.signed_total == 0


def test_windows_day_week_month():
    r = load([_case(1, signed_days_ago=0), _case(2, signed_days_ago=5),
              _case(3, signed_days_ago=20), _case(4, signed_days_ago=60)])
    assert r.signed == {"день": 1, "неделя": 2, "месяц": 3}
    assert r.signed_total == 4


def test_manager_sees_only_cases_they_can_open():
    r = load([_case(1, product=1, owner="test_manager"),
              _case(2, product=2, owner="test_manager")],      # туры — чужое направление
             actor=VISA_MANAGER)
    assert r.signed_total == 1


def test_direction_filter():
    r = load([_case(1, product=1), _case(2, product=2)], direction="tours")
    assert r.signed_total == 1


def test_debtors_sorted_by_largest_debt():
    r = load([_case(1, amount="100.00"), _case(2, amount="900.00"), _case(3, amount="500.00")])
    assert [d.case_id for d in r.debtors] == [2, 3, 1]


# --- ревью Codex 11.12: три находки ------------------------------------------------

def test_payment_on_unknown_amount_is_counted_but_debt_is_unknown():
    r = load([_case(1, amount=None, keep_currency=True)], [_pay(1, 1, "50.00")])
    usd = r.totals["USD"]
    assert (usd.paid, usd.paid_no_amount, usd.agreed, usd.debt) == (
        Decimal("50.00"), Decimal("50.00"), Decimal("0.00"), Decimal("0.00"))
    assert r.amount_unknown == 1 and r.debtors == [] and r.with_payment == 1


def test_debtor_date_is_bishkek_like_the_case_card():
    """Подписан 10.12 в 20:00 UTC = 11.12 02:00 по Бишкеку: в отчёте — 11.12."""
    r = load([_case(1, signed_days_ago=0)])
    r2 = load([dict(_case(1), signed_at=datetime(2026, 12, 10, 20, 0, tzinfo=timezone.utc))])
    assert r2.debtors[0].signed_local.strftime("%d.%m.%Y") == "11.12.2026"
    assert r.debtors[0].signed_local is not None


def test_future_signed_date_is_not_in_past_windows():
    r = load([_case(1, signed_days_ago=-30)])
    assert r.signed == {"день": 0, "неделя": 0, "месяц": 0} and r.signed_total == 1


def test_large_sets_are_loaded_in_batches(monkeypatch):
    import app.integrations.panel.report_money as rm
    monkeypatch.setattr(rm, "BATCH", 2)
    cases = [_case(i, amount="100.00") for i in range(1, 6)]
    r = load(cases, [_pay(i, i, "40.00") for i in range(1, 6)])
    assert r.totals["USD"].paid == Decimal("200.00") and len(r.debtors) == 5
    assert {d.phone for d in r.debtors} == {f"99650049{i:04d}" for i in range(1, 6)}


# --- страница отчётов --------------------------------------------------------------

def _reports_page(monkeypatch, *, money_on, money=None, fail=False):
    from fastapi.testclient import TestClient

    import app.admin.router as ar
    import app.main as main

    async def flag(key):
        return {"panel_reports_enabled": True, "reports_money_enabled": money_on}.get(key, False)

    async def convs():
        return []

    monkeypatch.setattr(ar, "_media_flag", flag)
    monkeypatch.setattr(ar, "_reports_conversations", convs)

    import app.integrations.panel.report_money as rm

    async def fake_load(session, **kw):
        if fail:
            raise RuntimeError("db down")
        return money

    monkeypatch.setattr(rm, "load_money_report", fake_load)
    main.app.dependency_overrides[ar.require_admin] = lambda: {"login": "admin", "admin": True}
    try:
        return TestClient(main.app).get("/admin/reports").text
    finally:
        main.app.dependency_overrides.pop(ar.require_admin, None)


def test_flag_off_page_is_unchanged(monkeypatch):
    html = _reports_page(monkeypatch, money_on=False)
    assert "Договоры подписаны" not in html and "Должники" not in html


def test_flag_on_shows_money_and_debtors(monkeypatch):
    money = load([_case(1, amount="1234.50")], [_pay(1, 1, "234.50")])
    html = _reports_page(monkeypatch, money_on=True, money=money)
    assert "Договоры подписаны" in html and "Деньги, USD" in html
    assert "1 234.50" in html and "1 000.00" in html       # Decimal без потерь
    assert "Должники (1)" in html and "/admin/case/1" in html
    assert "Договоры пока не считаются" not in html


def test_load_error_is_shown_not_zero(monkeypatch):
    html = _reports_page(monkeypatch, money_on=True, fail=True)
    assert "ошибка загрузки, а не ноль" in html
