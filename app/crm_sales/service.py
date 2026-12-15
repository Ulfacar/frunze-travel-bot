"""Сервис заявок новой CRM продаж, шаг 1 «каркас заявки».

Карточка: ai/tasks/2026-12-14-crm-sales-step1.md (Codex APPROVE rev4).

Каждая команда — одна транзакция в порядке карточки:
  (1) роль и видимость заявки (чужая для менеджера = 404);
  (2) сериализация по command_id и поиск сохранённого события: тот же хеш → прежний результат,
      состояние и revision НЕ проверяются; другой хеш → 409;
  (3) только для новой команды — состояние и revision;
  (4) изменение + событие журнала в той же транзакции.
Доска менеджеру показывает чужие заявки только короткой карточкой (номер, продукт, этап, владелец).
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, exists, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.crm_sales import fields as F
from app.crm_sales.funnels import (FIFTEEN_MINUTES_ITEM, FUNNEL_VERSION, FUNNELS, HOTNESS, PRODUCTS,
                                   REFUSAL_REASONS, SILENT_TOUCHES, SOURCES)
from app.domain.models import (Contact, ContactIdentity, Request, SalesRequest, SalesRequestEvent,
                               SalesSequence, SalesStaff)
from app.domain.services import ContactService

POOL = "new"
POOL_ANSWER = timedelta(minutes=15)
DIRECTION_PREFIX = "sales_"          # своё пространство направлений; общий DIRECTIONS не трогается
FT_SEQUENCE = "ft"
OPEN, REFUSED = "open", "refused"


# ---------------------------------------------------------------- ошибки

class SalesError(Exception):
    status = 400

    def __init__(self, code: str, detail=None):
        super().__init__(code)
        self.code = code
        self.detail = detail


class NotFound(SalesError):
    status = 404


class Forbidden(SalesError):
    status = 403


class Conflict(SalesError):
    status = 409


class Invalid(SalesError):
    status = 422


# ---------------------------------------------------------------- роли

@dataclass(frozen=True)
class SalesActor:
    login: str
    role: str            # admin | founder | manager
    office: str = ""

    @property
    def full(self) -> bool:
        return self.role in ("admin", "founder")


async def resolve_actor(session: AsyncSession, login: str, *, is_admin: bool) -> SalesActor:
    """Роль читается из БД на КАЖДОМ запросе: понижение и отключение действуют сразу."""
    login = (login or "").strip().lower()
    if not login:
        raise Forbidden("no_login")
    if is_admin:
        return SalesActor(login, "admin")
    staff = await session.get(SalesStaff, login, populate_existing=True)
    if staff is None or not staff.active:
        raise Forbidden("no_sales_profile")
    return SalesActor(login, staff.role, staff.office or "")


def can_open(actor: SalesActor, sr: SalesRequest) -> bool:
    """Полная карточка: учредитель/админ — любая (и удалённую, чтобы вернуть); менеджер — своя или
    из пула, кроме удалённых."""
    if actor.full:
        return True
    if sr.deleted_at is not None:
        return False
    return sr.owner_login is None or sr.owner_login == actor.login


# ---------------------------------------------------------------- воронки

def stages(product: str):
    return FUNNELS[product]


def stage_keys(product: str) -> list[str]:
    return [POOL] + [s.key for s in FUNNELS[product]]


def stage_of(product: str, key: str):
    for s in FUNNELS[product]:
        if s.key == key:
            return s
    return None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _iso(value: datetime | None) -> str | None:
    value = _aware(value)
    return value.isoformat() if value else None


# ---------------------------------------------------------------- снимки

def snapshot(sr: SalesRequest, req: Request) -> dict:
    return {
        "ft": sr.ft_number, "product": sr.product, "stage": sr.sales_stage,
        "status": REFUSED if req.status == REFUSED else OPEN,
        "owner": sr.owner_login, "office": sr.owner_office, "source": sr.source,
        "hotness": sr.hotness, "next_contact_at": _iso(sr.next_contact_at),
        "pool_entered_at": _iso(sr.pool_entered_at), "stage_entered_at": _iso(sr.stage_entered_at),
        "refusal_reason": sr.refusal_reason, "fields": dict(sr.fields or {}),
        "checks": json.loads(json.dumps(sr.checks or {})), "touches": touches_of(sr),
        "revision": sr.revision, "deleted": sr.deleted_at is not None,
    }


def touches_of(sr: SalesRequest) -> list[dict]:
    """Касания «Клиент замолчал» копией (снимок не должен делить список с моделью)."""
    return json.loads(json.dumps(sr.touches if isinstance(sr.touches, list) else []))


def silent(sr: SalesRequest) -> bool:
    """Режим «Клиент замолчал» идёт, пока есть цикл касаний — даже если все три уже выполнены.

    Выполнение касаний не означает ответ клиента: режим снимает только «Клиент вернулся»
    (или отказ / возврат в пул). Ревью Codex 15.12, P2.
    """
    touches = sr.touches if isinstance(sr.touches, list) else []
    return any(isinstance(t, dict) for t in touches)


def short(sr: SalesRequest) -> dict:
    """Карточка чужой заявки на доске менеджера — ровно 4 поля (ответ владельца №7)."""
    return {"ft": sr.ft_number, "product": sr.product, "stage": sr.sales_stage, "owner": sr.owner_login}


# ---------------------------------------------------------------- чтение

async def _phone(session: AsyncSession, contact_id: int) -> str:
    row = await session.scalar(select(ContactIdentity).where(
        ContactIdentity.contact_id == contact_id, ContactIdentity.identity_type == "phone"))
    return (row.display_value or row.normalized_value) if row else ""


async def _load(session: AsyncSession, ft: str, *, for_update: bool = False):
    stmt = select(SalesRequest, Request).join(Request, Request.id == SalesRequest.request_id).where(
        SalesRequest.ft_number == ft)
    if for_update and session.bind.dialect.name == "postgresql":
        stmt = stmt.with_for_update(of=SalesRequest)
    row = (await session.execute(stmt.execution_options(populate_existing=True))).first()
    return (row[0], row[1]) if row else (None, None)


async def card(session: AsyncSession, actor: SalesActor, ft: str) -> dict:
    sr, req = await _load(session, ft)
    if sr is None or not can_open(actor, sr):
        raise NotFound("request")
    data = snapshot(sr, req)
    data["phone"] = await _phone(session, req.contact_id)
    from app.crm_sales.next_action import next_action   # модуль импортирует service — ленивый импорт
    data["next_action"] = (None if req.status == REFUSED or req.closed_at is not None or sr.deleted_at is not None
                           else next_action(sr))
    return data


async def journal(session: AsyncSession, actor: SalesActor, ft: str) -> list[dict]:
    sr, _ = await _load(session, ft)
    if sr is None or not can_open(actor, sr):
        raise NotFound("request")
    rows = (await session.scalars(select(SalesRequestEvent).where(
        SalesRequestEvent.request_id == sr.request_id).order_by(SalesRequestEvent.id))).all()
    return [{"at": _iso(e.at), "actor": e.actor, "command": e.command,
             **({"note": e.note} if e.note is not None else {})} for e in rows]


CLOSED_ON_BOARD = timedelta(days=30)


async def board(session: AsyncSession, actor: SalesActor, *, product: str = "", who: str = "all",
                q: str = "", now: datetime | None = None) -> list[dict]:
    """Все заявки CRM. Менеджеру чужие — короткой карточкой; поиск — только среди своих и пула.

    Закрытые («Отказ») на доске — за последние 30 дней (api.md §3, доска); поиск находит и старые.
    Удалённых нет ни на доске, ни в поиске — ни у кого.
    """
    cutoff = (_aware(now) or _now()) - CLOSED_ON_BOARD     # naive now = UTC, как и closed_at из SQLite
    stmt = (select(SalesRequest, Request).join(Request, Request.id == SalesRequest.request_id)
            .where(SalesRequest.deleted_at.is_(None)))
    if product:
        stmt = stmt.where(SalesRequest.product == product)
    if who == "mine":
        stmt = stmt.where(SalesRequest.owner_login == actor.login)
    elif who == "pool":
        stmt = stmt.where(SalesRequest.owner_login.is_(None), Request.status != REFUSED)
    q = (q or "").strip()
    phone_hit = None
    if q:
        if not actor.full:   # поиск менеджера не раскрывает чужие заявки даже коротко
            stmt = stmt.where(or_(SalesRequest.owner_login.is_(None),
                                  SalesRequest.owner_login == actor.login))
        digits = "".join(ch for ch in q if ch.isdigit())
        if len(digits) >= 4:
            phone_hit = exists().where(and_(ContactIdentity.contact_id == Request.contact_id,
                                            ContactIdentity.identity_type == "phone",
                                            ContactIdentity.normalized_value.like(f"%{digits}%")))
            stmt = stmt.add_columns(phone_hit.label("phone_hit"))
    stmt = stmt.order_by(SalesRequest.pool_entered_at.nulls_last(), SalesRequest.request_id)
    needle = q.casefold()
    out = []
    for row in (await session.execute(stmt)).all():
        sr, req = row[0], row[1]
        if not q and req.closed_at is not None and _aware(req.closed_at) < cutoff:
            continue
        if q:
            # Текст сверяется в Python: JSON хранит кириллицу как \uXXXX, а lower() SQLite её не знает.
            hay = " ".join([sr.ft_number or ""] + [str(v) for v in (sr.fields or {}).values()]).casefold()
            if needle not in hay and not (phone_hit is not None and row[2]):
                continue
        out.append(snapshot(sr, req) if can_open(actor, sr) else short(sr))
    return out


# ---------------------------------------------------------------- команды

ADMIN_ONLY = {"return_to_pool", "assign", "delete", "restore"}   # set_next_ft — отдельная функция (заявки нет)
COMMANDS = {"create", "claim", "move_stage", "toggle_check", "set_next_contact", "update_fields",
            "refuse", "client_silent", "client_back", "touch_done", "touch_undo", "add_note"} | ADMIN_ONLY


def payload_hash(command: str, ft: str | None, actor: str, payload: dict) -> str:
    body = json.dumps({"c": command, "ft": ft, "a": actor, "p": payload},
                      sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


async def _serialize(session: AsyncSession, command_id: str) -> None:
    if session.bind.dialect.name == "postgresql":
        await session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": "crm:" + command_id})


async def _stored(session: AsyncSession, command_id: str, digest: str):
    event = await session.scalar(select(SalesRequestEvent).where(
        SalesRequestEvent.command_id == command_id).execution_options(populate_existing=True))
    if event is None:
        return None
    if event.payload_hash != digest:
        raise Conflict("command_id_reused")
    return dict(event.after or {})


async def _visible(session: AsyncSession, actor: SalesActor, stored: dict | None) -> dict | None:
    """Сохранённый результат отдаётся только тому, кому заявка видна СЕЙЧАС (ревью Codex P1)."""
    if stored is None or not stored.get("ft"):
        return stored
    sr, _ = await _load(session, stored["ft"])
    if sr is None or not can_open(actor, sr):
        raise NotFound("request")
    return stored


async def execute(session: AsyncSession, actor: SalesActor, command: str, *, command_id: str,
                  ft: str | None = None, payload: dict | None = None) -> dict:
    """Выполнить команду в ОДНОЙ транзакции сессии (коммитит сам). Возвращает снимок `after`."""
    payload = dict(payload or {})
    command_id = (command_id or "").strip()
    if command not in COMMANDS:
        raise Invalid("unknown_command")
    if not command_id or len(command_id) > 64:
        raise Invalid("command_id")
    digest = payload_hash(command, ft, actor.login, payload)
    gate = {"access_ok": False}
    try:
        result = await _execute(session, actor, command, command_id, ft, payload, digest, gate)
        await session.commit()
        return result
    except IntegrityError:
        # Конкурентный дубль command_id или гонка уникальности: откат и повторное чтение.
        await session.rollback()
        stored = await _visible(session, actor, await _stored(session, command_id, digest))
        if stored is not None:
            return stored
        raise Conflict("conflict")
    except SalesError:
        await session.rollback()
        # Второй из конкурентных повторов мог упереться в состояние/revision — вернуть сохранённое.
        # ТОЛЬКО если доступ уже проверен: отказ в доступе никогда не подменяется сохранённым
        # результатом (повтор после потери доступа → 404).
        if gate["access_ok"]:
            stored = await _visible(session, actor, await _stored(session, command_id, digest))
            if stored is not None:
                return stored
        raise
    except BaseException:
        await session.rollback()
        raise


async def _execute(session, actor, command, command_id, ft, payload, digest, gate) -> dict:
    # (1) доступ
    sr = req = None
    if command != "create":
        if not ft:
            raise Invalid("ft")
        sr, req = await _load(session, ft, for_update=True)
        if sr is None:
            raise NotFound("request")
        if not can_open(actor, sr):
            # Проигравший одновременный «Забрать себе» получает 409 (карточка п.3). Что заявка
            # существует и кто владелец, менеджер и так видит на доске короткой карточкой (ответ №7);
            # поля, телефон и журнал чужой заявки остаются 404.
            if command == "claim" and sr.deleted_at is None:   # удалённая — 404 и для «Забрать»
                raise Conflict("taken")
            raise NotFound("request")
    if command in ADMIN_ONLY and not actor.full:
        raise Forbidden("founder_only")
    gate["access_ok"] = True
    # (2) повтор
    await _serialize(session, command_id)
    stored = await _visible(session, actor, await _stored(session, command_id, digest))
    if stored is not None:
        return stored
    # (3) состояние и revision — только для новой команды
    result = None
    if command == "create":
        sr, req, before = await _create(session, actor, payload)
    else:
        if payload.get("revision") != sr.revision:
            raise Conflict("stale_revision", {"revision": sr.revision})
        # удалённая заявка принимает только «Вернуть»; удалить и вернуть можно и закрытую
        if sr.deleted_at is not None and command != "restore":
            raise Conflict("deleted")
        if command not in ("delete", "restore") and (req.status == REFUSED or req.closed_at is not None):
            raise Conflict("closed")
        before = snapshot(sr, req)
        result = await HANDLERS[command](session, actor, sr, req, payload)
        sr.revision = (sr.revision or 0) + 1
    after = snapshot(sr, req)
    # (4) событие в той же транзакции
    note = result if command == "add_note" else None
    session.add(SalesRequestEvent(request_id=sr.request_id, actor=actor.login, command=command,
                                  command_id=command_id, payload_hash=digest, note=note,
                                  before=before, after=after))
    await session.flush()
    return after


async def _next_ft(session: AsyncSession) -> str:
    seq = await session.get(SalesSequence, FT_SEQUENCE)
    if seq is None:
        try:
            async with session.begin_nested():
                session.add(SalesSequence(name=FT_SEQUENCE, next_value=1))
                await session.flush()
        except IntegrityError:
            pass
    value = await session.scalar(
        update(SalesSequence).where(SalesSequence.name == FT_SEQUENCE)
        .values(next_value=SalesSequence.next_value + 1)
        .returning(SalesSequence.next_value - 1))
    return f"FT-{int(value):04d}"


async def _create(session, actor, payload):
    product = payload.get("product")
    if product not in PRODUCTS:
        raise Invalid("product")
    phone = str(payload.get("phone") or "").strip()
    if not phone:
        raise Invalid("phone")
    source = payload.get("source") or ""
    if source and source not in SOURCES:
        raise Invalid("source")
    hotness = payload.get("hotness") or ""
    if hotness and hotness not in HOTNESS:
        raise Invalid("hotness")
    try:
        values = F.clean(product, payload.get("fields") or {})
    except F.FieldsError as exc:
        raise Invalid("fields", str(exc)) from None
    try:
        contact = await ContactService.find_or_create_by_identity(session, "phone", phone)
    except ValueError:
        raise Invalid("phone") from None
    direction = DIRECTION_PREFIX + product
    active = await session.scalar(select(Request.id).where(
        Request.contact_id == contact.id, Request.direction == direction, Request.closed_at.is_(None)))
    if active is not None:
        raise Conflict("active_request_exists")
    now = _now()
    take = bool(payload.get("take_self"))
    req = Request(contact_id=contact.id, direction=direction, status="new")
    session.add(req)
    await session.flush()
    first = stages(product)[0]
    sr = SalesRequest(
        request_id=req.id, ft_number=await _next_ft(session), product=product,
        sales_stage=first.key if take else POOL, funnel_version=FUNNEL_VERSION,
        stage_entered_at=now, pool_entered_at=None if take else now,
        owner_login=actor.login if take else None, owner_office=actor.office if take else "",
        source=source, hotness=hotness, fields=values, checks={}, fields_version=F.FIELDS_VERSION,
        revision=0, created_by=actor.login)
    session.add(sr)
    await session.flush()
    return sr, req, None


# ---------------------------------------------------------------- обработчики

def _need_owner(actor: SalesActor, sr: SalesRequest) -> None:
    if sr.owner_login is None:
        raise Conflict("claim_first")
    if not actor.full and sr.owner_login != actor.login:
        raise NotFound("request")


def _checks(sr: SalesRequest, stage_key: str) -> dict:
    data = json.loads(json.dumps(sr.checks or {}))
    data.setdefault(stage_key, {"items": [], "goal": False})
    return data


async def _claim(session, actor, sr, req, payload):
    if sr.owner_login is not None:
        raise Conflict("taken")
    now = _now()
    first = stages(sr.product)[0]
    # Условный UPDATE: из двух одновременных захватов побеждает один (второй — 409).
    res = await session.execute(update(SalesRequest).where(
        SalesRequest.request_id == sr.request_id, SalesRequest.owner_login.is_(None))
        .values(owner_login=actor.login).execution_options(synchronize_session=False))
    if res.rowcount != 1:
        raise Conflict("taken")
    sr.owner_login = actor.login
    sr.owner_office = actor.office
    sr.sales_stage = first.key
    sr.stage_entered_at = now
    checks = _checks(sr, first.key)
    pool_at = _aware(sr.pool_entered_at)
    if FIFTEEN_MINUTES_ITEM in first.checklist:
        # Пересчитывается при КАЖДОМ захвате: отметка прошлого захвата не переживает возврат в пул.
        idx = first.checklist.index(FIFTEEN_MINUTES_ITEM)
        items = [i for i in checks[first.key]["items"] if i != idx]
        if pool_at is not None and now - pool_at <= POOL_ANSWER:
            items.append(idx)
        checks[first.key]["items"] = sorted(items)
    sr.checks = checks


def _goal_met(sr: SalesRequest, key: str) -> bool:
    checks = sr.checks if isinstance(sr.checks, dict) else {}
    mark = checks.get(key)
    return isinstance(mark, dict) and mark.get("goal") is True


async def _move_stage(session, actor, sr, req, payload):
    _need_owner(actor, sr)
    target = payload.get("to")
    keys = [s.key for s in stages(sr.product)]
    if target not in keys:
        raise Invalid("stage")
    stage = stage_of(sr.product, target)
    if stage.closed:
        raise Conflict("stage_closed_until_next_step")
    if target == sr.sales_stage:
        raise Conflict("same_stage")
    cur = keys.index(sr.sales_stage) if sr.sales_stage in keys else -1
    to = keys.index(target)
    if to > cur:
        skipped = [k for k in keys[max(cur, 0):to] if not _goal_met(sr, k)]
        if skipped and not payload.get("skip_confirmed"):
            raise Invalid("goals_not_met", [stage_of(sr.product, k).goal for k in skipped])
    sr.sales_stage = target
    sr.stage_entered_at = _now()


async def _toggle_check(session, actor, sr, req, payload):
    _need_owner(actor, sr)
    key = payload.get("stage")
    stage = stage_of(sr.product, key)
    if stage is None or stage.closed:
        raise Invalid("stage")
    value = payload.get("value")
    if not isinstance(value, bool):
        raise Invalid("value")
    checks = _checks(sr, key)
    item = payload.get("item")
    if item == "goal":
        if value and stage.goal_needs_next_contact and sr.next_contact_at is None:
            raise Invalid("next_contact_required")
        checks[key]["goal"] = value
    else:
        if not isinstance(item, int) or isinstance(item, bool) or not 0 <= item < len(stage.checklist):
            raise Invalid("item")
        if stage.checklist[item] == FIFTEEN_MINUTES_ITEM:
            raise Invalid("auto_item")
        items = set(checks[key]["items"])
        items.add(item) if value else items.discard(item)
        checks[key]["items"] = sorted(items)
    sr.checks = checks


async def _set_next_contact(session, actor, sr, req, payload):
    _need_owner(actor, sr)
    raw = payload.get("at")
    if raw in (None, ""):
        sr.next_contact_at = None
        return
    try:
        value = datetime.fromisoformat(str(raw))
    except ValueError:
        raise Invalid("at") from None
    if value.tzinfo is None:
        raise Invalid("at_timezone")
    # В UTC: SQLite хранит время без зоны, и +06:00 иначе читалось бы как UTC (сдвиг на 6 часов).
    sr.next_contact_at = value.astimezone(timezone.utc)


async def _update_fields(session, actor, sr, req, payload):
    if sr.owner_login is not None:
        _need_owner(actor, sr)
    try:
        values = F.clean(sr.product, payload.get("fields") or {})
    except F.FieldsError as exc:
        raise Invalid("fields", str(exc)) from None
    merged = dict(sr.fields or {})
    merged.update(values)
    sr.fields = merged


async def _refuse(session, actor, sr, req, payload):
    if sr.owner_login is not None:
        _need_owner(actor, sr)
    elif not actor.full:
        raise Conflict("claim_first")
    reason = payload.get("reason")
    if reason not in REFUSAL_REASONS:
        raise Invalid("reason")
    req.status = REFUSED
    req.closed_at = _now()
    sr.refusal_reason = reason


async def _return_to_pool(session, actor, sr, req, payload):
    if sr.owner_login is None:
        raise Conflict("already_in_pool")
    now = _now()
    sr.owner_login = None
    sr.owner_office = ""
    sr.sales_stage = POOL
    sr.pool_entered_at = now
    if sr.touches:
        # Касания (и выполненные тоже) запускал прежний владелец; новый их не наследует —
        # история в журнале (ревью Codex 15.12, P2).
        sr.touches = []
    sr.stage_entered_at = now


async def _assign(session, actor, sr, req, payload):
    login = str(payload.get("login") or "").strip().lower()
    staff = await session.get(SalesStaff, login, populate_existing=True)
    if staff is None or not staff.active:
        raise Invalid("login")
    if sr.owner_login == login:
        raise Conflict("same_owner")
    sr.owner_login = login
    sr.owner_office = staff.office or ""
    if sr.sales_stage == POOL:
        sr.sales_stage = stages(sr.product)[0].key
        sr.stage_entered_at = _now()


# ---------------------------------------------------------------- «Клиент замолчал» (api.md §5.6)

async def _client_silent(session, actor, sr, req, payload):
    """Три касания: через 1, 3 и 6 дней от нажатия. Повторно — только после «Клиент вернулся»."""
    _need_owner(actor, sr)
    if silent(sr):
        raise Conflict("already_silent")
    now = _now()
    sr.touches = [{"n": i, "title": title, "due": (now + timedelta(days=days)).isoformat(), "done": None}
                  for i, (days, title) in enumerate(SILENT_TOUCHES, start=1)]


async def _client_back(session, actor, sr, req, payload):
    """Клиент ответил: цикл касаний снимается целиком; история остаётся в журнале."""
    _need_owner(actor, sr)
    if not silent(sr):
        raise Conflict("not_silent")
    sr.touches = []


def _touch(sr: SalesRequest, payload: dict) -> tuple[list[dict], dict]:
    n = payload.get("n")
    if not isinstance(n, int) or isinstance(n, bool):
        raise Invalid("n")
    touches = touches_of(sr)
    for t in touches:
        if isinstance(t, dict) and t.get("n") == n:
            return touches, t
    raise NotFound("touch")


async def _touch_done(session, actor, sr, req, payload):
    _need_owner(actor, sr)
    touches, t = _touch(sr, payload)
    if t.get("done") is not None:
        raise Conflict("touch_done")
    t["done"] = _now().isoformat()
    sr.touches = touches


async def _touch_undo(session, actor, sr, req, payload):
    _need_owner(actor, sr)
    touches, t = _touch(sr, payload)
    if t.get("done") is None:
        raise Conflict("touch_not_done")
    t["done"] = None
    sr.touches = touches


NOTE_MAX = 2000


async def _add_note(session, actor, sr, req, payload):
    """Заметка в историю (screens.md §4.13): текст пишется в событие журнала, поля заявки не меняются.
    Права как у полей: заявку в пуле может дополнить любой, кто её видит; взятую — владелец или руководитель."""
    if sr.owner_login is not None:
        _need_owner(actor, sr)
    text_ = payload.get("text")
    if not isinstance(text_, str) or not text_.strip() or len(text_.strip()) > NOTE_MAX:
        raise Invalid("text")
    return text_.strip()


async def _delete(session, actor, sr, req, payload):
    """Удалить заявку (учредитель, screens.md §4): прячется отовсюду, журнал остаётся, есть «Вернуть».

    Открытая заявка при этом закрывается (closed_at): в БД одна активная заявка на клиента и
    направление (uq_active_request_per_contact_direction), и спрятанная не должна мешать завести новую.
    """
    now = _now()
    sr.deleted_at = now
    sr.deleted_by = actor.login
    if req.closed_at is None:
        req.closed_at = now


async def _restore(session, actor, sr, req, payload):
    """«Вернуть»: открытая до удаления заявка снова открыта, отказ остаётся отказом. Если клиенту
    тем временем завели новую активную заявку того же продукта — 409, вернуть нельзя."""
    if sr.deleted_at is None:
        raise Conflict("not_deleted")
    if req.status != REFUSED:
        other = await session.scalar(select(Request.id).where(
            Request.contact_id == req.contact_id, Request.direction == req.direction,
            Request.closed_at.is_(None), Request.id != req.id))
        if other is not None:
            raise Conflict("active_request_exists")
        req.closed_at = None
    sr.deleted_at = None
    sr.deleted_by = None


HANDLERS = {
    "delete": _delete, "restore": _restore,
    "add_note": _add_note,
    "client_silent": _client_silent, "client_back": _client_back, "touch_done": _touch_done,
    "touch_undo": _touch_undo,
    "claim": _claim, "move_stage": _move_stage, "toggle_check": _toggle_check,
    "set_next_contact": _set_next_contact, "update_fields": _update_fields, "refuse": _refuse,
    "return_to_pool": _return_to_pool, "assign": _assign,
}


async def set_next_ft(session: AsyncSession, actor: SalesActor, value: int, *, command_id: str) -> int:
    """Следующий номер FT вручную — только учредитель/админ и не ниже уже выданного.

    По протоколу команд: command_id (повтор → прежний результат), событие в журнале без заявки,
    условный UPDATE — конкурентная выдача номера не затирается меньшим значением (ревью Codex).
    """
    if not actor.full:
        raise Forbidden("founder_only")
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise Invalid("value")
    command_id = (command_id or "").strip()
    if not command_id or len(command_id) > 64:
        raise Invalid("command_id")
    digest = payload_hash("set_next_ft", None, actor.login, {"value": value})
    try:
        await _serialize(session, command_id)
        stored = await _stored(session, command_id, digest)
        if stored is not None:
            await session.rollback()
            return int(stored["next"])
        if await session.get(SalesSequence, FT_SEQUENCE) is None:
            try:
                async with session.begin_nested():
                    session.add(SalesSequence(name=FT_SEQUENCE, next_value=1))
                    await session.flush()
            except IntegrityError:
                pass
        lock = select(SalesSequence.next_value).where(SalesSequence.name == FT_SEQUENCE)
        if session.bind.dialect.name == "postgresql":
            lock = lock.with_for_update()        # before в журнале — под той же блокировкой, что UPDATE
        before = await session.scalar(lock.execution_options(populate_existing=True))
        res = await session.execute(update(SalesSequence).where(
            SalesSequence.name == FT_SEQUENCE, SalesSequence.next_value <= value)
            .values(next_value=value).execution_options(synchronize_session=False))
        if res.rowcount != 1:
            current = await session.scalar(select(SalesSequence.next_value).where(
                SalesSequence.name == FT_SEQUENCE).execution_options(populate_existing=True))
            raise Invalid("below_issued", {"next": current})
        session.add(SalesRequestEvent(request_id=None, actor=actor.login, command="set_next_ft",
                                      command_id=command_id, payload_hash=digest,
                                      before={"next": before}, after={"next": value}))
        await session.flush()
        await session.commit()
        return value
    except IntegrityError:
        await session.rollback()
        stored = await _stored(session, command_id, digest)
        if stored is not None:
            return int(stored["next"])
        raise Conflict("conflict")
    except BaseException:
        await session.rollback()
        raise


async def upsert_staff(session: AsyncSession, actor: SalesActor, login: str, *, role: str,
                       office: str = "", active: bool = True) -> None:
    """Профиль сотрудника раздела. Только админ (первичное заполнение — карточка шага 1)."""
    if actor.role != "admin":
        raise Forbidden("admin_only")
    login = (login or "").strip().lower()
    if not login or role not in ("founder", "manager"):
        raise Invalid("staff")
    staff = await session.get(SalesStaff, login)
    if staff is None:
        session.add(SalesStaff(login=login, role=role, office=office, active=active))
    else:
        staff.role, staff.office, staff.active = role, office, active
    await session.commit()


async def list_staff(session: AsyncSession, actor: SalesActor) -> list[dict]:
    """Сотрудники раздела для вкладки «Команда» (screens.md §9): видят все с профилем, меняет админ.

    Только логин, роль, офис и активность — процентов и денег здесь нет (шаг 3).
    """
    rows = (await session.scalars(select(SalesStaff).order_by(SalesStaff.login))).all()
    return [{"login": s.login, "role": s.role, "office": s.office or "", "active": bool(s.active)}
            for s in rows]
