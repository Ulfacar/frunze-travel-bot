"""Новая CRM продаж, шаг 1: JSON-API раздела «Заявки» (`/admin/sales/api/...`).

Экран (вид выбирает владелец — варианты «Сетка»/«Табло») рендерится на клиенте поверх этого API.
Тумблер `crm_sales_enabled` (дефолт OFF): при OFF КАЖДЫЙ маршрут раздела отвечает 404, даже без
входа. Права — в `app.crm_sales.service` (роль читается из БД на каждом запросе).
Запись — только POST с JSON и заголовком X-CSRF-Token, равным токену сессии.
"""
from __future__ import annotations

import secrets
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

import app.admin.router as ar
from app.config import settings
from app.crm_sales import fields as F
from app.crm_sales import funnels as FN
from app.crm_sales import service as S
from app.crm_sales import today as T

PREFIX = "/sales/api"
PAGE_FILE = Path(__file__).with_name("sales_page.html")
MAX_BODY = 32 * 1024
CSRF_KEY = "sales_csrf"

# Свой роутер БЕЗ зависимостей панели (оформление `_load_new_look` трогает сессию входа):
# тумблер проверяется первым, до любого чтения сессии (ревью Codex 15.12). Подключается в app/main.py.
api = APIRouter(prefix="/admin" + PREFIX, tags=["sales"])


async def _enabled() -> bool:
    from app.core import flags
    try:
        return bool(await flags.get_flag("crm_sales_enabled", settings.crm_sales_enabled))
    except Exception:  # noqa: BLE001 — сбой чтения флага = раздел выключен
        return False


def _csrf(request: Request) -> str:
    if not request.session.get(CSRF_KEY):
        request.session[CSRF_KEY] = secrets.token_hex(32)
    return request.session[CSRF_KEY]


def _err(exc: S.SalesError) -> JSONResponse:
    return JSONResponse({"error": exc.code, "detail": exc.detail}, status_code=exc.status,
                        headers={"Cache-Control": "no-store"})


def _ok(data) -> JSONResponse:
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


async def _gate(request: Request):
    """Тумблер → вход → профиль раздела. Возвращает (session, actor); вызывающий закрывает сессию."""
    if not await _enabled():
        raise HTTPException(404)
    manager = ar.current_manager(request)
    if not manager:
        raise HTTPException(401, "login required")
    session = ar._domain_sessionmaker()()
    try:
        actor = await S.resolve_actor(session, manager.get("login", ""), is_admin=bool(manager.get("admin")))
    except S.SalesError:
        await session.close()
        raise HTTPException(403, "no sales profile")
    except BaseException:
        await session.close()
        raise
    return session, actor


async def _body(request: Request) -> dict:
    expected = request.session.get(CSRF_KEY, "")
    got = request.headers.get("x-csrf-token", "")
    if not expected or not secrets.compare_digest(expected.encode(), got.encode()):
        raise HTTPException(403, "csrf")
    if not (request.headers.get("content-type", "").split(";")[0].strip() == "application/json"):
        raise HTTPException(415)
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > MAX_BODY):
        raise HTTPException(413)
    chunks, size = [], 0
    async for chunk in request.stream():      # ранний отказ: тело не читается в память целиком
        size += len(chunk)
        if size > MAX_BODY:
            raise HTTPException(413)
        chunks.append(chunk)
    raw = b"".join(chunks)
    try:
        import json
        data = json.loads(raw or b"{}")
    except ValueError:
        raise HTTPException(422, "json") from None
    if not isinstance(data, dict):
        raise HTTPException(422, "json")
    return data


@api.get("/meta")
async def sales_meta(request: Request):
    session, actor = await _gate(request)
    await session.close()
    return _ok({
        "actor": {"login": actor.login, "role": actor.role, "office": actor.office},
        "csrf": _csrf(request),
        "products": [{"key": p, "title": FN.PRODUCT_TITLES[p],
                      "stages": [{"key": s.key, "title": s.title, "goal": s.goal, "checklist": list(s.checklist),
                                  "closed": s.closed, "goal_needs_next_contact": s.goal_needs_next_contact}
                                 for s in FN.FUNNELS[p]],
                      "fields": [{"key": f.key, "title": f.title, "kind": f.kind, "max_len": f.max_len,
                                  "group": f.group, "options": list(f.options)}
                                 for f in F.schema(p)]}
                     for p in FN.PRODUCTS],
        "sources": list(FN.SOURCES), "hotness": list(FN.HOTNESS),
        "refusal_reasons": list(FN.REFUSAL_REASONS), "pool_minutes": 15,
        "fifteen": FN.FIFTEEN_MINUTES_ITEM,
    })


