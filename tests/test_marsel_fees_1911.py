"""Ответы Марселя: цена e-Visa в КР (09.12.2026, заменила 13.11) и деловая США 600$.

09.12.2026 Марсель на встрече: «52 это консульский, 102 это с нашими услугами … экспресс
155 госпошлина, цена продажи 210, два рабочих дня»; «бизнес-виза: 1 месяц 120, 2 месяца 155,
3 месяца 188; быстрая 260, 297, 381»; «однократная» (туристическая), «мульти» (деловая);
«для узбеков 5500, в сомах … бизнес-виза на 90 дней, срочное, мульти; рабочую узбекам не
делаем»; «гарантию не даём, решает департамент, мы отвечаем за подачу», деньги не
возвращаются. Источник: docs/sources/2026-12/marsel-otvety-2026-12-09.md.

Оба изменения — цена клиенту, поэтому главный предмет проверки здесь не новые ответы,
а то, что при ВЫКЛЮЧЕННЫХ флагах бот говорит ровно то же, что до 19.11.2026.

Суммы в тесте переписаны из сообщения Марселя, а не из кода: «турист виза-52 … 155;
Бизнес виза 1 месяц стандарт-52 … 155$, 2 месяца стандарт-78$-срочная виза-232$,
3 месяца стандарт-93$ срочная виза-279$», «стандарт рас-е 5 раб дней», «срочное рас-е
2 рабочих дня», «туризм 250 доларов деловая 600 долларов».

Путь — настоящий: `run_kg_entry_turn` и `run_visa_turn` с фейковой моделью и
`Orchestrator.handle` для выездного прайса. Живой моделью не мерилось.
"""
import asyncio
from unittest.mock import AsyncMock

import pytest

import app.agent.runner as runner
import app.config
from app.channels.base import Message
from app.core import flags
from app.core.state import DialogState
from app.core.visa_pricing import visa_price_reply
from app.knowledge.entry_fees import (FEES, REPLY_EN, REPLY_RU, UZ_REPLY_EN, UZ_REPLY_RU,
                                      entry_fee_reply)

BOT = "getvisa"
USA_BEFORE = ("По США: сопровождение 250$, консульский сбор 185$ с человека оплачивается "
              "отдельно. Итоговую сумму по типу визы и записи подтвердит менеджер.")


@pytest.fixture(autouse=True)
def clean_flags():
    flags.reset()
    yield
    flags.reset()


class FakeBlock:
    def __init__(self, text):
        self.type, self.text, self.name, self.input, self.id = "text", text, None, {}, None

    def model_dump(self):
        return {"type": "text", "text": self.text}


class FakeResp:
    def __init__(self, text):
        self.stop_reason, self.content, self.usage = "end_turn", [FakeBlock(text)], None


def _fake_model(monkeypatch, text="Уточню у специалиста."):
    fake = AsyncMock()
    fake.messages.create = AsyncMock(return_value=FakeResp(text))
    monkeypatch.setattr(runner, "client", lambda: fake)
    return fake


def _entry_state():
    s = DialogState(user_id=f"{BOT}:996700000077", funnel="visa", bot_id=BOT)
    s.qualification["entry_mode"] = "kg_entry"
    s.qualification["kg_entry"] = {}
    return s


# --- A. Таблица сборов — дословно из сообщения Марселя --------------------------

def test_fee_table_matches_the_message():
    assert FEES == (("tourist", 1, 102, 210), ("business", 1, 120, 260),
                    ("business", 2, 155, 297), ("business", 3, 188, 381))


@pytest.mark.parametrize("reply", [REPLY_RU, REPLY_EN])
def test_reply_carries_every_confirmed_sum_and_nothing_else(reply):
    import re
    sums = sorted({int(a or b) for a, b in re.findall(r"\$(\d+)|(\d+)\$", reply)})
    assert sums == [102, 120, 155, 188, 210, 260, 297, 381]
    # Госпошлина (52/78/93/155-сбор) клиенту как цена больше не называется: 52 — сбор,
    # клиент платит 102. 155 остаётся только как цена деловой на 2 месяца.
    for foreign in ("52$", "$52", "78$", "$78", "93$", "$93", "232", "279", "50$", "$50"):
        assert foreign not in reply


