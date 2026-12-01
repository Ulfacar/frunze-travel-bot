# Инвентаризация мёртвого кода и флагов — M5, 02.12.2026

Граф импортов — Codex (gpt-6-astra, только чтение, снимок `a175c99`). Значения флагов на проде — Opus,
чтение `flags.get_flag` в боевом контейнере 02.12. Ничего не удалено: удаление — M6, только по решению Алана.

## Мёртвый код: почти нет

Прошлая оценка «65 из 103 модулей `domain` не импортируются снаружи» была **неверным признаком**: они
достижимы транзитивно через другие модули `domain`. Полный граф от `app/main.py` и `app/admin/router.py`:

| Модуль | Строк | Кем используется |
|---|---:|---|
| `app/domain/anti_loop.py` | 106 | только тест — кандидат на удаление |
| `app/domain/bitrix_lead_import.py` | 278 | разовый скрипт импорта из Битрикса |
| `app/domain/legacy_match.py` | 259 | тот же скрипт |

Все 36 `app/admin/kg_*` достижимы (выключены флагами, но подключены). Вывод: объём CRM — не мёртвый код,
а **живой, но неиспользуемый**. Сокращать его можно только решением D1, а не чисткой.

## Флаги: 101 в `config.py`

Отсчёт «с какого дня» — дата последней записи в `app_flags` на проде, а если записи нет — дата появления
флага в git. Это дата появления, не включения: где истории нет, длительность UNKNOWN.

### А. Кандидаты закрепить (ON больше 14 дней) — убрать ветку OFF и тумблер

Поведенческие, ON с августа–октября:
`stt_public`, `stt_guard`, `media_capture`, `tours_cards`, `tours_summary`, `readiness_rescore`,
`outcome_infer`, `outcome_infer_skip_unchanged`, `sale_check`, `instant_handoff`, `instant_handoff_catchup`,
`calendar_brief`, `calendar_autotask`, `lost_reason`, `visa_card_fields`, `visa_touch_tasks`,
`visa_autoassign`, `tours_pilot_assign`, `service_cases`, `authz_enforce`, `board_columns_by_direction`,
`bitrix_autodeal`, `bitrix_deal_contact`, `bitrix_read_back`, `bitrix_lead_fields`, `bitrix_stage_catchup`,
`dossier_refresh`, `dossier_when_intercepted`, `dossier_shared_cards`, `panel_send_media`,
`panel_pilot_summary`, `pilot_reply_queue`, `awaiting_telegram`, `wappi_connecting_grace`,
интерфейс `admin_new_look`, `admin_chat_redesign`, `admin_focus`, `admin_workday`, `panel_simple_mode`,
`admin_inbox_limit` — **40 флагов**.

**Оставить тумблерами** (аварийные выключатели, ON): `admin_enabled`, `wappi_health`, `channel_heartbeat`,
`openrouter_balance_check`, `bitrix_health`, `watchdog_telegram`, `pipeline_controller_alert`.

### Б. Кандидаты удалить (OFF больше 30 дней) — удаляется код за флагом

| Группа | Флаги | Чьё решение |
|---|---|---|
| Продукт, выключен с лета | `followup`, `dozhim`, `morning_brief` | Алан/Даулет: вернуть или удалить |
| Тени и эксперименты | `domain_shadow`, `messaging_shadow`, `watchdog_silence`, `silence_webhook_proof`, `wappi_reconnecting_advice`, `llm_fallback_handoff`, `tour_facts_budget`, `tour_flights`, `pilot_reply_alert` | технически — можно удалять |
| Отдельная CRM и визовые экраны | `crm_standalone`, `crm_bot_send`, `admin_kg_entry`, `kg_entry_manager_access`, `kg_entry_stop_factors`, `kg_entry_outbound_isolation` | **D1** |
| Панель, сделано и не включено | `panel_media_view`, `panel_missing_cards`, `panel_manual_lead`, `panel_client_card`, `panel_send_unknown_status`, `panel_bitrix_archive`, `admin_direction_split` | включить или удалить — по пилоту Медины |
| Продажи | `sale_by_full_payment`, `sale_check_panel_contract` | Даулет/Гриша |

### В. Не трогать сейчас

- Моложе 14/30 дней (15 флагов), в том числе вчерашние `tours_group_search`, тумблеры Гриши от 28.11,
  ждущие решения `auto_close_after_touches`, `touch_hygiene`, `board_stale_column`, сборы e-Visa и США 600$.
- С per-bot ключами (12): `night_mode`, `stt`, `tour_facts`, `facts_when_silent`, `bitrix_mirror`,
  `bitrix_pipeline`, `bitrix_stage_dialog_started`, `kg_entry*`, `assistant`, `service_notes_shield` —
  у разных ботов разные значения, закреплять нельзя.

## Предложение для M6

1. Первая партия — 9 «теней и экспериментов» из Б и `anti_loop.py`: никто их не ждёт, риск минимальный.
2. Вторая — 10 закреплений из А с самым старым ON (август), по одному коммиту на флаг, полный pytest на VPS.
3. Остальное — после D1 и пилота Медины.
