"""Доска: давние диалоги — в отдельную колонку (просьба Алана 30.11.2026).

«Диалоги больше месяца убрать в другую колонку, чтобы не мешали новым или актуальным».
Закреплено:
1. Тумблер OFF — раскладка прежняя, колонки «давние» нет.
2. ON — карточка с последним сообщением старше N дней уходит в последнюю колонку из
   любой стадии (и из «Молчат»); свежая остаётся на месте; граница — ровно N дней.
3. Стадия не меняется, метрики считаются по всем; перенос мышью в «давние» отклоняется.
4. Эндпоинт доски уважает тумблер; тумблер зарегистрирован, дефолт OFF.
"""
from datetime import datetime, timedelta, timezone

import app.config
from app.admin import router as r
from app.integrations.panel.store import ConversationView

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


def _conv(uid, days, stage="qualification", sender="client"):
    return ConversationView(user_id=f"getvisa:{uid}", funnel="visa", stage=stage,
                            last_message_at=NOW - timedelta(days=days), last_sender=sender,
                            last_text="x")


def _keys(cols):
    return [c["key"] for c in cols]


def _ids(cols, key):
    return [c["user_id"] for c in next(c for c in cols if c["key"] == key)["cards"]]


def test_flag_off_keeps_layout():
    convs = [_conv("old", 45), _conv("new", 1)]
    cols, _ = r._build_board(convs, NOW)
    assert r.STALE_COLUMN not in _keys(cols)
    assert sorted(u for c in cols for u in _ids(cols, c["key"])) == ["getvisa:new", "getvisa:old"]


def test_old_dialogs_move_to_the_last_column_from_any_stage():
    convs = [_conv("old_work", 45), _conv("old_new", 60, stage="greeting"),
             _conv("old_office", 31, stage="office", sender="bot"), _conv("new", 2),
             _conv("edge_in", 30), _conv("edge_out", 29.9)]
    cols, metrics = r._build_board(convs, NOW, stale_days=30)
    assert _keys(cols)[-1] == r.STALE_COLUMN
    assert cols[-1]["label"] == "Старше 30 дн."
    stale = _ids(cols, r.STALE_COLUMN)
    assert set(stale) == {"getvisa:old_work", "getvisa:old_new", "getvisa:old_office",
                          "getvisa:edge_in"}
    assert stale[0] == "getvisa:edge_in"                 # в давних свежие сверху
    working = {u for c in cols[:-1] for u in _ids(cols, c["key"])}
    assert working == {"getvisa:new", "getvisa:edge_out"}   # свежие — в рабочих колонках
    assert metrics["total"] == 6                          # метрики — по всем


def test_stale_wins_over_silent():
    old_silent = _conv("s", 40, sender="bot")
    cols, _ = r._build_board([old_silent], NOW, stale_days=30)
    assert _ids(cols, r.STALE_COLUMN) == ["getvisa:s"]
    assert _ids(cols, "silent") == []


def test_stage_is_not_touched_and_drop_into_stale_is_rejected():
    conv = _conv("old", 45)
    r._build_board([conv], NOW, stale_days=30)
    assert conv.stage == "qualification"
    assert r.STALE_COLUMN not in r.COLUMN_TO_STAGE


def test_cap_applies_to_the_stale_column_too():
    convs = [_conv(f"o{i}", 40 + i) for i in range(20)]
    cols, _ = r._build_board(convs, NOW, column_cap=5, stale_days=30)
    col = cols[-1]
    assert col["total"] == 20 and len(col["cards"]) == 5 and col["hidden"] == 15


def test_flag_registered_with_default_off():
    assert app.config.Settings.model_fields["board_stale_column_enabled"].default is False
    assert app.config.Settings.model_fields["board_stale_days"].default == 30
    assert r.FEATURE_FLAGS["board_stale_column_enabled"]["default"]() is False


def _client(monkeypatch, on):
    from fastapi.testclient import TestClient
    import app.main as main
    from app.config import ManagerConfig
    from app.core import flags
    from app.integrations.panel import store as ps
    ps._memory_store._conv.clear()
    flags.reset()
    monkeypatch.setattr(app.config.settings, "managers", [
        ManagerConfig(login="admin", name="Админ", password="frunze", admin=True)], raising=False)
    monkeypatch.setattr(app.config.settings, "board_stale_column_enabled", on, raising=False)
    monkeypatch.setattr(r, "_now", lambda: NOW)
    for c in (_conv("old", 45), _conv("new", 1)):
        ps._memory_store._conv[c.user_id] = c
    cl = TestClient(main.app, base_url="https://testserver")
    cl.post("/admin/login", data={"login": "admin", "password": "frunze"})
    return cl


def test_endpoint_respects_the_flag(monkeypatch):
    off = _client(monkeypatch, False).get("/admin/board/visa").text
    assert 'data-col="stale"' not in off
    on = _client(monkeypatch, True).get("/admin/board/visa").text
    assert 'data-col="stale"' in on and "Старше 30 дн." in on
    tail = on[on.index('data-col="stale"'):]
    assert 'data-uid="getvisa:old"' in tail and 'data-uid="getvisa:new"' not in tail


def test_endpoint_rejects_drop_into_stale(monkeypatch):
    cl = _client(monkeypatch, True)
    resp = cl.post("/admin/conversation/getvisa:old/stage", data={"stage": "stale"})
    assert resp.status_code == 400


def test_waiting_for_a_manager_stays_in_work_even_if_old():
    """Забытый клиент (ждёт ответа менеджера 40 дней) не прячется в давние."""
    forgotten = _conv("forgotten", 40, stage="manager", sender="client")
    cols, _ = r._build_board([forgotten], NOW, stale_days=30)
    assert _ids(cols, r.STALE_COLUMN) == []
    assert _ids(cols, "manager") == ["getvisa:forgotten"]


def test_endpoint_refuses_to_drag_a_stale_card_out(monkeypatch):
    from app.integrations.panel import store as ps
    cl = _client(monkeypatch, True)
    resp = cl.post("/admin/conversation/getvisa:old/stage", data={"stage": "office"})
    assert resp.status_code == 409
    assert ps._memory_store._conv["getvisa:old"].stage == "qualification"
    assert cl.post("/admin/conversation/getvisa:new/stage",
                   data={"stage": "office"}).status_code == 200


def test_endpoint_flag_off_drag_works_as_before(monkeypatch):
    cl = _client(monkeypatch, False)
    assert cl.post("/admin/conversation/getvisa:old/stage",
                   data={"stage": "office"}).status_code == 200


def test_js_locks_the_stale_column():
    js = open("app/admin/templates/boards.html", encoding="utf-8").read()
    init = js[js.index("function initBoardDnD"):js.index("async function onCardMoved")]
    assert "pull: false, put: false" in init and "'stale'" in init
