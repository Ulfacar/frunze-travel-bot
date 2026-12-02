# TASK: Шлифовка панели — декабрь, пункты 1–6

- CLASS / Mode: STANDARD / solo (`ai/protocol.json`).
- Completion target: local change; передача на ревью Claude Opus.
- Base: `p1-panel-polish`, `ed3ae1a`, исходно чистый worktree.
- Builder: OpenAI (Codex); Reviewer: Claude Opus по назначению пользователя, результат UNKNOWN.

## Scope and boundaries
Только этот worktree. Без коммитов, изменения `ai/STATE.md`, продакшена и полного pytest.
Не менять kg_*, общий base.html, серверные права и состояния задач.
Новый runtime-флаг `panel_polish_dec_enabled`, default False, шаблонное имя `polish_on`.

## Acceptance and evidence
| ID | Условие | Ожидание | Проверка |
|---|---|---|---|
| 1 | Флаг ON / OFF | Сегодня перед свёрнутой просрочкой / прежний порядок | Рендер списка и дня |
| 2 | ON + workday_on + cases_write_on | Существующая ссылка договора под шапкой | Рендер комбинаций флагов |
| 3 | ON, простой список | WhatsApp с t.wa | Рендер ON/OFF |
| 4 | Сбой загрузки задач | Явный текст ошибки вместо пустого календаря | Синтетический сбой list/day/week |
| 5 | HTTP/network ошибка переноса или архива | Видимый статус; перенос откатывается | Статика и исполнение JS с mock DOM |
| 6 | ON, 360/390px | Другой день в потоке с переносом | CSS + браузер при доступном окружении |

## Plan and risk
Добавить флаг, локальные ветки шаблонов, честные ошибки. Синтетические проверки без сети.
Отдельный SELF_REVIEW не заменяет назначенное ревью Claude Opus.
Команда тестов: `python -m pytest tests/test_panel_polish_dec.py -q`.
Релиз/CI: N/A, пользователь запросил только локальные изменения.
Handoff: `ai/handoffs/2026-12-03-1200-panel-polish-dec.md`.
