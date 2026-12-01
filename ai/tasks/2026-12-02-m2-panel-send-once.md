# TASK: M2 — текстовая отправка из панели

- CLASS: STANDARD / B; mode: solo.
- Completion target: local change; ревью Opus ожидается.
- Base: m2-panel-send-once, a175c99, исходно чистое дерево.
- Builder: Codex; Reviewer: Opus (UNKNOWN); Auditor: N/A (STANDARD).

## Цель и границы
Флаг panel_send_once_enabled OFF: ключ при рендере формы, атомарная отправка в PostgreSQL,
возврат сохранённого результата при повторе/конкуренции/рестарте. Таймаут и пустой Wappi ID:
unknown. Только обычная панель, только текст; CRM и send-file без изменений.
Файлы: router, send_unknown, panel/store, шаблоны формы/base, config, compose, тесты.
Без сети, прода, коммитов и запуска тестов — прямое требование пользователя.

## Приёмка и проверки
Двойной POST, конкурентные POST, повтор после рестарта: одна отправка.
Таймаут/пустой ID: unknown; OFF: прежнее поведение; невалидный ключ: отказ до отправки.
Тесты написать; выполнение UNKNOWN, прогонит Opus на VPS в изолированной тестовой БД.
Риск: сбой после приёма провайдером до записи статуса; фиксируем unknown без автоповтора.
Ревью и runtime-проверки UNKNOWN. Деплой N/A — вне задачи.
Handoff: ai/handoffs/2026-12-02-1200-m2-panel-send-once.md.
