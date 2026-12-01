"""M3: синтетические данные, без внешних подключений и клиентских сведений."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import Column, Integer, MetaData, String, Table, insert
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.domain.permissions import Actor
from app.integrations.panel.report_data import load_report_data_presence
from app.integrations.panel.reports import BLOCKED, ReportDataPresence, compute_reports


def reasons(data):
    return compute_reports([], data_presence=data)["пока_не_считается"]


def test_zero_cases_preserves_old_explanations():
    assert reasons(ReportDataPresence(False, False, False)) == BLOCKED


def test_one_case_is_not_a_payment_or_application():
    result = reasons(ReportDataPresence(True, False, False))
    assert "ни одного дела" not in " ".join(result.values())
    assert "ещё не считается" in result["contracts"]
    assert "нет записей об оплатах" in result["payments"]
    assert result["visa_outcomes"] == BLOCKED["visa_outcomes"]
    assert "которых нет" not in result["debts"]


def test_presence_never_claims_metrics_are_computed():
    result = reasons(ReportDataPresence(True, True, True))
    for key in ("contracts", "payments", "debts", "visa_outcomes"):
        assert "ещё не считается" in result[key]
    assert result["consultations"] == BLOCKED["consultations"]


def test_failed_load_is_not_zero():
    result = reasons(ReportDataPresence())
    for key in ("contracts", "payments", "debts", "visa_outcomes"):
        assert "Не удалось загрузить" in result[key]
        assert "ошибка" in result[key]
    assert "ни одного дела" not in " ".join(result.values())


def test_omitted_presence_preserves_legacy_result():
    assert reasons(None) == BLOCKED


def load_fixture(*, actor, direction, cases, payments=(), applications=()):
    """Минимальная read-schema: проверяем настоящий SQL и фильтрацию, не запись дел.

    Только колонки, которые читает загрузчик. Создание/валидация услуг проверяются
    отдельно в test_service_cases; здесь нет ни клиентов, ни денежных операций.
    """
    async def run():
        engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
        metadata = MetaData()
        products = Table("products", metadata, Column("id", Integer, primary_key=True),
                         Column("direction", String))
        case_table = Table("service_cases", metadata, Column("id", Integer, primary_key=True),
                           Column("product_id", Integer), Column("owner_login", String))
        payment_table = Table("service_payments", metadata,
                              Column("id", Integer, primary_key=True),
                              Column("case_id", Integer), Column("kind", String))
        application_table = Table("entry_applications", metadata,
                                  Column("id", Integer, primary_key=True),
                                  Column("case_id", Integer))
        try:
            async with engine.begin() as conn:
                await conn.run_sync(metadata.create_all)
                await conn.execute(insert(products), [
                    {"id": 1, "direction": "visa"}, {"id": 2, "direction": "tours"}])
                for table, values in ((case_table, cases), (payment_table, payments),
                                      (application_table, applications)):
                    if values:
                        await conn.execute(insert(table), list(values))
            async with async_sessionmaker(engine)() as session:
                return await load_report_data_presence(session, actor=actor, direction=direction)
        finally:
            await engine.dispose()
    return asyncio.run(run())


MANAGER = Actor(manager_id="test_manager", allowed_directions=frozenset({"visa"}))
ADMIN = Actor(manager_id="test_admin", is_full_admin=True)


@pytest.mark.parametrize("direction", ["visa", "tours", None])
@pytest.mark.parametrize("team_view", [False, True])
def test_foreign_direction_is_never_counted(direction, team_view):
    actor = Actor(manager_id="test_manager", allowed_directions=frozenset({"visa"}),
                  team_view=team_view)
    data = load_fixture(actor=actor, direction=direction,
                        cases=[{"id": 1, "product_id": 2, "owner_login": "test_manager"}],
                        payments=[{"id": 1, "case_id": 1, "kind": "payment"}],
                        applications=[{"id": 1, "case_id": 1}])
    assert data == ReportDataPresence(False, False, False)


@pytest.mark.parametrize("team_view", [False, True])
def test_colleague_presence_follows_existing_team_view(team_view):
    actor = Actor(manager_id="test_manager", allowed_directions=frozenset({"visa"}),
                  team_view=team_view)
    data = load_fixture(actor=actor, direction="visa",
                        cases=[{"id": 1, "product_id": 1, "owner_login": "test_colleague"}],
                        payments=[{"id": 1, "case_id": 1, "kind": "payment"}],
                        applications=[{"id": 1, "case_id": 1}])
    assert data == ReportDataPresence(team_view, team_view, team_view)


@pytest.mark.parametrize("paid,applied", [(False, False), (True, False), (False, True), (True, True)])
def test_independent_presence_is_loaded_from_visible_case(paid, applied):
    data = load_fixture(actor=MANAGER, direction="visa",
                        cases=[{"id": 1, "product_id": 1, "owner_login": " TEST_MANAGER "}],
                        payments=[{"id": 1, "case_id": 1, "kind": "payment"}] if paid else [],
                        applications=[{"id": 1, "case_id": 1}] if applied else [])
    assert data == ReportDataPresence(True, paid, applied)


def test_admin_selected_direction_filters_all_three_sources():
    data = load_fixture(actor=ADMIN, direction="visa",
                        cases=[{"id": 1, "product_id": 1, "owner_login": "test_manager"},
                               {"id": 2, "product_id": 2, "owner_login": "test_colleague"}],
                        payments=[{"id": 1, "case_id": 2, "kind": "payment"}],
                        applications=[{"id": 1, "case_id": 2}])
    assert data == ReportDataPresence(True, False, False)


def test_empty_database_is_zero_not_error():
    assert load_fixture(actor=ADMIN, direction="visa", cases=[]) == ReportDataPresence(False, False, False)


def test_visible_case_is_not_lost_after_two_hundred_foreign_cases():
    cases = [{"id": 1, "product_id": 1, "owner_login": "test_manager"}]
    cases += [{"id": i, "product_id": 1, "owner_login": "test_colleague"}
              for i in range(2, 203)]
    data = load_fixture(actor=MANAGER, direction="visa", cases=cases,
                        payments=[{"id": 1, "case_id": 1, "kind": "payment"}])
    assert data == ReportDataPresence(True, True, False)


def test_refund_record_is_not_payment_presence():
    data = load_fixture(actor=MANAGER, direction="visa",
                        cases=[{"id": 1, "product_id": 1, "owner_login": "test_manager"}],
                        payments=[{"id": 1, "case_id": 1, "kind": "refund_due"}])
    assert data == ReportDataPresence(True, False, False)


@pytest.mark.parametrize("enabled,data,fails", [
    (False, ReportDataPresence(True, True, True), False),
    (True, ReportDataPresence(False, False, False), False),
    (True, ReportDataPresence(True, False, False), False),
    (True, None, True),
])
def test_route_passes_presence_only_with_flag(monkeypatch, enabled, data, fails):
    from app.admin import router as ar
    from app.core import live_authz
    from app.domain.calendar_tasks import CalendarTaskService
    from app.integrations.panel import report_data

    flags = AsyncMock(side_effect=lambda key: key == "panel_reports_enabled" or enabled)
    monkeypatch.setattr(ar, "_media_flag", flags)
    monkeypatch.setattr(ar, "_manager_bot_scope", lambda manager: {"getvisa"})
    monkeypatch.setattr(ar, "get_conversation_store",
                        lambda: SimpleNamespace(all_conversations=AsyncMock(return_value=[])))
    session = AsyncMock()
    session.__aenter__.return_value = session
    factory = Mock(return_value=session)
    monkeypatch.setattr(ar, "_domain_sessionmaker", lambda: factory)
    monkeypatch.setattr(CalendarTaskService, "list_all", AsyncMock(return_value=[]))
    actor_loader = AsyncMock(return_value=MANAGER)
    monkeypatch.setattr(live_authz, "actor_for_request", actor_loader)
    loader = AsyncMock(return_value=data, side_effect=RuntimeError("synthetic failure") if fails else None)
    monkeypatch.setattr(report_data, "load_report_data_presence", loader)
    render = Mock(side_effect=lambda request, template, context, **kwargs: context)
    monkeypatch.setattr(ar.templates, "TemplateResponse", render)

    context = asyncio.run(ar.reports(SimpleNamespace(), direction="tours",
                                    manager={"login": "test_manager"}))
    result = context["r"]["пока_не_считается"]
    if not enabled:
        assert result == BLOCKED
        loader.assert_not_awaited()
        actor_loader.assert_not_awaited()
        assert factory.call_count == 1  # Только прежняя загрузка задач.
    else:
        loader.assert_awaited_once_with(session, actor=MANAGER, direction="visa")
        if fails:
            assert "ошибка загрузки" in result["contracts"]
            assert "synthetic failure" not in " ".join(result.values())
        elif data.cases:
            assert "ни одного дела" not in " ".join(result.values())
            assert "ещё не считается" in result["contracts"]
        else:
            assert result == BLOCKED


def test_flag_defaults_off_and_is_registered():
    from app.config import Settings
    from app.admin.router import FEATURE_FLAGS
    assert Settings.model_fields["reports_data_aware_enabled"].default is False
    assert "reports_data_aware_enabled" in FEATURE_FLAGS
