# HANDOFF: 2026-12-03 — panel-polish-dec

- STATUS: PARTIALLY_READY — локальная реализация готова, рендер-тесты и ревью ещё UNKNOWN.
- CLASS / MODE: STANDARD / solo.
- Task: `ai/tasks/2026-12-03-panel-polish-dec.md`; project: `ai/PROJECT.md`.
- Scope / branch / revision: `C:\dev\frunze-p1`, `p1-panel-polish`, UNCOMMITTED поверх `ed3ae1a`.
- Completion target: local change, передача Claude Opus.

## Outcome and files
- `app/config.py`, `docker-compose.yml`: новый флаг, default False и env.
- `app/admin/router.py`: FEATURE_FLAGS, `_media_flag` → уникальный `polish_on` в карточке/календаре;
  опциональный load_state сообщает сбой загрузки, прежние потребители списка сохраняют fallback.
- `app/admin/templates/calendar.html`: ON — сегодня раньше свёрнутой просрочки в списке/дне,
  WhatsApp простого списка, мобильный перенос в потоке. Неделя остаётся сеткой планирования.
  При ошибке чтения во всех видах — явное сообщение вместо пустого состояния.
- `app/admin/templates/_conversation.html`: ON — существующая ссылка договора сразу под шапкой,
  те же workday_on/cases_write_on. OFF — в прежнем меню. Серверные проверки не менялись.
- `app/admin/templates/boards.html`: HTTP/network ошибки архива и переноса видны через role=status;
  при неудаче карточка возвращается перед сохранённым соседним узлом исходной колонки.
- `tests/test_panel_polish_dec.py`: синтетические ON/OFF рендеры, сбой загрузки list/day/week,
  сочетания гейтов договора, регистрация/runtime-флаг, статика boards и Node-проверка отката.
- Task/handoff добавлены; `ai/STATE.md`, kg_*, base.html не менялись. Коммитов и прод-действий нет.

## Evidence
Все проверки относятся к локальному uncommitted snapshot, Windows, Python 3.15 / Node.

| Проверка | Команда/сценарий | Результат | Ограничение |
|---|---|---|---|
| Python syntax | `ast.parse` config.py, router.py, нового теста | PASS | Не импортирует зависимости |
| Whitespace | `git diff --check` | PASS | Не доказывает поведение |
| HTTP guards/status | `test_boards_check_http_errors`, отдельно через AST извлечение из нового файла | PASS | Статика |
| Откат переноса | `test_failed_move_restores_original_position` через AST, Node, HTTP 403 / network exception | PASS | Подставной DOM, не браузер |
| Рендер / runtime suite | `python -m pytest tests/test_panel_polish_dec.py -q` | UNKNOWN | Запуск остановился: No module named pytest; также отсутствуют FastAPI/Jinja2 |
| Мобильный вид 360/390px | Браузерная проверка | UNKNOWN | Нет Playwright и окружения приложения |
| Full pytest / prod | Не запускались | N/A | Прямой запрет пользователя |

## Review and remaining gates
SELF_REVIEW: OpenAI/Codex, просмотр diff и синтетические Node-проверки, не независимое ревью.
Назначенный пользователем reviewer — Claude Opus; фактический запуск/вердикт UNKNOWN.
Пакет ревью: task + `git diff` + новый tests/test_panel_polish_dec.py (untracked).
Нет полномочий на коммит/релиз; ревью не означает разрешения на них.

## Next action / resume
Claude Opus: сначала прочитать задачу и фактические изменения, затем проверить новый файл тестов
в окружении с зависимостями и мобильный вид 360/390px. Сохранять пользовательские ограничения.
STATE намеренно не обновлён по прямому указанию пользователя.
