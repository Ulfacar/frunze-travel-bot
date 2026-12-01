"""Дефекты бота Дили 01.12.2026: проговорка служебной заметки и группа 10-12 человек."""
import asyncio
from unittest.mock import AsyncMock

from app.agent import runner
from app.core import flags
from app.core.state import DialogState
from app.integrations.tourvisor import client as tv

GROUP_ARGS = {"destination": "Вьетнам", "region": "Фукуок", "dates": "15-22 декабря",
              "nights": "7", "tourists": "10-12"}


def _found(**kw):
    return tv.TourSearch(["Отель 4*, 7 ночей, 1000$"], 1, "ok", "Бишкек", **kw)


def _state():
    return DialogState(user_id="frunze_tours_dilya:996700000001", funnel="tours",
                       bot_id="frunze_tours_dilya")


def _search(monkeypatch, flag_on, fail_over_max=True, **extra):
    flags.reset()
    asyncio.run(flags.set_flag("tours_group_search_enabled", flag_on))
    calls = []

    async def fake(params):
        calls.append(dict(params))
        if fail_over_max and tv._parse_tourists(params.get("tourists", ""))[0] > tv.MAX_ADULTS:
            raise tv.TourVisorError("adults - bad format.")
        return _found()

    monkeypatch.setattr(runner._tourvisor, "search_detailed", fake)
    state = _state()
    out = asyncio.run(runner._tours_exec_tool("search_tours", {**GROUP_ARGS, **extra}, state,
                                              AsyncMock()))
    return out, calls, state


def test_max_adults_matches_tourvisor_probe():
    # Проба 01.12.2026 на живом API: 8 взрослых — requestid, 9 — «adults - bad format».
    assert tv.MAX_ADULTS == 8
    assert tv._parse_tourists("10-12")[0] == 10


def test_flag_off_keeps_old_behaviour(monkeypatch):
    out, calls, _ = _search(monkeypatch, False)
    assert "временно недоступен" in out
    assert calls[0]["tourists"] == "10-12"


def test_flag_on_group_is_searched_for_two_and_said_aloud(monkeypatch):
    out, calls, state = _search(monkeypatch, True)
    assert calls[0]["tourists"] == "2 взрослых"
    assert state.qualification["tourists"] == "10-12"  # анкета хранит слова клиента
    assert calls[0]["region"] == "Фукуок" and calls[0]["dates"] == "15-22 декабря"
    assert "временно недоступен" not in out
    assert "10 взрослых" in out and "ДВОИХ" in out and "менеджер" in out


def test_flag_on_small_group_untouched(monkeypatch):
    flags.reset()
    asyncio.run(flags.set_flag("tours_group_search_enabled", True))
    seen = []

    async def fake(params):
        seen.append(dict(params))
        return _found()

    monkeypatch.setattr(runner._tourvisor, "search_detailed", fake)
    out = asyncio.run(runner._tours_exec_tool(
        "search_tours", {**GROUP_ARGS, "tourists": "3 взрослых"}, _state(), AsyncMock()))
    assert seen[0]["tourists"] == "3 взрослых"
    assert "ДВОИХ" not in out


def test_group_budget_is_not_compared_and_kids_are_named(monkeypatch):
    out, calls, _ = _search(monkeypatch, True, budget="30000$ на всех",
                            tourists="9 взрослых и 3 детей", children_ages="5, 7, 9")
    assert calls[0]["budget"] == "" and calls[0]["children_ages"] == ""
    assert "бюджет клиента с ними не сравнивался" in out
    assert "Дети (3)" in out


def test_group_gets_no_cards_or_offer_page(monkeypatch):
    """Карточки и /t/<id> показали бы цену за двоих как цену группы."""
    async def on(key, default):
        return True if key in ("tours_group_search_enabled", "tours_cards_enabled") else default

    async def fake(params):
        return _found()

    monkeypatch.setattr(runner.flags, "get_flag", on)
    monkeypatch.setattr(runner._tourvisor, "search_detailed", fake)
    state = _state()
    out = asyncio.run(runner._tours_exec_tool("search_tours", dict(GROUP_ARGS), state,
                                              AsyncMock()))
    assert not state.pending_tour_cards and not state.pending_offer_url
    assert "ДВОИХ" in out


class _Block:
    type = "text"

    def __init__(self, text):
        self.text = text


class _Resp:
    stop_reason = "end_turn"
    usage = None

    def __init__(self, text):
        self.content = [_Block(text)]


def _first_messages(monkeypatch, bot_id):
    fake = AsyncMock()
    fake.messages.create = AsyncMock(return_value=_Resp("Хорошо 🙂"))
    monkeypatch.setattr(runner, "client", lambda: fake)
    state = DialogState(user_id=f"{bot_id}:996700000002", funnel="tours", bot_id=bot_id)
    asyncio.run(runner.run_tours_turn(state, "Хорошо"))
    return fake.messages.create.await_args.kwargs["messages"]


def test_per_bot_shield_key_shields_only_that_bot(monkeypatch):
    """Прод 01.12: стоял только `service_notes_shield_enabled:frunze_tours` и не работал."""
    asyncio.run(flags.set_flag("service_notes_shield_enabled:frunze_tours", True))
    shielded = _first_messages(monkeypatch, "frunze_tours")
    assert "НЕ СООБЩЕНИЕ КЛИЕНТА" in shielded[0]["content"]
    assert shielded[1]["role"] == "assistant"
    other = _first_messages(monkeypatch, "frunze_tours_dilya")
    assert other[0]["content"].startswith("[Служебная заметка")


def test_global_shield_key_still_covers_every_bot(monkeypatch):
    asyncio.run(flags.set_flag("service_notes_shield_enabled", True))
    for bot in ("frunze_tours_dilya", ""):
        assert "НЕ СООБЩЕНИЕ КЛИЕНТА" in _first_messages(monkeypatch, bot)[0]["content"]