@api.get("/board")
async def sales_board(request: Request, product: str = "", who: str = "all", q: str = ""):
    session, actor = await _gate(request)
    try:
        if product and product not in FN.PRODUCTS or who not in ("all", "mine", "pool") or len(q) > 100:
            raise HTTPException(422)
        return _ok({"items": await S.board(session, actor, product=product, who=who, q=q)})
    finally:
        await session.close()


@api.get("/today")
async def sales_today(request: Request, office: str = ""):
    session, actor = await _gate(request)
    try:
        if len(office) > 64:
            raise HTTPException(422)
        return _ok(await T.today(session, actor, office=office))
    finally:
        await session.close()


@api.get("/request/{ft}")
async def sales_card(request: Request, ft: str):
    session, actor = await _gate(request)
    try:
        return _ok(await S.card(session, actor, ft))
    except S.SalesError as exc:
        return _err(exc)
    finally:
        await session.close()


@api.get("/request/{ft}/journal")
async def sales_journal(request: Request, ft: str):
    session, actor = await _gate(request)
    try:
        return _ok({"items": await S.journal(session, actor, ft)})
    except S.SalesError as exc:
        return _err(exc)
    finally:
        await session.close()


@api.post("/command")
async def sales_command(request: Request):
    session, actor = await _gate(request)
    try:
        body = await _body(request)
        if set(body) - {"command", "command_id", "ft", "payload"}:
            raise HTTPException(422, "keys")
        payload = body.get("payload") or {}
        if not isinstance(payload, dict):
            raise HTTPException(422, "payload")
        ft = body.get("ft")
        if ft is not None and not isinstance(ft, str):
            raise HTTPException(422, "ft")
        return _ok(await S.execute(session, actor, str(body.get("command") or ""),
                                   command_id=str(body.get("command_id") or ""), ft=ft, payload=payload))
    except S.SalesError as exc:
        return _err(exc)
    finally:
        await session.close()


@api.post("/next-ft")
async def sales_next_ft(request: Request):
    session, actor = await _gate(request)
    try:
        body = await _body(request)
        value = body.get("value")
        return _ok({"next": await S.set_next_ft(session, actor, value,
                                                command_id=str(body.get("command_id") or ""))})
    except S.SalesError as exc:
        return _err(exc)
    finally:
        await session.close()


@api.get("/staff")
async def sales_staff_list(request: Request):
    session, actor = await _gate(request)
    try:
        return _ok({"items": await S.list_staff(session, actor), "can_edit": actor.role == "admin"})
    finally:
        await session.close()


@api.post("/staff")
async def sales_staff(request: Request):
    session, actor = await _gate(request)
    try:
        body = await _body(request)
        active = body.get("active", True)
        office = body.get("office", "")
        if not isinstance(active, bool) or not isinstance(office, str) or not isinstance(body.get("login"), str) \
                or not isinstance(body.get("role"), str):
            raise HTTPException(422, "staff")
        await S.upsert_staff(session, actor, body["login"], role=body["role"], office=office[:64], active=active)
        return _ok({"ok": True})
    except S.SalesError as exc:
        return _err(exc)
    finally:
        await session.close()


# ---------------------------------------------------------------- экран раздела

page = APIRouter(tags=["sales"])


@page.get("/admin/sales")
async def sales_page(request: Request):
    """Экран CRM продаж (вид «Сетка» + пул «Табло», решение Алана 15.12): одна страница поверх API.

    Тот же порядок, что у API: тумблер (OFF → 404 до чтения сессии) → вход (→ страница входа) →
    профиль раздела (→ 403). Данные страница берёт только через `/admin/sales/api/*`.
    """
    if not await _enabled():
        raise HTTPException(404)
    if not ar.current_manager(request):
        return RedirectResponse("/admin/login", status_code=303)
    session, _actor = await _gate(request)
    await session.close()
    # Скрипт страницы — только по одноразовому nonce: внедрённый в данные <script> не выполнится
    # (ревью Codex 15.12, P3: 'unsafe-inline' в script-src снимал защиту CSP).
    nonce = secrets.token_urlsafe(18)
    html = PAGE_FILE.read_text(encoding="utf-8").replace("__CSP_NONCE__", nonce)
    return HTMLResponse(html, headers={
        "Cache-Control": "no-store",
        "Content-Security-Policy": (f"default-src 'self'; script-src 'nonce-{nonce}'; style-src 'unsafe-inline' "
                                    "https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
                                    "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
                                    "base-uri 'none'; form-action 'none'"),
        "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin"})
