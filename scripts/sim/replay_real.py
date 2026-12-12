"""Реальные диалоги → живой бот (сверка «бот сейчас» против «что было на самом деле»). НЕ ПРОД.

Берёт выборку реальных диалогов (jsonl, ВНЕ git — там персональные данные клиентов),
подаёт реплики клиента боту в том же времени суток (ночь остаётся ночью), подряд
идущие сообщения клиента склеивает в один ход, ответы бота пишет рядом с реальными
ответами бота и менеджера. Предохранители и потолок денег — из harness.py.

    SIM_LLM=live SIM_BUDGET_USD=7 SIM_DATABASE_URL=postgresql+asyncpg://sim:sim@sim-db:5432/sim \\
    python scripts/sim/replay_real.py --dialogs /real/dialogs.jsonl --out /out --max-turns 6

Итог — <out>/replay.jsonl (по диалогу) и <out>/replay-summary.json.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import sys
import time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import run_month as RM  # noqa: E402  — импортирует harness: предохранители ДО приложения
H = RM.H

import time_machine  # noqa: E402

BISHKEK = RM.BISHKEK
YEAR = 2026


def turns_of(d: dict, max_turns: int) -> list[dict]:
    """Ходы клиента: подряд идущие сообщения клиента — один ход; к ходу — что было в ответ."""
    turns: list[dict] = []
    cur = None
    last_ts = None
    for m in d.get("msgs") or []:
        s, t = m.get("s"), (m.get("t") or "").strip()
        if s == "client":
            ts = when(m.get("ts"), None)
            gap = ts is not None and last_ts is not None and (ts - last_ts) > timedelta(minutes=30)
            last_ts = ts or last_ts
            if cur is None or cur["answered"] or gap:     # пауза > 30 мин — новый ход (ревью Codex)
                if len(turns) >= max_turns:
                    break
                cur = {"ts": m.get("ts"), "client": [], "real_bot": [], "real_manager": [], "answered": False}
                turns.append(cur)
            if t:
                cur["client"].append(t)
        elif cur is not None and s in ("bot", "manager"):
            cur["real_" + s].append(t)
            cur["answered"] = True
    return [x for x in turns if x["client"]]


def when(ts: str | None, fallback: datetime | None) -> datetime | None:
    try:
        mo, rest = ts.split("-", 1)
        dd, hm = rest.split(" ")
        hh, mi = hm.split(":")
        return datetime(YEAR, int(mo), int(dd), int(hh), int(mi), tzinfo=BISHKEK).astimezone(timezone.utc)
    except Exception:  # noqa: BLE001
        return fallback


async def run(args):
    import app.main as main
    from app.core import flags
    from app.domain.models import DomainBase
    from app.integrations.crm import db as crm_db

    print("python-side timestamps:", H.python_side_timestamps(), flush=True)
    bad = H.self_check()
    if bad:
        raise SystemExit("ПРЕДОХРАНИТЕЛЬ: " + "; ".join(bad))
    if not H.DB_URL:
        raise SystemExit("нужна стендовая PG (SIM_DATABASE_URL)")
    crm_db.get_sessionmaker()
    await crm_db.init_models(crm_db._engine)
    async with crm_db._engine.begin() as conn:
        await conn.run_sync(DomainBase.metadata.create_all)
    from sqlalchemy import text as _text
    async with crm_db._engine.connect() as conn:
        if (await conn.execute(_text("select count(*) from conversations"))).scalar():
            raise SystemExit("ПРЕДОХРАНИТЕЛЬ: база не чистая")
    for k in H.PROD_FLAGS_ON:
        await flags.set_flag(k, True)
    for k in H.PROD_FLAGS_OFF:
        await flags.set_flag(k, False)
    for k in [x.strip() for x in os.environ.get("SIM_EXTRA_FLAGS", "").split(",") if x.strip()]:
        await flags.set_flag(k, True)
    # Тумблеры прода на сегодня (key=value, снято SELECT'ом), кроме сознательно выключенных стендом.
    mirrored = 0
    pf = os.environ.get("SIM_PROD_FLAGS_FILE")
    if pf:
        for line in open(pf, encoding="utf-8"):
            k, _, v = line.strip().partition("=")
            if "_enabled" in k and k not in H.PROD_FLAGS_OFF and v in ("true", "false"):
                await flags.set_flag(k, v == "true")
                mirrored += 1
    print(f"тумблеры прода: {mirrored}", flush=True)

    dialogs = [json.loads(line) for line in open(args.dialogs, encoding="utf-8") if line.strip()]
    if args.only_bot:
        dialogs = [d for d in dialogs if d["bot"].startswith(args.only_bot)]
    random.Random(args.seed).shuffle(dialogs)        # туры и визы вперемешку: потолок денег не съест одно направление
    W = RM.World(main.app, [], random.Random(args.seed), args)
    out = open(os.path.join(args.out, "replay.jsonl"), "w", encoding="utf-8")
    done = skipped = 0
    t0 = time.perf_counter()
    async with main.lifespan(main.app):
        for i, d in enumerate(dialogs):
            # Порог как у client_writes (0.6): ниже него run_month молча переводит клиента на
            # заглушку — replay останавливается раньше и не подменяет модель (ревью Codex).
            if H.LLM_MODE == "live" and H.SPEND["usd"] > H.BUDGET_USD - 0.7:
                skipped = len(dialogs) - i
                break
            bot = "frunze_tours_sezim" if d["bot"] == "frunze_tours_sezim" else (
                "getvisa" if d["bot"] == "getvisa" else "frunze_tours")
            funnel = "visa" if bot == "getvisa" else "tours"
            phone = f"99670088{i:04d}"
            turns = turns_of(d, args.max_turns)
            c = RM.Client(n=i, bot=bot, funnel=funnel, persona=f"real{d['id']}", name="Клиент",
                          phone=phone, live=True, fate="real", lines=["\n".join(t["client"]) for t in turns],
                          born=datetime.now(timezone.utc))
            first = when(turns[0]["ts"] if turns else None, datetime(YEAR, 12, 1, 6, tzinfo=timezone.utc))
            prev = first - timedelta(minutes=1)
            rec = {"real_id": d["id"], "bot": bot, "funnel": funnel, "outcome": d.get("outcome"),
                   "outcome_reason": d.get("outcome_reason"), "turns": []}
            for k, t in enumerate(turns):
                now = max(when(t["ts"], prev), prev + timedelta(minutes=1))   # время только вперёд
                prev = now
                RM.W_TRAVEL.move_to(now)
                before = len(H.OUTBOX)
                usd0 = H.SPEND["usd"]
                await W.client_writes(c, now)
                sim = [o["text"] for o in H.OUTBOX[before:] if phone in o["chat"]]
                conv = await W.conv(c.uid)
                rec["turns"].append({
                    "local": now.astimezone(BISHKEK).strftime("%a %d.%m %H:%M"),
                    "client": t["client"], "real_bot": t["real_bot"], "real_manager": t["real_manager"],
                    "sim_bot": sim, "usd": round(H.SPEND["usd"] - usd0, 4),
                    "stage": getattr(conv, "stage", None), "intercepted": bool(getattr(conv, "intercepted", False))})
            out.write(json.dumps(rec, ensure_ascii=False) + "\n")
            out.flush()
            done += 1
            if done % 10 == 0:
                print(json.dumps({"done": done, "usd": round(H.SPEND["usd"], 3),
                                  "wall_s": round(time.perf_counter() - t0)}), flush=True)
    out.close()
    summary = {"dialogs_total": len(dialogs), "replayed": done, "skipped_budget": skipped,
               "spend": H.SPEND, "by_model": dict(H.SPEND_BY_MODEL), "tourvisor": H.TV,
               "fail": {k: v[:15] for k, v in RM.L.fail.items()},
               "counts": dict(RM.L.counts), "live_downgraded": RM.L.counts.get("live_downgraded", 0),
               "wall_s": round(time.perf_counter() - t0)}
    with open(os.path.join(args.out, "replay-summary.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=1, default=str)
    print(json.dumps(summary, ensure_ascii=False, default=str)[:2000], flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dialogs", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--max-turns", type=int, default=6)
    ap.add_argument("--only-bot", default="")
    ap.add_argument("--seed", type=int, default=12)
    args = ap.parse_args()
    import logging
    logging.basicConfig(level=logging.WARNING)
    with time_machine.travel(datetime(YEAR, 10, 1, tzinfo=BISHKEK), tick=True) as tr:
        RM.W_TRAVEL = tr
        asyncio.run(run(args))


if __name__ == "__main__":
    main()