def test_reply_names_entry_count_as_marsel_said():
    """09.12: туристическая — однократная, деловая — многократная."""
    assert "туристическая на 30 дней (однократная)" in REPLY_RU
    assert "Деловая (многократная)" in REPLY_RU
    assert "(single entry)" in REPLY_EN and "Business (multiple entry)" in REPLY_EN


@pytest.mark.parametrize("reply", [REPLY_RU, UZ_REPLY_RU])
def test_reply_carries_no_guarantee_and_no_refund(reply):
    assert "Гарантий выдачи визы мы не даём" in reply
    assert "оплата не возвращается" in reply


@pytest.mark.parametrize("line", [
    "Сколько стоит виза?",
    "А сколько стоит виза?",
    "сколько стоит бизнес-виза?",
    "Сколько стоит виза в Кыргызстан?",
])
def test_uzbek_by_dialogue_record_gets_5500_som(line):
    """Гражданство УЗ записано в анкете движком въезда + голый вопрос о цене (решение 11.12)."""
    reply = entry_fee_reply(line, "UZB")
    assert reply == UZ_REPLY_RU
    assert "5500 сом" in reply and "90 дней" in reply and "$" not in reply


def test_uzbek_by_dialogue_record_in_english():
    assert entry_fee_reply("how much is the visa?", "UZB") == UZ_REPLY_EN


@pytest.mark.parametrize("line,stored", [
    # Гражданство только в тексте — суммы нет, ход идёт обычным путём.
    ("я из Узбекистана, сколько стоит виза?", None),
    ("Гражданин Узбекистана, какая цена визы", None),
    ("how much is the visa, I am from Uzbekistan", None),
    ("сколько стоит виза в Узбекистан", None),
    ("сколько стоит виза для узбеков", None),
    ("сколько стоит рабочая виза для узбеков", None),
    ("я узбек, сколько стоит виза в Турцию", None),
    ("how much is a visa to Uzbekistan", None),
    # При записанном UZB — всё, что не голый вопрос о цене.
    ("Сколько стоит виза для мамы?", "UZB"),
    ("сколько стоит виза в Узбекистан", "UZB"),
])
def test_uzbek_doubt_goes_to_the_normal_path(line, stored):
    assert entry_fee_reply(line, stored) is None


def test_reply_does_not_tell_a_visa_free_citizen_to_pay():
    assert REPLY_RU.startswith("Если по вашему гражданству виза нужна")
    assert REPLY_EN.startswith("If your citizenship requires a visa")


# --- B. Когда сбор называется, а когда нет --------------------------------------

@pytest.mark.parametrize("line", [
    "Сколько стоит виза в Кыргызстан?",
    "сколько будет стоить туристическая виза",
    "какая цена деловой визы на 2 месяца?",
    "Какой сбор за электронную визу?",
    "стоимость визы для гражданина Индии",
])
def test_price_of_a_visa_is_answered_in_russian(line):
    assert entry_fee_reply(line) == REPLY_RU


@pytest.mark.parametrize("line", [
    "How much is a visa to Kyrgyzstan?",
    "what is the e-visa fee for a tourist",
    "business visa cost for 3 months please",
])
def test_price_of_a_visa_is_answered_in_english(line):
    assert entry_fee_reply(line) == REPLY_EN


