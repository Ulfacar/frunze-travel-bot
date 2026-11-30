# Симуляция месяца (модельный период с 2026-12-01, 30 дн.)

Режим LLM: **stub**, потрачено **$0.00** из $0.0; вызовов живых 0, заглушки 1750, отказано по потолку 0.
TourVisor: живых поисков 0, повторов записанных 0, пустых 0.
Дней: 30, клиентов: 828 (живая модель: 190), входящих: 1835, HTTP-запросов: 6548, 5xx: **0**.
Попытки выхода в закрытую сеть: 0 ().
Джобы: 23 — watchdog, wappi_health, channel_heartbeat, balance_guard, awaiting, awaiting_telegram, reply_alerts, followup, touches, task_autoclose, rescore, outcome_infer, morning_brief, calendar_brief, tours_summary, handoff_digest, handoff_catchup, tourvisor_quota, tours_health, manager_sync, bitrix_pipeline_read_back, pipeline_controller, sale_check.

## Критерии

| критерий | PASS | FAIL |
|---|---|---|
| admin_pages | 182 | 0 |
| assistant | 78 | 0 |
| assistant_link | 78 | 0 |
| authz | 130 | 0 |
| auto_stage | 350 | 0 |
| contract_pages | 68 | 0 |
| login | 182 | 0 |
| manager_send | 791 | 0 |
| outcome | 147 | 0 |
| pages | 624 | 0 |
| reassign | 26 | 0 |
| report_leads | 26 | 0 |
| report_tasks | 26 | 0 |
| search | 26 | 0 |
| stage | 283 | 0 |
| take_colleague | 13 | 0 |
| takeover | 358 | 0 |
| task_complete | 269 | 0 |
| task_create | 190 | 0 |
| task_duplicates | 0 | 25 |
| task_snooze | 70 | 0 |
| visa_fields | 407 | 0 |

## Счётчики

- bot_replied: 1039
- bot_silent_intercepted: 47
- bot_silent_other: 2
- bot_silent_visa_day: 747
- first_reply_min_sum: 145682
- first_reply_n: 358
- inbound: 1835
- job_ok:awaiting: 720
- job_ok:awaiting_telegram: 720
- job_ok:balance_guard: 720
- job_ok:bitrix_pipeline_read_back: 720
- job_ok:calendar_brief: 720
- job_ok:channel_heartbeat: 720
- job_ok:followup: 720
- job_ok:handoff_catchup: 720
- job_ok:handoff_digest: 720
- job_ok:manager_sync: 720
- job_ok:morning_brief: 720
- job_ok:outcome_infer: 720
- job_ok:pipeline_controller: 720
- job_ok:reply_alerts: 720
- job_ok:rescore: 720
- job_ok:sale_check: 720
- job_ok:task_autoclose: 720
- job_ok:touches: 720
- job_ok:tours_health: 720
- job_ok:tours_summary: 720
- job_ok:tourvisor_quota: 720
- job_ok:wappi_health: 720
- job_ok:watchdog: 720
- outcome_forgotten: 65
- truth_outcome_lost: 83
- truth_outcome_office: 30
- truth_outcome_won: 34
- visa_night_handed_to_manager_silent: 2
- первая реакция менеджера, среднее: 407 мин

## Ожидание первого ответа человека (мин), по времени обращения

| направление:когда | n | медиана | p90 |
|---|---|---|---|
| visa:evening_19_22 | 43 | 850 | 2236 |
| visa:night_22_9 | 27 | 637 | 760 |
| visa:sunday | 53 | 1210 | 1530 |
| visa:work | 235 | 36 | 82 |

## Самые медленные маршруты (p95, мс)

