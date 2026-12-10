"""Цена электронной визы в Кыргызстан для клиента — то, что он платит нам, со всем включённым.

Источник (действует): ответы Марселя на встрече 09.12.2026
(`docs/sources/2026-12/marsel-otvety-2026-12-09.md`). Прежняя таблица 13.11.2026 называла
госпошлину с комиссией банка (52 / 155 $) как цену клиенту — это неверно: 52 $ и 155 $ —
сбор, клиенту называется цена с нашими услугами.

    виза                              стандарт (5 р.д.)   срочно (2 р.д.)   кратность
    туристическая 30 дней             102 $               210 $             однократная
    деловая (бизнес) 1 месяц          120 $               260 $             многократная
    деловая 2 месяца                  155 $               297 $             многократная
    деловая 3 месяца                  188 $               381 $             многократная
    граждане Узбекистана: только бизнес-виза 90 дней, срочно, мульти — 5500 сом

Обязательная оговорка (Марсель 09.12): гарантий выдачи нет — решает департамент; мы
отвечаем за подачу; деньги при отказе не возвращаются.

Почему отдельный модуль, а не правка базы знаний. `docs/kb-visa-inbound-v1.1-derived.md`
— конверсия PDF, её sha256 прибит в `app/knowledge/retrieval.py` (`MARKDOWN_HASH`), а на
тексте кусков стоят подписи одобрения. Вписать сюда суммы значило бы сломать поиск и
снять подписи.

Чего здесь НЕТ, и бот этого не говорит (ход идёт обычным путём, сумм не называет):
- рабочей визы и Единого разрешения: 990 $ пошлины + услуги 100–250 $ «по договорённости» —
  цену называет только специалист;
- остальных типов виз (студенческая, транзитная, семейная), продления, штрафов;
- вопросов про другую страну назначения и про Узбекистан как страну назначения.

Модуль ничего не решает про то, НУЖНА ли клиенту виза: это делает движок режима въезда.
Поэтому ответ начинается с оговорки «если виза нужна».
"""
from __future__ import annotations

import re

from app.core.lang import looks_english

CONFIRMED_ON = "2026-12-09"
CONFIRMED_BY = "Марсель"

# (тип, срок в месяцах, стандарт USD, срочно USD) — цена клиенту с нашими услугами
FEES: tuple[tuple[str, int, int, int], ...] = (
    ("tourist", 1, 102, 210),
    ("business", 1, 120, 260),
    ("business", 2, 155, 297),
    ("business", 3, 188, 381),
)
UZ_PRICE_SOM = 5500
STANDARD_WORKING_DAYS = 5
URGENT_WORKING_DAYS = 2

# Вопрос именно о цене. Голое «сколько» сюда не входит намеренно: «сколько дней можно
# находиться» — вопрос о сроке, и выездной прайс на этом уже ошибается.
_PRICE = re.compile(
    r"сколько\s+(?:\w+\s+){0,3}сто[ия]|стоимост|\bцен[аыуе]\b|прайс|\bпоч[её]м\b|"
    r"\bсбор(?:а|ы|ов|у)?\b(?!\s+документ)|"
    r"how\s+much|\bprices?\b|\bcosts?\b|\bfees?\b",
    re.IGNORECASE)
_VISA = re.compile(r"виз|visa", re.IGNORECASE)
# Темы, по которым подтверждённых сумм нет: штрафы и просрочка, работа и Единое
# разрешение, учёба, транзит, продление, регистрация, вид на жительство, наши услуги;
# сроки вне таблицы (полгода, год); вопрос за другого человека (ребёнок, супруг — льготы
# и отдельные ставки нам не подтверждали). Кратность и «ваши услуги» с 09.12 в таблице:
# цена уже с нашим оформлением, туристическая однократная, деловая многократная.
_OUT_OF_SCOPE = re.compile(
    r"штраф|просроч|нарушен|депорт|выдвор|разрешени|работ|рабоч|трудо|уч[её]б|студен|"
    r"транзит|продл|регистрац|вид\s+на\s+жительств|резидент|семь|семей|реб[её]н|дет[еяьс]|"
    r"\bжен[аеуыо]|\bмуж|супруг|"
    r"\bгод|полгод|\b(?:[4-9]|1[0-2])\s*(?:-?х?\s*)?мес|шест\w*\s+мес|"
    r"fine|penalt|overstay|permit|work|employ|stud(?:y|ent)|transit|exten|registr|"
    r"residen|family|child|kid|\bson\b|daughter|wife|husband|spouse|"
    r"year|annual|\b(?:[4-9]|1[0-2])\s*months?|\bsix\s+months?",
    re.IGNORECASE)
# Другая страна назначения. Режим въездной ветки липкий, и английское «how much is a
# visa to Turkey» детектор направления оставляет в ней: без этого списка клиент,
# спросивший про Турцию, получил бы сбор за кыргызскую визу (ревью 19.11.2026).
# Список заведомо шире нужного: упоминание любой другой страны, даже как гражданства
# («я из России»), снимает ответ — ход идёт обычным путём, где суммы не называются.
_OTHER_COUNTRY = re.compile(
    r"турци|турец|дуба|оаэ|эмират|\bсша\b|америк|штат|шенген|европ|кита|коре|япони|"
    r"канад|британ|англи|росси|казахстан|узбекистан|таджикистан|герман|франц|итал|"
    r"испан|польш|turk|dubai|\buae\b|emirat|\busa?\b|america|states|schengen|europ|"
    r"chin|korea|japan|canad|brit|\buk\b|england|russia|kazakh|uzbek|tajik|german|"
    r"franc|ital|spain|poland",
    re.IGNORECASE)

