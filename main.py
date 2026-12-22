#!/usr/bin/env python3
"""AGRI LEARNING POINT — Daily Current Affairs Pipeline Orchestrator.

Runs the bilingual (Hindi + English) daily edition pipeline end-to-end:
collect -> verify -> dedup -> score -> select -> edit -> MCQ -> PDF -> QA -> publish.

Canonical usage:
    python main.py --type daily                 # today (UTC)
    python main.py --type daily --date 2026-10-04   # backfill, date authoritative
    python main.py --type weekly --date 2026-10-11
    python main.py --type monthly --date 2026-09-30
    python main.py --watchdog                   # detect stuck/failed jobs

Exit codes:
    0  success / nothing to recover
    1  a critical stage failed / recovery needed (watchdog)
    2  bad invocation or fatal configuration error
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

def _load_dotenv(env_file: Path) -> None:
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip("'\"")
            if k not in os.environ:
                os.environ[k] = v

_load_dotenv(ROOT / ".env")

# ---------------------------------------------------------------------------
from pipeline.persistence import file_lock, redact, write_json_atomic
from pipeline.checkpoints import capture, resume_after
from pipeline.supervisor import (
    MasterSupervisor,
    STAGE_STATUS_FAILED_FINAL,
    STAGE_STATUS_PASS,
    STAGE_STATUS_PASS_WITH_LIMITATION,
    STAGE_STATUS_REPAIR,
)

# Stage registry (local mirror of config/workflow.py — MUST be kept in sync;
# tests/test_stage_registry.py enforces this contract).
#
# Task 01 decision: exactly ONE collection path runs in production.
#   - pipeline/01_source_fetch.py is the canonical collector (registry-driven,
#     job-date aware, enriched article schema).
#   - agents/03_news_collection.py is RETIRED from the stage list to prevent a
#     second competing collector writing different files/schemas. The script
#     itself is kept on disk for compatibility until its shim/deprecation
#     commit lands.
# ---------------------------------------------------------------------------

DAILY_STAGES: list[tuple[str, str, bool]] = [
    ("00_model_orchestrator",         "agents/00_model_orchestrator.py",          True),
    ("01_source_fetch",               "pipeline/01_source_fetch.py",              True),
    ("04_fact_verification",          "agents/04_fact_verification.py",           True),
    ("05_deduplication",              "agents/05_deduplication.py",               True),
    ("06_news_importance",            "agents/06_news_importance.py",             True),
    ("07_student_domain_relevance",   "agents/07_student_domain_relevance.py",    True),
    ("10_final_news_selection",       "agents/10_final_news_selection.py",        True),
    ("10b_article_fetch",             "agents/10b_article_fetch.py",              True),
    ("11_importance_memory",          "agents/11_importance_memory.py",           True),
    ("12_content_editor",             "agents/12_content_editor.py",              True),
    ("16_mcq_generator",              "agents/16_mcq_generator.py",               True),
    ("17_mcq_validator",              "agents/17_mcq_validator.py",               True),
    # Quick Bites + Agriculture Corner: optional, fail-soft, daily-only (non-critical).
    ("17b_auto_sections",             "agents/17b_auto_sections.py",              False),
    # Strict Static GK check (officeholders vs config/current_facts.json): fail-open, non-critical.
    ("17c_static_gk_validator",       "agents/17c_static_gk_validator.py",        False),
    ("18_pdf_design",                 "agents/18_pdf_design.py",                  True),
    ("19_pdf_qa",                     "agents/19_pdf_qa.py",                      True),
    ("22_telegram_publisher",         "agents/22_telegram_publisher.py",          True),
    ("23_telegram_pin_verifier",      "agents/23_telegram_pin_verifier.py",       True),
    ("24_final_health_audit",          "agents/24_final_health_audit.py",          True),
]

# Weekly/monthly reuse the daily content→publish tail. Select those stages BY
# NAME (order preserved from DAILY_STAGES) so re-ordering or inserting a daily
# stage can never silently change which stages weekly/monthly run.
_TAIL_STAGE_NAMES = (
    "12_content_editor", "16_mcq_generator", "17_mcq_validator", "17c_static_gk_validator", "18_pdf_design",
    "19_pdf_qa", "22_telegram_publisher", "23_telegram_pin_verifier",
    "24_final_health_audit",
)
_POST_SELECTION_STAGES: list[tuple[str, str, bool]] = [
    stage for stage in DAILY_STAGES if stage[0] in _TAIL_STAGE_NAMES
]

# Weekly/monthly are assembled from the already-published daily editions'
# content + MCQ JSON (pipeline/period_builder.py, run by the 20/21 stages), so
# they skip content/MCQ re-generation (12/16/17) and keep only the Static GK
# check (17c) and the PDF -> QA -> publish -> audit tail.
_PERIOD_TAIL_STAGE_NAMES = (
    "17c_static_gk_validator", "18_pdf_design", "19_pdf_qa",
    "22_telegram_publisher", "23_telegram_pin_verifier", "24_final_health_audit",
)
_PERIOD_TAIL_STAGES: list[tuple[str, str, bool]] = [
    stage for stage in DAILY_STAGES if stage[0] in _PERIOD_TAIL_STAGE_NAMES
]

WEEKLY_STAGES: list[tuple[str, str, bool]] = [
    DAILY_STAGES[0],
    ("20_weekly_editor", "agents/20_weekly_editor.py", True),
    *_PERIOD_TAIL_STAGES,
]

MONTHLY_STAGES: list[tuple[str, str, bool]] = [
    DAILY_STAGES[0],
    ("21_monthly_editor", "agents/21_monthly_editor.py", True),
    *_PERIOD_TAIL_STAGES,
]

STAGES_BY_TYPE = {
    "daily": DAILY_STAGES,
    "weekly": WEEKLY_STAGES,
    "monthly": MONTHLY_STAGES,
}

# Tunables (env-overridable so workflows can adjust without code change).
# Each accepts its legacy un-prefixed name as a documented backward-compatible
# alias (older .env files used STAGE_TIMEOUT_SECONDS / MAX_STAGE_RETRIES /
# WATCHDOG_STUCK_HOURS); the ALP_-prefixed name always wins.
def _fatal(msg: str) -> None:
    """Print a fatal configuration error and exit with the documented code 2."""
    print(f"FATAL: {msg}", file=sys.stderr, flush=True)
    raise SystemExit(2)


def _int_env(primary: str, legacy: str, default: int) -> int:
    for key in (primary, legacy):
        raw = os.environ.get(key)
        if raw is not None and raw.strip():
            try:
                return int(raw)
            except ValueError:
                _fatal(f"invalid {key}={raw!r}; expected an integer")
    return default


def _float_env(primary: str, legacy: str, default: float) -> float:
    for key in (primary, legacy):
        raw = os.environ.get(key)
        if raw is not None and raw.strip():
            try:
                return float(raw)
            except ValueError:
                _fatal(f"invalid {key}={raw!r}; expected a number")
    return default


STAGE_TIMEOUT_SECONDS = _int_env("ALP_STAGE_TIMEOUT", "STAGE_TIMEOUT_SECONDS", 900)
MAX_RETRIES = _int_env("ALP_MAX_RETRIES", "MAX_STAGE_RETRIES", 2)
RETRY_BASE_DELAY = _int_env("ALP_RETRY_BASE_DELAY", "RETRY_BASE_DELAY", 5)
RUNNING_STUCK_HOURS = _float_env("ALP_RUNNING_STUCK_HOURS", "WATCHDOG_STUCK_HOURS", 6)
FAILED_LOOKBACK_HOURS = _float_env("ALP_FAILED_LOOKBACK_HOURS", "FAILED_LOOKBACK_HOURS", 72)

_PUBLISH_STAGES = {"22_telegram_publisher", "23_telegram_pin_verifier"}
# The publish gate (ALP_PUBLISH_NOT_BEFORE) stops the run before this stage.
_PUBLISH_GATED_STAGES = {"22_telegram_publisher"}


def validate_settings(job_type: str) -> None:
    """Fail fast (exit code 2) on unusable numeric/behavioral settings.

    Runs before any expensive stage so misconfiguration surfaces immediately
    instead of after collection/PDF work.
    """
    if STAGE_TIMEOUT_SECONDS < 1:
        _fatal("ALP_STAGE_TIMEOUT/STAGE_TIMEOUT_SECONDS must be >= 1 second")
    if MAX_RETRIES < 0:
        _fatal("ALP_MAX_RETRIES/MAX_STAGE_RETRIES must be >= 0")
    if RUNNING_STUCK_HOURS <= 0:
        _fatal("ALP_RUNNING_STUCK_HOURS/WATCHDOG_STUCK_HOURS must be > 0")


def warn_missing_publish_credentials(job_type: str) -> list[str]:
    """Return (and log) missing Telegram credentials for a real publish run.

    Surfaced immediately at startup so misconfiguration is obvious in logs,
    while the enforcing failure stays in the publish stage (which fails the
    critical stage closed). Kept non-fatal so library/test callers that stub
    the publisher keep their execute_job() contract.
    """
    stages = {name for name, _, _ in STAGES_BY_TYPE.get(job_type, [])}
    if not (stages & _PUBLISH_STAGES) or os.getenv("DRY_RUN", "0") == "1":
        return []
    missing = [k for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")
               if not os.getenv(k, "").strip()]
    if missing:
        log_err(f"missing required publish settings ({', '.join(missing)}); "
                f"the publish stage will fail — set them as secrets or use DRY_RUN=1")
    return missing


def log(msg: str) -> None:
    """Timestamped orchestrator log line (stdout)."""
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[orchestrator {ts}] {msg}", flush=True)


def log_err(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[orchestrator {ts}] ERROR: {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Canonical job context (Task 01 §6 — date/backfill correctness)
# ---------------------------------------------------------------------------

def _previous_daily_window_end(date_str: str) -> datetime | None:
    """Recorded window end of the previous day's daily edition, if it published.

    Used so consecutive daily windows are contiguous (no overlap, no gap) even
    when yesterday's run was late, early or reset. Unreadable state -> None,
    which falls back to the fixed 06:00 IST edition window.
    """
    try:
        prev_id = f"daily_{(date.fromisoformat(date_str) - timedelta(days=1)).isoformat()}"
        entry = load_jobs_state().get(prev_id) or {}
        if entry.get("status") != "success":
            return None
        end = (entry.get("window") or {}).get("end")
        return datetime.fromisoformat(str(end)) if end else None
    except (ValueError, TypeError, OSError, AttributeError):
        return None


def publish_not_before(job_type: str, date_str: str) -> datetime | None:
    """Earliest moment the Telegram publish stage may send this edition.

    ALP_PUBLISH_NOT_BEFORE="HH:MM" (IST wall clock on the edition date) gates
    daily editions only; unset/empty disables the gate. Generation can finish
    hours earlier (01:00-05:30 IST crons) and the job then parks in
    "awaiting_publish" until a publish-window cron resumes it. After the gate
    opens there is no upper bound: a late edition still goes out immediately.
    """
    raw = (os.getenv("ALP_PUBLISH_NOT_BEFORE") or "").strip()
    if job_type != "daily" or not raw or os.getenv("DRY_RUN", "0") == "1":
        return None
    from datetime import time as dt_time
    from zoneinfo import ZoneInfo
    try:
        hh, mm = raw.split(":", 1)
        gate = dt_time(int(hh), int(mm))
        return datetime.combine(date.fromisoformat(date_str), gate, tzinfo=ZoneInfo("Asia/Kolkata"))
    except (ValueError, TypeError):
        log_err(f"ignoring invalid ALP_PUBLISH_NOT_BEFORE={raw!r}; expected HH:MM")
        return None


def stage_gate_not_before(job_type: str, date_str: str, stage_name: str) -> datetime | None:
    """Optional overnight pacing gate (ALP_STAGE_GATES="04_fact_verification=02:00,...").

    Spreads daily stages calmly across the 01:00–05:30 IST night window so GNews
    and free-tier AI APIs are never burst-exhausted. If a cron fires late or
    a backfill date runs, gates already in the past pass immediately.
    """
    raw = (os.getenv("ALP_STAGE_GATES") or "").strip()
    if job_type != "daily" or not raw or os.getenv("DRY_RUN", "0") == "1":
        return None
    from datetime import time as dt_time
    from zoneinfo import ZoneInfo
    for part in raw.split(","):
        part = part.strip()
        if "=" not in part:
            continue
        st, hhmm = (x.strip() for x in part.split("=", 1))
        if st != stage_name:
            continue
        try:
            hh, mm = hhmm.split(":", 1)
            gate = dt_time(int(hh), int(mm))
            return datetime.combine(date.fromisoformat(date_str), gate, tzinfo=ZoneInfo("Asia/Kolkata"))
        except (ValueError, TypeError):
            log_err(f"ignoring invalid ALP_STAGE_GATES entry {part!r}; expected STAGE=HH:MM")
            return None
    return None


def job_context_env(job_type: str, date_str: str | None) -> dict[str, str]:
    """Return the canonical ALP_JOB_* environment block for one run.

    Rules:
      * An explicit --date (or pre-set ALP_JOB_DATE) is AUTHORITATIVE. It is
        never silently replaced by wall-clock "today" (backfill safety).
      * job_id format: "<type>_<YYYY-MM-DD>" — matches collector/QA contracts.
      * Returned values are strings, ready to merge into a subprocess env.
    """
    date_str = (date_str or os.environ.get("ALP_JOB_DATE") or "").strip()
    if not date_str:
        # Editions are dated in IST: a 02:00 IST run belongs to today's IST
        # edition even though it is still the previous day in UTC.
        from zoneinfo import ZoneInfo
        date_str = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d")
    try:
        date.fromisoformat(date_str)
    except ValueError:
        raise SystemExit(
            f"invalid job date {date_str!r}; expected YYYY-MM-DD "
            f"(e.g. --date 2026-10-14)"
        )
    from pipeline.windows import collect_window
    previous_end = _previous_daily_window_end(date_str) if job_type == "daily" else None
    window_start, window_end = collect_window(job_type, date_str, previous_end=previous_end)
    return {
        "ALP_OUTPUT_PREFIX": f"{job_type}_{date_str}",
        "ALP_WINDOW_START": window_start.isoformat(),
        "ALP_WINDOW_END": window_end.isoformat(),
        "ALP_JOB_ID": f"{job_type}_{date_str}",
        "ALP_JOB_TYPE": job_type,
        "ALP_JOB_DATE": date_str,
    }


# ---------------------------------------------------------------------------
# Job state persistence (state/jobs.json — atomic writes)
# ---------------------------------------------------------------------------

JOBS_STATE_PATH = ROOT / "state" / "jobs.json"


def parse_jobs_state(data: object) -> dict:
    """Validate and unwrap legacy/current state without rewriting job history.

    Legacy files use {"jobs": {...}, "version": 1}; the current writer saves
    the job map directly. Both must yield the same map to the orchestrator.
    """
    if not isinstance(data, dict):
        raise ValueError("jobs.json top-level must be a JSON object")
    jobs = data.get("jobs", data)
    if not isinstance(jobs, dict):
        raise ValueError("jobs.json 'jobs' must be a JSON object")
    for job_id, entry in jobs.items():
        if not isinstance(entry, dict):
            raise ValueError(f"job {job_id!r} must be a JSON object")
        if not isinstance(entry.get("status"), str) or not entry["status"].strip():
            raise ValueError(f"job {job_id!r} must have a non-empty string status")
    return jobs


def load_jobs_state(*, strict: bool = False) -> dict:
    """Load both state formats; strict mode surfaces errors for CI validation.

    Normal operation retains the existing warn-and-start-empty behavior for
    unreadable state. CI must not mistake that fallback for a valid file.
    """
    if JOBS_STATE_PATH.exists():
        try:
            data = json.loads(JOBS_STATE_PATH.read_text(encoding="utf-8"))
            jobs = parse_jobs_state(data)
            if strict:
                return jobs
            aliases = {"RUNNING": "running", "SUCCESS": "success", "COMPLETE": "success", "FAILED": "failed", "FAILED_FINAL": "failed"}
            return {jid: dict(entry, status=aliases.get(entry["status"], entry["status"])) for jid, entry in jobs.items()}
        except (ValueError, OSError) as exc:
            if strict:
                raise
            log_err(f"jobs.json unreadable ({exc}); starting fresh state")
    return {}


def save_jobs_state(state: dict) -> None:
    """Atomic, flushed write; update_job locks read-modify-write operations."""
    write_json_atomic(JOBS_STATE_PATH, state)


def update_job(job_id: str, *, status: str | None = None,
               last_stage: str | None = None, error: str | None = None,
               started_new: bool = False, artifacts: dict | None = None,
               context: dict | None = None, record_attempt: bool = True,
               lifecycle_state: str | None = None, lifecycle_reason: str = "",
               pdf_sha256: str | None = None) -> dict:
    from pipeline.run_state_machine import (
        deterministic_artifact_id,
        deterministic_run_id,
        lifecycle_for_stage,
        record_lifecycle_transition,
    )
    with file_lock(JOBS_STATE_PATH.parent / "locks" / "state.lock"):
        state = load_jobs_state(strict=True)
        entry = state.setdefault(job_id, {})
        now_iso = datetime.now(timezone.utc).isoformat()
        if started_new:
            entry["started_at"] = now_iso
            entry.pop("last_success_stage", None)
            entry.pop("last_error", None)
            entry.pop("failed_stage", None)
            entry.pop("next_stage_gate", None)
            entry.pop("next_stage_name", None)
            entry.pop("gnews_waves_done", None)
            entry.pop("pdf_sha256", None)
            entry["artifacts"] = {}
            record_lifecycle_transition(entry, "SCHEDULED", reason="job initialized")
        if context:
            entry["run_attempts"] = int(entry.get("run_attempts", 0)) + int(record_attempt)
            entry.update(job_id=job_id, job_type=context["ALP_JOB_TYPE"],
                         job_date=context["ALP_JOB_DATE"], dry_run=os.getenv("DRY_RUN", "0") == "1")
            entry["deterministic_run_id"] = deterministic_run_id(
                job_id, context["ALP_JOB_DATE"], entry["run_attempts"]
            )
            entry["deterministic_artifact_id"] = deterministic_artifact_id(
                job_id, str(entry.get("pdf_sha256") or "")
            )
            entry["window"] = {"start": context["ALP_WINDOW_START"], "end": context["ALP_WINDOW_END"]}
            if os.getenv("GITHUB_RUN_ID"):
                entry["github_run_id"] = os.environ["GITHUB_RUN_ID"]
        if pdf_sha256:
            entry["pdf_sha256"] = pdf_sha256
            entry["deterministic_artifact_id"] = deterministic_artifact_id(job_id, pdf_sha256)
        if status is not None:
            entry["status"] = status
        if last_stage is not None:
            entry["last_success_stage"] = last_stage
            entry.pop("last_error", None)
            entry.pop("failed_stage", None)
        if error is not None:
            entry["last_error"] = error[:2000]
        if artifacts is not None:
            entry["artifacts"] = artifacts

        target_lifecycle = lifecycle_state
        if target_lifecycle is None:
            if entry.get("recovery_blocked"):
                target_lifecycle = "MANUAL_REVIEW_REQUIRED"
            elif status == "success":
                target_lifecycle = "DELIVERED"
            elif status == "awaiting_publish":
                target_lifecycle = "READY_FOR_DELIVERY"
            elif status == "failed":
                target_lifecycle = "FAILED"
            elif last_stage is not None:
                target_lifecycle = "READY_FOR_DELIVERY" if last_stage == "19_pdf_qa" else lifecycle_for_stage(last_stage)
            elif status == "running" and not entry.get("lifecycle_state"):
                target_lifecycle = "FETCHING"
        if target_lifecycle is not None:
            record_lifecycle_transition(
                entry,
                target_lifecycle,
                reason=lifecycle_reason or (last_stage or status or ""),
            )
        entry["updated_at"] = now_iso
        save_jobs_state(state)
        return entry


# ---------------------------------------------------------------------------
# Stage execution with retries
# ---------------------------------------------------------------------------

def _truncate(text: str, limit: int = 800) -> str:
    text = (text or "").strip()
    return text[-limit:] if len(text) > limit else text


def run_stage(name: str, script_rel: str, critical: bool,
              extra_env: dict[str, str]) -> tuple[bool, str]:
    """Execute one stage script as a subprocess. Returns (ok, message).

    Success contract (Task 01 §3.1 note): exit code 0 only. Stages that must
    hard-fail on empty output (like 01_source_fetch) use nonzero exits — the
    orchestrator does NOT paper over them.
    """
    script_path = ROOT / script_rel
    if not script_path.exists():
        msg = f"stage script missing: {script_rel}"
        # Missing non-critical stage => skip with warning; critical => fail.
        return (not critical, msg)

    env = os.environ.copy()
    env.update(extra_env)  # canonical ALP_JOB_* context reaches every stage
    env["ALP_STAGE_ID"] = name
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(ROOT), env.get("PYTHONPATH", "")]))
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    # The AI router derives its per-stage AI deadline from these, so AI calls stop
    # (and callers take their fallback) well before the hard stage timeout.
    env["ALP_STAGE_TIMEOUT"] = str(STAGE_TIMEOUT_SECONDS)
    stage_log = ROOT / "logs" / "stages" / extra_env.get("ALP_JOB_ID", "unknown_job") / f"{name}.log"

    # Deterministic local validators operate on immutable artifacts; retrying them
    # blindly on unchanged bytes delays Supervisor recovery without changing the verdict.
    attempts = 1 if name in {"19_pdf_qa", "17_mcq_validator"} else (MAX_RETRIES + 1)
    last_err = ""
    for attempt in range(1, attempts + 1):
        env["ALP_STAGE_STARTED_AT"] = f"{time.time():.3f}"
        try:
            result = subprocess.run(
                [sys.executable, str(script_path)],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=STAGE_TIMEOUT_SECONDS,
            )
            output = redact((result.stdout or "") + "\n" + (result.stderr or ""), env)
            stage_log.parent.mkdir(parents=True, exist_ok=True)
            with stage_log.open("a", encoding="utf-8") as handle:
                handle.write(f"\n--- attempt {attempt}; exit {result.returncode} ---\n{output}\n")
            if result.returncode == 0:
                return True, f"ok (attempt {attempt})"
            last_err = _truncate(output) or \
                       f"exit code {result.returncode}"
        except subprocess.TimeoutExpired as exc:
            last_err = f"timeout after {STAGE_TIMEOUT_SECONDS}s"
            # Keep what the killed attempt printed: without it a stage timeout
            # leaves no trace of where the time went (run 41513421804, stage 12).
            try:
                partial = "\n".join(
                    (part.decode("utf-8", "replace") if isinstance(part, bytes) else (part or ""))
                    for part in (exc.stdout, exc.stderr))
                stage_log.parent.mkdir(parents=True, exist_ok=True)
                with stage_log.open("a", encoding="utf-8") as handle:
                    handle.write(f"\n--- attempt {attempt}; TIMEOUT after {STAGE_TIMEOUT_SECONDS}s ---\n"
                                 f"{redact(partial, env)}\n")
            except OSError:
                pass
        except OSError as exc:
            last_err = f"launch failed: {exc}"
            break  # cannot even start the interpreter; retrying is pointless

        if attempt < attempts:
            delay = min(RETRY_BASE_DELAY * (2 ** (attempt - 1)), 60)
            log(f"stage {name} failed (attempt {attempt}/{attempts}): "
                f"{last_err[:200]} — retrying in {delay}s")
            time.sleep(delay)

    return False, f"failed after {attempts} attempt(s): {last_err}"


# ---------------------------------------------------------------------------
# Resume support
# ---------------------------------------------------------------------------

def resolve_resume_stage(job_id: str, stages: list[tuple[str, str, bool]]) -> str | None:
    """Resume interrupted/failed editions only with intact edition-local outputs.

    --reset is the explicit restart path after code/content changes. When a new
    Actions runner has no restored outputs, rewind rather than skipping stages.
    """
    entry = load_jobs_state().get(job_id, {})
    if entry.get("status") not in {"running", "failed", "success", "awaiting_publish", "awaiting_stage"}:
        return None
    if entry.get("dry_run") != (os.getenv("DRY_RUN", "0") == "1"):
        return None
    # 2026-11-13: a job that failed AT pdf_qa has a finished edition the gate
    # already rejected; resuming it replays stage 19 against the same PDF and
    # re-fails identically on every backup cron (seven red runs for one root
    # cause).  Rebuild from scratch instead - fresh providers, fresh choices.
    # Failures earlier than 19 keep resuming: those re-run the failed stage.
    if entry.get("status") in {"failed", "running"} and entry.get("failed_stage") == "19_pdf_qa":
        log(f"job '{job_id}' failed at 19_pdf_qa; resuming would replay the rejected "
            f"edition - rebuilding from scratch instead")
        return None
    return resume_after(ROOT, job_id, entry, [name for name, _, _ in stages])


# ---------------------------------------------------------------------------
# Job execution
# ---------------------------------------------------------------------------

def execute_job(job_type: str, date_str: str | None) -> int:
    validate_settings(job_type)
    ctx = job_context_env(job_type, date_str)
    job_id = ctx["ALP_JOB_ID"]
    stages = STAGES_BY_TYPE[job_type]

    from pipeline.publication import resolve_publish_hold
    hold_active, hold_error = resolve_publish_hold()
    if hold_error:
        log_err(f"job '{job_id}' blocked: {hold_error}")
        update_job(job_id, status="failed", error=hold_error, record_attempt=False)
        return 1

    previous = load_jobs_state().get(job_id, {})
    same_mode = previous.get("dry_run") == (os.getenv("DRY_RUN", "0") == "1")
    names = [name for name, _, _ in stages]
    # A corrected edition of an already-published job: a review run (publish=false)
    # with explicit revision approval rebuilds from scratch and parks before the
    # publisher; the later publish=true + allow_revision run sends that exact PDF.
    revision_review = (previous.get("status") == "success" and not previous.get("dry_run")
                       and hold_active
                       and os.getenv("ALP_ALLOW_EDITION_REVISION", "0") == "1")
    if revision_review:
        log(f"job '{job_id}' already published — revision review approved, rebuilding from the first stage")
    if (not revision_review and previous.get("status") == "success" and same_mode
            and resume_after(ROOT, job_id, previous, names) == names[-1]):
        if not previous.get("dry_run"):
            import hashlib
            from pipeline.publication import publication_issues
            pdf_path = ROOT / "output" / f"{job_id}.pdf"
            # A "success" job whose PDF is missing/unreadable cannot be proven
            # published — fail closed instead of crashing on read_bytes().
            if not pdf_path.is_file():
                update_job(job_id, status="failed",
                           error="completed edition PDF missing; manual reconciliation required")
                with file_lock(JOBS_STATE_PATH.parent / "locks" / "state.lock"):
                    state = load_jobs_state(strict=True)
                    state[job_id]["recovery_blocked"] = "completed edition PDF missing"
                    save_jobs_state(state)
                log_err(f"Completed edition '{job_id}' has no PDF at {pdf_path}; refusing replay")
                return 1
            try:
                digest = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
            except OSError as exc:
                update_job(job_id, status="failed", error=f"cannot read edition PDF: {exc}")
                log_err(f"Completed edition '{job_id}' PDF unreadable: {exc}")
                return 1
            issues = publication_issues(ROOT, job_id, digest, os.getenv("TELEGRAM_CHAT_ID"))
            if issues:
                update_job(job_id, status="failed", error="publication evidence missing; manual reconciliation required")
                with file_lock(JOBS_STATE_PATH.parent / "locks" / "state.lock"):
                    state = load_jobs_state(strict=True)
                    state[job_id]["recovery_blocked"] = "publication evidence missing; manual reconciliation required"
                    save_jobs_state(state)
                log_err("Completed edition has missing/mismatched publication evidence; refusing automatic replay")
                return 1
        log(f"job '{job_id}' already complete with intact checkpoints; use --reset for a fresh edition")
        return 0
    if previous.get("recovery_blocked"):
        log_err(f"job '{job_id}' requires manual reconciliation; refusing automatic replay")
        return 1
    resume_from = resolve_resume_stage(job_id, stages)
    if revision_review:
        resume_from = None
    if hold_active and previous.get("publish_hold") == "review":
        # Another review run of a held edition rebuilds from scratch so the
        # reviewer sees what the current code produces.
        resume_from = None
        log(f"job '{job_id}' held for review — review re-run rebuilds from the first stage")
    skipping = resume_from is not None

    previous = load_jobs_state().get(job_id, {})
    fresh_window_end = ctx["ALP_WINDOW_END"]
    if same_mode and isinstance(previous.get("window"), dict) and previous["window"].get("start") and previous["window"].get("end"):
        ctx["ALP_WINDOW_START"] = previous["window"]["start"]
        ctx["ALP_WINDOW_END"] = previous["window"]["end"]
    artifacts = dict(previous.get("artifacts", {})) if resume_from else {}
    if resume_from:
        prefix = [n for n, _, _ in stages][: [n for n, _, _ in stages].index(resume_from) + 1]
        artifacts = {path: record for path, record in artifacts.items() if record.get("stage") in prefix}
    was_parked = previous.get("status") in {"awaiting_stage", "awaiting_publish"}
    from pipeline.run_state_machine import (
        acquire_run_lease,
        heartbeat_run_lease,
        is_generation_cutoff_passed,
        release_run_lease,
    )
    state_root = JOBS_STATE_PATH.parent.parent
    lease = acquire_run_lease(state_root, job_id)
    if lease.get("reclaimed_from"):
        log(f"reclaimed stale run lease for '{job_id}' from {lease['reclaimed_from'].get('owner_run_id')}")
    try:
        return _execute_job_with_lease(
            job_type=job_type,
            ctx=ctx,
            job_id=job_id,
            stages=stages,
            previous=previous,
            same_mode=same_mode,
            hold_active=hold_active,
            hold_error=hold_error,
            resume_from=resume_from,
            skipping=skipping,
            fresh_window_end=fresh_window_end,
            artifacts=artifacts,
            was_parked=was_parked,
            lease=lease,
            state_root=state_root,
            heartbeat_run_lease=heartbeat_run_lease,
            is_generation_cutoff_passed=is_generation_cutoff_passed,
        )
    finally:
        release_run_lease(state_root, job_id, owner_run_id=lease.get("owner_run_id"))


def _execute_job_with_lease(
    *,
    job_type: str,
    ctx: dict,
    job_id: str,
    stages: list,
    previous: dict,
    same_mode: bool,
    hold_active: bool,
    hold_error: str | None,
    resume_from: str | None,
    skipping: bool,
    fresh_window_end: str,
    artifacts: dict,
    was_parked: bool,
    lease: dict,
    state_root: Path,
    heartbeat_run_lease,
    is_generation_cutoff_passed,
) -> int:
    reclaim_note = (
        f"reclaimed stale lease from {lease['reclaimed_from'].get('owner_run_id')}"
        if lease.get("reclaimed_from")
        else ""
    )
    update_job(job_id, status="running", started_new=not skipping, context=ctx,
               artifacts=artifacts, record_attempt=not (skipping and was_parked),
               lifecycle_reason=reclaim_note)
    log(f"{job_type} job '{job_id}' — {len(stages)} stages"
        + (f", resuming after completed stage '{resume_from}'" if skipping else ""))

    _PAUSE_AFTER_STAGES = {
        "01_source_fetch", "04_fact_verification", "12_content_editor",
        "16_mcq_generator", "17b_auto_sections", "17c_static_gk_validator",
    }
    stage_names = [n for n, _, _ in stages]
    stage_index = {n: i for i, n in enumerate(stage_names)}
    strict_supervisor_files = getattr(capture, "__module__", "") == "pipeline.checkpoints"
    supervisor = MasterSupervisor(ROOT, job_id, job_type, ctx["ALP_JOB_DATE"])
    supervisor.plan(stage_names, resume_from, artifacts)

    idx = 0
    while idx < len(stages):
        name, script, critical = stages[idx]
        if skipping:
            if name == resume_from:
                skipping = False
                log(f"stage {name}: already completed, skipping")
                idx += 1
                continue
            log(f"stage {name}: already completed earlier, skipping")
            idx += 1
            continue

        if (job_type == "daily"
                and name not in _PUBLISH_STAGES
                and name != "24_final_health_audit"
                and os.getenv("ALP_ENFORCE_GENERATION_CUTOFF", "0") == "1"
                and os.getenv("ALP_ALLOW_LATE_GENERATION", "0") != "1"
                and os.getenv("DRY_RUN", "0") != "1"
                and is_generation_cutoff_passed(ctx["ALP_JOB_DATE"])):
            cutoff_label = os.getenv("ALP_GENERATION_CUTOFF", os.getenv("ALP_DAILY_CUTOFF", "06:00"))
            reason = f"generation_cutoff_missed: {cutoff_label} IST reached before {name} completed"
            log_err(f"job '{job_id}' BLOCKED ({reason})")
            update_job(job_id, status="failed", error=reason,
                       lifecycle_state="FAILED", lifecycle_reason=reason, record_attempt=False)
            return 1

        if (name == "04_fact_verification"
                and job_type == "daily"
                and resume_from == "01_source_fetch"
                and os.getenv("ALP_GNEWS_TOPUP", "0") == "1"
                and os.getenv("DRY_RUN", "0") != "1"):
            from pipeline.news_api_sources import topup_gnews_into_raw
            cur_entry = load_jobs_state().get(job_id, {})
            waves_done = int(cur_entry.get("gnews_waves_done", 1) or 1)
            if waves_done < 3:
                ws = datetime.fromisoformat(ctx["ALP_WINDOW_START"])
                we = datetime.fromisoformat(fresh_window_end)
                if we > datetime.fromisoformat(ctx["ALP_WINDOW_END"]):
                    ctx["ALP_WINDOW_END"] = fresh_window_end
                raw_path = ROOT / "data" / "raw" / f"{job_id}.json"
                topup_res = topup_gnews_into_raw(raw_path, ws, we, wave=waves_done)
                if topup_res.get("added"):
                    log(f"GNews wave {waves_done + 1} added {topup_res['added']} new item(s) to {raw_path.name}")
                try:
                    artifacts = capture(ROOT, job_id, "01_source_fetch", artifacts)
                except (ValueError, OSError) as exc:
                    log_err(f"GNews topup artifact capture warning: {exc}")
                with file_lock(JOBS_STATE_PATH.parent / "locks" / "state.lock"):
                    state = load_jobs_state(strict=True)
                    state[job_id]["gnews_waves_done"] = waves_done + 1
                    state[job_id]["window"] = {"start": ctx["ALP_WINDOW_START"], "end": ctx["ALP_WINDOW_END"]}
                    state[job_id]["artifacts"] = artifacts
                    save_jobs_state(state)

        stage_gate = stage_gate_not_before(job_type, ctx["ALP_JOB_DATE"], name)
        if stage_gate is not None and datetime.now(timezone.utc) < stage_gate:
            update_job(job_id, status="awaiting_stage", record_attempt=False)
            with file_lock(JOBS_STATE_PATH.parent / "locks" / "state.lock"):
                state = load_jobs_state(strict=True)
                state[job_id]["next_stage_gate"] = stage_gate.isoformat()
                state[job_id]["next_stage_name"] = name
                save_jobs_state(state)
            log(f"job '{job_id}' PAUSED cleanly before {name} (not before "
                f"{stage_gate.isoformat()}); checkpoints kept for next overnight wave")
            return 0
        if load_jobs_state().get(job_id, {}).get("next_stage_gate"):
            with file_lock(JOBS_STATE_PATH.parent / "locks" / "state.lock"):
                state = load_jobs_state(strict=True)
                state[job_id].pop("next_stage_gate", None)
                state[job_id].pop("next_stage_name", None)
                save_jobs_state(state)

        if name in _PUBLISH_GATED_STAGES:
            decision = supervisor.issue_release_decision(strict_files=strict_supervisor_files)
            if not decision.get("approved"):
                reason_str = "; ".join(decision.get("reasons") or ["release rejected"])
                log_err(f"MasterSupervisor BLOCKED publish for '{job_id}': {reason_str}")
                update_job(job_id, status="failed", error=f"release_gate: {reason_str}", record_attempt=False)
                with file_lock(JOBS_STATE_PATH.parent / "locks" / "state.lock"):
                    state = load_jobs_state(strict=True)
                    state[job_id]["failed_stage"] = "19_pdf_qa"
                    save_jobs_state(state)
                return 1

        if name in _PUBLISH_STAGES and (hold_active or hold_error):
            # Review hold (workflow_dispatch publish=false): build + QA the PDF,
            # keep checkpoints, send nothing. A later publish=true run resumes
            # here and sends the exact reviewed PDF. The watchdog never
            # auto-recovers a held edition.
            import hashlib
            pdf_file = ROOT / "output" / f"{job_id}.pdf"
            pdf_digest = hashlib.sha256(pdf_file.read_bytes()).hexdigest() if pdf_file.is_file() else None
            update_job(job_id, status="awaiting_publish", pdf_sha256=pdf_digest,
                       lifecycle_state="READY_FOR_DELIVERY", lifecycle_reason="publish_hold=review",
                       record_attempt=False)
            with file_lock(JOBS_STATE_PATH.parent / "locks" / "state.lock"):
                state = load_jobs_state(strict=True)
                state[job_id]["publish_hold"] = "review"
                save_jobs_state(state)
            log(f"job '{job_id}' READY — publish held for review (ALP_HOLD_PUBLISH=1); "
                "checkpoints kept, nothing sent")
            return 0
        if name in _PUBLISH_GATED_STAGES and load_jobs_state().get(job_id, {}).get("publish_hold"):
            with file_lock(JOBS_STATE_PATH.parent / "locks" / "state.lock"):
                state = load_jobs_state(strict=True)
                state[job_id].pop("publish_hold", None)
                save_jobs_state(state)

        if name in _PUBLISH_GATED_STAGES:
            gate = publish_not_before(job_type, ctx["ALP_JOB_DATE"])
            separate_delivery = (
                job_type == "daily"
                and os.getenv("ALP_SEPARATE_DELIVERY", "0") == "1"
                and os.getenv("DRY_RUN", "0") != "1"
            )
            if separate_delivery or (gate is not None and datetime.now(timezone.utc) < gate):
                import hashlib
                pdf_file = ROOT / "output" / f"{job_id}.pdf"
                pdf_digest = hashlib.sha256(pdf_file.read_bytes()).hexdigest() if pdf_file.is_file() else None
                reason_txt = (
                    "separated_delivery_parked"
                    if separate_delivery and (gate is None or datetime.now(timezone.utc) >= gate)
                    else f"awaiting_publish_window:{gate.isoformat() if gate else ''}"
                )
                update_job(job_id, status="awaiting_publish", pdf_sha256=pdf_digest,
                           lifecycle_state="READY_FOR_DELIVERY", lifecycle_reason=reason_txt,
                           record_attempt=False)
                if gate is not None:
                    with file_lock(JOBS_STATE_PATH.parent / "locks" / "state.lock"):
                        state = load_jobs_state(strict=True)
                        state[job_id]["publish_not_before"] = gate.isoformat()
                        save_jobs_state(state)
                log(f"job '{job_id}' READY — awaiting delivery workflow/window"
                    + (f" (not before {gate.isoformat()})" if gate else "")
                    + "; checkpoints kept, nothing sent")
                return 0

        t_stage = time.monotonic()
        ok, msg = run_stage(name, script, critical, extra_env=ctx)
        heartbeat_run_lease(state_root, job_id, owner_run_id=lease.get("owner_run_id"))
        exit_ok = ok
        if ok:
            try:
                artifacts = capture(ROOT, job_id, name, artifacts)
            except (ValueError, OSError) as exc:
                ok, msg = False, str(exc)

        critique = supervisor.observe_and_critique(
            name,
            exit_ok=ok,
            msg=msg,
            duration_s=time.monotonic() - t_stage,
            strict_files=strict_supervisor_files,
        )
        if critique.status in {STAGE_STATUS_PASS, STAGE_STATUS_PASS_WITH_LIMITATION}:
            log(f"stage {name}: {msg} [{critique.status}]")
            update_job(job_id, status="running", last_stage=name, artifacts=artifacts, record_attempt=False)
            if (name in _PAUSE_AFTER_STAGES
                    and job_type == "daily"
                    and os.getenv("DRY_RUN", "0") != "1"
                    and not os.getenv("PYTEST_CURRENT_TEST")):
                try:
                    pause_s = float(os.getenv("ALP_INTER_STAGE_PAUSE", "0") or 0)
                except ValueError:
                    pause_s = 0.0
                if pause_s > 0:
                    time.sleep(min(pause_s, 60.0))
            idx += 1
            continue

        # Bounded supervisor repair cycle: rewind to repair_target only when either
        # an upstream producer needs regeneration or a stage exited 0 with defective output.
        target = critique.repair_target
        if (critique.status == STAGE_STATUS_REPAIR
                and target in stage_index
                and (target != name or exit_ok)
                and os.getenv("ALP_SUPERVISOR_REPAIR", "1") == "1"):
            if hasattr(supervisor, "preserve_failure_snapshot"):
                supervisor.preserve_failure_snapshot(name, critique.reasons)
            attempt = supervisor.record_repair_attempt(critique.defect_key or name, target, critique.reasons)
            target_idx = stage_index[target]
            keep_stages = set(stage_names[:target_idx])
            artifacts = {p: r for p, r in artifacts.items() if r.get("stage") in keep_stages}
            supervisor.invalidate_downstream(stage_names, target)
            log(f"supervisor REPAIR cycle #{attempt}: {name} defect -> rewinding to {target} "
                f"({'; '.join(critique.reasons[:2])})")
            idx = target_idx
            continue

        err_summary = "; ".join(critique.reasons) if critique.reasons else msg
        log_err(f"stage {name}: {err_summary} [{critique.status}]")
        enforce_critical = critical or (
            critique.status == STAGE_STATUS_FAILED_FINAL
            and strict_supervisor_files
            and os.getenv("DRY_RUN", "0") != "1"
            and os.getenv("ALP_SUPERVISOR_STRICT_SECTIONS", "0") == "1"
        )
        if enforce_critical:
            update_job(job_id, status="failed", error=f"{name}: {err_summary}", record_attempt=False)
            with file_lock(JOBS_STATE_PATH.parent / "locks" / "state.lock"):
                state = load_jobs_state(strict=True)
                state[job_id]["failed_stage"] = name
                save_jobs_state(state)
            log(f"job '{job_id}' FAILED at critical stage {name}")
            return 1
        update_job(job_id, error=f"non-critical {name}: {err_summary}", record_attempt=False)
        log(f"stage {name} is non-critical — continuing")
        idx += 1

    update_job(job_id, status="success", record_attempt=False)
    # Reconcile recovery_plan.json so a succeeded job does not remain flagged as stale unresolved failure.
    rp_path = ROOT / "recovery_plan.json"
    if rp_path.is_file():
        try:
            rp_data = json.loads(rp_path.read_text(encoding="utf-8"))
            if isinstance(rp_data, dict):
                changed = False
                for key in ("recent_failed_final", "stuck_running"):
                    lst = rp_data.get(key)
                    if isinstance(lst, list) and job_id in lst:
                        rp_data[key] = [x for x in lst if x != job_id]
                        changed = True
                ma = rp_data.get("manual_attention")
                if isinstance(ma, list) and any(isinstance(m, dict) and m.get("job_id") == job_id for m in ma):
                    rp_data["manual_attention"] = [m for m in ma if not (isinstance(m, dict) and m.get("job_id") == job_id)]
                    changed = True
                if changed:
                    rp_data.setdefault("resolved", []).append({"job_id": job_id, "reason": "completed successfully"})
                    write_json_atomic(rp_path, rp_data)
        except (ValueError, OSError):
            pass
    log(f"job '{job_id}' SUCCESS")
    return 0


# ---------------------------------------------------------------------------
# Watchdog (structured plan; workflow reads fields, not raw dict iteration)
# ---------------------------------------------------------------------------

def watchdog(stuck_hours: float | None = None) -> int:
    """Detect stuck-running and recently-failed jobs; write recovery plan.

    Plan schema (consumed by .github/workflows/watchdog.yml):
        {"generated_at", "stuck_running": [job_id...],
         "recent_failed_final": [job_id...], "actions": [{"job_id","action"}]}

    Exit codes: 0 = healthy, 1 = recovery actions exist, 2 = state unreadable
    or a job needs manual attention.

    Not counted as needing attention (listed in the plan for visibility):
      - "already_published": the edition reached the channel (a success record
        in the publication ledger) and only a later revision was refused
        (blocked_revision). Retrying would be refused again, so there is
        nothing to recover and nothing for an operator to do.
      - "acknowledged": job ids an operator listed in ALP_WATCHDOG_ACK
        (repo variable WATCHDOG_ACK_JOBS, comma separated) or marked
        "manual_ack": true in state/jobs.json after handling them by hand.
    """
    try:
        state = load_jobs_state(strict=True)
    except (ValueError, OSError) as exc:
        log_err(f"watchdog: state unreadable: {exc}")
        return 2
    aliases = {"RUNNING": "running", "FAILED": "failed", "FAILED_FINAL": "failed"}
    state = {jid: dict(entry, status=aliases.get(entry["status"], entry["status"])) for jid, entry in state.items()}
    now = datetime.now(timezone.utc)
    stuck: list[str] = []
    failed: list[str] = []

    for jid, entry in sorted(state.items()):
        status = entry.get("status")
        ts = entry.get("updated_at", "")
        try:
            updated = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=timezone.utc)
            age_h = (now - updated).total_seconds() / 3600.0
        except (ValueError, TypeError):
            age_h = float("inf")
        if status == "running" and age_h > (RUNNING_STUCK_HOURS if stuck_hours is None else stuck_hours):
            stuck.append(jid)
        elif status == "awaiting_publish" and entry.get("publish_hold") == "review":
            # Held on purpose for a human review (publish=false); an operator
            # publishes it with a publish=true dispatch. Never auto-recover.
            continue
        elif status == "awaiting_publish":
            # Parked by the publish gate; flag it only if no publish-window run
            # picked it up within ALP_WATCHDOG_PUBLISH_GRACE_MINUTES (default 90m).
            pub_grace_min = float(os.getenv("ALP_WATCHDOG_PUBLISH_GRACE_MINUTES", "90") or 90)
            try:
                gate = datetime.fromisoformat(str(entry.get("publish_not_before", "")))
                if gate.tzinfo is None:
                    gate = gate.replace(tzinfo=timezone.utc)
                if now > gate + timedelta(minutes=pub_grace_min):
                    stuck.append(jid)
            except (ValueError, TypeError):
                if age_h > (RUNNING_STUCK_HOURS if stuck_hours is None else stuck_hours):
                    stuck.append(jid)
        elif status == "awaiting_stage":
            # Parked between overnight waves (01:00-05:30 IST); flag only if no
            # cron resumed it within 90 minutes of its next_stage_gate opening.
            try:
                gate = datetime.fromisoformat(str(entry.get("next_stage_gate", "")))
                if gate.tzinfo is None:
                    gate = gate.replace(tzinfo=timezone.utc)
                if now > gate + timedelta(minutes=90):
                    stuck.append(jid)
            except (ValueError, TypeError):
                if age_h > (RUNNING_STUCK_HOURS if stuck_hours is None else stuck_hours):
                    stuck.append(jid)
        elif status == "failed" and age_h <= FAILED_LOOKBACK_HOURS:
            failed.append(jid)

    candidates = sorted(set(stuck) | set(failed))
    missing_expected: list[str] = []
    if os.getenv("ALP_WATCHDOG_CHECK_MISSING", "0") == "1":
        from zoneinfo import ZoneInfo
        now_ist = now.astimezone(ZoneInfo("Asia/Kolkata"))
        today_str = now_ist.date().isoformat()
        expected_ids: list[str] = []
        if (now_ist.hour, now_ist.minute) >= (7, 0):
            expected_ids.append(f"daily_{today_str}")
        if now_ist.weekday() == 6 and (now_ist.hour, now_ist.minute) >= (8, 30):
            expected_ids.append(f"weekly_{today_str}")
        if now_ist.day == 1 and (now_ist.hour, now_ist.minute) >= (9, 30):
            expected_ids.append(f"monthly_{today_str}")
        for ejid in expected_ids:
            eentry = state.get(ejid)
            if not eentry or eentry.get("status") not in {"success", "running", "awaiting_publish", "awaiting_stage"}:
                if ejid not in candidates:
                    missing_expected.append(ejid)
                    candidates.append(ejid)
    manual = []
    try:
        from pipeline.publication import records_at
        published = records_at(ROOT / "state" / "published_events.json")
        by_job: dict[str, set] = {}
        for record in published.values():
            by_job.setdefault(record.get("job_id"), set()).add(record.get("status"))
        # Edition delivered; only a later revision was refused → nothing to do.
        already_published = {job for job, statuses in by_job.items()
                             if "success" in statuses and statuses <= {"success", "blocked_revision"}}
        uncertain = {job for job, statuses in by_job.items()
                     if statuses & {"sending", "uncertain", "blocked_revision"} and job not in already_published}
        acked = {j.strip() for j in os.getenv("ALP_WATCHDOG_ACK", "").split(",") if j.strip()}
        max_recovery = int(os.getenv("ALP_RECOVERY_MAX_ATTEMPTS", "6"))
        if max_recovery < 1:
            raise ValueError("recovery budget must be positive")
        cooldown_min = float(os.getenv("ALP_WATCHDOG_RETRY_COOLDOWN_MINUTES", "0") or 0)
        latest_success_daily = max(
            (jid.split("_", 1)[1] for jid, ej in state.items()
             if jid.startswith("daily_") and ej.get("status") == "success" and len(jid) == 16),
            default="",
        )
        actions = []
        resolved = []
        for job in candidates:
            entry_j = state.get(job) or {}
            if job in already_published and entry_j.get("failed_stage", "22_telegram_publisher") == "22_telegram_publisher":
                resolved.append({"job_id": job, "reason": "already_published (later revision refused)"})
                continue
            if job in acked or entry_j.get("manual_ack") is True:
                resolved.append({"job_id": job, "reason": "acknowledged by operator"})
                continue
            attempts = int(entry_j.get("run_attempts", 0))
            if job in uncertain or attempts >= max_recovery or entry_j.get("recovery_blocked"):
                # Auto-resolve historical exhausted daily failures once a strictly newer
                # daily edition has been delivered (never bypass uncertain/recovery_blocked).
                if (
                    job not in uncertain
                    and not entry_j.get("recovery_blocked")
                    and job.startswith("daily_")
                    and len(job) == 16
                    and latest_success_daily
                    and job.split("_", 1)[1] < latest_success_daily
                ):
                    resolved.append({"job_id": job, "reason": f"superseded by delivered daily_{latest_success_daily}"})
                    continue
                manual.append({"job_id": job, "reason": entry_j.get("recovery_blocked") or ("publication outcome uncertain" if job in uncertain else "recovery budget exhausted")})
            else:
                if cooldown_min > 0 and job in failed:
                    ts_j = entry_j.get("updated_at", "")
                    try:
                        dt_j = datetime.fromisoformat(str(ts_j).replace("Z", "+00:00"))
                        if dt_j.tzinfo is None:
                            dt_j = dt_j.replace(tzinfo=timezone.utc)
                        if (now - dt_j).total_seconds() < cooldown_min * 60.0:
                            resolved.append({"job_id": job, "reason": f"cooldown active ({int(cooldown_min)}m)"})
                            continue
                    except (ValueError, TypeError):
                        pass
                if (
                    job in stuck
                    and job.startswith("daily_")
                    and entry_j.get("status") == "awaiting_publish"
                    and entry_j.get("lifecycle_state") == "READY_FOR_DELIVERY"
                    and not entry_j.get("missed_delivery_window")
                    and entry_j.get("publish_hold") != "review"
                ):
                    actions.append({"job_id": job, "action": "deliver", "reason": "overdue READY_FOR_DELIVERY"})
                    continue
                act = {"job_id": job, "action": "retry"}
                if job in missing_expected:
                    act["reason"] = "missed scheduled edition window"
                actions.append(act)
    except (TypeError, ValueError, OSError):
        write_json_atomic(ROOT / "recovery_plan.json", {"generated_at": now.isoformat(), "actions": [],
                                                      "error": "invalid recovery state, ledger, budget or run-attempt counter"})
        log_err("watchdog: unreadable recovery state; manual attention required")
        return 2
    plan = {
        "generated_at": now.isoformat(),
        "stuck_running": stuck,
        "recent_failed_final": failed,
        "missing_expected": missing_expected,
        "actions": actions,
        "manual_attention": manual,
        "resolved": resolved,
    }

    out = ROOT / "recovery_plan.json"
    write_json_atomic(out, plan)

    print(json.dumps(plan, indent=2, ensure_ascii=False))
    if actions:
        log(f"watchdog: {len(actions)} job(s) need recovery")
        return 1
    if manual:
        log_err("watchdog: recovery budget exhausted or publication uncertain; manual attention required: "
                + ", ".join(m["job_id"] for m in manual))
        return 2
    if resolved:
        log("watchdog: all clear (" + ", ".join(f"{r['job_id']}: {r['reason']}" for r in resolved) + ")")
        return 0
    log("watchdog: all clear")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="main.py",
        description="ALP daily current-affairs pipeline orchestrator",
    )
    p.add_argument("--job-type", "--type", dest="type", default="daily",
                   choices=sorted(STAGES_BY_TYPE), help="job type (default: daily)")
    p.add_argument("--date", default=None, metavar="YYYY-MM-DD",
                   help="authoritative job date for backfills; defaults to today UTC")
    p.add_argument("--watchdog", action="store_true",
                   help="scan job state for stuck/failed jobs and emit recovery plan")
    p.add_argument("--reset", action="store_true", help="restart this job from the first stage")
    p.add_argument("--stuck-hours", type=float, default=None, help="watchdog running-job age threshold")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.watchdog:
        return watchdog(args.stuck_hours)
    warn_missing_publish_credentials(args.type)
    try:
        with file_lock(JOBS_STATE_PATH.parent / "locks" / "pipeline.lock", blocking=False):
            if args.reset:
                job_id = job_context_env(args.type, args.date)["ALP_JOB_ID"]
                with file_lock(JOBS_STATE_PATH.parent / "locks" / "state.lock"):
                    state = load_jobs_state(strict=True)
                    state.pop(job_id, None)
                    save_jobs_state(state)
            return execute_job(args.type, args.date)
    except BlockingIOError:
        log_err("another pipeline process holds the run lock; no state changed")
        return 1



if __name__ == "__main__":
    raise SystemExit(main())