@pytest.mark.parametrize("line", [
    "",
    "виза",
    "Сколько дней можно находиться по визе?",          # срок, не цена
    "сколько делается виза?",                           # срок, не цена
    "стоит ли мне получать визу заранее?",             # «стоит» не о деньгах
    "какой сбор документов нужен для визы?",           # сбор — не деньги
    "Сколько стоит?",                                   # виза не названа
    "Сколько стоит рабочая виза?",                      # сумм по рабочим нет
    "сколько стоит виза и разрешение на работу",
    "сколько стоит студенческая виза",
    "какой штраф за просрочку визы, сколько стоит",
    "сколько стоит продление визы",
    "сколько стоит транзитная виза",
    "how much is the fine for overstaying my visa",
    "how much is a work visa",
    "how much is a visa extension",
    # Находки ревью 19.11: липкий въездной режим и вопрос про ДРУГУЮ страну.
    "how much is visa to Turkey",
    "price of visa to Dubai",
    "how much is a US visa",
    "сколько стоит виза в Турцию",
    # Срок вне таблицы, вопрос за другого человека.
    "сколько стоит годовая виза",
    "сколько стоит виза на 6 месяцев",
    "сколько стоит виза за ребёнка",
    "how much is a visa for my wife",
    "how much is a multiple entry visa for 6 months",
    # Кыргызский и опечатки не распознаём — ход идёт обычным путём, без сумм.
    "виза канча турат?",
    "визанын баасы канча",
    "сколко стоит виза",
])
def test_everything_outside_the_table_is_left_to_the_normal_path(line):
    assert entry_fee_reply(line) is None


# --- C. Въездная ветка: настоящий путь через run_kg_entry_turn ------------------

def test_flag_off_the_entry_turn_goes_to_the_model_and_names_no_sum(monkeypatch):
    fake = _fake_model(monkeypatch)
    state = _entry_state()
    reply = asyncio.run(runner.run_kg_entry_turn(state, "Сколько стоит виза в Кыргызстан?"))
    assert fake.messages.create.await_count == 1, "при OFF ход обязан идти в модель"
    assert reply is not None and "$" not in reply


def test_flag_on_the_entry_turn_answers_from_the_table_without_the_model(monkeypatch):
    fake = _fake_model(monkeypatch)
    state = _entry_state()

    async def go():
        await flags.set_flag(f"kg_entry_fees_reply_enabled:{BOT}", True)
        return await runner.run_kg_entry_turn(state, "Сколько стоит виза в Кыргызстан?")

    assert asyncio.run(go()) == REPLY_RU
    assert fake.messages.create.await_count == 0
    assert state.history[-2:] == [
        {"role": "user", "content": "Сколько стоит виза в Кыргызстан?"},
        {"role": "assistant", "content": REPLY_RU}]


def test_flag_on_for_another_bot_does_not_leak(monkeypatch):
    fake = _fake_model(monkeypatch)
    state = _entry_state()

    async def go():
        await flags.set_flag("kg_entry_fees_reply_enabled:getvisa_tg", True)
        return await runner.run_kg_entry_turn(state, "Сколько стоит виза в Кыргызстан?")

    reply = asyncio.run(go())
    assert fake.messages.create.await_count == 1 and "$" not in (reply or "")


def test_flag_on_out_of_scope_question_still_goes_to_the_model(monkeypatch):
    fake = _fake_model(monkeypatch)
    state = _entry_state()

    async def go():
        await flags.set_flag(f"kg_entry_fees_reply_enabled:{BOT}", True)
        return await runner.run_kg_entry_turn(state, "Сколько стоит рабочая виза?")

    reply = asyncio.run(go())
    assert fake.messages.create.await_count == 1 and "$" not in (reply or "")


def test_flag_on_intercepted_dialogue_stays_silent(monkeypatch):
    fake = _fake_model(monkeypatch)
    state = _entry_state()
    state.intercepted = True

    async def go():
        await flags.set_flag(f"kg_entry_fees_reply_enabled:{BOT}", True)
        return await runner.run_kg_entry_turn(state, "Сколько стоит виза в Кыргызстан?")

    assert asyncio.run(go()) is None
    assert fake.messages.create.await_count == 0


