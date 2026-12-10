"""Печатный договор: настоящий HTTP и доменная SQLite, только синтетические данные."""
import asyncio
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import event, select

import app.admin.router as ar
from app.config import Settings
from app.core import flags
from app.domain import precontract_cases, service_cases
from app.domain.models import DomainBase, Product
from app.domain.service_authz import SYSTEM_ACTOR
from app.domain.services import ContactService
from app.integrations.panel import store
from tests.test_admin_contracts import env as contract_env
from tests.test_admin_workday import Rendered, _login

FLAG = "contract_print_enabled"
COMPANY = {
    "name": "Синтетическая компания", "inn": "SYN-INN-001",
    "address": "Тестовый адрес", "bank": "Тестовый банк",
    "account": "SYN-ACCOUNT-001", "director": "Тестовый директор",
}


@pytest.fixture
def env(contract_env, monkeypatch):
    sm, conv, ids, client = contract_env
    monkeypatch.setattr(ar.settings, FLAG, False, raising=False)
    monkeypatch.setattr(ar.settings, "manager_sees_direction_cases_enabled", False)
    ar._look_cache["at"] = 0.0
    for key in COMPANY:
        monkeypatch.setattr(ar.settings, "contract_company_" + key, "", raising=False)

    def create(*, direction="tours", amount="1234.50", unsigned=False, channel="whatsapp"):
        conv.funnel = direction
        conv.assigned_to = "medina" if direction == "visa" else "ademi"
        store._memory_store._conv.pop(conv.user_id)
        conv.channel = channel
        if channel == "telegram":
            conv.phone = "123456789"
        conv.bot_id = "getvisa" if direction == "visa" else "frunze_tours"
        conv.user_id = f"{conv.bot_id}:{conv.phone}"
        store._memory_store._conv[conv.user_id] = conv

        async def seed():
            async with sm() as session:
                contact = await ContactService.find_or_create_by_identity(
                    session, "telegram" if channel == "telegram" else "phone",
                    conv.phone if channel == "telegram" else "+" + conv.phone)
                product = await session.get(Product, ids["visa" if direction == "visa" else "tour"])
                product.name = "Визовое сопровождение: Италия" if direction == "visa" else "Тур в Турцию"
                if unsigned:
                    opened = await precontract_cases.open_preliminary(
                        session, contact_id=contact.id, product_id=product.id,
                        workflow_version_id=product.current_version_id,
                        owner_login=conv.assigned_to, by=SYSTEM_ACTOR,
                        request_key="SYN-PRINT-OPEN", direction=direction)
                    case_id = opened["case_id"]
                else:
                    case = await service_cases.sign_contract(
                        session, contact_id=contact.id, product_id=product.id,
                        owner_login=conv.assigned_to, by=SYSTEM_ACTOR,
                        reference="SYN-PRINT-001", signed_at=datetime(2026, 12, 8, 21, 30, tzinfo=timezone.utc),
                        amount=Decimal(amount) if amount is not None else None,
                        currency="KGS" if amount is not None else "",
                        amount_unknown_reason="Ожидаем расчёт" if amount is None else "",
                        idempotency_key="SYN-PRINT-SIGNED")
                    case_id = case.id
                await session.commit()
                return case_id
        return f"/admin/case/{asyncio.run(seed())}"

    yield dict(sm=sm, client=client, conv=conv, create=create)
    ar._look_cache["at"] = 0.0
    client.close()


def enable():
    asyncio.run(flags.set_flag(FLAG, True))


def snapshot(sm):
    async def read():
        async with sm() as session:
            return {name: (await session.execute(select(table))).all()
                    for name, table in DomainBase.metadata.tables.items()}
    return asyncio.run(read())


