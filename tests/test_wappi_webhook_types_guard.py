"""Сторож типов вебхуков Wappi (01.12.2026): без эха менеджера перехват не работал молча."""
from types import SimpleNamespace

from app.core import wappi_health as wh

FULL = list(wh.REQUIRED_WH_TYPES)
DEFAULT_NEW_PROFILE = ["authorization_status", "incoming_message", "delivery_status"]
FAR = "2030-01-01T00:00:00Z"
NOW = 1.8e9  # 2027-01-15


def _st(types):
    s = {"authorized": True, "app_status": "open", "payment_expired_at": FAR}
    if types is not None:
        s["webhook_types"] = types
    return s


def _cfg(**kw):
    base = dict(wappi_health_enabled=True, wappi_health_cooldown_minutes=1440,
                wappi_payment_warn_days=5, wappi_health_confirm_ticks=1)
    base.update(kw)
    return SimpleNamespace(**base)


def _reasons(alerts):
    return [a.reason for a in alerts]


def test_missing_types_listed_in_order():
    assert wh.missing_webhook_types(_st(FULL)) == []
    assert wh.missing_webhook_types(_st(DEFAULT_NEW_PROFILE)) == [
        "outgoing_message_phone", "outgoing_message_api"]
    assert wh.missing_webhook_types(_st(None)) is None
    assert wh.missing_webhook_types(None) is None


def test_flag_off_no_alert_on_incomplete_types():
    alerts = wh.decide(NOW, {"getvisa": _st(DEFAULT_NEW_PROFILE)}, {}, _cfg())
    assert "webhooks" not in _reasons(alerts)


def test_flag_on_alerts_with_consequence():
    alerts = wh.decide(NOW, {"getvisa": _st(DEFAULT_NEW_PROFILE)}, {}, _cfg(),
                       webhooks_check=True)
    assert _reasons(alerts) == ["webhooks"]
    text = alerts[0][1]
    assert "outgoing_message_phone" in text and "бот не замолкает" in text
    assert "incoming_message —" not in text


def test_full_set_or_unknown_field_is_quiet():
    statuses = {"a": _st(FULL), "b": _st(None)}
    assert wh.decide(NOW, statuses, {}, _cfg(), webhooks_check=True) == []


def test_cooldown_and_latch_release():
    state, cfg = {}, _cfg()
    bad = {"getvisa": _st(DEFAULT_NEW_PROFILE)}
    assert wh.decide(NOW, bad, state, cfg, webhooks_check=True)
    assert wh.decide(NOW + 600, bad, state, cfg, webhooks_check=True) == []   # защёлка
    wh.decide(NOW + 1200, {"getvisa": _st(FULL)}, state, cfg, webhooks_check=True)
    assert "webhooks:getvisa" not in state                                  # починили
    assert wh.decide(NOW + 1800, bad, state, cfg, webhooks_check=True)       # снова сломали


def test_webhooks_reason_does_not_mute_payment():
    st = _st(DEFAULT_NEW_PROFILE)
    st["payment_expired_at"] = "2027-01-02T00:00:00Z"
    now = wh.parse_wappi_time("2027-01-01T00:00:00Z")
    assert sorted(_reasons(wh.decide(now, {"x": st}, {}, _cfg(), webhooks_check=True))) == [
        "payment", "webhooks"]


def test_unknown_types_keep_latch():
    """Ревью Codex 02.12: ответ без поля между двумя неполными не должен снимать кулдаун."""
    state, cfg = {}, _cfg()
    bad = {"getvisa": _st(DEFAULT_NEW_PROFILE)}
    assert wh.decide(NOW, bad, state, cfg, webhooks_check=True)
    wh.decide(NOW + 300, {"getvisa": _st(None)}, state, cfg, webhooks_check=True)
    assert "webhooks:getvisa" in state
    assert wh.decide(NOW + 600, bad, state, cfg, webhooks_check=True) == []
