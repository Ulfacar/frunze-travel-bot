"""Валидатор исходящих реплик бота — «ремень безопасности» поверх промптов.

Проверяет сгенерированный LLM ответ ДО отправки клиенту:
- АВТО-ЧИНИТ безопасное: убирает markdown (мессенджер, не лендинг); для туров дописывает
  дисклеймер про изменчивость цен, если в ответе есть сумма, а оговорки нет.
- МЯГКО ЛОГИРУЕТ рискованное (гарантии визы, цены в билетах, длина, много вопросов) — БЕЗ
  правки текста, чтобы случайно не испортить корректный ответ (напр. «визу НЕ гарантируем»
  или эхо бюджета клиента «поняла, 500$»). Профилактика этого — в самих промптах.
  NB: цены в ВИЗОВОЙ воронке больше не «нарушение» — заказчик разрешил называть официальный
  прайс услуг (см. VISA_SERVICE_PRICES); ремень безопасности здесь — только детектор гарантий.

Чистые функции (тестируемо). Подключается в `app/agent/runner.run_turn`; сводка сработок —
через `observ.note_validation` (видна на /admin/system).
"""
from __future__ import annotations

import re

from app.core.branding import PRICE_DISCLAIMER

MAX_LEN = 600  # мягкий лимит длины реплики (символов) — только для лога, текст не режем
_URL = re.compile(r"https?://[^\s>)\]]+", re.IGNORECASE)
# Разрешённых ссылок у бота НЕТ. Раньше здесь стоял поиск Google по названию отеля — и он
# уводил оплаченного рекламой клиента в выдачу с Booking и конкурентами. Своей карточки тура
# бот собрать не умеет, поэтому любой URL в его реплике теперь вырезается: ссылку с бронью
# присылает менеджер. Пустой кортеж оставлен намеренно — механизм понадобится, когда появится
# собственная карточка (`tourcart.ru/?tvcard=…`), которой пользуются менеджеры.
_SAFE_URL_PREFIXES: tuple[str, ...] = ()

# --- markdown-разметка, неуместная в мессенджере ---
_BOLD = re.compile(r"\*{1,3}(.+?)\*{1,3}", re.DOTALL)       # **жирный** / *курсив*
_UNDERSCORE = re.compile(r"__(.+?)__", re.DOTALL)
_HEADER = re.compile(r"^\s{0,3}#{1,6}\s*", re.MULTILINE)     # # Заголовок
_BULLET = re.compile(r"^\s{0,3}[-*•]\s+", re.MULTILINE)      # «- пункт» / «* пункт»
_MULTINL = re.compile(r"\n{3,}")
_SPACED_DASH = re.compile(r"\s+[—–]\s+")

# деньги: 250$, $300, 5000 сом, 185 usd, 5 тыс$
_PRICE = re.compile(
    r"(?:\$\s?\d[\d\s.,]*|\d[\d\s.,]*\s?(?:\$|usd|долл|сом|руб|eur|€|тыс))",
    re.IGNORECASE)
# утвердительная гарантия визы (для ЛОГА, не для правки). «не гарантируем» исключаем.
_GUARANTEE = re.compile(
    r"(100\s?%|(?<!не )гаранти\w*|обязательно (?:дад|одобр|получ)|"
    r"точно (?:дад|одобр|получ)|виза будет точно)",
    re.IGNORECASE)
# дисклеймер про цену уже присутствует?
_DISCLAIMER_MARK = re.compile(
    r"варьир|зависит от дат|может меня|уточним|подтвердим", re.IGNORECASE)

