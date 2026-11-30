# Симуляция месяца (модельный период с 2026-12-01, 30 дн.)

Режим LLM: **stub**, потрачено **$0.00** из $0.0; вызовов живых 0, заглушки 1749, отказано по потолку 0.
TourVisor: живых поисков 0, повторов записанных 0, пустых 0.
Дней: 30, клиентов: 828 (живая модель: 190), входящих: 1841, HTTP-запросов: 6596, 5xx: **0**.
Попытки выхода в закрытую сеть: 0 ().
Джобы: 23 — watchdog, wappi_health, channel_heartbeat, balance_guard, awaiting, awaiting_telegram, reply_alerts, followup, touches, task_autoclose, rescore, outcome_infer, morning_brief, calendar_brief, tours_summary, handoff_digest, handoff_catchup, tourvisor_quota, tours_health, manager_sync, bitrix_pipeline_read_back, pipeline_controller, sale_check.

## Критерии

| критерий | PASS | FAIL |
|---|---|---|
| admin_pages | 182 | 0 |
| assistant | 78 | 0 |
| assistant_link | 78 | 0 |
| authz | 130 | 0 |
| auto_stage | 352 | 0 |
| contract_pages | 70 | 0 |
| login | 182 | 0 |
| manager_send | 797 | 0 |
| outcome | 155 | 0 |
| pages | 624 | 0 |
| reassign | 26 | 0 |
| report_leads | 26 | 0 |
| report_tasks | 26 | 0 |
| search | 26 | 0 |
| stage | 286 | 0 |
| take_colleague | 13 | 0 |
| takeover | 360 | 0 |
| task_complete | 269 | 0 |
| task_create | 194 | 0 |
| task_duplicates | 0 | 25 |
| task_snooze | 78 | 0 |
| visa_fields | 410 | 0 |

## Счётчики

- bot_replied: 1039
- bot_silent_intercepted: 52
- bot_silent_other: 2
- bot_silent_visa_day: 748
- first_reply_min_sum: 147699
- first_reply_n: 360
- inbound: 1841
- outcome_forgotten: 57
- truth_outcome_lost: 89
- truth_outcome_office: 31
- truth_outcome_won: 35
- visa_night_handed_to_manager_silent: 2
- первая реакция менеджера, среднее: 410 мин

## Ожидание первого ответа человека (мин), по времени обращения

| направление:когда | n | медиана | p90 |
|---|---|---|---|
| visa:evening_19_22 | 43 | 851 | 2239 |
| visa:night_22_9 | 29 | 637 | 760 |
| visa:sunday | 52 | 1228 | 1537 |
| visa:work | 236 | 37 | 81 |

## Самые медленные маршруты (p95, мс)

| маршрут | p95 | n |
|---|---|---|
| GET /admin/system | 1309 | 26 |
| GET /admin/reports | 745 | 52 |
| GET /admin/analytics | 646 | 26 |
| POST /webhook/wappi | 413 | 1841 |
| POST /admin/conversation/{id}/send | 378 | 823 |
| POST /admin/conversation/{id}/takeover | 315 | 399 |
| GET /admin/inbox | 277 | 234 |
| GET /admin/conversation/{id} | 250 | 823 |
| POST /admin/conversation/{id}/visa-fields | 232 | 410 |
| POST /admin/conversation/{id}/task/create | 220 | 194 |
| GET /admin/calendar | 211 | 156 |
| POST /admin/conversation/{id}/task/{id}/complete | 197 | 269 |
| POST /admin/conversation/{id}/outcome | 190 | 155 |
| POST /admin/conversation/{id}/reassign | 188 | 26 |
| GET /admin/morning | 166 | 156 |

## Провалы (до 40 примеров на критерий)

