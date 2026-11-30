"""Третий туровый номер (+996551660009, Диля) — 30.11.2026.

Новый бот обязан быть туровым везде, где боты перечислены поимённо: иначе его клиенты
не видны ни одному туровику, а авторизация считает направление пустым.
"""
from app.core import live_authz, sale_check, stt_metrics
from app.core.manager_scope import BOT_SCOPE_BY_MANAGER, bot_scope_for, conversation_in_scope

BOT = "frunze_tours_dilya"


def test_dilya_sees_her_number_and_not_visas():
    scope = bot_scope_for({"login": "dilya", "name": "Диля"})
    assert conversation_in_scope(BOT, f"{BOT}:996700000001", scope)
    assert not conversation_in_scope("getvisa", "getvisa:996700000001", scope)
    assert not conversation_in_scope("frunze_tours", "frunze_tours:996700000001", scope)


def test_owner_and_leadership_see_the_new_number():
    for login in ("daulet", "даулет"):
        assert BOT in BOT_SCOPE_BY_MANAGER[login], login


def test_visa_managers_do_not_see_it():
    for login in ("medina", "eliza", "grisha", "marsel"):
        assert BOT not in BOT_SCOPE_BY_MANAGER[login], login


def test_the_new_bot_is_tours():
    # Реестр на проде — из BOTS в prod.env (scenario=tours); здесь — запасная привязка.
    assert live_authz._FALLBACK_DIRECTIONS[BOT] == "tours"


def test_our_own_numbers_are_not_clients():
    for n in ("996554660009", "996551660009"):
        assert n in sale_check.OWN_NUMBERS


def test_voice_report_names_the_bot():
    assert stt_metrics._BOT_NAMES[BOT] == "Диля"