SAFE_FLIGHT_REPLY = (
    "По прямым рейсам и наличию мест лучше проверить актуальность по конкретным датам — "
    "уточним и подскажем точный вариант."
)
# Отказ обязан заканчиваться ходом, а не точкой. До 11.08 бот отвечал «не занимаемся» и
# разговор кончался: живой диалог getvisa:996708011087 («В Америку рабочую визу делаете?»)
# оборвался ровно на этом ответе. Со встречи 11.08, дословно: «Мы можем сказать, что нет, но
# есть другие способы уехать, и тогда пригласить на консультацию» — и там же «уже третий,
# четвёртый человек приходит». Обещать рабочую визу по-прежнему нельзя ни в каком виде.
#
# «За границу» из формулировки убрано 14.08.2026 по ответу владельца: рабочие визы фирма
# делает ТОЛЬКО в Кыргызстан и только на отдельном канале, а на визовом номере их нет вовсе.
# Прежний текст оставлял щель — клиент слышал «за границу не оформляем» и логично спрашивал
# про рабочую в КР, на которую этому боту отвечать нечем.
SAFE_WORKVISA_REPLY = (
    "Рабочими визами мы не занимаемся: для них нужно приглашение от работодателя, это "
    "отдельная услуга. Часто подходит другой путь: туристическая, гостевая, деловая, учебная "
    "или медицинская виза (например, США: B1/B2, F1, M1). Давайте разберём вашу ситуацию на "
    "консультации и подскажем, что реально подходит именно вам."
)

_SENTENCE_SPLIT = re.compile(r"([^.!?\n]+)([.!?\n]+|$)")

# --- эхо служебной заметки ------------------------------------------------------------
# Второй рубеж к экрану в `runner._shielded_prefix`: если модель всё-таки заговорила о
# служебном контексте, клиент не должен это увидеть. Маркеры взяты из 9 РЕАЛЬНЫХ реплик
# на проде (11.07–21.08.2026), а не придуманы: «Спасибо за служебную заметку! 👍»,
# «Это была служебная заметка для меня», «Понял! 📝 Сегодня 11 июля 2026, суббота»,
# «Готов помогать клиентам!».
#
# Ловим ТОЛЬКО мета-разговор о заметках и дословные куски инструкций. Часы приёма и дату
# бот называет клиенту законно («работаем с 9 до 19», «сегодня пятница»), поэтому сами по
# себе они маркерами НЕ являются — иначе резали бы правильные ответы.
_SERVICE_NOTE_ECHO = re.compile(
    r"служебн\w*\s+(заметк|контекст|справк|данн|информац)"
    r"|\[\s*служебная\s+заметка"
    r"|готов\s+помогать\s+клиент"
    r"|отсчитыва\w*\s+(все\s+)?относительн\w*\s+дат"
    r"|не\s+угадыва\w*\s+(текущий\s+)?(месяц|год)"
    r"|уже\s+известно\s+от\s+клиента"
    r"|клиент\s+пишет\s+по-английски"
    r"|ближайшие\s+дни,?\s+котор\w*\s+можно\s+предлагать"
    r"|доступные\s+дни\s+для\s+визитов"
    # «Спасибо! Я учёл:» — двоеточие после «учёл/запомнил» открывает дамп заметки.
    # Не привязываемся к началу строки: на проде перед ним стояло «Спасибо! ».
    r"|(^|[.!?]\s*)(я\s+)?(учёл|учел|запомнил)\s*:",
    re.IGNORECASE | re.MULTILINE,
)

# Строки самого дампа: «Сегодня 21.08.2026, пятница», «Рабочие часы: 09:00–19:00»,
# «Выходной: воскресенье». Маркеров в них нет, и по отдельности они законны — бот имеет
# полное право сказать «сегодня пятница» или «работаем до 19:00». Поэтому этот список
# применяется ТОЛЬКО внутри реплики, которая уже уличена маркером выше: там такие строки
# заведомо часть пересказанной заметки, а не ответ клиенту.
_NOTE_DUMP_LINE = re.compile(
    r"^\s*[-*•]?\s*(сегодня|дата|рабочие\s+часы|часы\s+приёма|часы\s+приема|выходной"
    r"|выходные\s+дни|работаем\s+без\s+выходных|доступные\s+дни|ближайшие\s+дни"
    r"|время\s+бишкека|язык\s+клиента)\b",
    re.IGNORECASE,
)

# Чем заменяем реплику, от которой после чистки не осталось ничего содержательного.
SAFE_SERVICE_NOTE_REPLY = "Да, конечно 🙂 Чем могу помочь — тур, авиабилеты или виза?"

# Короче этого остаток считаем мусором («Понял!», «Ок 👍») и отдаём нейтральную реплику.
_MIN_MEANINGFUL_LEN = 20