| маршрут | p95 | n |
|---|---|---|
| GET /admin/system | 869 | 26 |
| GET /admin/reports | 732 | 52 |
| GET /admin/analytics | 674 | 26 |
| POST /webhook/wappi | 330 | 1835 |
| POST /admin/conversation/{id}/send | 272 | 817 |
| POST /admin/conversation/{id}/takeover | 241 | 397 |
| GET /admin/calendar | 211 | 156 |
| GET /admin/pilot-summary | 209 | 26 |
| GET /admin/conversation/{id} | 204 | 817 |
| GET /admin/inbox | 198 | 234 |
| POST /admin/conversation/{id}/reassign | 194 | 26 |
| GET /admin/search | 171 | 26 |
| GET /admin/morning | 165 | 156 |
| POST /admin/conversation/{id}/task/create | 164 | 190 |
| POST /admin/conversation/{id}/task/{id}/complete | 156 | 269 |

## Провалы (до 40 примеров на критерий)

### task_duplicates — 25
- 2026-12-06: 3 дублей, пример ('getvisa:996700990065', 'call', datetime.date(2026, 12, 6), 2, 'medina,bot')
- 2026-12-07: 2 дублей, пример ('getvisa:996700990121', 'call', datetime.date(2026, 12, 6), 2, 'eliza,bot')
- 2026-12-08: 4 дублей, пример ('getvisa:996700990156', 'call', datetime.date(2026, 12, 8), 2, 'medina,bot')
- 2026-12-09: 4 дублей, пример ('getvisa:996700990156', 'call', datetime.date(2026, 12, 8), 2, 'medina,bot')
- 2026-12-10: 9 дублей, пример ('getvisa:996700990156', 'call', datetime.date(2026, 12, 8), 2, 'medina,bot')
- 2026-12-11: 11 дублей, пример ('getvisa:996700990173', 'call', datetime.date(2026, 12, 8), 2, 'eliza,bot')
- 2026-12-12: 10 дублей, пример ('getvisa:996700990173', 'call', datetime.date(2026, 12, 8), 2, 'eliza,bot')
- 2026-12-13: 11 дублей, пример ('getvisa:996700990156', 'call', datetime.date(2026, 12, 8), 2, 'medina,bot')
- 2026-12-14: 11 дублей, пример ('getvisa:996700990156', 'call', datetime.date(2026, 12, 8), 2, 'medina,bot')
- 2026-12-15: 13 дублей, пример ('getvisa:996700990156', 'call', datetime.date(2026, 12, 8), 2, 'medina,bot')
- 2026-12-16: 10 дублей, пример ('getvisa:996700990224', 'call', datetime.date(2026, 12, 11), 2, 'eliza,bot')
- 2026-12-17: 11 дублей, пример ('getvisa:996700990224', 'call', datetime.date(2026, 12, 11), 2, 'eliza,bot')
- 2026-12-18: 14 дублей, пример ('getvisa:996700990224', 'call', datetime.date(2026, 12, 11), 2, 'eliza,bot')
- 2026-12-19: 13 дублей, пример ('getvisa:996700990359', 'call', datetime.date(2026, 12, 17), 2, 'medina,bot')
- 2026-12-20: 13 дублей, пример ('getvisa:996700990359', 'call', datetime.date(2026, 12, 17), 2, 'medina,bot')
- 2026-12-21: 12 дублей, пример ('getvisa:996700990359', 'call', datetime.date(2026, 12, 17), 2, 'medina,bot')
- 2026-12-22: 13 дублей, пример ('getvisa:996700990359', 'call', datetime.date(2026, 12, 17), 2, 'medina,bot')
- 2026-12-23: 16 дублей, пример ('getvisa:996700990568', 'call', datetime.date(2026, 12, 23), 2, 'eliza,bot')
- 2026-12-24: 19 дублей, пример ('getvisa:996700990568', 'call', datetime.date(2026, 12, 23), 2, 'eliza,bot')
- 2026-12-25: 18 дублей, пример ('getvisa:996700990568', 'call', datetime.date(2026, 12, 23), 2, 'eliza,bot')
- 2026-12-26: 22 дублей, пример ('getvisa:996700990568', 'call', datetime.date(2026, 12, 23), 2, 'eliza,bot')
- 2026-12-27: 25 дублей, пример ('getvisa:996700990568', 'call', datetime.date(2026, 12, 23), 2, 'eliza,bot')
- 2026-12-28: 25 дублей, пример ('getvisa:996700990568', 'call', datetime.date(2026, 12, 23), 2, 'eliza,bot')
- 2026-12-29: 28 дублей, пример ('getvisa:996700990568', 'call', datetime.date(2026, 12, 23), 2, 'eliza,bot')
- 2026-12-30: 29 дублей, пример ('getvisa:996700990724', 'call', datetime.date(2026, 12, 30), 2, 'medina,bot')