def test_model_still_cannot_name_a_sum_in_the_entry_branch(monkeypatch):
    """Флаг открывает таблицу, а не ремень: сумму от модели валидатор по-прежнему режет."""
    _fake_model(monkeypatch, "Виза стоит 52$ и ещё 100$ за наши услуги.")
    state = _entry_state()

    async def go():
        await flags.set_flag(f"kg_entry_fees_reply_enabled:{BOT}", True)
        return await runner.run_kg_entry_turn(state, "А что по деньгам в итоге выйдет?")

    reply = asyncio.run(go())
    assert "$" not in reply
    from app.agent.entry_guards import SAFE_PRICE_REPLY
    assert SAFE_PRICE_REPLY in reply, "заменой должен быть ответ ремня, а не пустота"


def test_follow_up_after_the_table_cannot_make_the_model_repeat_a_sum(monkeypatch):
    """Суммы остаются в истории, но повторить их модель не может: ремень прежний.

    «А срочная сколько?» без слова «виза» в таблицу не попадает и идёт в модель. Даже
    верное «155$» от модели режется — клиент получит «уточнит специалист». Это цена
    того, что ремень не ослаблен; поведение закреплено, чтобы не изменилось молча.
    """
    _fake_model(monkeypatch, "Срочная обойдётся в 155$.")
    state = _entry_state()

    async def go():
        await flags.set_flag(f"kg_entry_fees_reply_enabled:{BOT}", True)
        first = await runner.run_kg_entry_turn(state, "Сколько стоит виза в Кыргызстан?")
        second = await runner.run_kg_entry_turn(state, "А срочная сколько?")
        return first, second

    first, second = asyncio.run(go())
    assert first == REPLY_RU
    assert "$" not in second


# --- D. США: деловая поездка 600$ ------------------------------------------------

@pytest.mark.parametrize("line", [
    "Сколько стоит виза в США?",
    "Сколько стоит деловая виза в США?",
    "цена бизнес визы в америку",
])
def test_usa_reply_is_unchanged_without_the_flag(line):
    assert visa_price_reply(line) == USA_BEFORE


@pytest.mark.parametrize("line", [
    "Сколько стоит деловая виза в США?",
    "цена бизнес визы в америку",
    "еду на конференцию в Штаты, сколько стоит виза",
    "сколько стоит виза B1 в США",
])
def test_usa_business_purpose_gets_600(line):
    reply = visa_price_reply(line, usa_business=True)
    assert "600$" in reply and "185$" in reply and "250$" not in reply


@pytest.mark.parametrize("line", [
    # Находки ревью 19.11: отрицание и туристические слова рядом с деловым маркером.
    "сколько стоит виза в США для туризма, не бизнес",
    "цена визы в США, у меня нет бизнеса, еду отдыхать",
    "сколько стоит виза в США на выставку и потом отдых",
    "США виза цена B1/B2",
    "цена визы в США: бизнес или туризм?",
])
def test_usa_doubtful_purpose_gets_both_rates_never_600_alone(line):
    reply = visa_price_reply(line, usa_business=True)
    assert "250$" in reply and "600$" in reply


def test_usa_without_a_purpose_gets_both_rates():
    reply = visa_price_reply("Сколько стоит виза в США?", usa_business=True)
    assert "250$" in reply and "600$" in reply and "185$" in reply


@pytest.mark.parametrize("line,marks", [
    ("Цена шенген визы?", ("100€", "90€", "30€")),
    ("сколько стоит деловая виза в Китай", ("300$",)),
    ("сколько стоит бизнес виза в Канаду", ("300$",)),
])
def test_other_countries_do_not_change_with_the_flag(line, marks):
    assert visa_price_reply(line, usa_business=True) == visa_price_reply(line)
    assert "600" not in visa_price_reply(line, usa_business=True)
    for mark in marks:
        assert mark in visa_price_reply(line)


def test_non_price_message_is_still_not_captured_with_the_flag():
    assert visa_price_reply("Хочу деловую визу в США", usa_business=True) is None


def _visa_state():
    return DialogState(user_id=f"{BOT}:996700000078", funnel="visa", bot_id=BOT)