def _strip_service_note_echo(text: str) -> tuple[str, bool]:
    """Убрать строки, в которых бот проговаривает служебный контекст.

    Режем построчно, а не целиком: в реальном случае 21.08 первая строка была утечкой
    («Это была служебная заметка для меня»), а вторая — нормальным вопросом клиенту
    («Чем я могу вам помочь?»), и её надо сохранить.
    """
    if not _SERVICE_NOTE_ECHO.search(text):
        return text, False
    kept = [ln for ln in text.split("\n")
            if not _SERVICE_NOTE_ECHO.search(ln) and not _NOTE_DUMP_LINE.search(ln)]
    clean = "\n".join(kept).strip()
    clean = _MULTINL.sub("\n\n", clean)
    if len(clean) < _MIN_MEANINGFUL_LEN:
        return SAFE_SERVICE_NOTE_REPLY, True
    return clean, True
_AFFIRM_FLIGHT = re.compile(
    r"(?:\b(?:есть|доступн\w*)\s+прям\w*[^.!?\n]*(?:рейс|вылет|перел[её]т|чартер))|"
    r"(?:\b(?:летают|выполняются|доступны)\s+прям\w*)|"
    r"(?:\bпрям\w*[^.!?\n]*(?:рейс|вылет|перел[её]т)[^.!?\n]*"
    r"(?:есть|доступн\w*|летают|выполняются))|"
    r"(?:\b(?:есть|доступн\w*)\s+чартер\w*)|"
    r"(?:\bчартер\w*[^.!?\n]*(?:есть|доступн\w*|летают|выполняются))|"
    r"(?:\b(?:есть|доступн\w*)\s+(?:свободн\w*\s+)?мест\w*[^.!?\n]*"
    r"(?:рейс|вылет|чартер))|"
    r"(?:\b(?:рейс|вылет|чартер)[^.!?\n]*"
    r"(?:есть|доступн\w*)\s+(?:свободн\w*\s+)?мест\w*)",
    re.IGNORECASE,
)
_NEG_FLIGHT = re.compile(
    r"\b(?:нет|не|без)\b|пересадк|уточн|провер|актуальн|скорее всего|возможно|"
    r"обычно|ближе к осени|под вопросом|к сожалению",
    re.IGNORECASE,
)
_AFFIRM_WORKVISA = re.compile(r"рабоч\w*\s+виз", re.IGNORECASE)
_NEG_WORKVISA = re.compile(
    r"\bне\b|не\s+занимаемся|не\s+делаем|не\s+оформляем|к сожалению|нельзя",
    re.IGNORECASE,
)


def _replace_sentences(
    text: str,
    *,
    affirm: re.Pattern[str],
    neg: re.Pattern[str],
    safe_text: str,
) -> tuple[str, bool]:
    """Replace unsafe affirmative sentences with one safe sentence, preserving others."""
    parts: list[str] = []
    blocked = False
    safe_inserted = False
    pos = 0

    for match in _SENTENCE_SPLIT.finditer(text):
        if match.start() > pos:
            parts.append(text[pos:match.start()])
        pos = match.end()

        body, sep = match.group(1), match.group(2)
        if not body:
            parts.append(sep)
            continue

        sent = body.strip()
        if sent and affirm.search(sent) and not neg.search(sent):
            blocked = True
            if not safe_inserted:
                parts.append(safe_text)
                safe_inserted = True
            continue

        parts.append(body + sep)

    if pos < len(text):
        parts.append(text[pos:])

    if not blocked:
        return text, False

    replaced = " ".join("".join(parts).split())
    return replaced, blocked


def strip_markdown(text: str) -> str:
    """Снять markdown-разметку → обычный текст мессенджера."""
    text = _BOLD.sub(r"\1", text)
    text = _UNDERSCORE.sub(r"\1", text)
    text = _HEADER.sub("", text)
    text = _BULLET.sub("", text)
    text = _MULTINL.sub("\n\n", text)
    text = _SPACED_DASH.sub(". ", text)
    return text.strip()


def _strip_unknown_urls(text: str) -> tuple[str, bool]:
    """Убрать любой URL, кроме безопасных google-поисков отеля."""
    stripped = False

    def _rep(match: re.Match[str]) -> str:
        nonlocal stripped
        url = match.group(0)
        if url.startswith(_SAFE_URL_PREFIXES):
            return url
        stripped = True
        return ""

    new = _URL.sub(_rep, text)
    if stripped:
        new = " ".join(new.split())
    return new, stripped


