# TASK: Weekly CRM usage report

- Date: 2026-12-11; CLASS: STANDARD (user risk M); mode: solo.
- Completion target: reviewed working-tree change; no commit, SSH or deployment.
- Base: feat/owner-answers-2026-11-05 / 2372e4f, plus unrelated untracked files preserved.
- Builder: Codex; requested reviewer: Claude Opus (actual review pending).
- Scope: app/core/usage_report.py, config default OFF, admin toggle, scheduler,
  tests/test_usage_report.py, task/handoff/state.

## Acceptance

- Rolling [now-7d, now) and [now-14d, now-7d) metrics: panel sends, all manager
  messages, human task completion events, cases created, payments recorded,
  human outcome actions; open overdue tasks as of today in Bishkek.
- Top eight actors for panel sends and human completions, with previous values.
- Short Russian plain text, trend and factual conclusion.
- Runtime flag OFF by default; Monday [09:00,12:00) UTC+6 only; first configured
  ops recipient only; token and push reused; persistent ISO-week sent flag after
  success only; scheduler exceptions contained.
- Synthetic SQLite tests only: python -m pytest tests/test_usage_report.py -q.
  Include boundaries, system/bot exclusion, retries and owner isolation.
- No full suite/heavy tests. Production/CI acceptance N/A: local scope only.

## Risks and review

Send audit includes failed attempts; WhatsApp echoes can also have status sent.
Use panel idempotency keys or legacy send audit matched to a successful message.
Legacy attribution is approximate: there is no message-to-actor FK; document it.
No historic overdue snapshot exists: report current backlog without fabricated trend.
Independent Claude Opus review requested; if unavailable leave review UNKNOWN
and a concrete review packet/handoff. No business decisions outstanding.
