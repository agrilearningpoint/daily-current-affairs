# Agri Learning Point — Universal Current Affairs Architecture

## 1. Single Central Production Orchestrator
All daily, weekly, and monthly publications run deterministically through `main.py` governed by `pipeline/supervisor.py` (`MasterSupervisor` / `agents/26_master_supervisor.py`) and `config/supervisor_policy.json`.

### Loop-Prevention Guarantees
1. `.github/workflows/auto-heal.yml` is restricted to manual `workflow_dispatch` only (automatic `workflow_run` reactive cascades removed).
2. `.github/workflows/watchdog.yml` runs on a 2-hourly cadence (`0 */2 * * *`) with `ALP_WATCHDOG_RETRY_COOLDOWN_MINUTES: "30"` so failed jobs are never spam-retried inside tight 5-minute loops.
3. Bounded supervisor repair budgets (`ALP_MAX_REPAIR_CYCLES: "2"`, `ALP_MAX_TOTAL_REPAIR_CYCLES: "6"`) terminate cleanly into `FAILED_FINAL` + diagnostic snapshots (`logs/failures/`).
4. `pipeline/self_improvement.py` enforces `SELF_MODIFY_PROMPTS = False` and blocks writes outside `state/metrics/`.
5. Period jobs (`weekly_*`, `monthly_*`) rewind content/contradiction QA failures directly to `20_weekly_editor` / `21_monthly_editor` (never endlessly looping `18_pdf_design`).

## 2. Agent Inventory Classification
| Component | Classification | Role / Notes |
|---|---|---|
| `agents/00_model_orchestrator.py` | Essential | Provider & key health orchestration (`state/model_status.json`) |
| `pipeline/01_source_fetch.py` | Essential | Canonical registry-driven IST-window source fetcher |
| `agents/04_fact_verification.py` | Essential | Multi-tier primary/corroboration content verification |
| `agents/05_deduplication.py` | Essential | URL, normalized headline, similarity & cluster dedup |
| `agents/06_news_importance.py` | Essential | Editorial importance scoring |
| `agents/07_student_domain_relevance.py` | Essential | Universal exam tagging & balanced category scoring |
| `agents/10_final_news_selection.py` | Essential | 15–20 story curated selection (floor 10), funnel report |
| `agents/11_importance_memory.py` | Essential | Cross-edition novelty & lookback ledger |
| `agents/12_content_editor.py` | Essential | Bilingual English + Hindi structured curation |
| `agents/16_mcq_generator.py` | Essential | Bilingual exam-grade MCQ & Static GK generation |
| `agents/17_mcq_validator.py` | Essential | Answer grounding, adversarial exam & factual contradiction check |
| `agents/17b_auto_sections.py` | Essential | Quick Bites, One-Liners & Agriculture Corner deduplication |
| `agents/17c_static_gk_validator.py` | Essential | Live/officeholder Static GK check vs `config/current_facts.json` |
| `agents/18_pdf_design.py` | Essential | Deep Green + Golden Yellow HarfBuzz magazine renderer |
| `agents/19_pdf_qa.py` | Essential | Fail-closed structural, factual, Hindi & all-page Visual QA gate |
| `agents/20_weekly_editor.py` | Essential | Mon–Sun Best-of-Week compilation (`pipeline/period_builder.py`) |
| `agents/21_monthly_editor.py` | Essential | Calendar-month Best-of-Month compilation |
| `agents/22_telegram_publisher.py` | Essential | Idempotent Telegram delivery & SHA256 ledger |
| `agents/23_telegram_pin_verifier.py` | Essential | Telegram pin verification |
| `agents/24_final_health_audit.py` | Essential | Final E2E health audit & telemetry |
| `agents/26_master_supervisor.py` | Essential | Signed release approval & bounded supervisor CLI |
| `agents/static_gk_validator.py`, `static_gk_ai_lookup.py` | Consolidated | Called cleanly inside `17c_static_gk_validator.py` |
| `pipeline/period_editor.py`, `pipeline/gemini_helper.py` | Deprecated / Consolidated | Superseded by `pipeline/period_builder.py` & `pipeline/mcq_schema.py` |
| `agents/03_news_collection.py` | Retired | Disabled from stage list (compatibility shim -> `01_source_fetch.py`) |
| `agents/25_auto_healer.py` | Retired (auto-loop) | Automatic `workflow_run` trigger disabled; manual dispatch only |

## 3. Daily, Weekly & Monthly Schedules (Asia/Kolkata IST)
- **Daily Build**: Starts `04:00 IST` (`30 22 * * *` UTC) -> Editorial/MCQs `05:00–05:40 IST` -> QA Ready before `06:00 IST` -> Publish & Verify `06:00–07:00 IST` (`30 0`, `50 0`, `15 1` UTC).
- **Weekly**: Sundays `08:00 IST` (`30 2 * * 0`) + `10:00 IST` (`30 4 * * 0`) catch-up, with `reset` dispatch support.
- **Monthly**: 1st of month `09:00 IST` (`30 3 1 * *`) + `11:00 IST` (`30 5 1 * *`) catch-up covering the previous calendar month, with `reset` dispatch support.