def _period_is_quoted(body: str, need: frozenset[str],
                      allowed_claims: frozenset[str],
                      quoted_periods: frozenset[tuple[int, str]]) -> bool:
    """Можно ли пропустить предложение, где не хватает только разрешения на срок.

    Это СПИСОК буквальных чисел из одобренных человеком кусков базы, а не право
    говорить о сроках. Выдуманного числа в списке нет, и предложение с ним вырежется
    как прежде.

    Понадобилось потому, что иначе ремень убивал ответы про документы: «паспорт со
    сроком не менее 6 месяцев» — требование к документу, но «6 месяцев» ловится
    шаблоном срока и требует `stay_limit`, которого у визовой страны нет. Клиент
    получал отписку вместо подписанного человеком списка документов.

    Четыре условия, и все обязательны.
    """
    from app.agent import entry_guards as g

    if not quoted_periods:
        return False                                   # пустой список — как раньше
    if need - {"stay_limit"} - allowed_claims:
        return False                                   # послабление только для срока
    literals = g.period_literals(body)
    if not literals or not literals <= quoted_periods:
        return False                                   # число не из источника
    return not g.claims_remaining_days(body)           # остаток дней — никогда


def _apply_entry_profile(text: str, *, allowed_claims: frozenset[str],
                         consent_given: bool,
                         quoted_periods: frozenset[tuple[int, str]] = frozenset(),
                         ) -> tuple[str, list[str]]:
    """Шесть ремней въездной ветки. Подменяет текст, а не только логирует.

    Порядок важен: запрещённые формулировки Б.7 идут ПЕРВЫМИ, потому что их безопасные
    замены сами содержат правила («Единое разрешение», «не продлевает безвизовый срок»),
    и проверка неподтверждённого не должна их тут же вырезать.

    Ремень остатка дней стоит до проверки разрешений и не смотрит на них: его запрет
    (ТЗ 2.9) не снимается подтверждением единиц. Разрешение произносить лимит — это
    разрешение на норму, а не на расчёт по конкретному паспорту.
    """
    from app.agent import entry_guards as g

    violations: list[str] = []
    clean = text

    for name, pattern, negation, safe in g.FORBIDDEN:
        clean, blocked = _replace_sentences(
            clean, affirm=pattern, neg=negation,
            safe_text=g.forbidden_safe(name, clean, safe))
        if blocked:
            violations.append(f"kg_entry_forbidden_{name}")

    # Те же шесть запретов по-английски: аудитория въездной ветки — иностранцы, и
    # русские шаблоны их реплик не покрывают вообще.
    for name, pattern, negation in g.FORBIDDEN_EN_RULES:
        clean, blocked = _replace_sentences(
            clean, affirm=pattern, neg=negation,
            safe_text=g.FORBIDDEN_EN.get(name, g.safe_unconfirmed_reply(clean)))
        if blocked and f"kg_entry_forbidden_{name}" not in violations:
            violations.append(f"kg_entry_forbidden_{name}")

    if g.claims_remaining_days(clean):
        clean, blocked = _replace_sentences(
            clean, affirm=g._RULE_REMAINING, neg=re.compile(r"(?!x)x"),
            safe_text=g.safe_remaining_reply(clean))
        if blocked:
            violations.append("kg_entry_remaining_days_blocked")

    # Цены и гарантии: к общим шаблонам добавлены английские — въездной ветке они
    # нужны, а общие менять нельзя, их делит с собой выездная воронка.
    for affirm, neg in ((_PRICE, re.compile(r"(?!x)x")), (g.PRICE_EN, re.compile(r"(?!x)x"))):
        if affirm.search(clean):
            clean, blocked = _replace_sentences(
                clean, affirm=affirm, neg=neg, safe_text=g.safe_price_reply(clean))
            if blocked and "kg_entry_price_blocked" not in violations:
                violations.append("kg_entry_price_blocked")

    # Отрицание допускает пару слов между «не» и «гаранти»: правильный ответ бота
    # звучит как «мы НЕ МОЖЕМ гарантировать выдачу», и прежний шаблон затирал его.
    # Найдено прогоном клиентских историй 22.10.
    for affirm, neg in ((_GUARANTEE, g.GUARANTEE_RU_NEG),
                        (g.GUARANTEE_EN, g.GUARANTEE_EN_NEG)):
        if affirm.search(clean):
            clean, blocked = _replace_sentences(
                clean, affirm=affirm, neg=neg, safe_text=g.safe_guarantee_reply(clean))
            if blocked and "kg_entry_guarantee_blocked" not in violations:
                violations.append("kg_entry_guarantee_blocked")

    if not consent_given and g.asks_for_documents(clean):
        clean, blocked = _replace_sentences(
            clean, affirm=re.compile(g._ASK_DOCS.pattern, re.IGNORECASE),
            neg=re.compile(r"(?!x)x"), safe_text=g.safe_consent_reply(clean))
        if blocked:
            violations.append("kg_entry_scan_before_consent_blocked")

    # Последним: утверждения о законе, на которые нет разрешения.
    #
    # Знаки препинания сохраняем вместе с предложением. Прежняя версия собирала только
    # ТЕЛА предложений и склеивала пробелами — реплика теряла точки и вопросительные
    # знаки целиком, и клиент видел «Hi I am Medina Great question When do you plan to
    # arrive». Поймано живым прогоном в Telegram, тестами не ловилось: они проверяли,
    # что запрещённое не дошло, и ни один — что дошедшее читается.
    unconfirmed = False
    parts: list[str] = []
    pieces = [(m.group(1), m.group(2)) for m in _SENTENCE_SPLIT.finditer(clean)
              if m.group(1).strip()]
    for body, sep in pieces or [(clean, "")]:
        need = g.claimed_fields(body)
        if need and not need <= allowed_claims and not _period_is_quoted(
                body, need, allowed_claims, quoted_periods):
            unconfirmed = True
            continue
        parts.append((body.strip() + sep.strip()).strip())
    if unconfirmed:
        kept = " ".join(p for p in parts if p)
        safe = g.safe_unconfirmed_reply(clean)
        clean = f"{kept} {safe}".strip() if kept else safe
        violations.append("kg_entry_unconfirmed_claim_blocked")

    return clean.strip(), violations


