# TASK: K1 — предварительное дело для всех направлений

- CLASS: CRITICAL — расширение направлений записи договора; прежние правила прав и денег.
- Mode: solo; completion target: reviewed local change.
- Base: k1-precontract-all-directions / 7347c20; builder: OpenAI Codex; reviewer: Claude Opus (pending); auditor: UNKNOWN.
- Scope: runtime flag OFF by default, admin gates, domain direction matching, menus, controlled workflow errors, synthetic tests.
- Acceptance: OFF tours/tickets 404; ON tours and visa open/sign same case; visa manager denied tours; cross-direction product denied; tickets without process yields Russian form error; retries preserve single case/signature.
- Pre-audit: protect direction/owner checks, deny forged product and OFF signature POST, preserve receipt hashes and idempotency, no payments on opening/signing.
- Verification: only python -m pytest tests/test_precontract_all_directions.py -q; git diff --check. No full suite, commit, branch change, production or deploy.
- Recovery: flag OFF restores visa-only entry points; no migration.
- Review: independent Claude Opus; final audit required before release. No release in scope.
- Handoff: ai/handoffs/2026-12-02-1200-k1-precontract.md.
- Open business decisions: none for K1.
