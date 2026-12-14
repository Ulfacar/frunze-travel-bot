"""CRM продаж: «Что сделать сейчас» — блок 5 карточки (screens.md §4.2, api.md §5.7).

Одна строка с главным действием по приоритету api.md §5.7. Здесь пункты, для которых есть данные:
  2. новая заявка в пуле — «Заберите заявку, ждёт N минут» (красная после 15 минут);
  5. клиент молчит — ближайшее невыполненное касание;
  6. просрочен контакт;
  7. цель этапа достигнута — «Переведите на этап X»; иначе первый неотмеченный пункт чек-листа
     (и название первого шаблона этапа, если он есть);
  8. нет времени следующего контакта — «Назначьте время».
Пункты 1 (возврат), 3 (остаток после срока) и 4 (шаг сопровождения) придут с деньгами и сопровождением.
Если следующий этап закрыт до договора/оплаты, «Переведите» не предлагается: туда не перевести.
Авто-пункт «Ответили в течение 15 минут» действием не бывает (руками его не отметить).
Вопросы владельцу (пока None/«Назначьте время»): что показывать, когда следующий этап закрыт; когда
все пункты отмечены, а цель нет; на последнем этапе с достигнутой целью.
Текстов сообщений здесь нет (шаблонов в спеке нет) — только действие.
"""
from __future__ import annotations

from datetime import datetime

from app.crm_sales import service as S
from app.crm_sales.funnels import FIFTEEN_MINUTES_ITEM
from app.domain.models import SalesRequest


def next_action(sr: SalesRequest, now: datetime | None = None) -> dict | None:
    now = S._aware(now) or S._now()
    if sr.owner_login is None:
        entered = S._aware(sr.pool_entered_at) or now
        minutes = max(0, int((now - entered).total_seconds() // 60))
        return {"kind": "claim", "text": f"Заберите заявку, ждёт {minutes} минут",
                "red": now - entered > S.POOL_ANSWER}
    open_touches = []
    for t in S.touches_of(sr):
        try:
            if t.get("done") is None:
                open_touches.append((S._aware(datetime.fromisoformat(t["due"])), int(t["n"]), str(t["title"])))
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
    if open_touches:
        due, n, title = min(open_touches)
        return {"kind": "touch", "text": f"Касание {n}: {title}", "n": n, "due": S._iso(due), "red": due < now}
    nxt = S._aware(sr.next_contact_at)
    if nxt is not None and nxt < now:
        return {"kind": "contact_overdue", "text": "Контакт просрочен", "due": S._iso(nxt), "red": True}
    stages = S.stages(sr.product)
    keys = [s.key for s in stages]
    if sr.sales_stage in keys:
        i = keys.index(sr.sales_stage)
        stage = stages[i]
        checks = sr.checks if isinstance(sr.checks, dict) else {}
        mark = checks.get(stage.key) if isinstance(checks.get(stage.key), dict) else {}
        if mark.get("goal") is True:
            following = stages[i + 1] if i + 1 < len(stages) else None
            if following is not None and not following.closed:
                return {"kind": "move_stage", "text": f"Переведите на этап {following.title}",
                        "to": following.key, "red": False}
        else:
            items = mark.get("items") if isinstance(mark.get("items"), list) else []
            done = {i for i in items if isinstance(i, int) and not isinstance(i, bool)}
            for idx, item in enumerate(stage.checklist):
                # «Ответили в течение 15 минут» ставится только само при захвате — руками не отметить,
                # поэтому как действие не предлагается (ревью 15.12, P1).
                if idx not in done and item != FIFTEEN_MINUTES_ITEM:
                    action = {"kind": "checklist", "text": item, "item": idx, "red": False}
                    if stage.templates:
                        action["template"] = stage.templates[0]
                    return action
    if nxt is None:
        return {"kind": "set_next_contact", "text": "Назначьте время", "red": False}
    return None
