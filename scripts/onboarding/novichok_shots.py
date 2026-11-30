"""Скриншоты для инструкции «для новичка» docs/onboarding/instrukciya-dlya-novichka.md (n*.png)
и пересъёмка визовых картинок в конфигурации прода на 30.11.2026.

Только локально и на выдуманных данных: стенд stand.py (сеть наружу закрыта, токены обнулены).

    .venv\\Scripts\\python.exe scripts\\onboarding\\novichok_shots.py --stand
        поднимает stand.py на http://127.0.0.1:8113 (сам stand.py не меняется) и доливает:
          * тумблеры, включённые на проде 28.11: видеть клиентов направления, забрать клиента
            коллеги, «Новый лид» → «В работе» по ответу менеджера, задачи едут с клиентом,
            «Отчёты»; проверка владения (authz_enforce) — как на проде;
          * помощник «Спросить» — только у medina, как на проде. Модели на стенде нет: её
            подменяет заглушка, которая по-настоящему вызывает инструмент waiting_clients и
            складывает ответ из его данных (формулировка — заглушки, данные — панели);
          * второго визового менеджера «eliza» (пароль demo) и её клиента — показать
            «Взять себе» у коллеги.

    STAND_URL=http://127.0.0.1:8113 .venv\\Scripts\\python.exe scripts\\onboarding\\shots.py
        переснять визовые картинки 01–27 в этой конфигурации (стенд после — перезапустить).

    .venv\\Scripts\\python.exe scripts\\onboarding\\novichok_shots.py [n01 n05 ...]
        при запущенном стенде снимает n*.png. Стенд после прогона «грязный».
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
PORT = os.environ.setdefault("STAND_PORT", "8113")
os.environ.setdefault("STAND_URL", f"http://127.0.0.1:{PORT}")

COLLEAGUE = "getvisa:996700000121"

PROD_ON_2811 = ("manager_sees_direction_cases_enabled",
                "manager_can_take_colleague_dialog_enabled",
                "auto_stage_on_manager_reply_enabled",
                "reassign_moves_tasks_enabled",
                "authz_enforce_enabled",
                "panel_reports_enabled",
                "panel_pilot_summary_enabled")   # сводка пилота ON на проде с 11.11, видят только админы


# ======================================================================================
# Режим 1: стенд
# ======================================================================================
def run_stand():
    import runpy
    from datetime import datetime, timedelta, timezone

    import uvicorn

    real_run = uvicorn.Server.run

    def seeded_run(self, *a, **k):
        _seed()
        return real_run(self, *a, **k)

    def _seed():
        from app.config import ManagerConfig, settings as s
        from app.integrations.panel import store as ps
        from app.integrations.panel.store import ConversationView, MessageView

        for f in PROD_ON_2811:
            setattr(s, f, True)
        s.managers = list(s.managers) + [ManagerConfig(login="eliza", name="Элиза",
                                                       password="demo")]
        # Направление Элизы (визы) задано по логину в app/core/manager_scope.py.

        # --- клиент коллеги: ведёт Элиза, клиент ждёт ответа
        now = datetime.now(timezone.utc)
        last = now - timedelta(minutes=95)
        script = [("client", "Здравствуйте! Нужна виза в Южную Корею, едем вдвоём в марте"),
                  ("manager", "Здравствуйте, Канат! Подскажите, вы граждане КР? Есть загранпаспорта?"),
                  ("client", "Да, оба паспорта есть. Когда можно подойти в офис?")]
        msgs = []
        for i, (sender, text) in enumerate(script):
            msgs.append(MessageView(sender=sender, text=text, id=990000 + i,
                                    created_at=last - timedelta(minutes=(len(script) - 1 - i) * 4),
                                    status="" if sender == "client" else "sent"))
        cv = ConversationView(user_id=COLLEAGUE, phone="996700000121", channel="whatsapp",
                              chat_id="996700000121", bot_id="getvisa", funnel="visa",
                              stage="qualification", last_message_at=last, last_sender="client",
                              last_text=script[-1][1], qualification={"name": "Канат С."},
                              assigned_to="eliza", intercepted=True,
                              ai_summary="Южная Корея, 2 чел., март, паспорта есть.",
                              manager_next_step="Записать в офис (пн–сб)")
        cv.messages = msgs
        ps._memory_store._conv[COLLEAGUE] = cv

        # --- помощник: только medina, модель — заглушка над настоящим инструментом
        import app.assistant as asst
        from app.agent import llm

        async def _allowed(manager):
            return str((manager or {}).get("login") or "").lower() == "medina"
        asst.allowed = _allowed

        async def _avail(*a, **k):
            return True

        async def _chat(system, messages, model, **k):
            last_msg = messages[-1]
            if last_msg["role"] == "user" and isinstance(last_msg["content"], str):
                return {"content": [{"type": "tool_use", "id": "stand-1",
                                     "name": "waiting_clients", "input": {"limit": 3}}]}
            data = json.loads(last_msg["content"][0]["content"])
            lines = [f"Ждут ответа: {data['ждут_меньше_суток']} свежих и "
                     f"{data['ждут_дольше_суток']} давних.", "", "Свежие, по очереди:"]
            for r in data["свежие"][:3]:
                lines.append(f"- [{r['имя'] or r['номер']}]({r['ссылка']}) — ждёт {r['ждёт']}: "
                             f"«{r['последнее'][:60]}»")
            if data["давние_первые"]:
                lines += ["", "Давние:"]
                for r in data["давние_первые"][:2]:
                    lines.append(f"- [{r['имя'] or r['номер']}]({r['ссылка']}) — ждёт {r['ждёт']}")
            lines += ["", f"[Открыть «Главную»]({data['экран']})"]
            return {"content": [{"type": "text", "text": "\n".join(lines)}]}
        llm.llm_available = _avail
        llm.chat = _chat
        print("novichok stand: 28.11 flags on | eliza/demo + client | assistant for medina (stub)")

    uvicorn.Server.run = seeded_run
    sys.argv = [os.path.join(HERE, "stand.py")]
    runpy.run_path(os.path.join(HERE, "stand.py"), run_name="__main__")


# ======================================================================================
# Режим 2: съёмка
# ======================================================================================
def run_shots(only):
    sys.path.insert(0, HERE)
    import tours_shots
    S = tours_shots._helpers()
    from playwright.sync_api import sync_playwright
    B = S.B

    steps = []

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
            steps.append(run)
            return run
        return deco

    def board(pg):
        pg.goto(B + "/admin")
        S.settle(pg)
        pg.click(".tab[data-funnel=visa]")
        pg.wait_for_selector("#board [data-board]", timeout=20000)
        S.settle(pg, 1200)

    @step("n01", "верхнее меню и кнопка «Выйти»")
    def n01(br):
        pg = S.page(br, user="medina")
        S.settle(pg)
        S.mark(pg, [pg.locator("a.nav-link", has_text="Главная"),
                    pg.locator("a.nav-link", has_text="Диалоги"),
                    pg.locator("a.nav-link", has_text="Мои дела"),
                    pg.locator("a.nav-link", has_text="Договоры"),
                    "details.more-nav > summary",
                    pg.locator("button", has_text="Выйти")],
               ["1", "2", "3", "4", "5", "6"])
        S.shot(pg, "n01-menyu-i-vyjti")
        pg.context.close()

    @step("n02", "меню «Ещё» у визового менеджера")
    def n02(br):
        pg = S.page(br, user="medina")
        S.settle(pg)
        pg.locator("details.more-nav > summary").first.click()
        pg.wait_for_timeout(400)
        S.mark(pg, ["details.more-nav .more-pop"])
        S.shot(pg, "n02-menyu-eschyo")
        pg.context.close()

    @step("n03", "клиент коллеги: Медина видит клиента Элизы и забирает")
    def n03(br):
        pg = S.page(br, user="medina")
        pg.goto(B + f"/admin?open={COLLEAGUE}")
        pg.wait_for_selector("#chat .chat-palma", timeout=15000)
        S.settle(pg, 900)
        btn = pg.locator("#chat .chat-who-btn", has_text="Взять себе")
        print("  chat-who:", pg.locator(".chat-who").inner_text().replace("\n", " | "))
        print("  'Взять себе':", btn.count())
        S.mark(pg, [".chat-who-text", btn], ["1", "2"])
        S.shot(pg, "n03-klient-kollegi")
        btn.click()
        pg.wait_for_timeout(2000)
        S.settle(pg)
        print("  after:", pg.locator(".chat-who").inner_text().replace("\n", " | "))
        S.mark(pg, [".chat-who"], ["1"])
        S.shot(pg, "n04-klient-kollegi-zabrala")
        pg.context.close()

    @step("n05", "ответ менеджера — карточка сама переезжает в «В работе»")
    def n05(br):
        pg = S.page(br, user="medina")
        board(pg)
        cols = pg.locator("#board .col .col-head").all_inner_texts()
        print("  columns:", [c.split("\n")[0] for c in cols])
        card = pg.locator("#board .col[data-col=greeting] .card", has_text="Азамат").first
        S.mark(pg, [card], ["1"])
        S.shot(pg, "n05-doska-do-otveta")
        S.open_chat_from_inbox(pg, "Азамат")
        pg.fill("#chat textarea[name=text]",
                "Азамат, здравствуйте! Меня зовут Медина, я менеджер GetVisa. "
                "Подскажите, в какую страну планируете поездку?")
        pg.click("#chat .chat-send")
        pg.wait_for_timeout(1500)
        S.settle(pg)
        print("  stage line:", pg.locator("#chat .chat-ctx-pr").inner_text())
        board(pg)
        moved = pg.locator("#board .col[data-col=qualification] .card", has_text="Азамат")
        print("  in progress column:", moved.count())
        S.mark(pg, [moved, "#board .col[data-col=qualification] .col-head"], ["1", "2"])
        S.shot(pg, "n06-doska-posle-otveta")
        pg.context.close()

    @step("n07", "отчёты по визам")
    def n07(br):
        pg = S.page(br, user="medina")
        r = pg.goto(B + "/admin/reports?direction=visa")
        S.settle(pg)
        print("  reports status:", r.status)
        S.shot(pg, "n07-otchety", full=True)
        pg.context.close()

    @step("n08", "помощник: кнопка, окно, ответ")
    def n08(br):
        pg = S.page(br, user="medina")
        S.settle(pg)
        S.mark(pg, ["#asst-open"], ["1"])
        S.shot(pg, "n08-pomoshchnik-knopka")
        pg.click("#asst-open")
        pg.wait_for_timeout(500)
        S.mark(pg, [".asst-chips", "#asst-q", "#asst-send"], ["1", "2", "3"])
        S.shot(pg, "n09-pomoshchnik-okno")
        pg.locator(".asst-chips button", has_text="Кому ответить первым").click()
        pg.wait_for_function(
            "() => document.querySelectorAll('#asst-log .asst-msg.a').length >= 2", timeout=15000)
        pg.wait_for_timeout(600)
        S.mark(pg, ["#asst-log"], ["1"])
        S.shot(pg, "n10-pomoshchnik-otvet")
        pg.context.close()

    @step("n11", "помощника нет у того, кому не включён (daulet)")
    def n11(br):
        pg = S.page(br, user="daulet")
        S.settle(pg)
        print("  asst button for daulet:", pg.locator("#asst-open").count())
        pg.context.close()

    @step("n12", "главная с телефона: кнопка меню внизу")
    def n12(br):
        pg = S.page(br, vp=S.MOB, user="medina")
        S.settle(pg)
        S.shot(pg, "n12-tel-glavnaya")
        pg.context.close()

    # --- для инструкций руководителям (docs/onboarding/dlya-*.md): полный вход grisha-admin
    @step("o01", "меню полного входа (grisha-admin): «Ещё»")
    def o01(br):
        pg = S.page(br, user="grisha-admin")
        S.settle(pg)
        pg.locator("details.more-nav > summary").first.click()
        pg.wait_for_timeout(400)
        pop = pg.locator("details.more-nav .more-pop").first
        print("  more:", pop.inner_text().replace("\n", " | "))
        S.mark(pg, [pop.locator("a", has_text="Сводка пилота"),
                    pop.locator("a", has_text="Отчёты"),
                    pop.locator("a", has_text="Статус системы")], ["1", "2", "3"])
        S.shot(pg, "o01-admin-menyu-eschyo")
        pg.context.close()

    @step("o02", "сводка пилота (grisha-admin)")
    def o02(br):
        pg = S.page(br, user="grisha-admin")
        r = pg.goto(B + "/admin/pilot-summary?direction=visa&period=week")
        S.settle(pg)
        print("  pilot status:", r.status)
        S.shot(pg, "o02-svodka-pilota", full=True)
        pg.context.close()

    @step("o03", "отчёты по турам (daulet)")
    def o03(br):
        pg = S.page(br, user="daulet")
        r = pg.goto(B + "/admin/reports?direction=tours")
        S.settle(pg)
        print("  reports status:", r.status)
        S.shot(pg, "o03-otchety-tury", full=True)
        pg.context.close()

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
        run_shots(set(sys.argv[1:]))
