# TASK: 2026-12-11 — CI-гейт деплоя

- Class / mode: M / STANDARD / solo.
- Completion target: локальный diff для ревью Claude Opus.
- Branch / revision: `feat/owner-answers-2026-11-05`, UNCOMMITTED поверх `9b1fe0c`.

## Goal and current behavior
После fetch деплой сразу делает checkout; требуется проверять успешные full + pg
для целевого SHA либо предка с изменениями только документации.

## Scope and boundaries
- Гейт, включение перед checkout, pytest на временных git-репозиториях, CLAUDE.md §4.
- Только локальная работа. Production, SSH, коммиты в рабочем репозитории запрещены.
- Существующие чужие правки сохраняются. Независимое ревью выполнит Claude Opus.

## Acceptance and evidence
| ID | Scenario | Expected | Verification |
|---|---|---|---|
| AC1 | full + pg, DONE / 0 для одного SHA | Разрешение | pytest |
| AC2 | Нет режима/файла, ошибка, незавершённый прогон, плохой SHA | Отказ с подсказкой | pytest |
| AC3 | Только ai/, docs/, корневые *.md после проверенного предка; ни один изменённый путь не COPY/ADD input | Разрешение с SHA предка; максимум 30 предков first-parent | pytest |
| AC6 | COPY/ADD файл/каталог из Dockerfile TARGET; полный diff включая docs и удаления | Отказ с блокирующим путём | pytest |
| AC7 | Dockerfile TARGET нельзя прочитать/разобрать | Shortcut закрыт | pytest |
| AC4 | Override | Причина обязательна, UTC/SHA/причина в журнале | pytest |
| AC5 | Первый деплой без файла гейта | git show целевого коммита; отказ до checkout | Локальная проверка |

## Plan and risk
Реализация → точечные тесты и bash -n → передача diff. Ошибка чтения не даёт разрешения.
Изменений приложения, зависимостей и реальных данных нет. Открытых бизнес-решений нет.

## Completion requirements
- `.venv/Scripts/python -m pytest tests/test_deploy_gate.py -q -p no:cacheprovider` (Windows Git Bash); temp только в системном Temp.
- Ревью Claude Opus остаётся отдельным шагом; release вне scope.
- Handoff: `ai/handoffs/2026-12-11-1620-deploy-ci-gate.md`.

## Review correction F1
Пользователь передал FIX_REQUIRED от Claude Opus: исходная формулировка docs-only
пропускала runtime knowledge base и вложенные Markdown. Builder исправляет только
рабочее дерево, без SSH/коммита. Новый handoff: `ai/handoffs/2026-12-11-1625-deploy-gate-f1.md`.
Повторная независимая оценка исправленного snapshot ещё UNKNOWN.
