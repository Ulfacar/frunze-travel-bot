"""Read-only признаки для M3; ни сумм, ни расчёта бизнес-метрик."""
from sqlalchemy import select

from app.domain.models import EntryApplication, Product, ServiceCase, ServicePayment
from app.domain.permissions import Actor
from app.domain.service_authz import can_view_case
from app.integrations.panel.reports import ReportDataPresence


async def load_report_data_presence(session, *, actor: Actor,
                                    direction: str | None) -> ReportDataPresence:
    # EXISTS отличает наличие записи от суммы/действительности оплаты. Даже если
    # запись позже исправлена, утверждать, что оплаты вообще не вносились, нельзя.
    # Заявки — EntryApplication, не туровые попытки бронирования BookingAttempt.
    payments = select(ServicePayment.id).where(
        ServicePayment.case_id == ServiceCase.id,
        ServicePayment.kind == "payment").exists()
    applications = select(EntryApplication.id).where(
        EntryApplication.case_id == ServiceCase.id).exists()
    query = select(ServiceCase.owner_login, Product.direction, payments, applications).join(
        Product, Product.id == ServiceCase.product_id)
    if direction:
        query = query.where(Product.direction == direction)
    # Без лимита cases_for_owner: чужие/новые дела не должны вытеснять видимое.
    rows = await session.execute(query)
    has_cases = has_payments = has_applications = False
    for owner, case_direction, paid, applied in rows:
        if not can_view_case(actor, direction=case_direction, owner_login=owner):
            continue
        has_cases = True
        has_payments |= bool(paid)
        has_applications |= bool(applied)
    return ReportDataPresence(has_cases, has_payments, has_applications)
