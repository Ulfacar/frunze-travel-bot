"""CRM продаж: «Сегодня» на изолированном PostgreSQL (схема из миграций) — те же сценарии."""
import asyncio

import pytest

from tests import test_crm_sales_today as cases
from tests.test_crm_sales_service_postgres import pg_sm  # noqa: F401
from tests.test_entry_process_postgres import template  # noqa: F401


@pytest.mark.parametrize("scenario", cases.SCENARIOS, ids=lambda f: f.__name__)
def test_today_pg(pg_sm, scenario):  # noqa: F811
    asyncio.run(scenario(pg_sm))