def test_run_visa_turn_reads_the_flag(monkeypatch):
    _fake_model(monkeypatch)
    line = "Сколько стоит деловая виза в США?"

    async def go(on):
        flags.reset()
        if on:
            await flags.set_flag("visa_usa_business_price_enabled", True)
        return await runner.run_visa_turn(_visa_state(), line)

    assert asyncio.run(go(False)) == USA_BEFORE
    assert "600$" in asyncio.run(go(True))


def test_model_gets_the_usa_note_only_with_the_flag(monkeypatch):
    line = "Расскажите про деловую поездку в Штаты"     # не вопрос о цене → идёт в модель

    async def go(on):
        flags.reset()
        fake = _fake_model(monkeypatch)
        if on:
            await flags.set_flag("visa_usa_business_price_enabled", True)
        await runner.run_visa_turn(_visa_state(), line)
        sent = fake.messages.create.await_args.kwargs
        return str(sent["messages"]), sent["system"]

    off_messages, off_system = asyncio.run(go(False))
    on_messages, on_system = asyncio.run(go(True))
    assert "600$" not in off_messages
    assert "600$" in on_messages
    assert on_system == off_system, "системный промпт от флага зависеть не должен: кэш"


def test_usa_note_is_not_attached_when_usa_was_never_mentioned(monkeypatch):
    fake = _fake_model(monkeypatch)

    async def go():
        await flags.set_flag("visa_usa_business_price_enabled", True)
        await runner.run_visa_turn(_visa_state(), "Хочу деловую визу в Канаду")
        return str(fake.messages.create.await_args.kwargs["messages"])

    assert "600$" not in asyncio.run(go())


def test_entry_branch_never_gets_the_usa_note(monkeypatch):
    fake = _fake_model(monkeypatch)

    async def go():
        await flags.set_flag("visa_usa_business_price_enabled", True)
        await runner.run_kg_entry_turn(_entry_state(), "Я из Индии, хочу приехать туристом")
        return str(fake.messages.create.await_args.kwargs["messages"])

    assert "600$" not in asyncio.run(go())


def test_orchestrator_quotes_600_only_with_the_flag(monkeypatch):
    """Прайс стреляет в оркестраторе раньше воронки — проверяем именно этот вызов."""
    from app.config import BotConfig
    from app.core.orchestrator import Orchestrator

    class Collect:
        channel = "telegram"

        def __init__(self):
            self.sent = []

        async def parse(self, raw):
            raise NotImplementedError

        async def send(self, chat_id, text, **kw):
            self.sent.append(text)
            return "1"

    async def go(on, uid):
        flags.reset()
        await flags.set_flag("bots_enabled", True)
        await flags.set_flag("night_mode_enabled", False)
        if on:
            await flags.set_flag("visa_usa_business_price_enabled", True)
        monkeypatch.setattr(app.config.settings, "openrouter_api_key", "", raising=False)
        channel = Collect()
        orch = Orchestrator(channel=channel, bot=BotConfig(id=BOT, scenario="visa"))
        user = f"{BOT}:{uid}"
        await orch.handle(Message(channel="telegram", user_id=user, chat_id=user,
                                  text="Сколько стоит деловая виза в США?"))
        return "\n".join(channel.sent)

    off = asyncio.run(go(False, "996700000081"))
    on = asyncio.run(go(True, "996700000082"))
    assert "250$" in off and "600" not in off
    assert "600$" in on and "250$" not in on


def test_both_flags_default_off():
    assert app.config.settings.kg_entry_fees_reply_enabled is False
    assert app.config.settings.visa_usa_business_price_enabled is False


# --- Находки ревью Codex 11.12 -------------------------------------------------

@pytest.mark.parametrize("line", [
    "Сколько будет стоить виза и ваши услуги?",
    "сколько стоит многократная виза",
    "Сколько стоит деловая многократная виза на 2 месяца?",
])
def test_confirmed_since_0912_services_and_entry_count_are_answered(line):
    """09.12 цена уже с нашим оформлением, кратность названа — это больше не сомнение."""
    assert entry_fee_reply(line) == REPLY_RU


