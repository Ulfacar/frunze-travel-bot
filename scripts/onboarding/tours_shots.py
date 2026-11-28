"""Скриншоты туровой инструкции docs/onboarding/kak-rabotat-v-paneli-tury.md (картинки t*.png).

Два режима, оба только локально и на выдуманных данных:

    .venv\\Scripts\\python.exe scripts\\onboarding\\tours_shots.py --stand
        поднимает стенд stand.py (сам stand.py не меняется) на http://127.0.0.1:8112
        и перед стартом сервера доливает туровое:
          * тумблеры, включённые на проде с 28.11: менеджер видит клиентов направления,
            может забрать клиента коллеги, «Новый лид» → «В работе» по ответу менеджера;
            проверка владения (authz_enforce) — как на проде;
          * второй туровый менеджер «ademi» (пароль demo) — чтобы показать «забрать у коллеги»;
          * подборку туров от бота (карточки + страница /t/<slug>), задачи Даулету,
            «горячих» клиентов для «Горячего листа»; отчёты включены для показа.
        Номера клиентов 996700000xxx, отели и имена выдуманы.

    .venv\\Scripts\\python.exe scripts\\onboarding\\tours_shots.py [t03 t07 ...]
        при запущенном стенде снимает картинки в docs\\onboarding\\img\\t*.png.
        Стенд после прогона «грязный» — для повтора перезапустите его.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
PORT = os.environ.setdefault("STAND_PORT", "8112")
os.environ.setdefault("STAND_URL", f"http://127.0.0.1:{PORT}")

OFFER_SLUG = "demtury2k7"
COLLEAGUE_CLIENT = "frunze_tours:996700000211"


# ======================================================================================
# Режим 1: стенд
# ======================================================================================
def run_stand():
    import asyncio
    import runpy
    from datetime import timedelta

    import uvicorn

    real_run = uvicorn.Server.run

    def seeded_run(self, *a, **k):
        _seed_tours()
        return real_run(self, *a, **k)

    def _seed_tours():
        from app.config import ManagerConfig, settings as s
        from app.integrations.panel import store as ps
        from app.integrations.panel.store import ConversationView, MessageView
        from app.integrations.tourvisor.cards import render_cards, render_block, offer_items
        from datetime import datetime, timezone

        # Тумблеры прода на 28.11 (см. задачу): stand.py держит их выключенными.
        for f in ("manager_sees_direction_cases_enabled",
                  "manager_can_take_colleague_dialog_enabled",
                  "auto_stage_on_manager_reply_enabled",
                  "authz_enforce_enabled",
                  "panel_reports_enabled"):        # отчёты: включено ли на проде — уточнить
            setattr(s, f, True)
        s.public_base_url = f"http://127.0.0.1:{PORT}"
        s.managers = list(s.managers) + [ManagerConfig(login="ademi", name="Адеми",
                                                       password="demo")]
        now = datetime.now(timezone.utc)
        mid = [900000]

        def add(phone, name, stage, ago_min, script, step_min=3, **extra):
            uid = f"frunze_tours:{phone}"
            last = now - timedelta(minutes=ago_min)
            msgs = []
            for i, (sender, text) in enumerate(script):
                mid[0] += 1
                msgs.append(MessageView(
                    sender=sender, text=text, id=mid[0],
                    created_at=last - timedelta(minutes=(len(script) - 1 - i) * step_min),
                    status="" if sender == "client" else "sent"))
            cv = ConversationView(user_id=uid, phone=phone, channel="whatsapp", chat_id=phone,
                                  bot_id="frunze_tours", funnel="tours", stage=stage,
                                  last_message_at=last, last_sender=msgs[-1].sender,
                                  last_text=msgs[-1].text[:120], qualification={"name": name},
                                  **extra)
            cv.messages = msgs
            ps._memory_store._conv[uid] = cv
            return uid

        # --- подборка от бота: выдуманные отели в формате ответа TourVisor
        def hotel(name, stars, region, price, sea, meal, room, flydate="10.01.2027"):
            return {"hotelname": name, "hotelstars": str(stars), "hotelrating": "4.3",
                    "countryname": "Турция", "regionname": region, "seadistance": str(sea),
                    "picturelink": "", "hoteldescription": "Выдуманный отель для инструкции.",
                    "tours": {"tour": [{"price": str(price), "currency": "USD",
                                        "flydate": flydate, "nights": "7", "room": room,
                                        "adults": "2", "child": "0",
                                        "mealrussian": meal, "operatorname": "Demo Tour",
                                        "tourid": f"demo-{price}"}]}}
        hotels = [hotel("Ornek Beach Hotel", 4, "Аланья", 1240, 150, "AI - Все включено",
                        "Standard Room"),
                  hotel("Ornek Garden Resort", 5, "Сиде", 1395, 300, "UAI - Ультра все включено",
                        "Deluxe Room"),
                  hotel("Ornek Park Hotel", 4, "Кемер", 1460, 80, "AI - Все включено",
                        "Family Room")]
        url = f"{s.public_base_url}/t/{OFFER_SLUG}"
        cards = render_cards(hotels, departure="Бишкек")
        bot_text = ("Нашла для вас варианты в Турции на 10 января, 7 ночей, всё включено. "
                    "Цены ориентировочные, точную стоимость подтвердит менеджер.\n\n"
                    + render_block(cards, offer_url=url))
        add("996700000207", "Нургуль А.", "progress", 12, [
            ("client", "Здравствуйте! Турция на двоих, с 10 января на 7 ночей, всё включено. "
                       "Бюджет до 1500$"),
            ("bot", "Здравствуйте, Нургуль! Я Адеми, ваш менеджер Frunze Travel 😊 "
                    "Сейчас посмотрю варианты из Бишкека."),
            ("bot", bot_text),
            ("client", "Ornek Garden Resort нравится. Можно забронировать? Цена точно такая?"),
        ], ai_summary="Турция, 2 взр., вылет 10.01, 7 ночей, AI, бюджет до 1500$. Выбрала "
                   "Ornek Garden Resort, спрашивает бронь и точную цену.",
           manager_next_step="Проверить наличие и цену у оператора, пригласить в офис (пн–сб)",
           readiness_tier="green", readiness_reason="выбрала отель, спрашивает бронь",
           estimated_value=1395, estimated_value_currency="USD")

        async def _offer():
            from app.integrations.crm import db as crm_db
            async with crm_db._sessionmaker() as session:
                session.add(crm_db.TourOffer(
                    slug=OFFER_SLUG, user_id="frunze_tours:996700000207", bot_id="frunze_tours",
                    departure="Бишкек",
                    payload={"items": offer_items(hotels, departure="Бишкек"),
                             "fallback_departure": False}))
                await session.commit()
        asyncio.run(_offer())

        # --- Египет: поиск из Бишкека пуст, бот честно говорит и зовёт в офис
        add("996700000208", "Руслан Э.", "progress", 70, [
            ("client", "Египет, Шарм-эль-Шейх, в феврале на 10 ночей, двое взрослых"),
            ("bot", "Посмотрела: на февраль из Бишкека прямых туров в Египет сейчас нет. "
                    "Могу подобрать Турцию или ОАЭ на те же даты, либо менеджер в офисе "
                    "посмотрит варианты с вылетом из Алматы. Как вам удобнее?"),
            ("client", "А из Алматы сколько будет?"),
        ], ai_summary="Египет, февраль, 10 ночей, 2 взр. Из Бишкека поиск пуст. Интересуется "
                   "вылетом из Алматы.", manager_next_step="Предложить вылет из Алматы или Турцию/ОАЭ",
           readiness_tier="warm", readiness_reason="спрашивает цену")

        # --- клиент коллеги: закреплён за Даулетом, бот с ним НЕ замолчал, клиент ждёт
        add("996700000211", "Бермет Ж.", "qualification", 60 * 3, [
            ("client", "ОАЭ на майские, двое взрослых и ребёнок 4 года"),
            ("manager", "Здравствуйте, Бермет! Подскажите, пожалуйста, бюджет и какие даты?"),
            ("client", "С 1 по 8 мая, до 2500$. Можете сегодня скинуть варианты?"),
        ], assigned_to="daulet", ai_summary="ОАЭ, 1–8 мая, 2 взр. + реб. 4 г., до 2500$.",
           manager_next_step="Отправить варианты сегодня")

        # --- Баку: хороший кандидат на «Горячий лист» (тёплый, ничей)
        add("996700000212", "Талант М.", "qualification", 60 * 9, [
            ("client", "Баку на 4 ночи в марте, двое. Сколько примерно?"),
            ("bot", "Подскажите, пожалуйста, точные даты и какой отель рассматриваете: 4★ или 5★?"),
            ("client", "Числа 8–12 марта, 4 звезды"),
        ], readiness_tier="warm", readiness_reason="назвал даты и звёздность",
           ai_summary="Азербайджан (Баку), 8–12 марта, 2 взр., 4★.")

        # --- задачи Даулету в «Мои дела»
        async def _tasks():
            from app.domain.calendar_tasks import CalendarTaskService, bishkek_today
            from app.domain.services import ContactService
            from app.integrations.crm import db as crm_db
            async with crm_db._sessionmaker() as session:
                for phone, uid, kind, comment, prio in (
                        ("996700000204", "frunze_tours:996700000204", "office_visit",
                         "Венера: бронь Антальи, придёт с паспортами в 12:00", "high"),
                        ("996700000208", "frunze_tours:996700000208", "call",
                         "Руслан: перезвонить про Египет с вылетом из Алматы", "normal")):
                    contact = await ContactService.find_or_create_by_identity(
                        session, "phone", phone, assume_e164=True)
                    await CalendarTaskService.create(
                        session, manager_id="daulet", direction="tours", kind=kind,
                        scheduled_date=bishkek_today(now), scheduled_at=None,
                        contact_id=contact.id, user_id=uid, priority=prio,
                        created_by="daulet", comment=comment)
                await session.commit()
        asyncio.run(_tasks())
        print("tours stand: seeded offer", OFFER_SLUG, "| ademi/demo added | flags on")

    uvicorn.Server.run = seeded_run
    sys.argv = [os.path.join(HERE, "stand.py")]
    runpy.run_path(os.path.join(HERE, "stand.py"), run_name="__main__")


# --- помощники съёмки: копия из shots.py (импорт shots.py создал бы в репо файл-памятку PDF)
def _helpers():
    import types
    from playwright.sync_api import sync_playwright  # noqa: F401
    B = os.environ["STAND_URL"]
    IMG = os.path.join(REPO, "docs", "onboarding", "img")
    DESK = {"width": 1366, "height": 900}
    MOB = {"width": 390, "height": 844}
    RESULTS = []
    MARK_JS = """([sels, labels]) => {
      document.querySelectorAll('.__mark').forEach(e => e.remove());
      sels.forEach((sel, i) => {
        let el = null;
        try { el = typeof sel === 'string' ? document.querySelector(sel) : null; } catch (e) {}
        if (!el) return;
        const r = el.getBoundingClientRect();
        if (!r.width) return;
        const d = document.createElement('div');
        d.className = '__mark';
        d.style.cssText = `position:fixed;left:${r.left-5}px;top:${r.top-5}px;width:${r.width+10}px;`
          + `height:${r.height+10}px;border:3px solid #e11d48;border-radius:10px;z-index:99999;`
          + `pointer-events:none;box-shadow:0 0 0 3px rgba(225,29,72,.18)`;
        document.body.appendChild(d);
        const lab = labels && labels[i];
        if (lab) {
          const b = document.createElement('div');
          b.className = '__mark';
          b.textContent = lab;
          b.style.cssText = `position:fixed;left:${Math.max(4, r.left-14)}px;top:${Math.max(4, r.top-16)}px;`
            + `min-width:26px;height:26px;padding:0 6px;border-radius:13px;background:#e11d48;color:#fff;`
            + `font:700 15px/26px system-ui,sans-serif;text-align:center;z-index:100000;pointer-events:none`;
          document.body.appendChild(b);
        }
      });
    }"""


    def mark(pg, sels, labels=None):
        """Обвести элементы красной рамкой. sels — CSS-селекторы или Locator'ы."""
        css = []
        for i, sel in enumerate(sels):
            if isinstance(sel, str):
                css.append(sel)
            else:   # Locator → временный атрибут, чтобы найти его из JS
                sel.first.evaluate(f"e => e.setAttribute('data-mark', 'm{i}')")
                css.append(f"[data-mark=m{i}]")
        pg.evaluate(MARK_JS, [css, labels or []])


    def unmark(pg):
        pg.evaluate("() => { document.querySelectorAll('.__mark').forEach(e => e.remove());"
                    " document.querySelectorAll('[data-mark]').forEach(e => e.removeAttribute('data-mark')); }")


    def shot(pg, name, full=False):
        path = os.path.join(IMG, f"{name}.png")
        pg.screenshot(path=path, full_page=full)
        unmark(pg)
        print("  shot", name)
        return path


    def login(pg, user):
        pg.goto(B + "/admin/login")
        pg.fill("input[name=login]", user)
        pg.fill("input[name=password]", "demo")
        pg.click("button[type=submit]")
        pg.wait_for_load_state("networkidle")


    def settle(pg, ms=700):
        pg.wait_for_load_state("networkidle")
        pg.wait_for_timeout(ms)


    def open_chat_from_inbox(pg, name):
        pg.goto(B + "/admin")
        settle(pg)
        pg.locator("[data-attention] .card, .inbox-list .card", has_text=name).first.click()
        pg.wait_for_selector("#chat .chat-palma", timeout=15000)
        settle(pg, 900)


    def page(browser, vp=DESK, user=None):
        ctx = browser.new_context(viewport=vp, locale="ru-RU", timezone_id="Asia/Bishkek",
                                  device_scale_factor=1 if vp is DESK else 2,
                                  is_mobile=vp is MOB, has_touch=vp is MOB)
        pg = ctx.new_page()
        if user:
            login(pg, user)
        return pg


    return types.SimpleNamespace(**{k: v for k, v in locals().items() if k != "types"})