def test_settings_defaults_and_runtime_registration(monkeypatch):
    for suffix in ("ENABLED", *("COMPANY_" + k.upper() for k in COMPANY)):
        monkeypatch.delenv("CONTRACT_PRINT_ENABLED" if suffix == "ENABLED" else "CONTRACT_" + suffix, raising=False)
    settings = Settings(_env_file=None)
    assert settings.contract_print_enabled is False
    assert all(getattr(settings, "contract_company_" + key) == "" for key in COMPANY)
    spec = ar.FEATURE_FLAGS[FLAG]
    assert spec["title"] and spec["desc"]
    for key, value in COMPANY.items():
        monkeypatch.setenv("CONTRACT_COMPANY_" + key.upper(), value)
    settings = Settings(_env_file=None)
    assert all(getattr(settings, "contract_company_" + k) == v for k, v in COMPANY.items())


def test_off_hides_route_and_link_including_runtime_override(env, monkeypatch):
    card = env["create"]()
    for setting in (False, True):
        monkeypatch.setattr(ar.settings, FLAG, setting)
        if setting:
            asyncio.run(flags.set_flag(FLAG, False))
        assert env["client"].get(card + "/contract/print").status_code == 404
        page = env["client"].get(card)
        assert page.status_code == 200 and "Договор для печати" not in page.text


@pytest.mark.parametrize("direction,owner", [("visa", "medina"), ("tours", "ademi")])
def test_on_prints_saved_values_payment_terms_and_link(env, monkeypatch, direction, owner):
    card = env["create"](direction=direction)
    for key, value in COMPANY.items():
        monkeypatch.setattr(ar.settings, "contract_company_" + key, value)
    enable()
    with closing(_login(owner)) as client:
        page = client.get(card)
        assert page.status_code == 200
        assert Rendered(page.text).by_attr("href", card + "/contract/print")
        response = client.get(card + "/contract/print")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    for value in ("SYN-PRINT-001", "1234.50 KGS", "09.12.2026", "Бишкек",
                  "Тестовый клиент", ar._phone_human(env["conv"].phone), *COMPANY.values()):
        assert value in response.text
    if direction == "visa":
        assert "Визовое сопровождение: Италия" in response.text
        assert "предоплата, полная оплата после выдачи всех документов" in response.text
        assert "Гарантий выдачи визы Исполнитель не даёт" in response.text
        assert "решение принимает консульство/департамент" in response.text
        assert "предоплата 40%" not in response.text
    else:
        assert "Тур в Турцию" in response.text and "предоплата 40%" in response.text
        assert "Гарантий выдачи визы" not in response.text


def test_empty_details_are_visible_and_paper_fields_remain_blank(env, monkeypatch):
    card = env["create"]()
    monkeypatch.setattr(ar.settings, "contract_company_name", "  ")
    enable()
    response = env["client"].get(card + "/contract/print")
    assert response.status_code == 200
    assert response.text.count("[реквизит не задан]") == 6
    for value in ("Паспорт", "Кем выдан", "Дата выдачи", "Подпись Исполнителя", "Подпись Заказчика",
                  "@page", "size: A4", "@media print", "window.print()", "Печать / сохранить в PDF"):
        assert value in response.text


