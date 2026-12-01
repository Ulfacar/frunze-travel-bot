"""Прежние советы о здоровье профиля после удаления эксперимента."""
from __future__ import annotations

from app.core import channel_heartbeat as hb


def test_real_logout_keeps_the_qr_advice():
    """AC2: слетевшая авторизация — это ровно тот случай, ради которого совет существует."""
    text = hb._text("getvisa", 18 * 60, diagnosis="", healthy=False).lower()

    assert "qr" in text


def test_gate_cases_are_untouched():
    """AC4: три случая гейта 01.09 ведут себя ровно как прежде."""
    healthy = hb._text("getvisa", 18 * 60, diagnosis="", healthy=True).lower()
    unknown = hb._text("getvisa", 18 * 60, diagnosis="", healthy=None).lower()

    assert "qr" in healthy and "не нужно" in healthy      # здоров: QR прямо отменён
    assert "qr" in unknown                                # неизвестно: прежний нейтральный текст


def test_log_line_never_raises_on_an_unknown_state():
    """Следующее новое состояние не должно ронять джобу — это тот же дефект второй раз."""
    for value in (True, False, None, "что-то новое", 0, 1):
        assert "CHANNEL DOWN" in hb.down_log_line("getvisa", 60, healthy=value)