# ======================================================================================
# Режим 2: съёмка
# ======================================================================================
def run_shots():
    S = _helpers()
    from playwright.sync_api import sync_playwright

    B = S.B
    only = set(ONLY)

    def step(num, title):
        def deco(fn):
            def run(browser):
                if only and num not in only:
                    return
                print(num, title)
                try:
                    fn(browser)
                    S.RESULTS.append((num, title, "OK", ""))
                except Exception as exc:  # noqa: BLE001
                    import traceback
                    traceback.print_exc()
                    S.RESULTS.append((num, title, "FAIL", repr(exc)[:200]))
            run.num = num
            return run
        return deco

    def chat(pg, name):
        S.open_chat_from_inbox(pg, name)

    def menu(pg):
        if not pg.locator("#chat details.chat-menu[open]").count():
            pg.click("#chat details.chat-menu > summary")
            pg.wait_for_timeout(400)

    @step("t01", "главная туров")
    def t01(br):
        pg = S.page(br, user="daulet")
        S.settle(pg)
        assert "/admin/focus" in pg.url, pg.url
        S.mark(pg, [".focus-h", ".lead", ".queue.today", ".queue:not(.today)"], ["1", "2", "3", "4"])
        S.shot(pg, "t01-glavnaya")
        pg.context.close()

    @step("t02", "входящие туров")
    def t02(br):
        pg = S.page(br, user="daulet")
        pg.goto(B + "/admin")
        S.settle(pg)
        S.mark(pg, [".tab[data-tab=inbox]", pg.locator(".inbox-list .card, [data-attention] .card").first,
                    ".tab[data-funnel=tours]"], ["1", "2", "3"])
        S.shot(pg, "t02-vhodyaschie")
        pg.context.close()

    @step("t03", "подборка от бота в переписке")
    def t03(br):
        pg = S.page(br, user="daulet")
        chat(pg, "Нургуль")
        msg = pg.locator("#chat .msg.bot", has_text="Ornek Beach Hotel").first
        msg.scroll_into_view_if_needed()
        pg.wait_for_timeout(300)
        # сообщение выше окна чата: обводим окно переписки, а не само сообщение
        S.mark(pg, ["#chat .chat-log", ".chat-who"], ["1", "2"])
        S.shot(pg, "t03-chat-podborka")
        # «О клиенте»
        pg.locator("#chat details.chat-dossier:not(.chat-visa) > summary").first.click()
        pg.wait_for_timeout(500)
        S.mark(pg, ["#chat details.chat-dossier:not(.chat-visa)"])
        S.shot(pg, "t03b-o-kliente")
        print("  visa block in tour chat:", pg.locator("details.chat-visa").count())
        pg.context.close()

    @step("t04", "страница подборки глазами клиента")
    def t04(br):
        pg = S.page(br, vp=S.MOB)
        pg.goto(B + f"/t/{OFFER_SLUG}")
        S.settle(pg)
        S.shot(pg, "t04-stranica-podborki")
        pg.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
        pg.wait_for_timeout(400)
        S.shot(pg, "t04b-stranica-podborki-niz")
        pg.context.close()

    @step("t05", "ответ клиенту, бот замолкает, вернуть боту; этап туров не двигается")
    def t05(br):
        pg = S.page(br, user="daulet")
        chat(pg, "Айбек")
        S.mark(pg, [".chat-who", pg.locator("#chat .chat-who-btn", has_text="Взять себе")], ["1", "2"])
        S.shot(pg, "t05-chat-otvechaet-bot")
        pg.fill("#chat textarea[name=text]",
                "Айбек, здравствуйте! По Турции на 10 января есть хорошие варианты до 1500$. "
                "Удобно подойти в офис завтра, в субботу, к 11:00? Покажу всё подробно.")
        pg.click("#chat .chat-send")
        pg.wait_for_timeout(1500)
        S.settle(pg)
        S.mark(pg, [".chat-who", pg.locator("#chat .chat-who-btn", has_text="Вернуть боту")], ["1", "2"])
        S.shot(pg, "t06-chat-otvet-otpravlen")
        ctx = pg.locator("#chat .chat-ctx-pr").inner_text()
        print("  stage after manager reply (tours, greeting):", ctx)
        pg.context.close()

    @step("t07", "доска туров")
    def t07(br):
        pg = S.page(br, user="daulet")
        pg.goto(B + "/admin")
        S.settle(pg)
        pg.click(".tab[data-funnel=tours]")
        pg.wait_for_selector("#board [data-board]", timeout=20000)
        S.settle(pg, 1200)
        labels = pg.locator("#board .col .col-head").all_inner_texts()
        print("  columns:", [x.split("\n")[0] for x in labels])
        S.mark(pg, ["#board .col[data-col=greeting] .col-head", "#board .col[data-col=qualification] .col-head",
                    "#board .col[data-col=progress] .col-head", "#board .stat.needs-reply",
                    "#board .stat.mine-filter"], ["1", "2", "3", "4", "5"])
        S.shot(pg, "t07-doska-tury")
        pg.evaluate("() => { const b = document.querySelector('#board .board'); b.scrollLeft = b.scrollWidth; }")
        pg.wait_for_timeout(500)
        S.mark(pg, ["#board .col[data-col=office] .col-head", "#board .col[data-col=manager] .col-head",
                    "#board .col[data-col=silent] .col-head", "#board .col[data-col=follow_up] .col-head"],
               ["4", "5", "6", "7"])
        S.shot(pg, "t08-doska-tury-dalshe")
        pg.context.close()

    @step("t09", "закрыть лид с причиной")
    def t09(br):
        pg = S.page(br, user="daulet")
        chat(pg, "Руслан")
        menu(pg)
        pg.locator("#chat .chat-menu-body .chat-chip", has_text="Клиент отказался").first.click()
        pg.wait_for_timeout(1200)
        menu(pg)
        pg.locator("#chat .chat-lost-reasons .chat-chip", has_text="Отложил поездку").click()
        pg.wait_for_timeout(1200)
        menu(pg)
        S.mark(pg, ["#chat .chat-menu-body .chat-outcomes .chat-chip.selected",
                    "#chat .chat-lost-reasons .chat-chip.selected"], ["1", "2"])
        S.shot(pg, "t09-otkaz-prichina")
        pg.context.close()

    @step("t10", "напомнить и мои дела")
    def t10(br):
        pg = S.page(br, user="daulet")
        chat(pg, "Талант")
        pg.locator("#chat .chat-remind > summary").click()
        pg.wait_for_timeout(400)
        pg.fill("#chat .chat-remind-form input[name=comment]",
                "Талант: отправить 2–3 варианта по Баку на 8–12 марта")
        S.mark(pg, ["#chat .chat-remind > summary", "#chat .chat-remind-form"], ["1", "2"])
        S.shot(pg, "t10-napomnit")
        pg.click("#chat .chat-remind-form button[type=submit]")
        pg.wait_for_timeout(1200)
        pg.goto(B + "/admin/calendar")
        S.settle(pg)
        S.mark(pg, ["a.nav-link[href='/admin/calendar']",
                    pg.locator("button", has_text="Сделано").first,
                    pg.locator("text=Открыть чат").first], ["1", "2", "3"])
        S.shot(pg, "t11-moi-dela", full=True)
        pg.context.close()

    @step("t12", "горячий лист")
    def t12(br):
        pg = S.page(br, user="daulet")
        pg.goto(B + "/admin/morning")
        S.settle(pg)
        S.shot(pg, "t12-goryachiy-list")
        pg.context.close()

    @step("t13", "отчёты (туры)")
    def t13(br):
        pg = S.page(br, user="daulet")
        pg.goto(B + "/admin/focus")
        S.settle(pg)
        pg.locator("details.more-nav > summary").first.click()
        pg.wait_for_timeout(400)
        S.mark(pg, ["details.more-nav .more-pop"])
        S.shot(pg, "t13-menyu-eschyo")
        r = pg.goto(B + "/admin/reports?direction=tours")
        S.settle(pg)
        print("  reports status:", r.status)
        S.shot(pg, "t14-otchety", full=True)
        pg.context.close()

    @step("t15", "клиент коллеги: Адеми забирает клиента Даулета")
    def t15(br):
        pg = S.page(br, user="ademi")
        # 1) в чате: что видно на клиенте коллеги
        chat(pg, "Бермет")
        print("  chat-who:", pg.locator(".chat-who").inner_text().replace("\n", " | "))
        print("  'Взять себе' in chat:", pg.locator("#chat .chat-who-btn", has_text="Взять себе").count())
        S.mark(pg, [".chat-who"], ["1"])
        S.shot(pg, "t15-kollega-v-chate")
        # 2) попытка ответить без «Взять себе»
        pg.fill("#chat textarea[name=text]", "Бермет, здравствуйте! Сейчас пришлю варианты по ОАЭ.")
        pg.click("#chat .chat-send")
        pg.wait_for_timeout(1500)
        S.settle(pg)
        note = pg.locator("#chat .chat-error")
        print("  notice:", note.first.inner_text() if note.count() else "(нет)")
        S.mark(pg, ["#chat .chat-error"], ["2"])
        S.shot(pg, "t16-kollega-otkaz")
        # 3) «Главная» → этот клиент → «Взять себе»
        pg.goto(B + "/admin/focus?lead=" + COLLEAGUE_CLIENT.replace(":", "%3A"))
        S.settle(pg)
        btn = pg.locator(".act-row button", has_text="Взять себе")
        S.mark(pg, [".lead", btn], ["1", "2"])
        S.shot(pg, "t17-kollega-glavnaya")
        btn.click()
        pg.wait_for_timeout(2000)
        S.settle(pg)
        chat(pg, "Бермет")
        print("  after take, chat-who:", pg.locator(".chat-who").inner_text().replace("\n", " | "))
        S.mark(pg, [".chat-who"], ["1"])
        S.shot(pg, "t18-kollega-zabral")
        pg.context.close()

    @step("t19", "переписка с телефона: подборка")
    def t19(br):
        pg = S.page(br, vp=S.MOB, user="daulet")
        pg.goto(B + "/admin")
        S.settle(pg)
        pg.locator("[data-attention] .card, .inbox-list .card", has_text="Нургуль").first.click()
        pg.wait_for_selector("#chat .chat-palma", timeout=15000)
        S.settle(pg, 900)
        pg.locator("#chat .msg.bot", has_text="Ornek Beach Hotel").first.scroll_into_view_if_needed()
        pg.wait_for_timeout(300)
        S.shot(pg, "t19-tel-podborka")
        pg.context.close()

    steps = [t01, t02, t03, t04, t05, t07, t09, t10, t12, t13, t15, t19]
    with sync_playwright() as p:
        browser = p.chromium.launch()
        for st in steps:
            st(browser)
        browser.close()
    print("\nИТОГ:")
    for r in S.RESULTS:
        print(" ", *r)


if __name__ == "__main__":
    if "--stand" in sys.argv:
        run_stand()
    else:
        ONLY = [a for a in sys.argv[1:]]
        run_shots()