@pytest.mark.parametrize("unsigned", [False, True])
def test_repeated_get_never_writes_even_without_reference(env, unsigned):
    card = env["create"](direction="visa", unsigned=unsigned)
    enable()
    before = snapshot(env["sm"])
    writes = []
    def record(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().split()[0].upper() not in {"SELECT", "PRAGMA"}:
            writes.append(statement)
    engine = env["sm"].kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        with closing(_login("medina")) as client:
            for _ in range(2):
                response = client.get(card + "/contract/print")
                assert response.status_code == 200
                if unsigned:
                    assert "№ ____" in response.text and "не подписан" in response.text
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert writes == []
    assert snapshot(env["sm"]) == before


def test_unknown_amount_prints_reason_not_conversation_sale(env):
    card = env["create"](amount=None)
    enable()
    response = env["client"].get(card + "/contract/print")
    assert response.status_code == 200
    assert "сумма уточняется: Ожидаем расчёт" in response.text
    assert "999" not in response.text  # старое sale_amount переписки не является договором


@pytest.mark.parametrize("login", ["aisina", "medina"])
def test_foreign_case_matches_card_404(env, login):
    card = env["create"]()
    enable()
    with closing(_login(login)) as client:
        assert client.get(card).status_code == 404
        assert client.get(card + "/contract/print").status_code == 404


def test_team_read_permission_and_write_flag_match_card(env, monkeypatch):
    card = env["create"]()
    enable()
    asyncio.run(flags.set_flag("manager_sees_direction_cases_enabled", True))
    monkeypatch.setattr(ar.settings, "service_cases_enabled", False)
    with closing(_login("aisina")) as client:
        assert client.get(card).status_code == 200
        assert client.get(card + "/contract/print").status_code == 200


def test_missing_case_and_workday_disabled_return_404(env, monkeypatch):
    card = env["create"]()
    enable()
    assert env["client"].get("/admin/case/999999/contract/print").status_code == 404
    asyncio.run(flags.set_flag("admin_workday_enabled", False))
    monkeypatch.setitem(ar._look_cache, "at", 0.0)
    assert env["client"].get(card).status_code == 404
    assert env["client"].get(card + "/contract/print").status_code == 404


def test_untrusted_company_and_client_text_is_escaped(env, monkeypatch):
    card = env["create"]()
    env["conv"].qualification["name"] = "<script>SYN-client</script>"
    monkeypatch.setattr(ar.settings, "contract_company_name", "<script>SYN-company</script>")
    enable()
    response = env["client"].get(card + "/contract/print")
    assert response.status_code == 200
    assert "<script>SYN-" not in response.text
    assert "&lt;script&gt;SYN-client" in response.text
    assert "&lt;script&gt;SYN-company" in response.text


def test_telegram_name_is_printed_but_id_is_not_a_phone(env):
    card = env["create"](channel="telegram")
    enable()
    response = env["client"].get(card + "/contract/print")
    assert response.status_code == 200
    assert "Тестовый клиент" in response.text
    assert "123456789" not in response.text


def test_missing_contact_details_do_not_use_unrelated_conversation(env):
    card = env["create"]()
    store._memory_store._conv.clear()
    enable()
    response = env["client"].get(card + "/contract/print")
    assert response.status_code == 200
    assert "Тестовый клиент" not in response.text
    assert ar._phone_human(env["conv"].phone) in response.text


def test_read_failure_does_not_produce_printable_incomplete_contract(env, monkeypatch):
    card = env["create"]()
    enable()
    def unavailable():
        raise RuntimeError("synthetic private database details")
    monkeypatch.setattr(ar, "_domain_sessionmaker", unavailable)
    response = env["client"].get(card + "/contract/print")
    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"
    assert "временно недоступен" in response.text
    assert "synthetic private" not in response.text and "window.print" not in response.text


def test_known_customer_name_survives_empty_legacy_funnel(env):
    card = env["create"]()
    env["conv"].funnel = ""
    enable()
    response = env["client"].get(card + "/contract/print")
    assert response.status_code == 200 and "Тестовый клиент" in response.text


def test_phone_contact_does_not_take_name_from_same_digits_telegram_id(env):
    card = env["create"]()
    wrong = store.ConversationView(user_id="frunze_tours:" + env["conv"].phone,
        phone=env["conv"].phone, channel="telegram", bot_id="frunze_tours", funnel="tours",
        qualification={"name": "Чужой Telegram-клиент"})
    store._memory_store._conv.clear()
    store._memory_store._conv[wrong.user_id] = wrong
    enable()
    response = env["client"].get(card + "/contract/print")
    assert response.status_code == 200
    assert "Чужой Telegram-клиент" not in response.text


def test_flag_read_failure_closes_print_and_hides_link(env, monkeypatch):
    card = env["create"]()
    enable()
    original = flags.get_flag
    async def broken(key, default):
        if key == FLAG:
            raise RuntimeError("synthetic flag store unavailable")
        return await original(key, default)
    monkeypatch.setattr(flags, "get_flag", broken)
    assert env["client"].get(card + "/contract/print").status_code == 404
    page = env["client"].get(card)
    assert page.status_code == 200 and "Договор для печати" not in page.text