## По дням

```
{"planned": 7, "overdue": 0, "by_status": {"planned": 7}, "created_by": {"medina": 3, "eliza": 4}, "open_touches_of_won_lost": 0, "day": "2026-12-01", "inbound": 55, "usd": 0.0, "unassigned_visa": 0, "wall_s": 41}
{"planned": 12, "overdue": 0, "by_status": {"rescheduled": 1, "completed": 2, "planned": 12}, "created_by": {"bot": 4, "medina": 4, "eliza": 7}, "open_touches_of_won_lost": 0, "day": "2026-12-02", "inbound": 121, "usd": 0.0, "unassigned_visa": 0, "wall_s": 81}
{"planned": 22, "overdue": 0, "by_status": {"rescheduled": 4, "planned": 22, "completed": 10}, "created_by": {"bot": 16, "medina": 8, "eliza": 12}, "open_touches_of_won_lost": 0, "day": "2026-12-03", "inbound": 187, "usd": 0.0, "unassigned_visa": 0, "wall_s": 129}
{"planned": 28, "overdue": 4, "by_status": {"rescheduled": 6, "planned": 28, "completed": 17}, "created_by": {"bot": 27, "medina": 10, "eliza": 14}, "open_touches_of_won_lost": 0, "day": "2026-12-04", "inbound": 257, "usd": 0.0, "unassigned_visa": 0, "wall_s": 183}
{"planned": 41, "overdue": 6, "by_status": {"rescheduled": 6, "planned": 41, "completed": 30}, "created_by": {"bot": 46, "medina": 11, "eliza": 20}, "open_touches_of_won_lost": 0, "day": "2026-12-05", "inbound": 330, "usd": 0.0, "unassigned_visa": 0, "wall_s": 239}
{"planned": 63, "overdue": 25, "by_status": {"rescheduled": 6, "planned": 63, "completed": 30}, "created_by": {"bot": 68, "medina": 11, "eliza": 20}, "open_touches_of_won_lost": 0, "day": "2026-12-06", "inbound": 376, "usd": 0.0, "unassigned_visa": 0, "wall_s": 264}
{"planned": 80, "overdue": 39, "by_status": {"rescheduled": 12, "planned": 80, "completed": 46}, "created_by": {"bot": 87, "medina": 23, "eliza": 28}, "open_touches_of_won_lost": 0, "day": "2026-12-07", "inbound": 438, "usd": 0.0, "unassigned_visa": 0, "wall_s": 331}
{"planned": 95, "overdue": 45, "by_status": {"rescheduled": 15, "planned": 95, "completed": 57}, "created_by": {"grisha": 1, "bot": 111, "medina": 26, "eliza": 29}, "open_touches_of_won_lost": 0, "day": "2026-12-08", "inbound": 500, "usd": 0.0, "unassigned_visa": 0, "wall_s": 379}
{"planned": 127, "overdue": 67, "by_status": {"rescheduled": 15, "planned": 127, "completed": 67}, "created_by": {"grisha": 1, "bot": 149, "medina": 28, "eliza": 31}, "open_touches_of_won_lost": 2, "day": "2026-12-09", "inbound": 544, "usd": 0.0, "unassigned_visa": 0, "wall_s": 415}
{"planned": 155, "overdue": 103, "by_status": {"rescheduled": 16, "planned": 155, "completed": 76}, "created_by": {"grisha": 1, "bot": 180, "medina": 32, "eliza": 34}, "open_touches_of_won_lost": 2, "day": "2026-12-10", "inbound": 609, "usd": 0.0, "unassigned_visa": 0, "wall_s": 464}
{"planned": 187, "overdue": 129, "by_status": {"rescheduled": 18, "planned": 187, "completed": 92}, "created_by": {"grisha": 1, "bot": 226, "medina": 33, "eliza": 37}, "open_touches_of_won_lost": 4, "day": "2026-12-11", "inbound": 686, "usd": 0.0, "unassigned_visa": 0, "wall_s": 514}
{"planned": 215, "overdue": 168, "by_status": {"rescheduled": 21, "planned": 215, "completed": 98}, "created_by": {"grisha": 1, "bot": 254, "medina": 37, "eliza": 42}, "open_touches_of_won_lost": 4, "day": "2026-12-12", "inbound": 753, "usd": 0.0, "unassigned_visa": 0, "wall_s": 564}
{"planned": 245, "overdue": 199, "by_status": {"rescheduled": 21, "planned": 245, "completed": 98}, "created_by": {"grisha": 1, "bot": 284, "medina": 37, "eliza": 42}, "open_touches_of_won_lost": 4, "day": "2026-12-13", "inbound": 806, "usd": 0.0, "unassigned_visa": 0, "wall_s": 593}
{"planned": 281, "overdue": 222, "by_status": {"rescheduled": 27, "planned": 281, "completed": 108}, "created_by": {"grisha": 1, "bot": 322, "medina": 45, "eliza": 48}, "open_touches_of_won_lost": 6, "day": "2026-12-14", "inbound": 872, "usd": 0.0, "unassigned_visa": 0, "wall_s": 654}
{"planned": 300, "overdue": 252, "by_status": {"rescheduled": 30, "planned": 300, "completed": 118}, "created_by": {"grisha": 1, "bot": 348, "medina": 48, "eliza": 51}, "open_touches_of_won_lost": 6, "day": "2026-12-15", "inbound": 931, "usd": 0.0, "unassigned_visa": 0, "wall_s": 700}
{"planned": 330, "overdue": 273, "by_status": {"rescheduled": 34, "planned": 330, "completed": 130}, "created_by": {"grisha": 1, "bot": 390, "medina": 50, "eliza": 53}, "open_touches_of_won_lost": 7, "day": "2026-12-16", "inbound": 986, "usd": 0.0, "unassigned_visa": 0, "wall_s": 737}
{"planned": 355, "overdue": 305, "by_status": {"rescheduled": 41, "planned": 355, "completed": 135}, "created_by": {"grisha": 1, "bot": 421, "medina": 55, "eliza": 54}, "open_touches_of_won_lost": 7, "day": "2026-12-17", "inbound": 1052, "usd": 0.0, "unassigned_visa": 0, "wall_s": 800}
{"planned": 382, "overdue": 329, "by_status": {"rescheduled": 43, "planned": 382, "completed": 147}, "created_by": {"grisha": 1, "bot": 455, "medina": 58, "eliza": 58}, "open_touches_of_won_lost": 8, "day": "2026-12-18", "inbound": 1105, "usd": 0.0, "unassigned_visa": 0, "wall_s": 854}
{"planned": 399, "overdue": 357, "by_status": {"rescheduled": 45, "planned": 399, "completed": 160}, "created_by": {"grisha": 1, "bot": 484, "medina": 59, "eliza": 60}, "open_touches_of_won_lost": 7, "day": "2026-12-19", "inbound": 1155, "usd": 0.0, "unassigned_visa": 0, "wall_s": 903}
{"planned": 426, "overdue": 391, "by_status": {"rescheduled": 45, "planned": 426, "completed": 160}, "created_by": {"grisha": 1, "bot": 511, "medina": 59, "eliza": 60}, "open_touches_of_won_lost": 7, "day": "2026-12-20", "inbound": 1201, "usd": 0.0, "unassigned_visa": 0, "wall_s": 936}
{"planned": 451, "overdue": 399, "by_status": {"rescheduled": 49, "planned": 451, "completed": 178}, "created_by": {"grisha": 1, "bot": 542, "medina": 67, "eliza": 68}, "open_touches_of_won_lost": 7, "day": "2026-12-21", "inbound": 1278, "usd": 0.0, "unassigned_visa": 0, "wall_s": 1003}
{"planned": 468, "overdue": 416, "by_status": {"rescheduled": 54, "planned": 468, "completed": 190}, "created_by": {"grisha": 1, "bot": 568, "medina": 71, "eliza": 72}, "open_touches_of_won_lost": 7, "day": "2026-12-22", "inbound": 1334, "usd": 0.0, "unassigned_visa": 0, "wall_s": 1071}
{"planned": 507, "overdue": 441, "by_status": {"rescheduled": 57, "planned": 507, "completed": 196}, "created_by": {"grisha": 1, "bot": 609, "medina": 74, "eliza": 76}, "open_touches_of_won_lost": 8, "day": "2026-12-23", "inbound": 1390, "usd": 0.0, "unassigned_visa": 0, "wall_s": 1124}
{"planned": 534, "overdue": 479, "by_status": {"rescheduled": 59, "planned": 534, "completed": 203}, "created_by": {"grisha": 1, "bot": 641, "medina": 76, "eliza": 78}, "open_touches_of_won_lost": 8, "day": "2026-12-24", "inbound": 1441, "usd": 0.0, "unassigned_visa": 0, "wall_s": 1177}
{"planned": 558, "overdue": 507, "by_status": {"rescheduled": 63, "planned": 558, "completed": 216}, "created_by": {"grisha": 1, "bot": 676, "medina": 79, "eliza": 81}, "open_touches_of_won_lost": 9, "day": "2026-12-25", "inbound": 1511, "usd": 0.0, "unassigned_visa": 0, "wall_s": 1246}
{"planned": 587, "overdue": 533, "by_status": {"rescheduled": 64, "planned": 587, "completed": 228}, "created_by": {"grisha": 1, "bot": 711, "medina": 81, "eliza": 86}, "open_touches_of_won_lost": 10, "day": "2026-12-26", "inbound": 1572, "usd": 0.0, "unassigned_visa": 0, "wall_s": 1307}
{"planned": 615, "overdue": 574, "by_status": {"rescheduled": 64, "planned": 615, "completed": 228}, "created_by": {"grisha": 1, "bot": 739, "medina": 81, "eliza": 86}, "open_touches_of_won_lost": 10, "day": "2026-12-27", "inbound": 1619, "usd": 0.0, "unassigned_visa": 0, "wall_s": 1342}
{"planned": 648, "overdue": 592, "by_status": {"rescheduled": 66, "planned": 648, "completed": 242}, "created_by": {"grisha": 1, "bot": 777, "medina": 87, "eliza": 91}, "open_touches_of_won_lost": 11, "day": "2026-12-28", "inbound": 1703, "usd": 0.0, "unassigned_visa": 0, "wall_s": 1436}
{"planned": 671, "overdue": 619, "by_status": {"rescheduled": 69, "planned": 671, "completed": 256}, "created_by": {"grisha": 1, "bot": 811, "medina": 91, "eliza": 93}, "open_touches_of_won_lost": 10, "day": "2026-12-29", "inbound": 1773, "usd": 0.0, "unassigned_visa": 0, "wall_s": 1495}
{"planned": 701, "overdue": 647, "by_status": {"rescheduled": 70, "planned": 701, "completed": 269}, "created_by": {"grisha": 1, "bot": 850, "medina": 92, "eliza": 97}, "open_touches_of_won_lost": 10, "day": "2026-12-30", "inbound": 1835, "usd": 0.0, "unassigned_visa": 0, "wall_s": 1555}
```
