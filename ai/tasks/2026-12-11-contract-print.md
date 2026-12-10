# TASK: Печатный договор по делу

- ID / date: contract-print / 2026-12-11
- Project/scope: Frunze Travel; панель FastAPI/Jinja
- CLASS: CRITICAL (C) — денежный документ, персональные данные
- Mode: solo
- Completion target: local change + локальный коммит по прямому запросу пользователя
- Base: night/contract-print / 8adc6c6; исходное дерево чистое
- Builder: Codex (OpenAI); Reviewer: contract_print_review, Auditor: contract_print_audit
  (отдельные контексты OpenAI, точные модели UNKNOWN; same-vendor).

## Goal and current behavior
Менеджер печатает договор для подписи на бумаге. Сейчас формы записывают уже
подписанный договор, отдельной печатной страницы нет. Решения владельцев от 09.12
даны в текущем ТЗ: visa — предоплата, полная оплата после выдачи документов;
tours — предоплата 40%. Автонумерация и изменение поведения бота исключены.

## Scope and boundaries
Настройки и их env-mappings в docker-compose.yml, регистрация флага, GET в contracts.py, контекст и ссылка карточки,
новый Jinja-шаблон, tests/test_contract_print.py, task/review/handoff/STATE.
Только этот worktree; разрешён локальный коммит с заданным Co-Authored-By.
Не менять модель/схему/доступы/платежи. Не пушить, не деплоить, не обращаться к проду.

## Acceptance and evidence
| ID | Сценарий | Результат | Проверка |
|---|---|---|---|
| AC1 | Флаг не задан/OFF | 404, ссылки нет; настройки реквизитов пусты | pytest |
| AC2 | Флаг ON, разрешён просмотр дела | 200, ссылка, номер/дата/Бишкек/продукт/контакт | pytest |
| AC3 | Чужое дело/направление/несуществующее дело | 404 как у карточки; team-view учитывается | pytest |
| AC4 | Сумма Decimal/неизвестная | 1234.50 + валюта / причина; без float | pytest |
| AC5 | Пустые реквизиты/номер/подпись | заметные подсказки / № ____ / не подписан | pytest |
| AC6 | Visa/tours | соответствующая оплата, гарантии только visa | pytest |
| AC7 | Повторный GET | нет SQL-записей, снимок БД неизменен | pytest |
| AC8 | Печать | A4, навигация скрыта, window.print, линии паспортов/подписей | HTML/CSS и по возможности браузер |

## Pre-audit: risks and recovery
- Утечка чужого дела: переиспользовать _require_workday, actor_for_request и
  _case_or_404 ровно как карточка, не for_write.
- Выдуманные деньги/реквизиты/подпись: только сохранённые значения, явные пропуски.
- Contact не имеет имени: телефон из ContactIdentity, имя из доступной переписки
  того же контакта и направления; отсутствие имени — линия для заполнения.
- GET не вызывает create/sign/commit; проверить снимок всех таблиц и SQL-события.
- Пользовательские строки экранируются Jinja; no-store для денежного документа.
- Восстановление: флаг OFF закрывает маршрут и ссылку; миграций нет.

## Completion requirements
Только целевые pytest и соседние тесты дел/договоров, git diff --check,
prod_traps_check. Полный pytest запрещён пользователем. Калибровка детекторов N/A:
детекторы и пороги не меняются. Независимые review + final audit обязательны;
недоступность кросс-вендора помечается явно. Прод/CI/физическая подпись вне задачи.
Handoff: ai/handoffs/2026-12-11-0155-contract-print.md.

## Open decisions
Нет: бизнес-тексты заданы пользователем. Реквизиты не заполнять выдуманными данными.

## Result
PARTIALLY_READY: код и локальные проверки завершены (19 печать, 268 соседние PASS;
4 PG skipped), независимые same-vendor статические review APPROVE и audit GO.
Коммит не создан: git add получает Permission denied на index.lock за writable root.
Cross-vendor, Docker/PG runtime и физический принтер не проверены; полный pytest,
push/deploy/прод не выполнялись. Точные команды/ограничения в handoff.