### task_duplicates — 25
- 2026-12-06: 3 дублей, пример ('getvisa:996700990065', 'call', datetime.date(2026, 12, 6), 2, 'medina,bot')
- 2026-12-07: 2 дублей, пример ('getvisa:996700990121', 'call', datetime.date(2026, 12, 6), 2, 'eliza,bot')
- 2026-12-08: 4 дублей, пример ('getvisa:996700990156', 'call', datetime.date(2026, 12, 8), 2, 'medina,bot')
- 2026-12-09: 3 дублей, пример ('getvisa:996700990156', 'call', datetime.date(2026, 12, 8), 2, 'medina,bot')
- 2026-12-10: 9 дублей, пример ('getvisa:996700990156', 'call', datetime.date(2026, 12, 8), 2, 'medina,bot')
- 2026-12-11: 11 дублей, пример ('getvisa:996700990156', 'call', datetime.date(2026, 12, 8), 2, 'medina,bot')
- 2026-12-12: 11 дублей, пример ('getvisa:996700990173', 'call', datetime.date(2026, 12, 8), 2, 'eliza,bot')
- 2026-12-13: 12 дублей, пример ('getvisa:996700990156', 'call', datetime.date(2026, 12, 8), 2, 'medina,bot')
- 2026-12-14: 12 дублей, пример ('getvisa:996700990156', 'call', datetime.date(2026, 12, 8), 2, 'medina,bot')
- 2026-12-15: 12 дублей, пример ('getvisa:996700990361', 'call', datetime.date(2026, 12, 15), 2, 'medina,bot')
- 2026-12-16: 10 дублей, пример ('getvisa:996700990224', 'call', datetime.date(2026, 12, 11), 2, 'eliza,bot')
- 2026-12-17: 11 дублей, пример ('getvisa:996700990224', 'call', datetime.date(2026, 12, 11), 2, 'eliza,bot')
- 2026-12-18: 13 дублей, пример ('getvisa:996700990224', 'call', datetime.date(2026, 12, 11), 2, 'eliza,bot')
- 2026-12-19: 12 дублей, пример ('getvisa:996700990359', 'call', datetime.date(2026, 12, 17), 2, 'medina,bot')
- 2026-12-20: 12 дублей, пример ('getvisa:996700990359', 'call', datetime.date(2026, 12, 17), 2, 'medina,bot')
- 2026-12-21: 12 дублей, пример ('getvisa:996700990359', 'call', datetime.date(2026, 12, 17), 2, 'medina,bot')
- 2026-12-22: 12 дублей, пример ('getvisa:996700990359', 'call', datetime.date(2026, 12, 17), 2, 'medina,bot')
- 2026-12-23: 16 дублей, пример ('getvisa:996700990568', 'call', datetime.date(2026, 12, 23), 2, 'eliza,bot')
- 2026-12-24: 19 дублей, пример ('getvisa:996700990568', 'call', datetime.date(2026, 12, 23), 2, 'eliza,bot')
- 2026-12-25: 18 дублей, пример ('getvisa:996700990568', 'call', datetime.date(2026, 12, 23), 2, 'eliza,bot')
- 2026-12-26: 20 дублей, пример ('getvisa:996700990568', 'call', datetime.date(2026, 12, 23), 2, 'eliza,bot')
- 2026-12-27: 24 дублей, пример ('getvisa:996700990568', 'call', datetime.date(2026, 12, 23), 2, 'eliza,bot')
- 2026-12-28: 26 дублей, пример ('getvisa:996700990678', 'call', datetime.date(2026, 12, 28), 2, 'eliza,bot')
- 2026-12-29: 26 дублей, пример ('getvisa:996700990678', 'call', datetime.date(2026, 12, 28), 2, 'eliza,bot')
- 2026-12-30: 29 дублей, пример ('getvisa:996700990678', 'call', datetime.date(2026, 12, 28), 2, 'eliza,bot')

## По дням