_DISCLAIMER_RU = ("Гарантий выдачи визы мы не даём: решение принимает департамент, мы "
                  "отвечаем за правильную подачу документов. При отказе оплата не "
                  "возвращается.")
_DISCLAIMER_EN = ("We do not guarantee the visa: the decision is made by the department; we "
                  "are responsible for submitting the documents correctly. The payment is "
                  "not refunded if the visa is refused.")

REPLY_RU = (
    "Если по вашему гражданству виза нужна — стоимость электронной визы с нашим "
    "оформлением: туристическая на 30 дней (однократная) — 102$ при обычном рассмотрении "
    f"({STANDARD_WORKING_DAYS} рабочих дней) или 210$ при срочном "
    f"({URGENT_WORKING_DAYS} рабочих дня). Деловая (многократная): на 1 месяц — "
    "120$ / 260$, на 2 месяца — 155$ / 297$, на 3 месяца — 188$ / 381$. "
    + _DISCLAIMER_RU + " Нужна ли виза именно вам, подтвердит специалист."
)
REPLY_EN = (
    "If your citizenship requires a visa, the e-visa price with our processing is: "
    "tourist, 30 days (single entry) — $102 for standard processing "
    f"({STANDARD_WORKING_DAYS} working days) or $210 for urgent processing "
    f"({URGENT_WORKING_DAYS} working days). Business (multiple entry): 1 month — "
    "$120 / $260, 2 months — $155 / $297, 3 months — $188 / $381. "
    + _DISCLAIMER_EN + " A specialist will confirm whether you need a visa."
)
UZ_REPLY_RU = (
    "Для граждан Узбекистана оформляем бизнес-визу на 90 дней, многократную, со "
    f"срочным рассмотрением ({URGENT_WORKING_DAYS} рабочих дня) — {UZ_PRICE_SOM} сом. "
    "Рабочую визу гражданам Узбекистана не оформляем. " + _DISCLAIMER_RU
)
UZ_REPLY_EN = (
    "For citizens of Uzbekistan we arrange a 90-day multiple-entry business visa with "
    f"urgent processing ({URGENT_WORKING_DAYS} working days) — {UZ_PRICE_SOM} som. "
    "We do not arrange work visas for citizens of Uzbekistan. " + _DISCLAIMER_EN
)

# Гражданин Узбекистана (не страна назначения): «я из Узбекистана», «гражданин
# Узбекистана», «узбек/узбеки/узбекам», «uzbek citizen». Голое «Узбекистан» — это может
# быть страна назначения, такой вопрос уходит обычным путём (см. _OTHER_COUNTRY).
_UZ_CITIZEN = re.compile(
    r"(?:\bя|\bмы)\s+из\s+узбекистан|граждан\w*\s+узбекистан|паспорт\w*\s+узбек|"
    r"узбекск\w*\s+(?:паспорт|граждан)|"
    r"\bузбек(?:и|ам|ов|у|а)?\b|"
    r"uzbek(?:istan)?\s+(?:citizen|passport|national)|citizens?\s+of\s+uzbekistan|"
    r"(?:\bi\s+am|\bi'm|\bwe\s+are)\s+(?:from\s+uzbekistan|uzbek\b)",
    re.IGNORECASE)
# Узбекистан как СТРАНА НАЗНАЧЕНИЯ — не наш случай (ревью Codex 11.12).
_UZ_DEST = re.compile(r"(?:\bв|\bна)\s+узбекистан|\b(?:to|into)\s+uzbekistan", re.IGNORECASE)
# Отрицание гражданства: «я не гражданин Узбекистана», «I am not from Uzbekistan».
_NEGATION = re.compile(
    r"\bне\s+(?:являюсь\s+)?(?:граждан|из\b|узбек)|\bnot\s+(?:an?\s+)?(?:uzbek|from|citizen)",
    re.IGNORECASE)
# Вопрос про чужое гражданство/паспорт («а для гражданина Индии?») — при сохранённом
# в анкете UZB это сомнение, а не повод назвать узбекскую цену.
_OTHER_CITIZEN = re.compile(r"граждан|паспорт|citizen|passport", re.IGNORECASE)


def entry_fee_reply(text: str, citizenship_iso3: str | None = None) -> str | None:
    """Ответ о цене визы или None, если это не вопрос о цене визы в рамках таблицы.

    `citizenship_iso3` — гражданство, уже записанное в анкете въезда (`kg_entry`).
    None при любом сомнении: тогда ход идёт обычным путём, где бот сумм не называет и
    передаёт вопрос специалисту.
    """
    body = text or ""
    if not _PRICE.search(body) or not _VISA.search(body):
        return None
    if _OUT_OF_SCOPE.search(body) or _UZ_DEST.search(body):
        return None
    english = looks_english(body)
    uz_in_text = bool(_UZ_CITIZEN.search(body))
    if uz_in_text and _NEGATION.search(body):
        return None
    stored_uz = (citizenship_iso3 or "").strip().upper() == "UZB"
    if stored_uz and not uz_in_text and _OTHER_CITIZEN.search(body):
        return None
    if uz_in_text or stored_uz:
        # Узбекистан как гражданство — своя цена; любая ДРУГАЯ страна рядом — сомнение.
        rest = _UZ_CITIZEN.sub(" ", body)
        rest = re.sub(r"узбек\w*|uzbek\w*", " ", rest, flags=re.IGNORECASE)
        if _OTHER_COUNTRY.search(rest):
            return None
        return UZ_REPLY_EN if english else UZ_REPLY_RU
    if _OTHER_COUNTRY.search(body):
        return None
    return REPLY_EN if english else REPLY_RU
