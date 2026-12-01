# HANDOFF: 2026-12-02 — M2, отправка текста из панели

- STATUS: PARTIALLY_READY — код и тесты написаны, runtime и ревью UNKNOWN.
- CLASS / MODE: STANDARD (B) / solo; по плану M2 ревью делает Opus.
- Task: ai/tasks/2026-12-02-m2-panel-send-once.md; профиль ai/PROJECT.md.
- Branch / revision: m2-panel-send-once / a175c99 + UNCOMMITTED snapshot.
- Completion target: local change; коммит, сеть, прод и запуск тестов запрещены пользователем.

## Результат и файлы
- app/config.py, docker-compose.yml, app/admin/router.py: panel_send_once_enabled OFF.
- app/admin/router.py: флаг действует только вне crm_standalone; видимость и ownership guard
  сохранены; ключ проверяется и хешируется с user_id без обрезания. Ключ генерируется при рендере.
- app/admin/templates/_conversation.html, base.html: обе версии формы несут ключ, hx-preserve
  сохраняет его при опросе/потере ответа. Обработчик сбрасывает форму и меняет ключ после исхода.
  Обработчик установлен заранее, но работает только с data-send-key (M2 ON или существующий CRM).
- app/admin/send_unknown.py: отдельная включаемая ветка переиспользует classify и add_message_once.
  При неопределённом результате/таймауте/пустом Wappi ID сохраняется unknown.
  Явный отказ до отправки остаётся failed. Отмена запроса сохраняет unknown через shield.
- app/integrations/panel/store.py: PG advisory transaction lock на всю попытку, статус из messages.
  Соединение блокировки detach от пула, чтобы конкуренты/разные ключи не заняли весь пул,
  необходимый владельцу для записи результата. После освобождения блокировки повтор читает
  результат; оставшийся pending становится unknown без повторной отправки.
  Запись ключа — существующий add_message_once с атомарной проверкой/вставкой. Миграций нет.
- tests/test_panel_send_once.py: HTTP-повторы/конкуренция, таймауты, обрыв, отказ соединения,
  пустой ID, OFF, отмена, невалидный ключ, orphan pending, новый ключ, ownership, обе формы.
- tests/test_panel_send_once_postgres.py: 8 конкурентных HTTP POST, пул из 2 соединений,
  отдельные store, новый engine/store после dispose (персистентность), orphan pending.
- ai/STATE.md и task/handoff: контекст для продолжения, существующая история сохранена.

## Evidence
| Claim | Command/scenario | Environment/revision | Result | Limitation |
|---|---|---|---|---|
| Python syntax | ast.parse для 4 изменённых модулей и 2 новых тестовых файлов | ноутбук, UNCOMMITTED | PASS | Без импорта/выполнения |
| Diff whitespace | git diff --check | ноутбук, UNCOMMITTED | PASS | Не функциональная проверка |
| Приёмка M2 | Новые HTTP/PG тесты | Не запускались | UNKNOWN | Прямой запрет пользователя |
| Регрессии CRM/MSG-02 | Существующие тесты | Не запускались | UNKNOWN | Прямой запрет пользователя |
| UI/HTMX lifecycle | Новый ключ, сохранение при сетевой потере, сброс после ответа | Не запускалось | UNKNOWN | Нужна браузерная проверка |
| Независимое ревью | Opus по требованиям и diff | Не выполнено | UNKNOWN | Передать Opus |
| Production/deploy | Вне задачи | Не обращались | N/A | Не авторизовано |

## Проверки для Opus (здесь НЕ выполнялись)
На VPS, только в изолированном тестовом окружении:
`python -m pytest tests/test_panel_send_once.py tests/test_panel_send_once_postgres.py tests/test_crm_bot_mode.py tests/test_crm_bot_mode_postgres.py tests/test_send_unknown_status.py -q`
PG-тест требует FRUNZE_LOCAL_PG_CONNECTION с существующим localhost rehearsal cluster;
без него будет skip — это UNKNOWN атомарности, не PASS. Нельзя указывать production DB.
`python scripts/prod_traps_check.py --diff-base HEAD` также не запускался.

## Ограничения и вопросы ревью
- Memory backend остаётся однопроцессным тестовым/демо: персистентность только PostgreSQL.
  SQLite для новой ветки явно отклоняется до внешнего вызова.
- Восстановление orphan pending выполняется при повторе POST с тем же ключом, не фоновым сканером.
- PG-тест моделирует рестарт заменой engine/store и оставшимся pending; реальный kill процесса
  и восстановление соединения не проверялись.
- Отдельно проверить в PG транзакционную блокировку на detached connection и освобождение
  при отмене/ошибках; в браузере — HTMX hx-preserve/afterRequest и переключение флага.
- send-file и CRM-отправка не менялись. Путь resend сохранил прежнюю политику MSG-02,
  включая свои процессные блокировки; расширение идемпотентности resend вне M2.
- Старый MSG-02 флаг OFF не мешает M2 выдавать unknown. При M2 OFF прежний MSG-02
  продолжает работать независимо, то есть OFF M2 не отключает ранее включённый MSG-02.

## Следующий шаг
Opus: прочитать M2 и diff, прогнать указанные тесты на изолированной БД, проверить браузер.
До этого не считать задачу проверенной и не включать флаг. Коммитов/пуша/деплоя не было.