```
{"planned": 7, "overdue": 0, "by_status": {"planned": 7}, "created_by": {"medina": 3, "eliza": 4}, "open_tasks_of_closed_clients": 5, "day": "2026-12-01", "inbound": 55, "usd": 0.0, "unassigned_visa": 0, "wall_s": 43}
{"planned": 12, "overdue": 0, "by_status": {"rescheduled": 1, "completed": 2, "planned": 12}, "created_by": {"bot": 4, "medina": 4, "eliza": 7}, "open_tasks_of_closed_clients": 6, "day": "2026-12-02", "inbound": 121, "usd": 0.0, "unassigned_visa": 0, "wall_s": 90}
{"planned": 22, "overdue": 0, "by_status": {"rescheduled": 4, "completed": 10, "planned": 22}, "created_by": {"bot": 16, "medina": 8, "eliza": 12}, "open_tasks_of_closed_clients": 9, "day": "2026-12-03", "inbound": 187, "usd": 0.0, "unassigned_visa": 0, "wall_s": 154}
{"planned": 28, "overdue": 2, "by_status": {"rescheduled": 6, "planned": 28, "completed": 17}, "created_by": {"bot": 27, "medina": 10, "eliza": 14}, "open_tasks_of_closed_clients": 12, "day": "2026-12-04", "inbound": 257, "usd": 0.0, "unassigned_visa": 0, "wall_s": 216}
{"planned": 41, "overdue": 6, "by_status": {"rescheduled": 6, "planned": 41, "completed": 30}, "created_by": {"bot": 46, "medina": 11, "eliza": 20}, "open_tasks_of_closed_clients": 10, "day": "2026-12-05", "inbound": 330, "usd": 0.0, "unassigned_visa": 0, "wall_s": 295}
{"planned": 63, "overdue": 25, "by_status": {"rescheduled": 6, "planned": 63, "completed": 30}, "created_by": {"bot": 68, "medina": 11, "eliza": 20}, "open_tasks_of_closed_clients": 10, "day": "2026-12-06", "inbound": 376, "usd": 0.0, "unassigned_visa": 0, "wall_s": 337}
{"planned": 80, "overdue": 39, "by_status": {"rescheduled": 12, "planned": 80, "completed": 46}, "created_by": {"bot": 87, "medina": 23, "eliza": 28}, "open_tasks_of_closed_clients": 14, "day": "2026-12-07", "inbound": 438, "usd": 0.0, "unassigned_visa": 0, "wall_s": 451}
{"planned": 95, "overdue": 46, "by_status": {"rescheduled": 15, "planned": 95, "completed": 57}, "created_by": {"grisha": 1, "bot": 111, "medina": 26, "eliza": 29}, "open_tasks_of_closed_clients": 15, "day": "2026-12-08", "inbound": 500, "usd": 0.0, "unassigned_visa": 0, "wall_s": 517}
{"planned": 127, "overdue": 67, "by_status": {"rescheduled": 15, "planned": 127, "completed": 67}, "created_by": {"grisha": 1, "bot": 149, "medina": 28, "eliza": 31}, "open_tasks_of_closed_clients": 17, "day": "2026-12-09", "inbound": 544, "usd": 0.0, "unassigned_visa": 0, "wall_s": 568}
{"planned": 155, "overdue": 102, "by_status": {"rescheduled": 16, "planned": 155, "completed": 76}, "created_by": {"grisha": 1, "bot": 180, "medina": 32, "eliza": 34}, "open_tasks_of_closed_clients": 20, "day": "2026-12-10", "inbound": 609, "usd": 0.0, "unassigned_visa": 0, "wall_s": 636}
{"planned": 186, "overdue": 130, "by_status": {"rescheduled": 18, "planned": 186, "completed": 92}, "created_by": {"grisha": 1, "bot": 225, "medina": 33, "eliza": 37}, "open_tasks_of_closed_clients": 22, "day": "2026-12-11", "inbound": 686, "usd": 0.0, "unassigned_visa": 0, "wall_s": 700}
{"planned": 214, "overdue": 167, "by_status": {"rescheduled": 21, "planned": 214, "completed": 98}, "created_by": {"grisha": 1, "bot": 253, "medina": 37, "eliza": 42}, "open_tasks_of_closed_clients": 26, "day": "2026-12-12", "inbound": 753, "usd": 0.0, "unassigned_visa": 0, "wall_s": 768}
{"planned": 244, "overdue": 198, "by_status": {"rescheduled": 21, "planned": 244, "completed": 98}, "created_by": {"grisha": 1, "bot": 283, "medina": 37, "eliza": 42}, "open_tasks_of_closed_clients": 26, "day": "2026-12-13", "inbound": 806, "usd": 0.0, "unassigned_visa": 0, "wall_s": 795}
{"planned": 281, "overdue": 221, "by_status": {"rescheduled": 27, "planned": 281, "completed": 108}, "created_by": {"grisha": 1, "bot": 322, "medina": 45, "eliza": 48}, "open_tasks_of_closed_clients": 28, "day": "2026-12-14", "inbound": 872, "usd": 0.0, "unassigned_visa": 0, "wall_s": 856}
{"planned": 300, "overdue": 251, "by_status": {"rescheduled": 30, "planned": 300, "completed": 118}, "created_by": {"grisha": 1, "bot": 348, "medina": 48, "eliza": 51}, "open_tasks_of_closed_clients": 32, "day": "2026-12-15", "inbound": 931, "usd": 0.0, "unassigned_visa": 0, "wall_s": 916}
{"planned": 330, "overdue": 273, "by_status": {"rescheduled": 34, "planned": 330, "completed": 130}, "created_by": {"grisha": 1, "bot": 390, "medina": 50, "eliza": 53}, "open_tasks_of_closed_clients": 34, "day": "2026-12-16", "inbound": 986, "usd": 0.0, "unassigned_visa": 0, "wall_s": 966}
{"planned": 355, "overdue": 305, "by_status": {"rescheduled": 41, "planned": 355, "completed": 135}, "created_by": {"grisha": 1, "bot": 421, "medina": 55, "eliza": 54}, "open_tasks_of_closed_clients": 32, "day": "2026-12-17", "inbound": 1052, "usd": 0.0, "unassigned_visa": 0, "wall_s": 1022}
{"planned": 382, "overdue": 329, "by_status": {"rescheduled": 43, "planned": 382, "completed": 147}, "created_by": {"grisha": 1, "bot": 455, "medina": 58, "eliza": 58}, "open_tasks_of_closed_clients": 37, "day": "2026-12-18", "inbound": 1105, "usd": 0.0, "unassigned_visa": 0, "wall_s": 1072}
{"planned": 399, "overdue": 358, "by_status": {"rescheduled": 45, "planned": 399, "completed": 160}, "created_by": {"grisha": 1, "bot": 484, "medina": 59, "eliza": 60}, "open_tasks_of_closed_clients": 37, "day": "2026-12-19", "inbound": 1155, "usd": 0.0, "unassigned_visa": 0, "wall_s": 1115}
{"planned": 426, "overdue": 391, "by_status": {"rescheduled": 45, "planned": 426, "completed": 160}, "created_by": {"grisha": 1, "bot": 511, "medina": 59, "eliza": 60}, "open_tasks_of_closed_clients": 37, "day": "2026-12-20", "inbound": 1201, "usd": 0.0, "unassigned_visa": 0, "wall_s": 1141}
{"planned": 451, "overdue": 400, "by_status": {"rescheduled": 49, "planned": 451, "completed": 178}, "created_by": {"grisha": 1, "bot": 542, "medina": 67, "eliza": 68}, "open_tasks_of_closed_clients": 39, "day": "2026-12-21", "inbound": 1278, "usd": 0.0, "unassigned_visa": 0, "wall_s": 1212}
{"planned": 468, "overdue": 416, "by_status": {"rescheduled": 54, "planned": 468, "completed": 190}, "created_by": {"grisha": 1, "bot": 568, "medina": 71, "eliza": 72}, "open_tasks_of_closed_clients": 43, "day": "2026-12-22", "inbound": 1334, "usd": 0.0, "unassigned_visa": 0, "wall_s": 1269}
{"planned": 505, "overdue": 441, "by_status": {"rescheduled": 57, "planned": 505, "completed": 196}, "created_by": {"grisha": 1, "bot": 609, "medina": 75, "eliza": 73}, "open_tasks_of_closed_clients": 45, "day": "2026-12-23", "inbound": 1395, "usd": 0.0, "unassigned_visa": 0, "wall_s": 1322}
{"planned": 529, "overdue": 472, "by_status": {"rescheduled": 60, "planned": 529, "completed": 209}, "created_by": {"grisha": 1, "bot": 642, "medina": 78, "eliza": 77}, "open_tasks_of_closed_clients": 47, "day": "2026-12-24", "inbound": 1443, "usd": 0.0, "unassigned_visa": 0, "wall_s": 1379}
{"planned": 549, "overdue": 502, "by_status": {"rescheduled": 66, "planned": 549, "completed": 220}, "created_by": {"grisha": 1, "bot": 675, "medina": 79, "eliza": 80}, "open_tasks_of_closed_clients": 49, "day": "2026-12-25", "inbound": 1509, "usd": 0.0, "unassigned_visa": 0, "wall_s": 1439}
{"planned": 579, "overdue": 525, "by_status": {"rescheduled": 69, "planned": 579, "completed": 231}, "created_by": {"grisha": 1, "bot": 710, "medina": 82, "eliza": 86}, "open_tasks_of_closed_clients": 51, "day": "2026-12-26", "inbound": 1571, "usd": 0.0, "unassigned_visa": 0, "wall_s": 1511}
{"planned": 606, "overdue": 566, "by_status": {"rescheduled": 69, "planned": 606, "completed": 231}, "created_by": {"grisha": 1, "bot": 737, "medina": 82, "eliza": 86}, "open_tasks_of_closed_clients": 51, "day": "2026-12-27", "inbound": 1621, "usd": 0.0, "unassigned_visa": 0, "wall_s": 1550}
{"planned": 651, "overdue": 591, "by_status": {"rescheduled": 72, "planned": 651, "completed": 236}, "created_by": {"grisha": 1, "bot": 778, "medina": 88, "eliza": 92}, "open_tasks_of_closed_clients": 58, "day": "2026-12-28", "inbound": 1700, "usd": 0.0, "unassigned_visa": 0, "wall_s": 1627}
{"planned": 673, "overdue": 617, "by_status": {"rescheduled": 74, "planned": 673, "completed": 253}, "created_by": {"grisha": 1, "bot": 811, "medina": 92, "eliza": 96}, "open_tasks_of_closed_clients": 64, "day": "2026-12-29", "inbound": 1777, "usd": 0.0, "unassigned_visa": 0, "wall_s": 1697}
{"planned": 697, "overdue": 639, "by_status": {"rescheduled": 78, "planned": 697, "completed": 269}, "created_by": {"grisha": 1, "bot": 850, "medina": 93, "eliza": 100}, "open_tasks_of_closed_clients": 67, "day": "2026-12-30", "inbound": 1841, "usd": 0.0, "unassigned_visa": 0, "wall_s": 1757}
```
