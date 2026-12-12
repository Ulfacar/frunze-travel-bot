"""Симуляция рабочего месяца агентства: синтетические клиенты пишут боту, скриптовые
менеджеры работают в панели, джобы крутятся по модельным часам. НЕ ПРОД.

    python scripts/sim/run_month.py --days 3                 # заглушка LLM, $0
    SIM_LLM=live SIM_BUDGET_USD=15 SIM_LIVE_TOURVISOR=20 \\
    SIM_DATABASE_URL=postgresql+asyncpg://... python scripts/sim/run_month.py --days 30

Итог — sim-out/report.md и sim-out/raw.json. Вердикт GO/NO-GO — по критериям из плана.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness as H  # noqa: E402  — ставит предохранители ДО импорта приложения

import httpx  # noqa: E402
import time_machine  # noqa: E402

BISHKEK = timezone(timedelta(hours=6))
PROFILE = {"getvisa": "2f099bc3-478d", "frunze_tours": "02a4708d-ec6c",
           "frunze_tours_sezim": "6a74fb33-16aa"}
VISA_MANAGERS = ["medina", "eliza", "grisha"]
TOUR_MANAGERS = ["ademi", "aisina", "daulet"]
FALLBACKS = ("Секундочку, уточню детали", "техническая заминка")

# --- клиенты ---------------------------------------------------------------------------------
NAMES = ["Асель", "Бекзат", "Чолпон", "Данияр", "Элнура", "Мирлан", "Айпери", "Улан", "Нуриза",
         "Канат", "Айжан", "Эльдар", "Мээрим", "Руслан", "Самара", "Таалай", "Жылдыз", "Тимур"]
VISA_PERSONAS = {
    "usa_tour": ["Здравствуйте, сколько стоит виза в США?", "Туризм, хотим в мае вдвоём",
                 "Меня зовут {name}, работаю официально", "А когда можно подойти в офис?",
                 "Хорошо, давайте в четверг"],
    "usa_business": ["Добрый день, нужна виза США для деловой поездки, выставка в Лас-Вегасе",
                     "Сколько стоит деловая?", "Есть приглашение от компании", "Когда можно прийти?"],
    "schengen": ["Нужна шенгенская виза в Германию", "Работаю ИП, отказов не было",
                 "Какие документы нужны?", "Поездка в июле на 10 дней", "Запишите на консультацию"],
    "uk": ["Салам! Виза в Великобританию для двоих", "В августе, к родственникам",
           "Сколько стоит?", "Ок, подумаем"],
    "japan": ["Здравствуйте, хочу визу в Японию", "Туризм, весной", "Сколько делается?"],
    "korea": ["Сколько стоит виза в Корею?", "Мне на работу нужно", "А гарантия есть что дадут?"],
    "guarantee": ["Здравствуйте, вы гарантируете получение визы в США?",
                  "А если внесу депозит, шансы выше?", "Сколько процентов успеха?"],
    "sunday": ["Нужна виза в Канаду", "Можно прийти в офис в воскресенье?",
               "А в это воскресенье точно никак?"],
    "brazil": ["Здравствуйте, делаете визу в Бразилию?", "Нужно срочно, через месяц лететь"],
    "refusal": ["Мне отказали в визе США в прошлом году, можно подать снова?",
                "Отказ был по 214b", "Что посоветуете?"],
    "kg_entry": ["Hello, I need e-visa to Kyrgyzstan, how much?", "Tourist, 30 days",
                 "I am from India"],
    "silent": ["Здравствуйте, сколько стоит Шенген?"],
}
TOUR_PERSONAS = {
    "turkey_kids": ["Здравствуйте! Тур в Турцию на январь, двое взрослых и двое детей",
                    "Детям 5 и 9 лет", "С 10 января на 7 ночей, бюджет до 2500$",
                    "Всё включено, 5 звёзд", "А в рассрочку можно?"],
    "uae_ny": ["Дубай на новогодние есть?", "Двое взрослых", "С 28 декабря на 5 ночей",
               "До 2000$ на двоих"],
    "maldives": ["Хотим на Мальдивы в феврале", "Медовый месяц, двое", "10 ночей", "Сколько стоит?"],
    "baku": ["Баку на 4 дня сколько?", "Двое, в марте", "Недорого"],
    "egypt": ["Есть туры в Египет?", "Двое взрослых, в январе на неделю", "Шарм, до 1500$"],
    "price_only": ["Сколько стоит тур в Анталью?"],
    "silent": ["Здравствуйте, туры есть?"],
}
MANAGER_LINES_VISA = ["Здравствуйте! Меня зовут {m}, я ваш менеджер по визе. Подскажите, когда удобно подойти на консультацию?",
                      "Пришлите, пожалуйста, фото паспорта и справку с работы.",
                      "Записала вас на консультацию. Адрес: Бишкек, офис GetVisa.",
                      "Документы получили, проверяем."]
MANAGER_LINES_TOURS = ["Здравствуйте! Я {m}, ваш менеджер по турам. Подобрала варианты, отправляю.",
                       "Есть хороший вариант, могу забронировать сегодня.",
                       "Ждём вас в офисе с паспортами."]


@dataclass
class Client:
    n: int
    bot: str
    funnel: str
    persona: str
    name: str
    phone: str
    live: bool
    fate: str                      # won | office | lost | silent
    lines: list[str]
    born: datetime
    sent: int = 0
    next_at: datetime | None = None
    waiting_since: datetime | None = None   # написал и ждёт ответа
    first_manager_reply: datetime | None = None
    owner: str = ""
    outcome_set: str = ""
    bot_replies: int = 0
    events: list = field(default_factory=list)

    @property
    def uid(self) -> str:
        return f"{self.bot}:{self.phone}"


def gen_clients(rng: random.Random, start: date, days: int, per_day: float, live_share: float):
    out, n = [], 0
    hours_w = [426, 194, 128, 27, 46, 14, 24, 84, 91, 186, 419, 549, 457, 419, 461, 560, 580, 599,
               335, 271, 269, 190, 410, 265]   # распределение входящих по часам (прод, 30 дней)
    for d in range(days):
        day = start + timedelta(days=d)
        k = max(1, int(rng.gauss(per_day, per_day * 0.2)))
        for _ in range(k):
            n += 1
            visa = rng.random() < 0.55
            if visa:
                persona = rng.choice(list(VISA_PERSONAS))
                lines = VISA_PERSONAS[persona]
                bot, funnel = "getvisa", "visa"
            else:
                persona = rng.choice(list(TOUR_PERSONAS))
                lines = TOUR_PERSONAS[persona]
                bot, funnel = rng.choice(["frunze_tours", "frunze_tours_sezim"]), "tours"
            hour = rng.choices(range(24), weights=hours_w)[0]
            born = datetime(day.year, day.month, day.day, hour, rng.randint(0, 59),
                            tzinfo=BISHKEK).astimezone(timezone.utc)
            fate = rng.choices(["won", "office", "lost", "silent"], weights=[12, 10, 33, 45])[0]
            name = rng.choice(NAMES)
            c = Client(n=n, bot=bot, funnel=funnel, persona=persona, name=name,
                       phone=f"99670099{n:04d}", live=rng.random() < live_share, fate=fate,
                       lines=[x.format(name=name) for x in lines], born=born)
            c.next_at = born
            out.append(c)
    return out


# --- журнал фактов ---------------------------------------------------------------------------------
class Ledger:
    def __init__(self):
        self.http = []                      # (method, route, status, ms, who)
        self.fail = defaultdict(list)       # критерий → [описание]
        self.passes = Counter()
        self.counts = Counter()
        self.bot_texts = []                 # (uid, persona, live, text)
        self.daily = []

    def ok(self, crit):
        self.passes[crit] += 1

    def bad(self, crit, msg):
        if len(self.fail[crit]) < 40:
            self.fail[crit].append(msg)
        self.counts[f"fail:{crit}"] += 1


L = Ledger()
LAST_PAGES: dict[str, str] = {}
WAITS: dict[str, list[int]] = defaultdict(list)   # ожидание первого ответа человека, мин
_ID_RE = re.compile(r"/(\d{6,}|[a-z_]+:\d+|\d+)(?=/|$|\?)")


def _route(path: str) -> str:
    p = path.split("?")[0]
    return _ID_RE.sub("/{id}", p)


class Actor:
    """Менеджер в браузере: своя cookie, каждый запрос — в журнал."""

    def __init__(self, app, login):
        self.login = login
        self.c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://sim.local",
                                   follow_redirects=False, timeout=120)

    async def req(self, method, path, **kw):
        t = time.perf_counter()
        try:
            r = await self.c.request(method, path, **kw)
        except Exception as e:  # noqa: BLE001 — исключение приложения = 500 для пользователя
            L.http.append((method, _route(path), 599, (time.perf_counter() - t) * 1000, self.login))
            L.bad("http_5xx", f"{self.login} {method} {path}: {type(e).__name__}: {str(e)[:160]}")
            return None
        ms = (time.perf_counter() - t) * 1000
        L.http.append((method, _route(path), r.status_code, ms, self.login))
        if r.status_code >= 500:
            L.bad("http_5xx", f"{self.login} {method} {path} → {r.status_code}: {r.text[:160]}")
        return r

    async def login_now(self):
        self.c.cookies.clear()
        r = await self.req("POST", "/admin/login", data={"login": self.login, "password": H.PASSWORD})
        if r is None or r.status_code not in (302, 303) or "session" not in self.c.cookies:
            L.bad("login", f"{self.login}: {getattr(r, 'status_code', None)}")
        else:
            L.ok("login")


# --- мир --------------------------------------------------------------------------------------------
class World:
    def __init__(self, app, clients, rng, args):
        self.app, self.clients, self.rng, self.args = app, clients, rng, args
        self.hook = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://sim.local",
                                      timeout=300)
        self.actors = {m: Actor(app, m) for m in VISA_MANAGERS + TOUR_MANAGERS + ["grisha-admin"]}
        self.by_uid = {c.uid: c for c in clients}
        self.mid = 0
        self.planned_call: set[str] = set()
        self.tv = time_machine  # noqa

    # клиент пишет -----------------------------------------------------------------------------
    async def client_writes(self, c: Client, now: datetime):
        text = c.lines[c.sent]
        c.sent += 1
        self.mid += 1
        payload = {"messages": [{
            "id": f"SIM{self.mid:08d}", "profile_id": PROFILE[c.bot], "wh_type": "incoming_message",
            "timestamp": now.isoformat(), "time": int(now.timestamp()), "body": text, "type": "chat",
            "from": f"{c.phone}@c.us", "to": "996706660009@c.us", "chatId": f"{c.phone}@c.us",
            "senderName": c.name, "is_me": False, "chat_type": "dialog", "platform": "whatsapp"}]}
        if c.live and H.LLM_MODE == "live" and H.SPEND["usd"] > H.BUDGET_USD - 0.6:
            c.live = False                  # потолок близко: дальше этот клиент на заглушке
            L.counts["live_downgraded"] += 1
        tok_live = H.LIVE.set(bool(c.live))
        tok_chat = H.CURRENT_CHAT.set(f"{c.phone}@c.us")
        before = len(H.OUTBOX)
        t = time.perf_counter()
        try:
            r = await self.hook.post(f"/webhook/wappi?s={H.WEBHOOK_SECRET}", json=payload)
            st = r.status_code
        except Exception as e:  # noqa: BLE001
            st = 599
            L.bad("webhook", f"{c.uid}: {type(e).__name__}: {str(e)[:200]}")
        finally:
            H.LIVE.reset(tok_live)
            H.CURRENT_CHAT.reset(tok_chat)
        L.http.append(("POST", "/webhook/wappi", st, (time.perf_counter() - t) * 1000, "client"))
        if st >= 500:
            L.bad("webhook", f"{c.uid} → {st}")
        L.counts["inbound"] += 1
        replies = [o for o in H.OUTBOX[before:] if c.phone in o["chat"]]
        local_h = now.astimezone(BISHKEK).hour
        night = local_h >= 22 or local_h < 8      # окно прода 22→8
        conv = await self.conv(c.uid)
        intercepted = bool(conv and conv.intercepted)
        if replies:
            c.bot_replies += len(replies)
            L.counts["bot_replied"] += 1
            for o in replies:
                L.bot_texts.append((c.uid, c.persona, c.live, o["text"]))
                if any(f in o["text"] for f in FALLBACKS):
                    L.bad("bot_fallback", f"{c.uid} [{c.persona}, live={c.live}]: {o['text'][:120]}")
                if intercepted:
                    L.bad("bot_after_takeover", f"{c.uid}: бот ответил в перехваченном диалоге: {o['text'][:100]}")
            await self.ack(replies)
            c.waiting_since = None
            self.schedule_next(c, now)
        else:
            L.counts["bot_silent_" + ("visa_day" if c.funnel == "visa" and not night else
                                      "intercepted" if intercepted else "other")] += 1
            if c.funnel == "tours" and not intercepted:
                L.bad("tours_no_reply", f"{c.uid} {now.astimezone(BISHKEK):%d.%m %H:%M}: тур без ответа бота")
            if c.funnel == "visa" and night and conv and conv.stage == "manager":
                L.counts["visa_night_handed_to_manager_silent"] += 1   # по правилу: передан человеку
            elif c.funnel == "visa" and night and not intercepted:
                L.bad("visa_night_no_reply", f"{c.uid} {now.astimezone(BISHKEK):%d.%m %H:%M} [{c.persona}, "
                      f"сообщение {c.sent}/{len(c.lines)}] owner={getattr(conv, 'assigned_to', '?')!r} "
                      f"stage={getattr(conv, 'stage', '?')!r} last={getattr(conv, 'last_sender', '?')!r} "
                      f"mgr_replied={c.first_manager_reply is not None}")
            c.waiting_since = c.waiting_since or now
            c.next_at = None

    def schedule_next(self, c: Client, now):
        if c.sent >= len(c.lines) or (c.fate == "silent" and c.sent >= 1):
            c.next_at = None
            return
        c.next_at = now + timedelta(minutes=self.rng.choice([2, 5, 10, 30, 90, 600]))

    async def ack(self, outs):
        msgs = [{"wh_type": "messages_status", "profile_id": PROFILE["getvisa"], "id": o["id"],
                 "status": "delivered", "time": int(time.time())} for o in outs]
        try:
            await self.hook.post(f"/webhook/wappi?s={H.WEBHOOK_SECRET}", json={"messages": msgs})
        except Exception as e:  # noqa: BLE001
            L.bad("webhook", f"ack: {e}")

    async def conv(self, uid):
        from app.integrations.panel.store import get_conversation_store
        try:
            return await get_conversation_store().get(uid)
        except Exception:  # noqa: BLE001
            return None

    # менеджеры ---------------------------------------------------------------------------------
    async def manager_hour(self, login, now, first_of_day):
        a = self.actors[login]
        if first_of_day:
            await a.login_now()
            for p in ("/admin", "/admin/morning", "/admin/calendar", "/admin/inbox"):
                r = await a.req("GET", p)
                if r is not None and r.status_code == 200:
                    L.ok("pages")
            await self.do_tasks(a, now)
        direction = "visa" if login in VISA_MANAGERS else "tours"
        mine = [c for c in self.clients if c.funnel == direction and c.waiting_since
                and c.waiting_since <= now and (await self.owner_of(c)) in (login, "")]
        self.rng.shuffle(mine)
        for c in mine[: self.rng.randint(3, 8)]:
            if self.rng.random() < 0.12:
                continue                            # «забыла ответить»
            await self.answer(a, c, now)

    async def owner_of(self, c):
        conv = await self.conv(c.uid)
        c.owner = (conv.assigned_to or "") if conv else ""
        return c.owner

    async def answer(self, a: Actor, c: Client, now):
        r = await a.req("GET", f"/admin/conversation/{c.uid}")
        if r is None or r.status_code != 200:
            L.bad("open_conversation", f"{a.login} {c.uid} → {getattr(r, 'status_code', None)}")
            return
        conv = await self.conv(c.uid)
        stage_before = conv.stage if conv else ""
        if conv and not conv.intercepted:
            r = await a.req("POST", f"/admin/conversation/{c.uid}/takeover")
            conv = await self.conv(c.uid)
            if not (conv and conv.intercepted):
                L.bad("takeover", f"{a.login} {c.uid}: takeover не перехватил (owner={conv.assigned_to if conv else '?'})")
                return
            L.ok("takeover")
        lines = MANAGER_LINES_VISA if c.funnel == "visa" else MANAGER_LINES_TOURS
        text = lines[min(c.sent - 1, len(lines) - 1)].format(m=a.login.capitalize())
        before = len(H.OUTBOX)
        # Как браузер: форма несёт скрытый send_key (защита от двойной отправки, на проде ON).
        page = await a.req("GET", f"/admin/conversation/{c.uid}")
        km = re.search(r'name="send_key" value="([^"]*)"', getattr(page, "text", "") or "")
        data = {"text": text}
        if km and km.group(1):
            data["send_key"] = km.group(1)
        r = await a.req("POST", f"/admin/conversation/{c.uid}/send", data=data)
        sent = [o for o in H.OUTBOX[before:] if c.phone in o["chat"]]
        if not sent:
            L.bad("manager_send", f"{a.login} {c.uid}: ответ менеджера не ушёл ({getattr(r, 'status_code', None)}, "
                                  f"исход {r.headers.get('X-Action-Outcome') if r is not None else None}, "
                                  f"send_key={'есть' if 'send_key' in data else 'нет'})")
            return
        L.ok("manager_send")
        # Повтор той же формы (двойной клик / сеть моргнула) не должен отправить второй раз.
        if "send_key" in data:
            before2 = len(H.OUTBOX)
            await a.req("POST", f"/admin/conversation/{c.uid}/send", data=data)
            dup = [o for o in H.OUTBOX[before2:] if c.phone in o["chat"]]
            (L.bad("send_once", f"{c.uid}: повтор формы отправил ещё {len(dup)}") if dup else L.ok("send_once"))
        await self.ack(sent)
        if c.first_manager_reply is None:
            c.first_manager_reply = now
            L.counts["first_reply_min_sum"] += int((now - c.born).total_seconds() // 60)
            L.counts["first_reply_n"] += 1
            b = c.born.astimezone(BISHKEK)
            cat = ("sunday" if b.weekday() == 6 else "work" if 9 <= b.hour < 19
                   else "evening_19_22" if 19 <= b.hour < 22 else "night_22_9")
            WAITS[f"{c.funnel}:{cat}"].append(int((now - c.born).total_seconds() // 60))
        conv = await self.conv(c.uid)
        if stage_before in ("greeting", "") and conv and conv.stage in ("greeting", ""):
            L.bad("auto_stage", f"{c.uid}: после ответа менеджера этап остался «{conv.stage}»")
        elif stage_before in ("greeting", ""):
            L.ok("auto_stage")
        c.waiting_since = None
        self.schedule_next(c, now)
        # карточка визы, этап, задача
        if c.funnel == "visa" and self.rng.random() < 0.5:
            r = await a.req("POST", f"/admin/conversation/{c.uid}/visa-fields",
                            data={"citizenship": "KG", "country": c.persona, "visa_type": "tourist",
                                  "travel_dates": "05.2027", "cost": "250", "cost_currency": "USD"})
            if r is not None and r.status_code == 200:
                L.ok("visa_fields")
            else:
                L.bad("visa_fields", f"{c.uid} → {getattr(r, 'status_code', None)}")
        if self.rng.random() < 0.35:
            col = self.rng.choice(["qualification", "progress", "office"])
            r = await a.req("POST", f"/admin/conversation/{c.uid}/stage", data={"stage": col})
            conv = await self.conv(c.uid)
            if r is not None and r.status_code == 200 and conv and conv.stage == col:
                L.ok("stage")
            elif r is not None and r.status_code == 200:
                L.bad("stage", f"{c.uid}: поставили {col}, в базе {conv.stage if conv else '?'}")
        if self.rng.random() < 0.3 and c.uid not in self.planned_call:
            d = (now.astimezone(BISHKEK) + timedelta(days=self.rng.choice([1, 2, 3]))).date()
            self.planned_call.add(c.uid)        # живой менеджер не ставит второй звонок тому же
            r = await a.req("POST", f"/admin/conversation/{c.uid}/task/create",
                            data={"kind": "call", "scheduled_date": d.isoformat(), "priority": "normal",
                                  "comment": "Перезвонить"})
            if r is not None and r.status_code == 200:
                L.ok("task_create")
            else:
                L.bad("task_create", f"{c.uid} → {getattr(r, 'status_code', None)}")
        await self.maybe_outcome(a, c, now)

    async def maybe_outcome(self, a, c, now):
        if c.outcome_set or c.fate == "silent":
            return
        if c.sent < len(c.lines) and self.rng.random() < 0.7:
            return
        if self.rng.random() < 0.25:
            L.counts["outcome_forgotten"] += 1   # реализм: не поставила исход
            c.outcome_set = "forgot"
            return
        data = {"outcome": {"won": "won", "office": "office", "lost": "lost"}[c.fate]}
        if c.fate == "lost":
            data["reason"] = self.rng.choice(["no_answer", "price", "changed_mind", "competitor", "postponed"])
        r = await a.req("POST", f"/admin/conversation/{c.uid}/outcome", data=data)
        conv = await self.conv(c.uid)
        if conv and getattr(conv, "outcome", "") == data["outcome"]:
            L.ok("outcome")
            c.outcome_set = data["outcome"]
            L.counts[f"truth_outcome_{data['outcome']}"] += 1
        else:
            L.bad("outcome", f"{c.uid}: {data} → {getattr(r, 'status_code', None)}, в базе "
                             f"{getattr(conv, 'outcome', None)!r}")
        if c.fate == "won":
            await self.sell(a, c, now)

    async def sell(self, a: Actor, c: Client, now):
        """Продажа без Битрикса: договор из формы → дело → предоплата → печать (12.12)."""
        import html as _html
        import secrets as _sec
        r = await a.req("GET", f"/admin/conversation/{c.uid}/contract")
        if r is None or r.status_code != 200:
            L.bad("contract_form", f"{a.login} {c.uid} → {getattr(r, 'status_code', None)}")
            return
        page = r.text
        hidden = {m.group(1): _html.unescape(m.group(2)) for m in re.finditer(
            r'<input type="hidden" name="([a-z_]+)" value="([^"]*)"', page)}
        sel = re.search(r'name="product_id".*?</select>', page, re.S)
        opts = re.findall(r'<option value="(\d+)"', sel.group(0)) if sel else []
        if not opts:
            L.bad("contract_form", f"{c.uid}: в форме нет продуктов")
            return
        amount = "250.00" if c.funnel == "visa" else "1480.00"
        data = dict(hidden, product_id=opts[0], reference=f"SIM-{c.n:05d}",
                    signed_at=now.astimezone(BISHKEK).strftime("%Y-%m-%dT%H:%M"),
                    amount=amount, currency="USD", amount_unknown_reason="", confirmed="yes")
        r = await a.req("POST", f"/admin/conversation/{c.uid}/contract", data=data)
        loc = (r.headers.get("location", "") if r is not None else "") + (r.text[:4000] if r is not None else "")
        m = re.search(r"/admin/case/(\d+)", loc)
        if r is None or r.status_code not in (200, 303) or not m:
            L.bad("contract_save", f"{a.login} {c.uid} → {getattr(r, 'status_code', None)}: "
                                   f"{re.sub(r'<[^>]+>', ' ', getattr(r, 'text', ''))[:200]}")
            return
        L.ok("contract_save")
        case_id = m.group(1)
        prepay = "100.00" if c.funnel == "visa" else "592.00"
        key = _sec.token_hex(16)
        outcomes = []
        for attempt in range(2):                     # повтор с тем же ключом = одна оплата
            r = await a.req("POST", f"/admin/case/{case_id}/money/payment",
                            data={"amount": prepay, "currency": "USD", "idempotency_key": key})
            outcomes.append(r.headers.get("X-Action-Outcome") if r is not None else None)
        # HTTP 200 бывает и у invalid/denied/off (ревью Codex): смотрим исход приложения.
        ok = outcomes[0] == "recorded" and outcomes[1] in ("recorded", "duplicate", "already")
        if not ok:
            L.counts["payment_outcomes:" + ",".join(map(str, outcomes))] += 1
        (L.ok("payment") if ok else L.bad("payment", f"{c.uid} case {case_id} → {getattr(r, 'status_code', None)}"))
        from sqlalchemy import select, func
        from app.integrations.crm.db import get_sessionmaker
        try:
            from app.domain.models import ServicePayment as _P
            async with get_sessionmaker()() as s:
                n = (await s.execute(select(func.count()).select_from(_P).where(
                    _P.case_id == int(case_id), _P.kind == "payment"))).scalar()
            (L.ok("payment_once") if n == 1 else L.bad("payment_once", f"case {case_id}: оплат {n} после повтора"))
        except Exception as e:  # noqa: BLE001 — модель могла называться иначе: не валим прогон
            L.counts["payment_count_unknown"] += 1
            L.bad("payment_model", f"{type(e).__name__}: {str(e)[:120]}")
        for p in (f"/admin/case/{case_id}", f"/admin/case/{case_id}/contract/print"):
            r = await a.req("GET", p)
            (L.ok("case_pages") if r is not None and r.status_code == 200
             else L.bad("case_pages", f"{p} → {getattr(r, 'status_code', None)}"))

    async def do_tasks(self, a: Actor, now):
        """Утром менеджер закрывает свои задачи на сегодня и раньше (часть — переносит)."""
        from sqlalchemy import select
        from app.domain.models import CalendarTask
        from app.integrations.crm.db import get_sessionmaker
        today = now.astimezone(BISHKEK).date()
        async with get_sessionmaker()() as s:
            rows = (await s.execute(select(CalendarTask).where(
                CalendarTask.manager_id == a.login, CalendarTask.status == "planned",
                CalendarTask.scheduled_date <= today))).scalars().all()
        for t in rows[: self.rng.randint(2, 10)]:
            if t.user_id and self.rng.random() < 0.8:
                r = await a.req("POST", f"/admin/conversation/{t.user_id}/task/{t.id}/complete")
                ok = r is not None and r.status_code == 200
                (L.ok("task_complete") if ok else L.bad("task_complete", f"{a.login} task {t.id} → {getattr(r, 'status_code', None)}"))
            else:
                r = await a.req("POST", f"/admin/calendar/task/{t.id}/snooze",
                                data={"mode": "tomorrow", "view": "list"})
                ok = r is not None and r.status_code in (200, 303)
                (L.ok("task_snooze") if ok else L.bad("task_snooze", f"{a.login} task {t.id} → {getattr(r, 'status_code', None)}"))

    # проверки прав, отчёты, помощник ----------------------------------------------------------
    async def daily_checks(self, now, day_idx):
        visa = [c for c in self.clients if c.funnel == "visa" and c.born <= now]
        tours = [c for c in self.clients if c.funnel == "tours" and c.born <= now]
        if visa and tours:
            t, v = self.rng.choice(tours), self.rng.choice(visa)
            r = await self.actors["medina"].req("GET", f"/admin/conversation/{t.uid}")
            (L.ok("authz") if r is not None and r.status_code in (403, 404)
             else L.bad("authz", f"medina видит тур {t.uid}: {getattr(r, 'status_code', None)}"))
            before = len(H.OUTBOX)
            r = await self.actors["ademi"].req("POST", f"/admin/conversation/{v.uid}/send",
                                               data={"text": "проверка прав"})
            leaked = [o for o in H.OUTBOX[before:] if v.phone in o["chat"]]
            (L.bad("authz", f"ademi написала визовому {v.uid}") if leaked else L.ok("authz"))
            before_conv = await self.conv(v.uid)
            r = await self.actors["ademi"].req("POST", f"/admin/conversation/{v.uid}/takeover")
            conv = await self.conv(v.uid)
            changed = conv and before_conv and (conv.assigned_to != before_conv.assigned_to
                                                 or conv.intercepted != before_conv.intercepted)
            denied = r is not None and (r.status_code in (403, 404)
                                        or r.headers.get("X-Action-Outcome") == "denied")
            (L.bad("authz", f"ademi перехват визового {v.uid}: {getattr(r, 'status_code', None)}, изменено={changed}")
             if changed or not denied else L.ok("authz"))
        for m in ("medina", "ademi", "daulet"):
            if "session" not in self.actors[m].c.cookies:
                await self.actors[m].login_now()
        r = await self.actors["daulet"].req("POST", "/admin/assistant/ask", json={"q": "кому ответить"})
        (L.ok("authz") if r is not None and r.status_code == 404
         else L.bad("authz", f"daulet: помощник отвечает {getattr(r, 'status_code', None)}"))
        r = await self.actors["medina"].req("GET", "/admin/reports?direction=tours")
        if r is not None and r.status_code == 200:
            (L.bad("authz", "medina видит отчёт туров (логины туровых)") if re.search(r"\b(ademi|aisina|daulet)\b", r.text)
             else L.ok("authz"))
        # «взять себе» у коллеги в своём направлении (раз в два дня)
        if day_idx % 2 == 0:
            for c in visa:
                if (await self.owner_of(c)) == "eliza":
                    r = await self.actors["medina"].req("POST", f"/admin/conversation/{c.uid}/takeover")
                    conv = await self.conv(c.uid)
                    (L.ok("take_colleague") if conv and conv.assigned_to == "medina"
                     else L.bad("take_colleague", f"{c.uid}: владелец {getattr(conv, 'assigned_to', '?')}"))
                    break
        # админ: переназначение, отчёты, поиск
        adm = self.actors["grisha-admin"]
        await adm.login_now()
        for p in ("/admin/reports", "/admin/pilot-summary", "/admin/analytics", "/admin/board/visa",
                  "/admin/board/tours", "/admin/system", "/admin/audit"):
            r = await adm.req("GET", p)
            if r is not None and r.status_code == 200:
                L.ok("admin_pages")
                if p == "/admin/reports":
                    LAST_PAGES["reports"] = r.text
                    await self.check_report(r.text, now)
        if visa:
            c = self.rng.choice(visa)
            r = await adm.req("POST", f"/admin/conversation/{c.uid}/reassign", data={"target": "grisha"})
            conv = await self.conv(c.uid)
            (L.ok("reassign") if conv and conv.assigned_to == "grisha"
             else L.bad("reassign", f"{c.uid}: {getattr(r, 'status_code', None)}, владелец {getattr(conv, 'assigned_to', '?')}"))
            r = await self.actors["medina"].req("GET", f"/admin/search?q={c.phone[-6:]}")
            if r is not None and r.status_code == 200:
                L.ok("search")
        # помощник Медины
        for q in ("Кому ответить первым?", "Мои задачи на сегодня", "Сколько заявок за неделю?"):
            r = await self.actors["medina"].req("POST", "/admin/assistant/ask", json={"q": q})
            if r is None or r.status_code != 200:
                L.bad("assistant", f"{q}: {getattr(r, 'status_code', None)}")
                continue
            ans = r.json().get("answer") or r.json().get("text") or ""
            links = re.findall(r"\]\((/admin[^)\s]*)\)", ans)
            bad_links = [l for l in links if l.startswith("/admin/conversation/")]
            if bad_links:
                L.bad("assistant", f"ссылка на кусок страницы: {bad_links[0]}")
            for l in links[:3]:
                rr = await self.actors["medina"].req("GET", l)
                (L.ok("assistant_link") if rr is not None and rr.status_code == 200
                 else L.bad("assistant", f"ссылка {l} → {getattr(rr, 'status_code', None)}"))
            L.ok("assistant")

    async def check_report(self, page: str, now):
        """Числа страницы «Отчёты» (визы — направление по умолчанию) против истины симулятора."""
        import html as _html
        from sqlalchemy import func, select
        from app.domain.models import ACTIVE_TASK_STATUSES, CalendarTask
        from app.integrations.crm.db import get_sessionmaker
        t = re.sub(r"<script.*?</script>|<style.*?</style>", "", page, flags=re.S)
        t = re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", t)))
        m = re.search(r"Новые лиды за день (\d+) за неделя (\d+) за месяц (\d+)", t)
        visa = [c for c in self.clients if c.funnel == "visa" and c.sent > 0]   # уже написал
        truth = [sum(1 for c in visa if c.born >= now - timedelta(days=d)) for d in (1, 7, 30)]
        if not m:
            L.bad("report_leads", "на странице нет строки «Новые лиды»")
        elif [int(x) for x in m.groups()] != truth:
            from app.integrations.panel.store import get_conversation_store
            cards = await get_conversation_store().list_cards("visa")
            known = {c.uid for c in visa}
            extra = [(c.user_id, c.stage, (c.messages[0].sender, c.messages[0].text[:50],
                      str(c.messages[0].created_at)) if c.messages else None)
                     for c in cards if c.user_id not in known][:3]
            L.bad("report_leads", f"{now.astimezone(BISHKEK):%d.%m %H:%M}: страница {m.groups()} ≠ истина "
                                  f"{tuple(truth)}; лишние карточки: {extra}")
        else:
            L.ok("report_leads")
        today = now.astimezone(BISHKEK).date()
        async with get_sessionmaker()() as ss:
            act = (await ss.execute(select(func.count()).select_from(CalendarTask).where(
                CalendarTask.direction == "visa", CalendarTask.status.in_(ACTIVE_TASK_STATUSES)))).scalar()
            od = (await ss.execute(select(func.count()).select_from(CalendarTask).where(
                CalendarTask.direction == "visa", CalendarTask.status.in_(ACTIVE_TASK_STATUSES),
                CalendarTask.scheduled_date < today))).scalar()
        m = re.search(r"Задачи открыто (\d+) просрочено (\d+)", t)
        if not m or (int(m.group(1)), int(m.group(2))) != (act, od):
            L.bad("report_tasks", f"{today}: страница {m.groups() if m else None} ≠ база ({act}, {od})")
        else:
            L.ok("report_tasks")
        won = Counter(); lost = Counter()
        for c in visa:
            o = await self.owner_of(c)
            if c.outcome_set == "won":
                won[o] += 1
            elif c.outcome_set == "lost":
                lost[o] += 1
        for login in VISA_MANAGERS:
            m = re.search(rf"{login} (\d+) · (\d+) · (\d+)", t)
            if m and (int(m.group(2)), int(m.group(3))) != (won[login], lost[login]):
                L.bad("report_outcomes", f"{today} {login}: страница оплатил/слился {m.group(2)}/{m.group(3)} "
                                          f"≠ истина {won[login]}/{lost[login]}")
            elif m:
                L.ok("report_outcomes")

    async def tasks_snapshot(self, now):
        from sqlalchemy import func, select
        from app.domain.models import CalendarTask
        from app.integrations.crm.db import get_sessionmaker
        today = now.astimezone(BISHKEK).date()
        async with get_sessionmaker()() as s:
            planned = (await s.execute(select(func.count()).select_from(CalendarTask).where(
                CalendarTask.status == "planned"))).scalar()
            overdue = (await s.execute(select(func.count()).select_from(CalendarTask).where(
                CalendarTask.status == "planned", CalendarTask.scheduled_date < today))).scalar()
            dup = (await s.execute(select(CalendarTask.user_id, CalendarTask.kind,
                                          CalendarTask.scheduled_date, func.count(),
                                          func.string_agg(CalendarTask.created_by, ",") if H.DB_URL
                                          else func.group_concat(CalendarTask.created_by)).where(
                # Задачи без клиента (user_id='') — личные дела разных менеджеров, не дубль.
                CalendarTask.status == "planned", CalendarTask.user_id != "").group_by(
                CalendarTask.user_id, CalendarTask.kind, CalendarTask.scheduled_date).having(
                func.count() > 1))).all()
            by_status = dict((await s.execute(select(CalendarTask.status, func.count()).group_by(
                CalendarTask.status))).all())
        async with get_sessionmaker()() as s2:
            creators = dict((await s2.execute(select(CalendarTask.created_by, func.count()).group_by(
                CalendarTask.created_by))).all())
            # Исход — из БАЗЫ, а не из памяти симуляции: «Слился / не выходит на связь»
            # снимается сам, когда клиент пишет снова, и касание тогда законно открыто.
            from app.integrations.crm.db import Conversation
            closed_open = (await s2.execute(select(func.count()).select_from(CalendarTask).join(
                Conversation, Conversation.user_id == CalendarTask.user_id).where(
                CalendarTask.status.in_(("planned", "rescheduled")), CalendarTask.created_by == "bot",
                CalendarTask.comment.like("Касание %"),
                Conversation.outcome.in_(("won", "lost"))))).scalar() or 0
        # Суточный лимит касаний — по суткам Бишкека (дефект 30.11: ночью выдавалась вторая порция).
        # Задачи, переехавшие к другому менеджеру («Взять себе», переназначение), бюджет
        # нового владельца не нарушают: бот их ему не создавал. Считаем только не переезжавшие.
        from app.domain.models import CalendarTaskEvent
        moved = select(CalendarTaskEvent.task_id).where(CalendarTaskEvent.event == "reassigned")
        async with get_sessionmaker()() as s3:
            touch_rows = (await s3.execute(select(CalendarTask.manager_id, CalendarTask.created_at).where(
                CalendarTask.created_by == "bot", CalendarTask.comment.like("Касание %"),
                CalendarTask.id.notin_(moved)))).all()
        per_day: dict = {}
        for mgr, created in touch_rows:
            if created is None:
                continue
            created = created if created.tzinfo else created.replace(tzinfo=timezone.utc)
            key = (mgr, created.astimezone(BISHKEK).date())
            per_day[key] = per_day.get(key, 0) + 1
        from app.config import settings as _cfg
        limit = int(getattr(_cfg, "touch_daily_limit", 10) or 0)
        touch_max = max(per_day.values(), default=0)
        if limit and touch_max > limit:
            worst = max(per_day, key=per_day.get)
            L.bad("touch_daily_limit", f"{today}: {worst[0]} {worst[1]} — {touch_max} касаний > {limit}")
        else:
            L.ok("touch_daily_limit")
        if dup:
            L.bad("task_duplicates", f"{today}: {len(dup)} дублей, пример {tuple(dup[0])}")
        return {"planned": planned, "overdue": overdue, "by_status": by_status, "created_by": creators,
                "open_touches_of_won_lost": closed_open, "touch_max_per_manager_day": touch_max}

    async def unassigned_visa(self, now):
        n = 0
        for c in self.clients:
            if c.funnel == "visa" and c.born < now - timedelta(hours=1):
                if not await self.owner_of(c):
                    n += 1
        return n


async def run_jobs(scheduler):
    """Как scheduler.run_once, но падение джобы — FAIL в отчёте, а не строка в логе."""
    for name, job in scheduler._jobs:
        try:
            await job()
            L.counts[f"job_ok:{name}"] += 1
        except Exception as e:  # noqa: BLE001
            L.bad("job_failed", f"{name}: {type(e).__name__}: {str(e)[:160]}")


# --- прогон -----------------------------------------------------------------------------------------
async def run(args):
    import app.main as main
    from app.core import flags, scheduler
    from app.domain.models import DomainBase
    from app.integrations.crm import db as crm_db

    print("python-side timestamps:", H.python_side_timestamps(), flush=True)
    bad = H.self_check()
    if bad:
        raise SystemExit("ПРЕДОХРАНИТЕЛЬ: " + "; ".join(bad))
    if not H.DB_URL:
        from sqlalchemy import NullPool
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        crm_db._engine = create_async_engine(H.s.database_url, poolclass=NullPool)
        crm_db._sessionmaker = async_sessionmaker(crm_db._engine, expire_on_commit=False)
        await crm_db.init_models(crm_db._engine)
    else:
        crm_db.get_sessionmaker()
        await crm_db.init_models(crm_db._engine)
    async with crm_db._engine.begin() as conn:
        await conn.run_sync(DomainBase.metadata.create_all)
    from sqlalchemy import text as _text
    async with crm_db._engine.connect() as conn:
        n_conv = (await conn.execute(_text("select count(*) from conversations"))).scalar()
    if n_conv:
        raise SystemExit(f"ПРЕДОХРАНИТЕЛЬ: в базе уже {n_conv} диалогов — это не чистый стенд")
    for k in H.PROD_FLAGS_ON:
        await flags.set_flag(k, True)
    for k in H.PROD_FLAGS_OFF:
        await flags.set_flag(k, False)
    # Тумблеры прода на сегодня (key=value из SELECT), кроме сознательно выключенных стендом.
    pf = os.environ.get("SIM_PROD_FLAGS_FILE")
    if pf:
        for line in open(pf, encoding="utf-8"):
            k, _, v = line.strip().partition("=")
            if "_enabled" in k and k not in H.PROD_FLAGS_OFF and v in ("true", "false"):
                await flags.set_flag(k, v == "true")
    for k in [x.strip() for x in os.environ.get("SIM_EXTRA_FLAGS", "").split(",") if x.strip()]:
        await flags.set_flag(k, True)
    # Продукты для договоров (как на стенде): без них форма договора пустая.
    import app.domain.service_cases as domain
    from app.domain.service_authz import SYSTEM_ACTOR
    async with crm_db.get_sessionmaker()() as session:
        for code, name, direction in (("visa_usa", "Виза США", "visa"), ("tour_turkey", "Тур Турция", "tours")):
            product = await domain.create_product(session, code=code, name=name,
                                                  direction=direction, by=SYSTEM_ACTOR)
            await domain.publish_version(session, product.id, domain.TOUR_STAGES,
                                         domain.TOUR_TRANSITIONS, "system", by=SYSTEM_ACTOR)
        await session.commit()

    rng = random.Random(args.seed)
    start = date.fromisoformat(args.start)
    clients = gen_clients(rng, start, args.days, args.per_day, args.live_share)
    W = World(main.app, clients, rng, args)
    t0 = time.perf_counter()
    async with main.lifespan(main.app):
        jobs = [n for n, _ in scheduler._jobs]
        day_stats = []
        for d in range(args.days):
            day = start + timedelta(days=d)
            workday = day.weekday() < 6
            for hour in range(24):
                h0 = datetime(day.year, day.month, day.day, hour, tzinfo=BISHKEK).astimezone(timezone.utc)
                h1 = h0 + timedelta(hours=1)
                clock = [h0]

                async def clients_until(limit):
                    # события клиентов по порядку; часы только вперёд
                    while True:
                        due = [c for c in clients if c.next_at and c.next_at < limit]
                        if not due:
                            return
                        c = min(due, key=lambda x: x.next_at)
                        clock[0] = max(c.next_at, clock[0])
                        W_TRAVEL.move_to(clock[0])
                        await W.client_writes(c, clock[0])

                def tick(minute):
                    clock[0] = max(clock[0], h0 + timedelta(minutes=minute))
                    W_TRAVEL.move_to(clock[0])
                    return clock[0]

                await clients_until(h0 + timedelta(minutes=50))
                if workday and 9 <= hour <= 18:
                    for m in VISA_MANAGERS + TOUR_MANAGERS:
                        await W.manager_hour(m, tick(50), first_of_day=(hour == 9))
                if hour == 18 and workday:
                    await W.daily_checks(tick(55), d)
                await clients_until(h0 + timedelta(minutes=58))
                tick(58)
                await run_jobs(scheduler)        # джобы раз в модельный час (на проде — раз в 5 мин)
                await clients_until(h1)
            snap = await W.tasks_snapshot(datetime.now(timezone.utc))
            snap.update(day=day.isoformat(), inbound=L.counts["inbound"], usd=round(H.SPEND["usd"], 3),
                        unassigned_visa=await W.unassigned_visa(datetime.now(timezone.utc)),
                        wall_s=round(time.perf_counter() - t0))
            day_stats.append(snap)
            print(json.dumps(snap, ensure_ascii=False), flush=True)
    L.daily = day_stats
    return W, jobs


W_TRAVEL = None


def report(W, jobs, args, out_dir):
    http = L.http
    by_route = defaultdict(list)
    for m, r, st, ms, who in http:
        by_route[f"{m} {r}"].append(ms)
    def p95(xs):
        xs = sorted(xs)
        return xs[int(len(xs) * 0.95) - 1] if xs else 0
    slow = sorted(((k, p95(v), len(v)) for k, v in by_route.items()), key=lambda x: -x[1])[:15]
    n5 = sum(1 for x in http if x[2] >= 500)
    crit_names = sorted(set(L.passes) | set(L.fail))
    lines = [f"# Симуляция месяца (модельный период с {args.start}, {args.days} дн.)",
             "", f"Режим LLM: **{H.LLM_MODE}**, потрачено **${H.SPEND['usd']:.2f}** из ${H.BUDGET_USD}; "
             f"вызовов живых {H.SPEND['calls_live']}, заглушки {H.SPEND['calls_stub']}, отказано по потолку {H.SPEND['refused_budget']}.",
             f"TourVisor: живых поисков {H.TV['live']}, повторов записанных {H.TV['replayed']}, пустых {H.TV['empty']}.",
             f"Дней: {args.days}, клиентов: {len(W.clients)} (живая модель: {sum(c.live for c in W.clients)}), "
             f"входящих: {L.counts['inbound']}, HTTP-запросов: {len(http)}, 5xx: **{n5}**.",
             f"Попытки выхода в закрытую сеть: {len(H.BLOCKED)} ({', '.join(sorted(set(H.BLOCKED))[:8])}).",
             f"Джобы: {len(jobs)} — {', '.join(jobs)}.", "",
             "## Критерии", "", "| критерий | PASS | FAIL |", "|---|---|---|"]
    for k in crit_names:
        lines.append(f"| {k} | {L.passes.get(k, 0)} | {L.counts.get('fail:' + k, 0)} |")
    lines += ["", "## Счётчики", ""] + [f"- {k}: {v}" for k, v in sorted(L.counts.items()) if not k.startswith("fail:")]
    if L.counts["first_reply_n"]:
        lines.append(f"- первая реакция менеджера, среднее: {L.counts['first_reply_min_sum'] / L.counts['first_reply_n']:.0f} мин")
    lines += ["", "## Ожидание первого ответа человека (мин), по времени обращения", "",
              "| направление:когда | n | медиана | p90 |", "|---|---|---|---|"]
    for k in sorted(WAITS):
        v = sorted(WAITS[k])
        lines.append(f"| {k} | {len(v)} | {v[len(v) // 2]} | {v[int(len(v) * 0.9) - 1] if len(v) > 1 else v[0]} |")
    lines += ["", "## Самые медленные маршруты (p95, мс)", "", "| маршрут | p95 | n |", "|---|---|---|"]
    lines += [f"| {k} | {v:.0f} | {n} |" for k, v, n in slow]
    lines += ["", "## Провалы (до 40 примеров на критерий)", ""]
    for k, v in L.fail.items():
        lines.append(f"### {k} — {L.counts['fail:' + k]}")
        lines += [f"- {x}" for x in v]
        lines.append("")
    lines += ["## По дням", "", "```"] + [json.dumps(d, ensure_ascii=False) for d in L.daily] + ["```"]
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "report.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    with open(os.path.join(out_dir, "bot_texts.jsonl"), "w", encoding="utf-8") as f:
        for uid, persona, live, text in L.bot_texts:
            f.write(json.dumps({"uid": uid, "persona": persona, "live": live, "text": text}, ensure_ascii=False) + "\n")
    for name, html in LAST_PAGES.items():
        with open(os.path.join(out_dir, f"page_{name}.html"), "w", encoding="utf-8") as f:
            f.write(html)
    with open(os.path.join(out_dir, "raw.json"), "w", encoding="utf-8") as f:
        json.dump({"counts": L.counts, "passes": L.passes, "fail": L.fail, "daily": L.daily,
                   "spend": H.SPEND, "tv": H.TV}, f, ensure_ascii=False, indent=1, default=str)
    print("\n".join(lines[:12]))


def main():
    global W_TRAVEL
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=3)
    ap.add_argument("--start", default="2026-12-01")
    ap.add_argument("--per-day", type=float, default=28.0)
    ap.add_argument("--live-share", type=float, default=0.2)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--out", default="sim-out")
    args = ap.parse_args()
    import logging
    logging.basicConfig(level=logging.WARNING)
    first = datetime.fromisoformat(args.start).replace(tzinfo=BISHKEK)
    with time_machine.travel(first, tick=True) as tr:
        W_TRAVEL = tr
        globals()["W_TRAVEL"] = tr
        W, jobs = asyncio.run(run(args))
    report(W, jobs, args, args.out)


if __name__ == "__main__":
    main()
