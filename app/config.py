"""Конфигурация приложения (pydantic-settings, читает .env)."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class BotConfig(BaseModel):
    """Один из продакшн-ботов: туры или визы.

    Каждый бот = свой профиль Wappi (WhatsApp-номер) + свой чат-бот Bitrix (imbot)
    в своей Открытой линии + своя CRM-воронка (category_id). Сценарий жёстко задаёт
    воронку, поэтому тур-боты не угадывают её по ключевым словам.
    Маршрутизация входящих событий Bitrix — по `bitrix_bot_id` (BOT_ID, который
    Bitrix присылает в событии imbot).
    """

    id: str                              # frunze_tours | getvisa
    scenario: Literal["tours", "visa"]
    title: str = ""                      # человекочитаемое имя профиля (FrunzeTravel…)
    manager_name: str = ""               # имя персоны в клиентских ответах
    wappi_profile_id: str = ""           # профиль Wappi Pro (WhatsApp)
    bitrix_bot_id: str = ""              # imbot BOT_ID — ключ маршрутизации входящих
    bitrix_line_id: str = ""             # CONFIG_ID Открытой линии
    category_id: str = ""                # CRM CATEGORY_ID воронки этого бота


class TelegramBotConfig(BaseModel):
    """Тестовый Telegram-бот — песочница («черновик») для обкатки правок, чтобы не
    экспериментировать на живых WhatsApp-номерах, где сидят реальные клиенты.

    Каждый бот = свой токен @BotFather + ЖЁСТКО заданный сценарий (как WhatsApp-бот):
    одна копия воронки туров, другая — виз. Поведение 1:1 с продакшн-ботами.
    """

    id: str                              # frunze_tours_tg | getvisa_tg
    scenario: Literal["tours", "visa"]
    token: str                           # токен бота от @BotFather
    title: str = ""                      # человекочитаемое имя (для логов/панели)


class ManagerConfig(BaseModel):
    """Аккаунт менеджера админ-панели. Список задаётся в env MANAGERS (JSON),
    как и BOTS. Пароль в открытом виде (как admin_password) — для простой команды
    из нескольких человек; хеширование можно добавить позже."""

    login: str
    name: str = ""
    password: str = ""
    admin: bool = False  # True → полный доступ ко всем воронкам и статистике (как admin_user)
    # Личный Telegram chat_id менеджера для персонального Morning Brief. ТОЛЬКО из env
    # (MANAGERS JSON); НЕ хардкодить в исходниках и НЕ логировать. Пусто → бриф этому
    # менеджеру не шлётся (календарь работает), в общую группу НЕ уходит.
    telegram_chat_id: str = ""


# Дефолтный реестр — 2 стартовых Wappi-бота. Реальные секреты приходят из .env
# (через JSON-переменную BOTS) либо проставляются в Фазе 0 после imbot.register.
DEFAULT_BOTS: list[BotConfig] = [
    BotConfig(id="frunze_tours", scenario="tours", title="FrunzeTravel2", manager_name="Адеми", wappi_profile_id="02a4708d-ec6c"),
    # Сезим уволилась 07.2026 — её номер ведёт Айсина, бот представляется её именем.
    BotConfig(id="frunze_tours_sezim", scenario="tours", title="FrunzeTravel", manager_name="Айсина", wappi_profile_id="6a74fb33-16aa"),
    BotConfig(id="getvisa", scenario="visa", title="FrunzeTravel Visa", manager_name="Медина", wappi_profile_id="2f099bc3-478d"),
]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # LLM
    openrouter_api_key: str = ""
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_site_url: str = ""
    openrouter_app_name: str = "Frunze Travel Bot"
    openrouter_timeout_seconds: float = 60.0
    anthropic_api_key: str = ""
    llm_model_main: str = "anthropic/claude-3.5-sonnet"
    llm_model_cheap: str = "anthropic/claude-3-haiku"
    llm_max_tokens: int = 512
    llm_temperature: float = 0.3
    llm_history_max_messages: int = 40  # 0 = no window; send full history
    llm_daily_budget_usd: float = 0.0
    llm_daily_budget_soft_ratio: float = 0.8
    # Экран служебных заметок: дата/график/язык/реклама/квалификация подмешиваются в ход
    # с ролью `user`, то есть выглядят для модели как речь клиента. На содержательном
    # ходе это безвредно, а на пустом («Спасибо», «Хорошо», фото) модель отвечает именно
    # на заметку и пересказывает её вслух: 9 случаев с 11.07.2026, последний — 21.08 при
    # менеджере («Спасибо! Я учёл: Сегодня 21.08.2026… Готов помогать клиентам! 👍»).
    # Экран схлопывает заметки в одно сообщение и закрывает их ответом ассистента, а
    # валидатор режет утёкшее эхо. Дефолт OFF: включаем отдельным решением.
    service_notes_shield_enabled: bool = False

    # Каналы
    telegram_bot_token: str = ""         # дев-демо: один бот с keyword-детектом воронки (легаси)
    # Тестовые Telegram-боты (песочница «черновик»): по боту на сценарий, жёсткая воронка.
    # JSON в env: TELEGRAM_BOTS='[{"id":"frunze_tours_tg","scenario":"tours","token":"123:abc"},
    #                             {"id":"getvisa_tg","scenario":"visa","token":"456:def"}]'.
    # Вебхук каждого: POST /webhook/telegram/<id>.
    telegram_bots: list[TelegramBotConfig] = []

    # Секрет проверки входящих вебхуков (defense-in-depth поверх IP-фильтра nginx).
    # Пусто → проверка выключена (обратная совместимость). Wappi/Bitrix: ?s=<secret>
    # или заголовок X-Webhook-Secret; Telegram: заголовок X-Telegram-Bot-Api-Secret-Token.
    webhook_secret: str = ""

    # Wappi Pro (WhatsApp): token аккаунтовый, profile_id — на каждого бота (см. bots)
    wappi_base_url: str = "https://wappi.pro"
    wappi_token: str = ""
    wappi_profile_id: str = ""           # дев-демо: одиночный профиль (легаси)
    capture_manager_echo: bool = False
    manager_silence_hours: int = Field(
        default=3, ge=1
    )                                      # часов молчания бота после ответа менеджера с телефона

    # Голосовые включаются отдельно, чтобы первый деплой только собирал реальные payload,
    # а платное распознавание можно было безопасно открыть по ботам и номерам клиентов.
    stt_enabled: bool = False
    # Публичный допуск — рантайм-флаг поверх allowlist: его меняют без рестарта в момент запуска.
    stt_public_enabled: bool = False
    stt_provider: str = "openai"
    stt_fallback_provider: str = ""  # задел на yandex/google, в этой версии не работает
    stt_api_key: str = ""
    stt_base_url: str = "https://api.openai.com/v1"
    stt_model: str = "gpt-4o-mini-transcribe"
    stt_timeout_seconds: float = 25.0
    stt_download_timeout_seconds: float = 15.0
    stt_max_duration_seconds: int = 300
    stt_max_bytes: int = 20_000_000
    # Пустая подсказка сохраняет автоопределение для русской, кыргызской и смешанной речи.
    stt_language_hint: str = ""
    stt_allowlist_phones: list[str] = []
    stt_cache_ttl_seconds: int = 604800
    # Сбой распознавания помним минуту, а не неделю: Wappi повторяет доставку вебхука по
    # таймауту, и длинная отметка «не получилось» навсегда закрыла бы повторную попытку.
    stt_failure_cache_seconds: int = 60
    stt_lock_ttl_seconds: int = 120
    # --- сторож живости каналов (app/core/channel_heartbeat.py) -------------------
    # Отдельно от alert_* старого watchdog: тот смотрит агрегат («легло всё»), этот —
    # каждый канал («легла часть»). 03.08 визовый молчал 12 часов, и агрегат промолчал.
    channel_heartbeat_enabled: bool = True
    # Будить только когда тишина означает поломку: Wappi принимает сообщения, а до нас
    # они не доходят. «Тихо и там, и у нас» — отсутствие клиентов, а не авария. Замер
    # 23-24.08: четыре красные тревоги за трое суток по ЗДОРОВЫМ каналам, три из них
    # сразу после ночи (порог 12 ч стоит впритык к обычной ночной паузе). Дефолт OFF.
    silence_alert_only_on_gap: bool = False
    # Не обвинять вебхук, когда он доказанно жив. Счётчик `message_count` у Wappi один на
    # всё: ответ менеджера с телефона растит его так же, как клиентское сообщение, — и
    # 24-26.09 по живому getvisa трижды ушло «сообщения приходят, а до нас не доходят».
    # Служебные события Wappi (статусы доставки, эхо) до нас в это время доезжали.
    # Дефолт OFF: пока выключен, вердикт прежний, а расхождение пишется в лог.
    silence_webhook_proof_enabled: bool = False
    # Тишина — ПРЕДОХРАНИТЕЛЬ, а не основной детектор: основной спрашивает Wappi напрямую
    # (app/core/wappi_health.py). Честная симуляция на 21 сутках (тик 5 мин, как в проде):
    # 90/300 → 5.3 ложных инцидента в сутки, 180/420 → 2.5, 720/720 → 0.8, и все 16
    # оставшихся длиннее 12 часов, то есть похожи на настоящий простой. Порог держим на
    # 12 часах: тишина нужна только для случая «профиль жив, но вебхук до нас не доходит»,
    # который статус Wappi не покрывает.
    channel_silence_minutes: int = 720           # днём
    channel_silence_night_minutes: int = 720     # ночью
    # Один инцидент — одно сообщение. Раньше стояло 180 мин, и суточный простой давал
    # владельцу 8 сообщений об одном событии («сделай, чтобы одно и то же не приходило»,
    # 07.08). Сутки = максимум одно напоминание, и текст у него другой.
    channel_alert_cooldown_minutes: int = 1440
    channel_heartbeat_quiet_from: int = 22       # тихое окно по Бишкеку
    channel_heartbeat_quiet_to: int = 9
    # Насколько старую историю из БД принимаем за отметку живости. Старше — канал не
    # «внезапно лёг», а выведен из работы; вечный алерт по нему = алерт-фатиг.
    channel_heartbeat_baseline_max_age_hours: int = 168
    # --- основной сторож: прямой опрос Wappi (app/core/wappi_health.py) ------------
    # Разлогин профиля — точный факт, а не догадка по тишине. 03.08 Wappi знал об аварии
    # (logouted_at 09:06), а мы 12 часов её не видели.
    wappi_health_enabled: bool = True
    wappi_health_cooldown_minutes: int = 1440    # одно напоминание в сутки, не чаще
    # Короткие провалы статуса — штатное поведение Wappi: 07.08 getvisa провалился на одной
    # пробе и переавторизовался сам через 34 секунды. Ждём подтверждения: 3 пробы по 5 минут.
    # Настоящий разлогин (03.08 — 12 часов) это переживает с запасом.
    wappi_health_confirm_ticks: int = 3
    wappi_health_timeout_seconds: float = 15.0   # джоба планировщика не имеет права висеть
    # Чтение истории чата у Wappi. Было 25 с хардкодом, и 29.09.2026 это дало 39 таймаутов
    # за 12 часов: планировщик выполняет джобы последовательно, поэтому каждое ожидание
    # отнималось у сторожей, стоящих в очереди за manager_sync. Не ответил за 12 с —
    # вернёмся следующим тиком, он через пять минут.
    wappi_messages_timeout_seconds: float = 12.0
    wappi_payment_warn_days: int = 5             # подписка кончается → предупредить заранее
    # Сторож: у профиля включены не все 5 типов вебхуков (01.12.2026 — не было эха менеджера).
    wappi_webhook_types_check_enabled: bool = False
    stt_media_host_allowlist: list[str] = []
    stt_cost_per_minute_usd: float = 0.003
    # --- guard v1: фильтр доверия к расшифровке (app/core/stt_guard.py) ------------
    # Дефолт = shadow: вердикт считается и виден менеджеру, но текст ВСЁ РАВНО уходит
    # боту. Для клиента после выкатки не меняется ничего. Режим на бота — двумя
    # рантайм-флагами `stt_guard_enabled:<bot_id>` и `stt_guard_block:<bot_id>`.
    stt_guard_enabled: bool = True
    stt_guard_block: bool = False
    stt_guard_llm_model: str = ""        # пусто -> llm_model_cheap (Haiku), не хардкодим
    stt_guard_llm_timeout_seconds: float = 4.0
    stt_guard_foreign_share: float = 0.02   # доля букв чужого алфавита (қ ғ ұ …)
    stt_guard_glued_max_len: int = 20       # длина токена, после которой это склейка
    stt_guard_repeat_max: int = 3           # одно слово подряд N раз
    # Отдельный адресат технических аварий: карточки клиентских заявок сюда не попадают.
    # Первый id — владелец (получает всё), остальные — заказчики: им повторы про один и тот
    # же повод идут не чаще owner_reminder_hours. Замер 21.08: без этого заказчик получил бы
    # ~30 сообщений в месяц, из них 16 — повторы про два лежащих канала.
    ops_alert_chat_ids: list[str] = []
    owner_reminder_hours: int = 72
    # Баланс OpenRouter. 21.08 бот замолчал на исходе счёта, узнали от клиента. Порог в ДНЯХ,
    # а не в долларах: «осталось $5» при визовом трафике — две недели, при туровом — четыре дня.
    openrouter_balance_check_enabled: bool = False
    openrouter_balance_min_days: int = 7
    openrouter_balance_cooldown_hours: int = 24
    # Живость портала. Одиночный провал молчит: Битрикс моргает, и будить на один таймаут —
    # тот же шум, что и на 34-секундный разлогин Wappi.
    bitrix_health_enabled: bool = False
    bitrix_health_confirm_ticks: int = 3
    bitrix_health_cooldown_hours: int = 24
    media_capture_enabled: bool = True
    media_capture_keep: int = 50
    media_capture_ttl_seconds: int = 86400

    # TourVisor — кабинетные креды подходят и для XML API (проверено 19.06.2026)
    # Суточная квота тарифа TourVisor. При исчерпании бот не падает, а отвечает всем
    # «поиск временно недоступен» — тихо, без алерта. Счётчик + предупреждение владельцу
    # на пороге: узнать об исчерпании до клиентов, а не от клиентов. 0 = не следить.
    tourvisor_daily_quota: int = 3000
    tourvisor_quota_alert_ratio: float = 0.7
    tourvisor_login: str = ""
    tourvisor_pass: str = ""
    # Приблизительный курс нужен только для машинной пометки «в бюджет/выше». Клиенту
    # цену не пересчитываем: для брони менеджер всё равно проверяет актуальный курс.
    currency_rates_to_usd: dict[str, float] = {
        "USD": 1.0, "EUR": 1.08, "KGS": 0.0115, "RUB": 0.011,
    }

    # Хранилище
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/frunze"
    redis_url: str = "redis://localhost:6379/0"
    state_backend: Literal["memory", "redis"] = "memory"  # прод: STATE_BACKEND=redis
    state_ttl_seconds: int = 7 * 24 * 3600  # неактивный диалог живёт 7 дней

    # CRM (портал один — облако getvisakg.bitrix24.kz; вебхук портал-уровня)
    crm_backend: Literal["stub", "postgres", "bitrix24"] = "stub"
    bitrix24_webhook_url: str = ""
    # ⚠️ Бот создаёт ЛИДЫ (не сделки): воронки Bitrix начинаются после оплаты, менеджер
    # конвертит Лид→Сделку сам. Поэтому CATEGORY_ID лиду НЕ задаётся — эта карта пока не
    # используется (оставлена на будущее, если заведём конвертацию/распределение по воронкам).
    bitrix_category_by_funnel: dict[str, str] = {}
    # [?] Внутренняя стадия бота → STATUS_ID ЛИДА Bitrix (напр. "IN_PROCESS"); пусто → не двигаем.
    bitrix_stage_map: dict[str, str] = {}
    bitrix_pipeline_enabled: bool = False
    # Карточка едет по собранным фактам, даже когда диалог ведёт менеджер. Замер 21.08.2026:
    # перехвачено 69–88% туровых диалогов, 64 из них с полной квалификацией стояли в NEW, а
    # в портале 45 из 59 туровых лидов вообще никем не двигались. Перехват означает «менеджер
    # пишет в чат», а не «менеджер двигал карточку» — от перезаписи ручного переноса защищают
    # frozen_manual, терминальные статусы и движение только вперёд. Дефолт OFF.
    bitrix_stage_catchup_enabled: bool = False
    bitrix_stage_catchup_days: int = 30      # как глубоко в прошлое догоняем стадии
    bitrix_stage_catchup_limit: int = 25     # карточек за тик: каждая — два запроса к порталу
    # Карточка уходит из «Новый лид», как только с клиентом начали работать, — не дожидаясь
    # полной квалификации. Замер 07.09: 340 из 426 туровых лидов стояли в NEW, потому что
    # порог «направление + даты + туристы» проходят 11% диалогов — 85% забирает менеджер
    # раньше. У виз этой беды нет: там карточки двигают руками сами менеджеры (Медина 322
    # перевода за месяц, Элиза 242), а по турам Адеми 13, Айсина 0. Дефолт OFF.
    bitrix_stage_dialog_started_enabled: bool = False
    # Сторож самого контроллера карточек. 07.09 догоняющий проход сутки отдавал moved=0
    # при непустой очереди, и это не увидел никто: stats уходили только в log.info.
    # Пороги калибруются на истории прогонов, дефолт OFF — детектор, который пишет
    # человеку, включается отдельным решением после замера.
    pipeline_controller_alert_enabled: bool = False
    pipeline_stall_runs: int = 3             # прогонов подряд «очередь есть, движения нет»
    pipeline_silence_hours: float = 2        # столько часов без прогона = джоба встала
    pipeline_errors_per_day: int = 20        # ошибок портала за сутки, выше — поломка
    pipeline_alert_cooldown_hours: float = 12
    # Досье в карточке ведётся и при перехвате. Требование заказчика по турам: бот ведёт
    # карточку сам, менеджер лишь сверяется с клиентом в офисе. Замер 21.08: 8 из 11 туровых
    # диалогов перехвачены — при старом правиле сводка не появлялась почти нигде. От затирания
    # ручной правки защищает проверка владения полем по содержимому. Дефолт OFF.
    dossier_when_intercepted_enabled: bool = False
    # Свежие факты доносятся в уже записанное досье. Замер 14.09: у 28 из 52 туровых
    # диалогов бот знал направление, а в карточке его не было — досье записалось пустым в
    # начале, а дочитывание после перехвата обновляло только нашу базу. Дефолт OFF.
    dossier_refresh_enabled: bool = False
    # Туровые поля самого портала («Какая страна ?», «Даты поездки ?», «Количество
    # туристов»). Менеджер смотрит на поля, а не в комментарий: 14.09 они были пусты во всех
    # 165 свежих карточках. Пишем только в ПУСТОЕ поле — рука человека главнее. Дефолт OFF.
    bitrix_lead_fields_enabled: bool = False
    # Досье на ОБЩЕЙ карточке Открытой линии (замер 11.09: 74 карточки, на одной 19
    # клиентов). Без подписи бот перезаписывал комментарий целиком, и менеджер читал
    # сводку последнего написавшего как сводку про всех. С флагом каждая секция подписана
    # номером клиента, чужие секции сохраняются, показываем 10 свежих. Дефолт OFF.
    dossier_shared_cards_enabled: bool = False
    # Сторож всплеска сбоев шлёт в Telegram, когда WhatsApp-адресат не задан. Замер 15.09:
    # ALERT_WHATSAPP_TO и ALERT_BOT_ID на проде пусты, поэтому `watchdog.run` выходил
    # первой строкой и молчал — при живом Telegram-канале с двумя получателями. Дефолт OFF:
    # оживший сторож начинает писать людям, это включают решением, а не деплоем.
    watchdog_telegram_enabled: bool = False
    # Тревога «бот не получал сообщений ~N мин» по тишине ВСЕХ каналов разом. Замер 23.09:
    # за 14 дней 45 дневных пауз клиентов дольше 30 мин (~3 в день) — обычное затишье, а
    # алерт советует «проверить Wappi/вебхуки». 23.09 в 20:34 так и вышло: вебхуки живы
    # (эхо менеджеров шло), клиенты просто молчали. Мёртвый канал ловит сторож v3 по
    # статусу профиля Wappi. Дефолт OFF: сторож сбоев работает, тишина — только по решению.
    watchdog_silence_enabled: bool = False
    tour_facts_enabled: bool = False
    # Группа больше 8 взрослых: искать на двоих вместо «поиск недоступен» (01.12.2026).
    tours_group_search_enabled: bool = False
    bitrix_autodeal_enabled: bool = False
    # Привязывать ли к сделке контакт клиента. В Битриксе телефон живёт у контакта, а не
    # у сделки: без него менеджер не может позвонить прямо из карточки. Но это НОВЫЕ
    # записи в CRM заказчика, поэтому по умолчанию выключено — включаем по его слову.
    bitrix_deal_contact_enabled: bool = False
    # Обратное чтение продаж из портала — сейчас единственный автоматический учёт продаж,
    # поэтому дефолт ON (сохраняет текущее поведение). Выключается при отказе от Bitrix.
    bitrix_read_back_enabled: bool = True
    bitrix_read_back_days: int = 45
    bitrix_deal_category_id: str = "27"
    bitrix_deal_stage_id: str = "C27:NEW"
    # --- в какую карточку пишет бот (разобрано на живом портале 06.08.2026) --------
    # В Битрикс идут ДВА потока лидов на одного клиента: интеграция Wappi через
    # Открытые линии (SOURCE_ID вида «25|02A4708D-EC6C», ответственный проставлен
    # очередью — там работают менеджеры) и наш бот (SOURCE_ID «CALL», 604 лида на
    # служебном аккаунте вебхука — туда не смотрит никто). Флаг переключает бота на
    # карточку Открытой линии; дефолт False — выкатываем, ничего не меняя.
    # Адрес портала для КЛИКАБЕЛЬНЫХ ссылок в уведомлениях (не для API — там вебхук).
    # Визовые менеджеры работают в Битриксе и просили, чтобы утренний бриф кидал сразу
    # в нужную карточку: «чтобы утром сразу на битрикс перекидывала, чтобы мы сразу
    # их нашли и от этого отвечали» (встреча 06.08). Пусто → ссылки нет.
    bitrix_portal_url: str = ""
    bitrix_prefer_openline_lead: bool = False
    # Сколько ждать лид Открытой линии, прежде чем завести свой. Из 12 наших лидов
    # у 6 близнец от Wappi появился в ту же минуту — без ожидания дубль неизбежен.
    bitrix_openline_wait_seconds: int = 600
    # Запасной путь: если лид Открытой линии так и не появился, свой лид обязан уйти
    # менеджеру, а не служебному аккаунту. bot_id -> ID пользователя Битрикса.
    bitrix_assignee_by_bot: dict[str, str] = {}
    # Точнее предыдущей карты: на getvisa менеджеров двое (Медина 96451, Элиза 110841),
    # и канал не говорит, чей это диалог. Логин владельца -> ID пользователя Битрикса;
    # пусто или логина нет в карте — падаем обратно на bitrix_assignee_by_bot.
    bitrix_assignee_by_manager: dict[str, str] = {}
    # Зеркалирование диалога в Bitrix как ЛИД + комментарии (ТЗ 02.07 п.3). Отдельный
    # best-effort сайд-канал, НЕ зависит от crm_backend. Дефолт OFF — включается флагом из БД.
    bitrix_mirror_enabled: bool = False

    # Подборка туров карточками, как её присылают менеджеры (встреча 11.08). Дефолт OFF —
    # выкатываем, ничего не меняя. Публичный адрес нужен для ссылки «Подробнее здесь»:
    # пусто → карточки уйдут без ссылки, это не авария.
    tours_cards_enabled: bool = False
    public_base_url: str = ""

    # Рейсы в карточке (просьба Гриши 02.10.2026: шаблон, как шлют туроператоры). Данные
    # из `actdetail.php` — время туда-обратно, авиакомпания, багаж. Дефолт OFF, потому что
    # это не бесплатно: замер на проде 02.10 — пять туров 18–22 с против 4 с на весь
    # нынешний подбор. Владелец выбрал полную карточку, зная цену ожидания; тумблер
    # оставляет откат мгновенным, если клиенты начнут отваливаться на ожидании.
    tour_flights_enabled: bool = False

    # Инбокс панели страницей, а не всей базой. Замер на проде 02.10.2026: `/admin/inbox`
    # отдавал 1.95 МБ HTML и 1012 карточек одним ответом, и этот же список перезагружает себя
    # каждые 10 секунд — порядка 12 МБ в минуту на телефон менеджера. Дефолт OFF: список
    # диалогов — рабочая реальность менеджеров, откат должен быть тумблером.
    # Новый визуальный язык панели (требование Алана 02.10.2026: «всё менять, но чтобы
    # функционал тот же»). Дефолт OFF — вид это рабочая реальность менеджеров, и откат
    # обязан быть тумблером, а не выкаткой. ON → бирюзовая палитра, Onest вместо Fira,
    # полноценная тёмная тема. Разметка и классы в обоих режимах одни и те же.
    admin_new_look_enabled: bool = False
    # Чат включается отдельно от оболочки панели, чтобы их можно было откатывать
    # независимо. ON включает «Пальму»: читаемые пузыри, компактную шапку и досье.
    admin_chat_redesign_enabled: bool = False
    # Экран «Фокус»: один следующий клиент вместо трёх экранов, отвечающих на один и тот
    # же вопрос «с кем работать сейчас» (доска, «Покупатели сегодня», «Горячий лист»).
    # Дефолт OFF: выключили — маршрута нет, меню прежнее.
    admin_focus_enabled: bool = False
    # «Рабочий день» и карточка услуги (E2-06). Дефолт OFF: выключили — маршрутов нет,
    # ссылки в меню нет, панель прежняя. Отдельно от `service_cases_enabled`, который
    # гейтит ЗАПИСЬ: можно включить показ на реальных данных, не открывая операции.
    admin_workday_enabled: bool = False
    # Простой режим (21.10, требование заказчика «снизить порог входа»): вторичные
    # действия прячутся до того момента, когда они применимы, а менеджер после входа
    # попадает на «Фокус» — один клиент за раз. Ни одна возможность не удаляется:
    # замер 21.10 показал 199 интерактивных элементов в инбоксе при том, что рабочий
    # путь менеджера задействует пять. Дефолт OFF: выключили — панель прежняя.
    panel_simple_mode_enabled: bool = False
    # Пилот анкеты въезда из визовой услуги: прежний full-admin scope, default OFF.
    admin_kg_entry_enabled: bool = False
    # DEC-07 authority must be explicitly configured after an owner decision.
    # Empty defaults deny publication; these values are never editable in forms.
    kg_knowledge_publishers: list[str] = Field(default_factory=list)
    kg_knowledge_policy_ref: str = ""
    kg_knowledge_policy_sha256: str = ""
    # No document/privacy/source approval or reviewer identity is implied by default.
    kg_document_package_policy: dict = Field(default_factory=dict)
    # Empty until storage/privacy/retention and named uploaders are authorized.
    kg_document_quarantine_policy: dict = Field(default_factory=dict)
    # Explicit named-operator authority for selected procedural source edges.
    kg_process_execution_policy: dict = Field(default_factory=dict)
    # Explicit portal observation storage/mapping/manual verification authority.
    kg_portal_observation_policy: dict = Field(default_factory=dict)
    # Explicit source/privacy/operator authority for the local applicant interview.
    kg_interview_policy: dict = Field(default_factory=dict)
    # Executable qualification predicates/product routes need separate source approval.
    kg_qualification_policy: dict = Field(default_factory=dict)
    kg_assessment_policy: dict = Field(default_factory=dict)
    # Internal quotation recipes require explicit source/commercial authority.
    kg_quote_policy: dict = Field(default_factory=dict)
    kg_specialist_policy: dict = Field(default_factory=dict)
    # Conditional review reminders require separate source/person/task authority.
    kg_work_review_authorities: list[dict] = Field(default_factory=list)
    kg_actual_anchor_policy: dict | None = None
    kg_conditional_deadline_authorities: list[dict] = Field(default_factory=list)
    kg_operator_sop_authorities: list[dict] = []
    kg_notification_storage_policy: dict = Field(default_factory=dict)
    # Permanent stops are enrolled only under explicit authority, on activated Wappi profiles.
    kg_channel_guard_scopes: list[dict] = Field(default_factory=list)
    kg_channel_stop_policy: dict = Field(default_factory=dict)
    # Exact managed routes remain denied when the separate typed authority is absent.
    kg_dialogue_managed_routes: list[dict] = Field(default_factory=list)
    kg_typed_dialogue_authority: dict = Field(default_factory=dict)
    # Secure-флаг на cookie сессии. На проде ОБЯЗАТЕЛЕН (TLS терминирует nginx) и потому
    # True по умолчанию. Выключается только для локального просмотра панели по http —
    # иначе браузер не сохранит cookie и войти в панель на localhost нельзя.
    session_https_only: bool = True
    admin_inbox_limit_enabled: bool = False
    # Сколько карточек на странице. 60 — это около десяти экранов телефона; живых диалогов
    # за неделю на проде 213 из 3757, так что страница покрывает работу целиком.
    admin_inbox_page_size: int = 60

    # Реестр ботов. Переопределяется JSON-строкой в env BOTS='[{...}, ...]'.
    bots: list[BotConfig] = DEFAULT_BOTS

    # Админ-панель (канбан + чат + перехват). Бэкенд лога диалогов и доступ.
    panel_backend: Literal["memory", "postgres"] = "memory"  # прод: PANEL_BACKEND=postgres
    admin_enabled: bool = True
    crm_standalone_enabled: bool = False
    crm_public_origin: str = ""
    crm_database_name: str = "frunze_crm"
    crm_release_revision: str = ""
    # B1 (14.10): "standalone" — своя пустая БД (R9); "bot" — БД и Redis работающего бота,
    # переписка и перехват. Отправка клиенту в режиме bot — отдельный флаг, дефолт OFF.
    crm_data_mode: str = "standalone"
    # B2a (14.10, к пилоту виз без Bitrix): файлы в панели. Оба OFF до проверки на тестовом
    # номере (S1). Лимит — свой, в документации Wappi размера нет.
    panel_send_media_enabled: bool = False
    panel_media_view_enabled: bool = False
    panel_send_media_max_mb: int = 10
    # B2b/B2c (14.10): очередь «ждут ответа» и уведомление владельцу. X минут — ЖДЁТ РЕШЕНИЯ
    # ГРИШИ (дефолт 30). Считаются рабочие минуты по часам приёма (schedule.py).
    pilot_reply_sla_minutes: int = 30
    # Въездные визы в КР (ТЗ Гриши v1.1). Главный флаг ветки и отдельный флаг РЕЧИ:
    # второй позволяет выкатить движок и карточку, не разрешая боту произносить правила.
    kg_entry_enabled: bool = False
    kg_entry_say_confirmed_enabled: bool = False
    # Поиск по базе знаний ТЗ (блоки 1-2, 5-13, 15-17) в руках бота. Отдельный флаг от
    # речи по единицам: движок режима въезда и база знаний — разные источники с разной
    # приёмкой. Дефолт OFF, per-bot ключ `kg_entry_knowledge_enabled:<bot_id>`.
    kg_entry_knowledge_enabled: bool = False
    # Стоп-факторы ТЗ 4.1, которые распознаёт КОД по реплике клиента, а не модель по
    # промпту. Пока только 4.1 «цель работа, а просит туристическую/деловую». Дефолт
    # OFF: ветка уже на боевом номере GetVisa, и это поведение клиент увидит сразу.
    # Per-bot ключ `kg_entry_stop_factors_enabled:<bot_id>`.
    kg_entry_stop_factors_enabled: bool = False
    # Маршрутизация v2: основы слов вместо точных фраз, «Бишкек» сам по себе ветку не
    # включает, кыргызский язык, и четвёртый исход — уточняющий вопрос о направлении
    # вместо молчаливого ухода в выездную воронку. Дефолт OFF: решает, какой клиент в
    # какую воронку попадёт на боевом номере. Per-bot `kg_entry_routing_v2_enabled:<bot>`.
    kg_entry_routing_v2_enabled: bool = False
    # Изоляция въездного клиента от ВЫЕЗДНЫХ автоответов на том же номере (PM-ревью
    # 30.10.2026): выездной FAQ («какие документы» → «страховка, справка с работы»;
    # «сколько стоит» → «назову официальный прайс») и выездной ремень валидатора
    # «рабочими визами не занимаемся (США: B1/B2…)» срабатывали на иностранце, который
    # едет В Кыргызстан. Дефолт OFF: меняет ответы клиенту на боевом номере GetVisa.
    # Per-bot `kg_entry_outbound_isolation_enabled:<bot_id>`.
    kg_entry_outbound_isolation_enabled: bool = False
    # Фактические сборы за электронную визу в КР (ответ Марселя 13.11.2026): бот называет
    # их сам на прямой вопрос о цене визы. Отменяет для этих строк решение 21.10 «во
    # въездной ветке сумм не называем» — оно держалось на том, что фактических сумм не
    # было. Дефолт OFF: цена клиенту. Per-bot `kg_entry_fees_reply_enabled:<bot_id>`.
    kg_entry_fees_reply_enabled: bool = False
    # Деловая поездка в США — 600 $ (Гриша 05.11, Марсель 13.11.2026). Без флага бот на
    # любой вопрос о цене по США называет туристические 250 $. Дефолт OFF: цена клиенту.
    visa_usa_business_price_enabled: bool = False
    # Доступ визового менеджера к въездной CRM по PDF (`/admin/kg-entry/*`,
    # `/admin/case/{id}/kg-entry/*`). Без него все эти экраны — только полный админ.
    # При ON менеджер направления «визы» работает по СВОИМ услугам; публикация знаний,
    # решения по единицам и импорт остаются админскими. Дефолт OFF (права).
    kg_entry_manager_access_enabled: bool = False
    panel_missing_cards_enabled: bool = False
    # Замена Bitrix (30.10): «Новый клиент» вручную и заметки/карточка клиента. Оба OFF.
    panel_manual_lead_enabled: bool = False
    panel_client_card_enabled: bool = False
    # ТЗ TASK-04: «Передать менеджеру…» переносит и открытые задачи клиента. OFF.
    reassign_moves_tasks_enabled: bool = False
    # ТЗ MSG-02: таймаут/обрыв после отправки — «неизвестно», повтор только с подтверждением. OFF.
    panel_send_once_enabled: bool = False  # M2: текст обычной панели
    panel_send_unknown_status_enabled: bool = False
    # Страница «Архив Битрикса» (поиск старого клиента по телефону в JSONL-архиве,
    # `scripts/bitrix_archive_export.py`). Каталог архива на сервере. OFF; только админ.
    panel_bitrix_archive_enabled: bool = False
    bitrix_archive_dir: str = ""
    # «Сводка пилота» для руководителя направления (30.10). OFF. Руководители — логины по
    # направлениям, JSON: {"visa": ["grisha"], "tours": []}. Полный админ видит всё и без списка.
    # Колонки доски по направлению — решение Алана 11.11.2026 по ответам Медины.
    # Визовая воронка в общей доске не читалась: у виз нет «подбора», зато есть
    # консультация и касания. Стадии не меняются, меняются названия и порядок
    # колонок. Дефолт OFF: доска — то, что менеджер видит каждый день.
    board_columns_by_direction_enabled: bool = False
    # Показ Грише 14.11.2026: «показывает старые лиды, а не свежие». Входящие, Фокус,
    # доска и поиск сортировали по «дольше всех ждёт ответа» — и наверх всплывали
    # брошенные диалоги месячной давности, а свежие уходили за обрезку страницы.
    # С тумблером: ждущие ответа не дольше `panel_fresh_wait_cap_hours` — наверху
    # (внутри по-прежнему дольше ждёт — выше), всё остальное — по свежести последнего
    # сообщения. Доска и поиск — по свежести. Ничего не скрывается. Дефолт OFF.
    panel_fresh_first_enabled: bool = False
    panel_fresh_wait_cap_hours: int = 72
    # Замер 27.11.2026: доска виз под Гришей — 6.5 МБ HTML, 2692 карточки одной
    # страницей, и опрос перерисовывает её целиком каждые 15 с. Отсюда «панель лагает»
    # на показе. С тумблером в колонке рисуются первые `panel_board_column_cap`
    # карточек, счётчик колонки — полный, кнопка «Показать все» снимает обрезку.
    # Метрики считаются по всем карточкам. Дефолт OFF.
    panel_board_column_cap_enabled: bool = False
    panel_board_column_cap: int = 50
    # Просьба Алана 30.11.2026: диалоги, где последнее сообщение старше N дней, — в
    # отдельную последнюю колонку доски, чтобы не мешали новым. Стадия не меняется. OFF.
    board_stale_column_enabled: bool = False
    board_stale_days: int = 30
    panel_pilot_summary_enabled: bool = False
    panel_direction_leads: dict[str, list[str]] = {}
    # Ответы заказчика 2.1 и 2.2 от 05.11.2026. Два ОТДЕЛЬНЫХ флага, оба OFF — чтобы
    # на проде выключать по одному, а не всё разом (решение Алана). Меняют права
    # доступа к клиентским данным, поэтому класс C: ревью до включения.
    # 2.1 — менеджер видит всех клиентов своего направления (сейчас только своих).
    manager_sees_direction_cases_enabled: bool = False
    # 2.2 — менеджер может забрать клиента коллеги внутри своего направления, включая
    # живую переписку. Отменяет прежнее правило «перехват чужого запрещён» в границах
    # направления; между направлениями запрет остаётся.
    manager_can_take_colleague_dialog_enabled: bool = False
    # Ответ заказчика 2.5 от 05.11.2026: рабочее окно CRM. Сторож «клиент ждёт»
    # считает ожидание в РАБОЧИХ минутах направления (туры с 9:00, визы с 10:00 —
    # app/core/schedule.py, решение Гриши 09.08), а не в календарных. Иначе он тикает
    # ночью и у виз с 9 до 10, когда менеджеров нет. Второго источника правды о часах
    # не заводим: берём тот же reply_sla.working_minutes. Дефолт OFF — сторож пишет
    # человеку сам, порог меняется, значит нужна калибровка на истории прода.
    awaiting_working_hours_enabled: bool = False
    pilot_reply_queue_enabled: bool = False
    pilot_reply_alert_enabled: bool = False
    crm_bot_send_enabled: bool = False
    # B3 (решение Алана 14.10, ТЗ §20): продажа = полная оплата по договору. Первый флаг —
    # после записи денег в панели считать баланс и ставить won диалогу; второй — вечерняя
    # ссылка sale_check не пишет CONVERTED в Bitrix и ведёт к договору в панели. Оба OFF.
    sale_by_full_payment_enabled: bool = False
    sale_check_panel_contract_enabled: bool = False
    admin_user: str = "admin"
    admin_password: str = "frunze"  # ПРОД: переопределить ADMIN_PASSWORD!
    # Аккаунты менеджеров: JSON в env MANAGERS='[{"login":"sezim","name":"Сезим","password":"..."}]'.
    # Пусто → один менеджер из admin_user/admin_password (обратная совместимость).
    managers: list[ManagerConfig] = []
    # Watchdog-алерты: уведомлять админа в WhatsApp при тишине вебхуков / всплеске сбоев.
    # Пусто → алерты выключены. alert_bot_id — id бота (профиля), от чьего имени слать.
    alert_whatsapp_to: str = ""          # номер админа (chat_id), напр. 996700...@c.us или 996700...
    alert_bot_id: str = ""               # с какого бота слать (frunze_tours|getvisa)
    alert_silence_minutes: int = 30      # тишина дольше → алерт
    alert_fail_threshold: int = 5        # столько новых сбоев за тик → алерт (всплеск)
    # Медленная деградация. 17-22.09 OpenRouter отдавал 402 ровным потоком (~1.7 сбоя за
    # тик при пороге 5), и сторож молчал шесть дней. Окно ловит именно это. Порог взят
    # не из головы: прогон `scripts/watchdog_replay.py` по 30 дням прода — см. его шапку.
    alert_fail_window_minutes: int = 60
    alert_fail_window_threshold: int = 6
    # Честная отписка при сбое LLM вместо «вернусь к вам» + диалог остаётся неотвеченным,
    # чтобы сторож `awaiting` позвал человека. Меняет то, что читает клиент → по умолчанию
    # OFF, включается отдельным решением (тумблер `llm_fallback_handoff_enabled`).
    llm_fallback_handoff_enabled: bool = False
    alert_cooldown_minutes: int = 60     # не повторять один и тот же алерт чаще
    alert_awaiting_minutes: int = 10     # клиент ждёт живого менеджера дольше → алерт команде
    # Напоминание владельцу диалога в личный Telegram о клиенте, который ждёт
    # человека. Default OFF; рантайм-ключ `awaiting_telegram_enabled`. Сторож на
    # WhatsApp-номер команды существовал и не сработал ни разу: ALERT_WHATSAPP_TO
    # на проде пуст (замер 11.09), а личный телеграм менеджеров уже работает.
    awaiting_telegram_enabled: bool = False
    # Старше этого не напоминаем: лид недельной давности уже мёртв, звонок по нему
    # только злит менеджера (то же правило, что в догоняющей отправке заявок).
    awaiting_max_age_hours: int = 24
    # Тот же потолок, но в РАБОЧИХ часах — используется только при
    # `awaiting_working_hours_enabled`. Отдельным числом, а не пересчётом 24: ревью
    # 09.11.2026 показало, что «24 рабочих часа» это 2,4 рабочих дня (окно 9/10–19),
    # то есть 3–4 календарных, и недельный лид снова будил бы менеджера. Замер на
    # пн 11:00, канал getvisa: клиент субботнего вечера — 1 рабочий час, вечер
    # пятницы — 11, четверг — 27. Отсюда 12: живое ожидание проходит, недельное нет.
    awaiting_max_age_working_hours: int = 12
    # Сколько раз всего напоминать по одному ожиданию. Замер первых суток: 279
    # напоминаний на 36 диалогов, рекорд 23 по одному. Менеджер приходил в 16 случаях
    # из 36 — значит работает первое-второе, а дальше это уже не напоминание.
    awaiting_max_pings: int = 2
    # Бот молча дочитывает переписку и дозаполняет карточку, пока диалог ведёт менеджер.
    # Клиенту при этом не пишет и стадию не двигает. Default OFF; рантайм-ключ
    # `facts_when_silent_enabled`, есть per-bot вариант — обкатываем по одному каналу.
    facts_when_silent_enabled: bool = False
    # Писать ли в карточку бюджет, названный в разговоре. Отдельно от остальных полей:
    # ошибка в бюджете дороже — раньше он уезжал в сумму сделки. Default OFF; рантайм-ключ
    # `tour_facts_budget_enabled`, есть per-bot вариант.
    tour_facts_budget_enabled: bool = False

    # Дебаунс входящих: клиенты пишут дробно (несколько коротких сообщений подряд). Бот ждёт
    # «тихое окно» этой длины, склеивает реплики и отвечает одним ходом LLM (без задвоений).
    # 0 = выключено (синхронная обработка как раньше). Прод: DEBOUNCE_SECONDS=8.
    debounce_seconds: float = 0.0

    # Автодожим: проактивный пинг клиентам, замолчавшим на этапе квалификации.
    readiness_rescore_enabled: bool = True   # ghost-ре-скоринг тира (застойный неготовый → noise)
    # Авто-исход через LLM (advisory): классифицирует won/lost/ghosted по переписке. ВЫКЛ по умолчанию
    # (стоит денег + пишет в отдельное поле outcome_inferred, ручной outcome не трогает).
    outcome_infer_enabled: bool = False
    outcome_infer_stale_hours: int = 24      # диалог без активности дольше → кандидат на классификацию
    outcome_infer_max_per_run: int = 20      # потолок вызовов LLM за прогон (бюджет)
    # Не пересуживать «active», если с прошлого раза в диалоге не появилось сообщений.
    # 28.09.2026: 2837 диалогов висят в `active`, sweep берёт по 20 в час — и крутит одни и
    # те же мёртвые диалоги по кругу (полный обход ~6 суток, потом заново). 27.09 это дало
    # 499 вызовов LLM на $0.60 при шести ответах живым клиентам. Флаг OFF: включаем решением.
    outcome_infer_skip_unchanged_enabled: bool = False
    # «Профиль авторизован, но приложение не `open`» — переподключение Wappi, а не разлогин:
    # QR тут не при чём. 27.09.2026 такая серия держалась 64 минуты синхронно по трём
    # профилям, и сторож отправил три тревоги «сканируйте QR» — при том что канал
    # frunze_tours_sezim в эти же минуты принимал голосовые и документы от клиентов.
    # Порог 90 мин взят от замера (64 мин + запас), настоящий разлогин 03.08 держался 12 часов.
    wappi_connecting_grace_enabled: bool = False
    # Та же правда — во второй двери: сторож ТИШИНЫ советует сканировать QR, когда
    # `profile_health` видит не-`open`. При живой авторизации это переподключение, и
    # совет уводит владельца чинить работающее (так уже было 01.09.2026).
    wappi_reconnecting_advice_enabled: bool = False
    wappi_connecting_grace_minutes: int = 90
    # Касания до договора — НАПОМИНАНИЯ менеджеру, не сообщения бота (ответы Медины
    # 11.11.2026, вопросы 2 и 3). Бот создаёт задачу владельцу лида, текст кладёт в
    # комментарий; менеджер отправляет сам своими словами. Дефолт OFF.
    # Причина закрытия лида из справочника Медины (ответы 11.11.2026, вопрос 5).
    # Дефолт OFF: меняет то, что менеджер жмёт каждый день.
    lost_reason_enabled: bool = False
    # Отдельные поля визовой карточки: гражданство, страна, тип визы, даты, стоимость
    # (ответы Медины 11.11.2026, вопрос 6; её же отчёт «клиенты по странам», вопрос 21).
    # Заполняет менеджер руками — автозаполнения нет осознанно, см. замер в
    # `app/integrations/crm/db.py` над колонками. Дефолт OFF.
    visa_card_fields_enabled: bool = False
    # Страница отчётов по списку Медины (её ответы по воронкам, раздел «Отчёты и
    # доступ»). Метрики без данных показывают ПРИЧИНУ, а не ноль. Дефолт OFF.
    panel_reports_enabled: bool = False
    reports_data_aware_enabled: bool = False
    # Правка Медины 12.11.2026: «комбинированный вариант» — когда менеджер начал
    # общение, система сама переводит лид из «Новый лид» во «В работе», остальные
    # стадии менеджер меняет сам. Признак — сообщение с отправителем `manager`
    # (в том числе зеркало из WhatsApp и Битрикса). Дефолт OFF: замер на проде
    # 12.11.2026 — переедет 1279 карточек из 2239.
    auto_stage_on_manager_reply_enabled: bool = False
    auto_stage_funnels: list[str] = ["visa"]   # её правка про визы; туры отдельно
    visa_touch_tasks_enabled: bool = False
    # Гигиена касаний (симуляция 30.11.2026): исход «Оплатил»/«Слился» снимает открытые
    # касания; касание не ставится, если по клиенту человек уже поставил открытую задачу на
    # сегодня или просроченную. Дефолт OFF.
    touch_hygiene_enabled: bool = False
    # Автозадача бота «позвонить» закрывается, когда менеджер написал клиенту после её
    # создания (`app/core/task_autoclose.py`). Дефолт OFF; завал 28.11.2026: 4723 задачи.
    task_autoclose_on_reply_enabled: bool = False
    # Помощник CRM, этап 1 (только чтение): `app/assistant/`, ТЗ docs/task-crm-assistant-stage1.md.
    # Общий тумблер `assistant_enabled` + персональный `assistant_enabled:<логин>` (пилот).
    assistant_enabled: bool = False
    assistant_daily_limit: int = 100        # вопросов на человека в сутки
    assistant_model: str = ""               # пусто → llm_model_cheap
    touch_after_days: list[int] = [1, 3, 6]   # её график: 1 день, 3 дня, 5–7 дней
    touch_funnels: list[str] = ["visa"]       # её направление; туры отдельным решением
    touch_batch_limit: int = 20               # задач за прогон (урок дожима 07.09: 818 залпом)
    touch_max_age_days: int = 30              # молчит дольше — это рассылка, не касание
    # Замер 11.11.2026: под первое касание подходило 201 визовый лид, а Медина
    # на выезде одна. Порция за прогон завал не лечит — растягивает; поэтому
    # суточный бюджет новых касаний на одного менеджера.
    touch_daily_limit: int = 10
    # Автоперевод в «Не реализовано» после всех касаний — ответ Медины на вопрос 4:
    # «Если клиент не отвечает, переводим его в стадию „Не реализовано“ с причиной
    # „Не выходит на связь“». Дефолт OFF: это запись исхода в карточку клиента.
    auto_close_after_touches_enabled: bool = False
    auto_close_after_days: int = 7        # молчания ПОСЛЕ последнего касания
    auto_close_batch_limit: int = 20      # закрытий за прогон
    # Предел на СУТКИ. Порция выше — предел на прогон, а прогон идёт каждые пять
    # минут: 288 раз в сутки. Без этого «не больше 20» в подсказке тумблера было
    # бы неправдой (аудит 12.11.2026).
    auto_close_daily_limit: int = 20
    followup_enabled: bool = False
    # Гейт блока дожима и ценовой вилки в системном промпте.
    dozhim_enabled: bool = False
    followup_after_hours: int = 24       # молчит дольше → ПЕРВЫЙ мягкий пинг
    followup_max_pings: int = 2          # максимум пингов на клиента (ритм ~2×/неделю), потом стоп
    followup_interval_hours: int = 84    # между повторными пингами (~3.5 суток) — не чаще
    noise_stale_days: int = 3            # пустой greeting без ответа бота старше N дней = мусор
    # Предохранители веерной рассылки. Сухой прогон 07.09.2026 на боевых данных: без них
    # первое включение дожима отправило бы 818 сообщений залпом по всей базе за месяцы.
    # Вечерний вопрос менеджеру «клиент оплатил?». Кнопка в панели живёт с июля и ей
    # воспользовались 1-3 раза за 90 дней: в момент продажи менеджер в WhatsApp, а не
    # в админке. Отсюда «Продано: 0» в еженедельной сводке владельцу при 251 обращении.
    # Класс C (пишем людям + правим боевой CRM), дефолт OFF.
    sale_check_enabled: bool = False
    sale_check_hour: int = 18            # час по Бишкеку, когда спрашиваем
    sale_check_max_items: int = 5        # диалогов в одном сообщении
    sale_check_min_age_hours: int = 12   # моложе — разговор ещё идёт, спрашивать рано
    sale_check_max_age_days: int = 14    # старше — менеджер уже не помнит разговор
    sale_check_snooze_days: int = 3      # «клиент думает» — через сколько спросить снова
    # Кому вечерний вопрос уходит. Пусто = ВСЕМ менеджерам с телеграмом (на 10.09 их
    # пятеро, включая визовых и заказчика). Класс C обкатывается на одном человеке,
    # поэтому список задаётся явно, а не «повезёт, что у остальных нет туровых диалогов».
    sale_check_managers: list[str] = []
    followup_batch_limit: int = 20        # сколько касаний уходит за один прогон
    followup_max_age_days: int = 14       # молчит дольше — не дожимаем, это уже спам
    followup_quiet_from: int = 22        # «тихие часы» (Бишкек, UTC+6): не слать с 22:00…
    followup_quiet_to: int = 9           # …до 09:00

    # Утренний «горячий лист» (Фаза 0 календаря звонков): раз в сутки утром по Бишкеку
    # cron-джоба собирает green/warm лидов и пушит менеджерам. ВЫКЛ по умолчанию. Экран
    # /admin/morning доступен всегда; Telegram-пуш — только если задан managers_telegram_chat_id
    # (+ telegram_bot_token). chat_id группы менеджеров можно завести позже без правки кода.
    morning_brief_enabled: bool = False
    morning_brief_hour: int = 9              # час Бишкека для отправки, окно [hour, hour+3); держать 0–20
    managers_telegram_chat_id: str = ""      # chat_id группы менеджеров (пусто → без Telegram-пуша)
    # Токен бота для пуша менеджерам. Пусто → фолбэк на telegram_bot_token (легаси демо-бот). Прод:
    # завести ВЫДЕЛЕННОГО бота менеджеров, чтобы пуш не зависел от тестовой песочницы.
    managers_telegram_bot_token: str = ""
    # Фикс-курс сом→$ ТОЛЬКО для тайбрейка сортировки чека в горячем листе (не для отображения —
    # там показываем как сказал клиент). Ручное обновление по необходимости, НЕ live-API. ~89 сом/$.
    som_to_usd_rate: float = 0.0112

    # Sprint 1 — персональный календарный Morning Brief менеджеру (задачи на сегодня +
    # ночные заявки) в его ЛИЧНЫЙ Telegram (ManagerConfig.telegram_chat_id). Отдельный
    # флаг от «горячего листа»; ВЫКЛ по умолчанию — включается на rollout. Окно отправки
    # и час берутся из morning_brief_hour (те же). Экран /admin/calendar работает всегда.
    calendar_brief_enabled: bool = False
    # Шаг 1 связки бот→календарь: при доставке брифа бот САМ ставит задачу-звонок
    # (kind=call, created_by='bot', на сегодня) на каждый owner-routed ночной лид —
    # чтобы утренний список звонков материализовался в календарь без ручного труда.
    # Идемпотентно: «ночные» уже исключают лидов с задачей на сегодня. Default OFF;
    # runtime key `calendar_autotask_enabled`. Требует calendar_brief_enabled.
    calendar_autotask_enabled: bool = False
    # P1.1 — главное требование встречи 29.07: «когда заявка заполнена — сразу скинуть,
    # чтобы клиент не ждал», ночью тоже. Пуш идёт ВЛАДЕЛЬЦУ диалога в личный Telegram в
    # момент, когда бот собрал заявку (stage → manager/office). Default OFF; runtime key
    # `instant_handoff_enabled`. Дедуп — условный UPDATE по conversations.handoff_notified_at.
    instant_handoff_enabled: bool = False
    # Ограничение из той же минуты записи: «главное, чтобы их это не доставало». Канал в
    # этом списке НЕ получает мгновенных пушей — его заявки уходят дайджестом в указанные
    # часы по Бишкеку. Это замена мгновенному пушу, а не добавка: два касания, не пять.
    instant_handoff_digest_bots: list[str] = []
    instant_handoff_digest_hours: list[int] = [12, 15, 19]
    # Догоняющая отправка (03.08): мгновенный пуш живёт только внутри хода диалога, и
    # если владельца в ту секунду не было — второй попытки не случалось никогда. Замер
    # на проде: 13 из 31 готовой заявки (42%) остались без уведомления, у ВСЕХ владелец
    # уже был. Default ON — сама фича на проде включена, а разрыв стоит живых лидов;
    # kill switch — runtime-ключ `instant_handoff_catchup_enabled`.
    instant_handoff_catchup_enabled: bool = True
    instant_handoff_catchup_window_hours: int = 72
    # Владелец бизнеса (Даулет, 30.07) хочет видеть готовые заявки ПО ОБОИМ направлениям, а
    # не только по своему — своего у него и нет. Пуш менеджеру адресный (по владельцу лида),
    # поэтому владельцу нужна отдельная копия. Список личных chat_id, НЕ логин в панели:
    # уведомления не требуют доступа к переписке клиентов.
    instant_handoff_cc_chat_ids: list[str] = []
    # Еженедельная тур-сводка ВЛАДЕЛЬЦУ (Грише) в личный Telegram: закрывает «не вижу
    # цифр по турам → не оправдать таргет». Только честные факты + ручные продажи;
    # AI-оценка отдельной строкой с пометкой. Default OFF; runtime key
    # `tours_summary_enabled`. Получатель — менеджеры admin=True с telegram_chat_id.
    tours_summary_enabled: bool = False
    tours_summary_weekday: int = 0            # день недели отправки (0=Пн), окно = morning_brief_hour
    # Блок «ночные заявки» брифа: показывать только СВЕЖИХ клиентов (последняя активность
    # за последние N часов по Бишкеку), а не весь открытый пайплайн менеджера. 16ч —
    # окно «вечер→утро», покрывает ночь и не тащит вчерашние/недельные лиды. Список на
    # обзвон, а не свалка. Сортировка внутри — дольше всех ждёт наверху.
    night_lookback_hours: int = 16
    # Необязательный префикс абсолютных ссылок на клиента в Telegram-брифе (напр.
    # https://panel.frunzetravel.kg). Пусто → относительный путь /admin/conversation/...
    admin_base_url: str = ""

    # Секрет подписи cookie-сессии (Starlette SessionMiddleware). ПРОД: SESSION_SECRET!
    session_secret: str = "change-me-frunze-session-secret"
    # Быстрый вход на странице логина (кнопки «войти как …» без пароля) — ТОЛЬКО для демо.
    # Выключить (DEMO_LOGIN=false) перед боевым запуском с реальными клиентами.
    demo_login: bool = False

    # WP1B domain shadow bridge: mirror live Conversation events into the new domain
    # entities (Contact/Identity/Dialog) as a best-effort, fail-safe side effect.
    # Default OFF; can be flipped at runtime via app_flags key `domain_shadow_enabled`.
    # Shadow writes NEVER change bot answers, webhooks, outbound, or the source of truth.
    domain_shadow_enabled: bool = False
    # Реестр услуг подключается отдельно: создание схемы не включает новый рабочий процесс.
    service_cases_enabled: bool = False
    # Visa round-robin ELIGIBILITY: explicit roster of visa-team manager logins (each
    # has its own Bitrix account). Temporary AVAILABILITY is a SEPARATE axis, toggled
    # per manager via app_flags key `manager_off:<login>`. The team is defined here —
    # NOT derived from the admin panel scope map. No cross-team (tours) routing.
    visa_manager_roster: list[str] = ["medina", "eliza"]

    # WP2 messaging foundation: mirror live inbound/outbound into the domain
    # CanonicalMessage/InboxEvent/OutboxJob ledgers. SEPARATE flag from the WP1B
    # contact/dialog shadow; default OFF; runtime key `messaging_shadow_enabled`.
    # These ledgers are NOT wired into live delivery and do NOT touch the Bitrix mirror.
    messaging_shadow_enabled: bool = False
    # Sprint 2: живое применение WP3-прав владения в админке. Default OFF; runtime
    # key `authz_enforce_enabled`. ON → писать можно только своим или ничьим клиентам
    # (ничей закрепляется за первым ответившим); чужой лид передаёт только полный
    # админ через «Переназначить». OFF → прежнее мягкое предупреждение «уже ведёт X».
    authz_enforce_enabled: bool = False
    # M1 (01.10.2026): разделение рабочих пространств по направлениям. Требование Даулета
    # и Алана — «невозможно читать», когда туры и визы в одном списке. Default OFF;
    # runtime key `admin_direction_split_enabled`. ON → инбокс, поиск и счётчики живут в
    # пределах одного направления, полный админ переключает его в шапке. OFF → прежний
    # смешанный список. Меняет рабочую реальность менеджеров, поэтому тумблером, а не
    # деплоем: откат мгновенный. Скоуп по ботам работает всегда и от флага не зависит.
    admin_direction_split_enabled: bool = False
    # Sprint 2: авто-назначение нового ВИЗОВОГО лида по round-robin (least-recently-
    # assigned по visa_manager_roster). Default OFF; runtime key `visa_autoassign_enabled`.
    # Назначение НЕ перехватывает бота — фиксирует владельца + опц. личный TG-пуш.
    visa_autoassign_enabled: bool = False
    # Пилот: single-manager назначение туровых лидов (закрывает owner-gap Morning Brief —
    # без owner ночной туровый лид не попадает в личный бриф менеджера). Default OFF;
    # runtime key `tours_pilot_assign_enabled`. ТОЛЬКО bot_id=frunze_tours, ТОЛЬКО если у
    # контакта нет активного tours-owner. Владелец из tours_pilot_manager (не хардкод).
    tours_pilot_assign_enabled: bool = False
    tours_pilot_manager: str = "ademi"        # login Адеми (совпадает с BOT_SCOPE_BY_MANAGER)
    # 30.07: туровых каналов ДВА, у каждого свой менеджер. Пара выше описывает ровно один,
    # поэтому второй канал оставался без владельца — а без владельца мгновенный пуш «заявка
    # готова» слать некому (в логах «no owner yet»). Карта bot_id → логин перекрывает пилота;
    # пусто = прежнее одноканальное поведение.
    tours_owner_by_bot: dict[str, str] = {}
    tours_pilot_bot_id: str = "frunze_tours"  # единственный боевой туровый WA-бот
    # Ночной режим: бот авто-отвечает ТОЛЬКО в ночное окно по Бишкеку (менеджеры днём
    # ведут вручную, ночью подхватывает бот). Default OFF; runtime key `night_mode_enabled`.
    # Окно [night_mode_from, night_mode_to) через полночь: 22→8 = с 22:00 до 08:00.
    # Работает поверх bots_enabled: если бот выключен кнопкой — ночь его не включит;
    # если включён — днём молчит, ночью отвечает. Входящие всё равно копятся в панель.
    night_mode_enabled: bool = False
    night_mode_from: int = 22                 # час Бишкека начала ночного окна (вкл)
    night_mode_to: int = 8                    # час Бишкека конца ночного окна (выкл)
    # Anti-loop thresholds (pure service; not enforced in the live path yet).
    antiloop_repeat_window_seconds: int = 60   # identical outbound within window = loop
    antiloop_runaway_window_seconds: int = 60  # window for the runaway burst check
    antiloop_runaway_max_outbound: int = 5     # >= N outbound w/o inbound in window = runaway

    def manager_list(self) -> list[ManagerConfig]:
        """Эффективный список менеджеров (с дефолтом из admin_user/admin_password)."""
        if self.managers:
            return self.managers
        return [ManagerConfig(login=self.admin_user, name="Менеджер", password=self.admin_password)]


settings = Settings()