# Шенген: «220€ плюс консульский сбор / консульские платежи / отдельные платежи» — сбор
# уже внутри 220€ (100€ + 90€ + 30€, `app/core/visa_pricing.py`). Срезаем только хвост
# после «220€» до конца фразы; «плюс возможные расходы по кейсу» не трогаем.
_SCHENGEN_DOUBLE_FEE = re.compile(
    r"(?<!\d)(220\s*(?:€|евро))\s*,?\s*(?:плюс|\+)\s*"
    r"(?:консульск\w*\s+(?:сбор\w*|платеж\w*)|отдельн\w*\s+платеж\w*)"
    # Хвост — только перечисленные слова и сразу конец фразы: «…за перевод документов»,
    # «(90€)» и прочее неизвестное не трогаем (ревью Codex 12.12, жадный хвост резал лишнее).
    r"(?:\s+(?:оплачива\w*|оплатите|платится))?(?:\s+отдельно)?(?:\s+в\s+консульств\w*)?"
    # Конец фразы: знак, пустая строка или конец текста; одиночный перенос — нет.
    r"(?=[ \t]*(?:[.!?;)]|\n[ \t]*\n|$))",
    re.IGNORECASE)
_SCHENGEN_FEE_90 = re.compile(r"(?<!\d)90\s*(?:€|евро)", re.IGNORECASE)


def _fix_schengen_total(text: str) -> tuple[str, bool]:
    """Убрать «плюс консульский сбор» после итога 220€, если в ответе прайс Шенгена (90€)."""
    if not _SCHENGEN_FEE_90.search(text):
        return text, False
    fixed = _SCHENGEN_DOUBLE_FEE.sub(r"\1", text)
    return fixed, fixed != text


