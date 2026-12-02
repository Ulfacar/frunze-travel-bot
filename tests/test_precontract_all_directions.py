"""K1: synthetic HTTP -> SQLite; external networking blocked by conftest."""
import asyncio

import pytest

import app.admin.router as ar
from app.core import flags
from app.domain import service_cases
from app.domain.models import Product
from app.domain.service_authz import SYSTEM_ACTOR
from tests.test_admin_contracts import env as contract_env, snapshot, Rendered
from tests.test_admin_precontract import env, inputs, signed_data
from tests.test_admin_workday import _login


@pytest.fixture(autouse=True)
def runtime_flag(monkeypatch):
    state = {'on': False}
    original = flags.get_flag

    async def get_flag(key, default=False):
        if key == 'precontract_all_directions_enabled':
            return state['on']
        return await original(key, default)

    monkeypatch.setattr(flags, 'get_flag', get_flag)
    monkeypatch.setattr(ar.settings, 'precontract_all_directions_enabled', False)
    return state


def direction(env, value):
    env['conv'].funnel = value
    env['conv'].assigned_to = {'visa':'medina', 'tours':'ademi', 'tickets':'admin'}[value]


def opening(env, product):
    data = inputs(env['client'].get(env['url']))

    async def choice():
        async with env['sm']() as session:
            row = await session.get(Product, env['ids'][product])
            return f'{row.id}:{row.current_version_id or 999}'

    data['product_choice'] = asyncio.run(choice())
    return data


@pytest.mark.parametrize('value', ['tours', 'tickets'])
def test_off_nonvisa_get_and_post_are_404(env, value):
    direction(env, value)
    assert env['client'].get(env['url']).status_code == 404
    assert env['client'].post(env['url'], data={}).status_code == 404
    assert not snapshot(env['sm'])['service_cases']


@pytest.mark.parametrize('value,product,on', [('tours','tour',True), ('visa','visa',True), ('visa','visa',False)])
def test_open_sign_same_case_and_retry(env, runtime_flag, value, product, on):
    runtime_flag['on'] = on
    direction(env, value)
    client = env['client']
    page = client.get(env['url'])
    assert ('Это не утверждение типа визы' in page.text) == (value == 'visa')
    data = opening(env, product)
    created = client.post(env['url'], data=data, follow_redirects=False)
    assert created.status_code == 303, created.text
    card = created.headers['location']
    url = card + '/contract'
    assert url in client.get(card).text
    before = snapshot(env['sm'])
    assert before['service_cases'][0]._mapping['signed_at'] is None
    assert not before['calendar_tasks']
    sig = signed_data(env, url)
    saved = client.post(url, data=sig, follow_redirects=False)
    assert saved.status_code == 303, saved.text
    assert saved.headers['location'] == card
    after = snapshot(env['sm'])
    assert len(after['service_cases']) == 1
    assert after['service_cases'][0]._mapping['signed_at'] is not None
    assert after['service_cases'][0]._mapping['contract_reference'] == 'SYN-CONTRACT'
    assert not after['service_payments']
    assert len(after['calendar_tasks']) == 1
    for target, values in ((env['url'], data), (url, sig)):
        assert client.post(target, data=values, follow_redirects=False).status_code == 303
    assert snapshot(env['sm']) == after


def test_visa_manager_cannot_open_tour(env, runtime_flag):
    runtime_flag['on'] = True
    direction(env, 'tours')
    env['conv'].assigned_to = 'medina'
    client = _login('medina')
    try:
        assert client.get(env['url']).status_code == 404
        assert client.post(env['url'], data={}).status_code == 404
    finally:
        client.close()
    assert not snapshot(env['sm'])['service_cases']


@pytest.mark.parametrize('value,product', [('visa','tour'), ('tours','visa')])
def test_cross_direction_product_rejected_even_for_admin(env, runtime_flag, value, product):
    runtime_flag['on'] = True
    direction(env, value)
    before = snapshot(env['sm'])
    response = env['client'].post(env['url'], data=opening(env, product))
    assert response.status_code == 404
    assert snapshot(env['sm']) == before


def test_tickets_without_process_and_unpublished_product(env, runtime_flag):
    runtime_flag['on'] = True
    direction(env, 'tickets')

    async def seed():
        async with env['sm']() as session:
            await service_cases.create_product(session, code='ticket', name='Ticket', direction='tickets', by=SYSTEM_ACTOR)
            await session.commit()

    asyncio.run(seed())
    response = env['client'].get(env['url'])
    assert response.status_code == 422
    assert 'Нет услуг с опубликованным процессом для этого направления' in response.text
    direction(env, 'tours')
    response = env['client'].post(env['url'], data=opening(env, 'draft'))
    assert response.status_code == 422
    assert 'нет опубликованного процесса' in response.text
    assert not snapshot(env['sm'])['service_cases']


def test_flag_disabled_after_opening_blocks_signature_get_and_post(env, runtime_flag):
    runtime_flag['on'] = True
    direction(env, 'tours')
    created = env['client'].post(env['url'], data=opening(env, 'tour'), follow_redirects=False)
    card = created.headers['location']
    url = card + '/contract'
    sig = signed_data(env, url)
    runtime_flag['on'] = False
    before = snapshot(env['sm'])
    assert env['client'].get(url).status_code == 404
    assert env['client'].post(url, data=sig).status_code == 404
    assert url not in env['client'].get(card).text
    assert snapshot(env['sm']) == before


@pytest.mark.parametrize('on,value,visible', [(False,'tours',False), (True,'tours',True), (True,'tickets',True), (False,'visa',True)])
def test_chat_menu_runtime_flag(env, runtime_flag, on, value, visible):
    runtime_flag['on'] = on
    direction(env, value)
    template = ar.templates.get_template('_conversation.html')
    html = template.render(c=env['conv'], manager={'login':'admin'}, chat_redesign=True, workday_on=True, cases_write_on=True,
        precontract_all_directions_on=asyncio.run(ar._media_flag('precontract_all_directions_enabled')),
        tasks=[], quick_replies={}, outcomes={}, lost_reasons={})
    assert ('Открыть карточку до договора' in html) == visible
