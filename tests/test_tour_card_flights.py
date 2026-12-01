"""Карточки без рейсов сохраняют прежний текст и очистку состояния."""
from app.integrations.tourvisor import cards

# Реальный ответ actdetail.php (тур 13267327993537, Бишкек → Анталия, 22.10.2026).
HOTEL = {
    "hotelname": "KLEOPATRA SUN LIGHT HOTEL", "hotelstars": "3",
    "countryname": "Турция", "regionname": "Аланья", "seadistance": "250",
    "tours": {"tour": [{
        "tourid": "13267327993537", "flydate": "22.10.2026", "nights": "7",
        "room": "standard room a block", "adults": "2", "child": "0",
        "mealrussian": "AI - Ультра Все Включено", "price": "1499", "currency": "EUR",
    }]},
}


def _card() -> str:
    return cards.render_card(HOTEL, departure="Бишкек")


def test_card_without_flights_is_exactly_the_old_one():
    """Тумблер OFF — текст прежний дословно, иначе это не откат, а другое поведение."""
    assert _card() == (
        "🏠 *KLEOPATRA SUN LIGHT HOTEL 3⭐️*\n"
        "✈️ Бишкек ➡️ Турция, Аланья\n"
        "📅 22 окт, 🌙 7нч\n"
        "🛌 standard room a block, 2взр\n"
        "🍽️ Ультра Все Включено\n"
        "🏖️ до моря 250 м\n"
        "🏷️ 1 499 eur за двоих"
    )


def test_flights_are_cleared_with_the_rest_of_the_turn():
    """Рейсы прошлого поиска, приклеенные к следующей реплике, — это чужие данные
    в чужом ответе. Чистятся там же, где карточки: и на выдаче, и на входе хода."""
    import inspect
    from app.agent import runner
    from app.core.state import DialogState

    assert DialogState(user_id="frunze_tours:996700000001").pending_tour_flights == {}
    attach = inspect.getsource(runner._attach_tour_cards)
    enter = inspect.getsource(runner.run_tours_turn)
    assert "pending_tour_flights = {}" in attach, "рейсы не сбрасываются после выдачи"
    assert "pending_tour_flights = {}" in enter, "рейсы не сбрасываются на входе хода"