@pytest.mark.parametrize("line", [
    "Я не гражданин Узбекистана, сколько стоит виза?",
    "Я узбек, сколько стоит виза в Узбекистан?",
])
def test_negation_and_uzbekistan_as_destination_name_no_sum(line):
    assert entry_fee_reply(line) is None


def test_other_stored_citizenship_gets_the_dollar_table():
    assert entry_fee_reply("Сколько стоит виза?", "IND") == REPLY_RU


def test_stored_uzbek_asking_about_another_citizenship_is_doubt():
    assert entry_fee_reply("а для гражданина Индии сколько стоит виза?", "UZB") is None


def test_entry_turn_passes_the_stored_citizenship(monkeypatch):
    """Настоящий путь: гражданство из анкеты доходит до таблицы."""
    monkeypatch.setattr(app.config.settings, "kg_entry_fees_reply_enabled", True)
    _fake_model(monkeypatch, "не должен вызываться")
    state = _entry_state()
    state.qualification["kg_entry"]["citizenship_iso3"] = "UZB"
    assert asyncio.run(runner.run_kg_entry_turn(state, "Сколько стоит виза?")) == UZ_REPLY_RU


@pytest.mark.parametrize("line,stored", [
    ("Я не из Узбекистана, сколько стоит виза в Кыргызстан?", "UZB"),
    ("У меня нет узбекского паспорта, сколько стоит виза в Кыргызстан?", None),
    ("А для индийца сколько стоит виза в Кыргызстан?", "UZB"),
    ("How much is an Uzbekistan visa?", "UZB"),
    ("А гражданину Индии сколько стоит виза?", "UZB"),
    ("Я узбек, сколько стоит виза на въезд в Республику Узбекистан?", None),
    ("I am Uzbek. How much is a visa? I don\u2019t have Uzbek citizenship.", None),
])
def test_review_rounds_any_doubt_names_no_uzbek_price(line, stored):
    """Ревью Codex 11.12, круги 2–3: любое сомнение — без суммы, вопрос специалисту."""
    assert entry_fee_reply(line, stored) is None


# --- Ревью Codex 11.12, четвёртый круг -----------------------------------------

@pytest.mark.parametrize("line", [
    "Сколько стоит виза в Индию?",
    "How much is a visa to Thailand?",
    "сколько стоит виза в Египет?",
    "Сколько стоит виза для въезда в Индию?",
])
def test_question_about_another_destination_gets_no_kyrgyz_price(line):
    assert entry_fee_reply(line) is None


@pytest.mark.parametrize("raw", ["не UZB", "не Узбекистан", "not Uzbek", "без гражданства"])
def test_negated_citizenship_is_not_stored_as_a_country(raw):
    """Нормализатор срезал отрицание: «не UZB» записывалось как UZB → ложные 5500 сом."""
    state = _entry_state()
    asyncio.run(runner._kg_entry_exec_tool("kg_entry_facts", {"citizenship": raw}, state, None))
    assert state.qualification["kg_entry"].get("citizenship_iso3") is None


def test_plain_uzbek_citizenship_is_still_stored():
    state = _entry_state()
    asyncio.run(runner._kg_entry_exec_tool("kg_entry_facts", {"citizenship": "Узбекистан"},
                                           state, None))
    assert state.qualification["kg_entry"].get("citizenship_iso3") == "UZB"


@pytest.mark.parametrize("line", [
    "Сколько стоит виза в Республику Кыргызстан?",
    "How much is a visa to the Republic of Kyrgyzstan?",
    "Сколько стоит виза для въезда в Кыргызстан?",
])
def test_kyrgyzstan_named_in_full_still_gets_the_table(line):
    assert entry_fee_reply(line) in (REPLY_RU, REPLY_EN)
