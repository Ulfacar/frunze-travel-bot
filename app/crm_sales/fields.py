"""Схема полей заявки CRM продаж по продукту (screens.md §4.5–4.6, шаг 1).

Белый список: `update_fields` принимает только ключи схемы продукта. Служебные свойства
(этап, владелец, статус, номер) здесь не живут — у них свои команды. Паспортных полей и
списков пассажиров в шаге 1 нет (они придут с договором, шаг 3).
"""
from __future__ import annotations

from dataclasses import dataclass

FIELDS_VERSION = 1


@dataclass(frozen=True)
class Field:
    key: str
    title: str
    kind: str = "text"      # text | longtext | bool | select (одно из options) | multi (список из options)
    max_len: int = 200
    group: str = ""         # "" — блок «Заявка»; "needs" — «Выявление потребностей»; "tour" — детали тура
    options: tuple[str, ...] = ()


COMMON: tuple[Field, ...] = (
    Field("name", "Имя", max_len=120),
    Field("ad", "Реклама", max_len=120),
    Field("destination", "Куда", max_len=120),
    Field("people", "Человек", max_len=80),
    Field("depart", "Вылет", max_len=40),
    Field("return", "Возвращение", max_len=40),
    Field("budget", "Бюджет", max_len=80),
    Field("birthday", "День рождения", max_len=20),
    Field("essence", "Суть запроса", "longtext", 2000),
    Field("next_step", "Следующий шаг", "longtext", 1000),
)

# 10 вопросов выявления потребностей (api.md §5, screens.md §4.7): подпись поля = вопрос скрипта,
# ответы хранятся в карточке. «Составить резюме» помощником — с ИИ, позже; поле резюме ручное.
NEEDS: tuple[Field, ...] = tuple(Field(k, t, "longtext", 500, group="needs") for k, t in (
    ("need_where", "Куда хотите?"),
    ("need_dates", "Даты и сколько ночей, можно ли сдвинуть?"),
    ("need_who", "Кто едет, есть ли дети и сколько им лет?"),
    ("need_seen", "Смотрели ли уже отели или подборки?"),
    ("need_past", "Прошлый отдых: что понравилось и что нет?"),
    ("need_budget", "Бюджет на всех, с перелётом?"),
    ("need_upsell", "Можно показать вариант на 10% дороже?"),
    ("need_activity", "Чем хотите заниматься на отдыхе?"),
    ("need_musts", "Что важно и что категорически не подходит?"),
    ("need_else", "Что ещё важно?"),
)) + (Field("need_summary", "Резюме", "longtext", 2000, group="needs"),)

# Детали тура (api.md §5, «Поля тура»). Туроператор и номер брони — в «Финансах сделки» (шаг «деньги»),
# туристы с паспортами — отдельным куском (хранение и срок удаления паспортов).
TOUR_DETAILS: tuple[Field, ...] = (
    Field("room_type", "Тип номера", max_len=120, group="tour"),
    Field("meal", "Питание", "select", group="tour", options=("RO", "BB", "HB", "FB", "AI", "UAI")),
    Field("flight", "Перелёт (маршрут)", max_len=200, group="tour"),
    Field("includes", "Что входит", "multi", group="tour",
          options=("Перелёт", "Трансфер", "Проживание", "Питание", "Медстраховка", "Виза", "Экскурсии")),
    Field("nonrefundable", "Невозвратный тур", "bool", group="tour"),
    Field("nonrefundable_reason", "Причина невозвратности", "select", group="tour",
          options=("Высокий сезон", "Раннее бронирование", "Невозвратный тариф", "Групповой тур")),
)

BY_PRODUCT: dict[str, tuple[Field, ...]] = {
    "tour": COMMON + (
        Field("selection_url", "Ссылка на подборку", max_len=500),
        Field("hotel", "Выбранный отель", max_len=200),
    ) + TOUR_DETAILS + NEEDS,
    "tickets": COMMON + (
        Field("origin", "Откуда", max_len=120),
        Field("route", "Маршрут", max_len=200),
        Field("baggage", "Багаж", max_len=80),
        Field("flight", "Авиакомпания и рейс", max_len=120),
        Field("pnr", "Номер билета или PNR", max_len=40),
    ),
    "insurance": COMMON + (
        Field("purpose", "Цель поездки", max_len=80),
        Field("coverage", "Покрытие", max_len=80),
        Field("insurer", "Страховая", max_len=120),
        Field("policy_no", "Номер полиса", max_len=60),
        Field("annual", "Годовой полис", "bool"),
    ),
}


class FieldsError(ValueError):
    """Недопустимый ключ или значение поля — ответ 422."""


def schema(product: str) -> tuple[Field, ...]:
    try:
        return BY_PRODUCT[product]
    except KeyError:
        raise FieldsError(f"unknown product {product!r}") from None


def clean(product: str, values: dict) -> dict:
    """Проверить и нормализовать изменения полей. Чужой ключ, тип или длина — FieldsError."""
    if not isinstance(values, dict):
        raise FieldsError("fields must be an object")
    known = {f.key: f for f in schema(product)}
    out: dict = {}
    for key, value in values.items():
        f = known.get(key)
        if f is None:
            raise FieldsError(f"unknown field {key!r}")
        if f.kind == "bool":
            if not isinstance(value, bool):
                raise FieldsError(f"field {key!r} must be boolean")
            out[key] = value
            continue
        if f.kind == "select":
            if value is None:
                value = ""
            if not isinstance(value, str) or (value and value not in f.options):
                raise FieldsError(f"field {key!r} must be one of the options")
            out[key] = value
            continue
        if f.kind == "multi":
            if value is None:
                value = []
            if not isinstance(value, list) or any(not isinstance(v, str) or v not in f.options for v in value):
                raise FieldsError(f"field {key!r} must be a list of options")
            out[key] = [o for o in f.options if o in value]      # без повторов, в порядке справочника
            continue
        if value is None:
            value = ""
        if not isinstance(value, str):
            raise FieldsError(f"field {key!r} must be text")
        value = value.strip()
        if len(value) > f.max_len:
            raise FieldsError(f"field {key!r} is longer than {f.max_len}")
        out[key] = value
    return out
