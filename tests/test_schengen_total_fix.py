"""Шенген: «220€ плюс консульский сбор» — сбор посчитан дважды (симуляция 12.12.2026).

Фразы — ответы бота из прогона на живой модели (персональных данных в них нет).
"""
from app.agent.validator import validate_reply

PRICE = "По Шенгену сопровождение 100€, консульский сбор 90€ и сервисный сбор 30€. "


def _v(text, on=True, funnel="visa", profile=None):
    return validate_reply(text, funnel, fix_schengen_total=on, profile=profile)


def test_strips_plus_consular_fee_after_total():
    out, v = _v(PRICE + "Итого ориентировочно 220€ плюс консульский сбор оплачивается "
                        "отдельно в консульстве.\n\nТочную сумму подтвердит менеджер.")
    assert "220€." in out
    assert "оплачивается отдельно" not in out
    assert "Точную сумму подтвердит менеджер." in out
    assert "schengen_double_fee_stripped" in v


def test_strips_inside_parentheses_and_plus_sign():
    out, _ = _v(PRICE + "(ориентировочно 220€ плюс консульский сбор).")
    assert "(ориентировочно 220€)." in out
    out, _ = _v(PRICE + "Итого ориентировочно 220€ + консульские платежи. Дальше.")
    assert "220€. Дальше." in out
    out, _ = _v(PRICE + "Итого ориентировочно 220€ плюс отдельные платежи.")
    assert out.endswith("220€.")


def test_correct_answers_untouched():
    for text in (
        PRICE + "Итого ориентировочно 220€. Точную сумму подтвердит менеджер.",
        PRICE + "Итого ориентировочно 220€ плюс возможные дополнительные расходы по кейсу.",
        "Для Великобритании сопровождение 300$. Плюс консульский сбор оплачивается отдельно.",
        "По США: сопровождение 250$, консульский сбор 185$ с человека оплачивается отдельно.",
    ):
        out, v = _v(text)
        assert out == text.strip()
        assert "schengen_double_fee_stripped" not in v


def test_without_schengen_price_untouched():
    """Нет «90€» в ответе — это не прайс Шенгена, ничего не режем."""
    text = "Итого 220€ плюс консульский сбор по стране."
    assert _v(text)[0] == text


def test_flag_off_or_other_funnel_untouched():
    text = PRICE + "Итого ориентировочно 220€ плюс консульский сбор."
    assert _v(text, on=False)[0] == text.strip()
    assert "плюс консульский" in _v(text, funnel="tours")[0]
    assert "schengen_double_fee_stripped" not in _v(text, profile="kg_entry")[1]


def test_review_cases_codex():
    """Ревью Codex 12.12: не съедать продолжение, не трогать чужие платежи, не ломать скобки."""
    out, _ = _v(PRICE + "Итого 220€ плюс консульский сбор отдельно; точную сумму подтвердит менеджер.")
    assert out.endswith("Итого 220€; точную сумму подтвердит менеджер.")
    text = PRICE + "Итого 220€ плюс отдельные платежи за перевод документов."
    assert _v(text)[0] == text.strip()
    text = PRICE + "Итого 220€ плюс консульский сбор (90€) оплачивается отдельно."
    assert _v(text)[0] == text.strip()
    out, _ = _v(PRICE + "Итого 220€, плюс консульский сбор оплачивается отдельно.")
    assert out.endswith("Итого 220€.")
    out, _ = _v(PRICE + "Итого 220€ плюс консульский сбор оплачиваете отдельно в консульстве.\nДальше")
    assert "Итого 220€.\nДальше" in out


def test_single_newline_is_not_sentence_end():
    text = PRICE + "Итого 220€ плюс отдельные платежи\nза перевод документов."
    assert _v(text)[0] == text.strip()
    out, _ = _v(PRICE + "Итого 220€ плюс консульский сбор\n\nТочную сумму подтвердит менеджер.")
    assert "Итого 220€\n\nТочную сумму" in out