def validate_reply(text: str, funnel: str | None,
                   *, shield_service_notes: bool = False,
                   profile: str | None = None,
                   allowed_claims: frozenset[str] = frozenset(),
                   consent_given: bool = False,
                   quoted_periods: frozenset[tuple[int, str]] = frozenset(),
                   outbound_isolated: bool = False,
                   fix_schengen_total: bool = False,
                   ) -> tuple[str, list[str]]:
    """Вернуть (очищенный_текст, список_нарушений).

    Мутируем ТОЛЬКО безопасное (markdown, дисклеймер цен туров). Остальное — в список
    нарушений для логирования, текст не трогаем.

    `shield_service_notes` — второй рубеж экрана служебных заметок; ходит вместе с
    флагом `service_notes_shield_enabled`, поэтому по умолчанию выключен.

    `profile` — дополнительный набор правил сверх воронки. Единственный пока профиль
    `kg_entry` (въездные визы в КР) не логирует нарушения, а ПОДМЕНЯЕТ текст: там бот
    излагает закон чужой страны, и ошибка стоит человеку консульского сбора и запрета
    на въезд. `allowed_claims` — поля, которые разрешено произносить (см.
    `EntryVerdict.sayable`); `consent_given` — получено ли согласие на обработку данных.
    При `profile=None` поведение прежних воронок не меняется ни на символ.

    `outbound_isolated` — флаг `kg_entry_outbound_isolation_enabled`: для профиля
    `kg_entry` отключает ВЫЕЗДНОЙ ремень «рабочими визами не занимаемся». Тот ремень
    написан для граждан КР, которым фирма рабочие визы за границу не делает; иностранцу,
    едущему в Кыргызстан, он подменял верное «для работы нужно Единое разрешение» на
    «не занимаемся… (США: B1/B2, F1, M1)» — против ТЗ 1.1 и Б.7. Для `profile=None`
    аргумент ничего не меняет.
    """
    violations: list[str] = []

    clean = strip_markdown(text)
    if clean != text.strip():
        violations.append("markdown")

    if shield_service_notes:
        clean, echoed = _strip_service_note_echo(clean)
        if echoed:
            violations.append("service_note_echo_stripped")

    clean, url_stripped = _strip_unknown_urls(clean)
    if url_stripped:
        violations.append("invented_url_stripped")

    # Флаг `schengen_total_fix_enabled`: только визовая воронка без профиля въезда.
    if fix_schengen_total and funnel == "visa" and profile is None:
        clean, fixed = _fix_schengen_total(clean)
        if fixed:
            violations.append("schengen_double_fee_stripped")

    has_price = bool(_PRICE.search(clean))

    # Туры: цены показываем, но обязателен дисклеймер изменчивости — допишем, если забыт.
    if funnel == "tours" and has_price and not _DISCLAIMER_MARK.search(clean):
        clean = f"{clean}\n\n{PRICE_DISCLAIMER}"
        violations.append("tours_price_disclaimer_added")

    if funnel == "tours":
        clean, blocked = _replace_sentences(
            clean,
            affirm=_AFFIRM_FLIGHT,
            neg=_NEG_FLIGHT,
            safe_text=SAFE_FLIGHT_REPLY,
        )
        if blocked:
            violations.append("direct_flight_claim_blocked")
    elif funnel == "visa" and not (profile == "kg_entry" and outbound_isolated):
        clean, blocked = _replace_sentences(
            clean,
            affirm=_AFFIRM_WORKVISA,
            neg=_NEG_WORKVISA,
            safe_text=SAFE_WORKVISA_REPLY,
        )
        if blocked:
            violations.append("work_visa_offer_blocked")

    if profile == "kg_entry":
        clean, profile_violations = _apply_entry_profile(
            clean, allowed_claims=allowed_claims, consent_given=consent_given,
            quoted_periods=quoted_periods)
        violations.extend(profile_violations)
        if len(clean) > MAX_LEN:
            violations.append("too_long")
        # Б.2 п.1 разрешает 2-3 вопроса за сообщение — общий порог здесь не годится.
        if clean.count("?") > 3:
            violations.append("too_many_questions")
        return clean, violations

    # --- мягкие сигналы (только лог, без правки текста) ---
    # Визы теперь называют официальный прайс услуг → цена тут НЕ нарушение. Билеты — цену
    # называет менеджер, поэтому сумму в реплике бота помечаем.
    if funnel == "tickets" and has_price:
        violations.append("price_in_no_price_funnel")
    if funnel == "visa" and _GUARANTEE.search(clean):
        violations.append("possible_visa_guarantee")
    if len(clean) > MAX_LEN:
        violations.append("too_long")
    if clean.count("?") > 1:
        violations.append("multiple_questions")

    return clean, violations
