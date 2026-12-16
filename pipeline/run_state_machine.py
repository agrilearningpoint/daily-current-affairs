# -*- coding: utf-8 -*-
"""Persistent Daily Run State Machine, Lease Recovery, and IST Cutoff Guards.

Separates generation (01:00-06:00 IST) from delivery (06:00-07:00 IST) while
preserving backward compatibility with legacy `state/jobs.json` status fields
(`running`, `awaiting_stage`, `awaiting_publish`, `failed`, `success`).
"""

from __future__ import annotations

from datetime import date, datetime, time as dt_time, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import socket
from typing import Any, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

from pipeline.persistence import file_lock, write_json_atomic

IST = ZoneInfo("Asia/Kolkata")

# Canonical lifecycle states required for deterministic orchestration
LIFECYCLE_STATES: Tuple[str, ...] = (
    "SCHEDULED",
    "FETCHING",
    "PROCESSING",
    "EDITORIAL_QA",
    "MCQ_GENERATION",
    "PDF_RENDERING",
    "PDF_QA",
    "READY_FOR_DELIVERY",
    "DELIVERING",
    "DELIVERED",
    "MISSED_DELIVERY_WINDOW",
    "FAILED",
    "MANUAL_REVIEW_REQUIRED",
)

TERMINAL_STATES = frozenset({"DELIVERED", "MISSED_DELIVERY_WINDOW", "MANUAL_REVIEW_REQUIRED"})

# Stage-to-lifecycle mapping for all daily stages
STAGE_TO_LIFECYCLE: Dict[str, str] = {
    "00_model_orchestrator": "FETCHING",
    "01_source_fetch": "FETCHING",
    "04_fact_verification": "PROCESSING",
    "05_deduplication": "PROCESSING",
    "06_news_importance": "PROCESSING",
    "07_student_domain_relevance": "PROCESSING",
    "10_final_news_selection": "PROCESSING",
    "10b_article_fetch": "PROCESSING",
    "11_importance_memory": "PROCESSING",
    "12_content_editor": "EDITORIAL_QA",
    "16_mcq_generator": "MCQ_GENERATION",
    "17_mcq_validator": "MCQ_GENERATION",
    "17b_auto_sections": "MCQ_GENERATION",
    "17c_static_gk_validator": "MCQ_GENERATION",
    "18_pdf_design": "PDF_RENDERING",
    "19_pdf_qa": "PDF_QA",
    "22_telegram_publisher": "DELIVERING",
    "23_telegram_pin_verifier": "DELIVERING",
    "24_final_health_audit": "DELIVERED",
}

ALLOWED_TRANSITIONS: Dict[str, frozenset[str]] = {
    "SCHEDULED": frozenset({"FETCHING", "MISSED_DELIVERY_WINDOW", "FAILED", "MANUAL_REVIEW_REQUIRED"}),
    "FETCHING": frozenset({"FETCHING", "PROCESSING", "MISSED_DELIVERY_WINDOW", "FAILED", "MANUAL_REVIEW_REQUIRED"}),
    "PROCESSING": frozenset({"PROCESSING", "EDITORIAL_QA", "MISSED_DELIVERY_WINDOW", "FAILED", "MANUAL_REVIEW_REQUIRED"}),
    "EDITORIAL_QA": frozenset({"EDITORIAL_QA", "MCQ_GENERATION", "MISSED_DELIVERY_WINDOW", "FAILED", "MANUAL_REVIEW_REQUIRED"}),
    "MCQ_GENERATION": frozenset({"MCQ_GENERATION", "EDITORIAL_QA", "PDF_RENDERING", "MISSED_DELIVERY_WINDOW", "FAILED", "MANUAL_REVIEW_REQUIRED"}),
    "PDF_RENDERING": frozenset({"PDF_RENDERING", "PDF_QA", "MISSED_DELIVERY_WINDOW", "FAILED", "MANUAL_REVIEW_REQUIRED"}),
    "PDF_QA": frozenset({"PDF_QA", "EDITORIAL_QA", "MCQ_GENERATION", "PDF_RENDERING", "READY_FOR_DELIVERY", "DELIVERING", "MISSED_DELIVERY_WINDOW", "FAILED", "MANUAL_REVIEW_REQUIRED"}),
    "READY_FOR_DELIVERY": frozenset({"READY_FOR_DELIVERY", "DELIVERING", "FETCHING", "MISSED_DELIVERY_WINDOW", "FAILED", "MANUAL_REVIEW_REQUIRED"}),
    "DELIVERING": frozenset({"DELIVERING", "DELIVERED", "MISSED_DELIVERY_WINDOW", "FAILED", "MANUAL_REVIEW_REQUIRED"}),
    "DELIVERED": frozenset({"DELIVERED", "FETCHING", "MANUAL_REVIEW_REQUIRED"}),
    "MISSED_DELIVERY_WINDOW": frozenset({"MISSED_DELIVERY_WINDOW", "MANUAL_REVIEW_REQUIRED", "SCHEDULED", "FETCHING"}),
    "FAILED": frozenset({"SCHEDULED", "FETCHING", "PROCESSING", "EDITORIAL_QA", "MCQ_GENERATION", "PDF_RENDERING", "PDF_QA", "READY_FOR_DELIVERY", "DELIVERING", "MISSED_DELIVERY_WINDOW", "MANUAL_REVIEW_REQUIRED"}),
    "MANUAL_REVIEW_REQUIRED": frozenset({"MANUAL_REVIEW_REQUIRED", "SCHEDULED", "FETCHING"}),
}

_HISTORY_LIMIT = 40


def parse_hhmm(raw: Optional[str], default: Tuple[int, int]) -> dt_time:
    val = (raw or "").strip()
    if not val:
        return dt_time(*default)
    try:
        hh, mm = val.split(":", 1)
        return dt_time(int(hh), int(mm))
    except (ValueError, TypeError):
        return dt_time(*default)


def ist_datetime_for(edition_date: str, hhmm: str, default: Tuple[int, int]) -> datetime:
    day = date.fromisoformat(edition_date)
    return datetime.combine(day, parse_hhmm(hhmm, default), tzinfo=IST)


def delivery_window_status(
    edition_date: str,
    *,
    now: Optional[datetime] = None,
    not_before_hhmm: Optional[str] = None,
    not_after_hhmm: Optional[str] = None,
) -> Tuple[bool, str]:
    """Check strict delivery window: 06:00:00 IST <= cur < 07:00:00 IST.

    Returns ``(allowed, reason)`` where ``reason`` is one of:
      - ``"in_window"``      : inside ``[06:00:00, 07:00:00)`` on ``edition_date`` (IST)
      - ``"before_window"``  : strictly before ``06:00:00`` IST
      - ``"missed_window"``  : at or after ``07:00:00`` IST (including next-day dates)
    """
    if not_before_hhmm is None:
        not_before_hhmm = os.getenv("ALP_PUBLISH_NOT_BEFORE", "06:00")
    if not_after_hhmm is None:
        not_after_hhmm = os.getenv("ALP_PUBLISH_NOT_AFTER", "07:00")
    start = ist_datetime_for(edition_date, not_before_hhmm, (6, 0))
    end = ist_datetime_for(edition_date, not_after_hhmm, (7, 0))
    cur = (now or datetime.now(IST)).astimezone(IST)
    if cur < start:
        return False, "before_window"
    if cur >= end:
        return False, "missed_window"
    return True, "in_window"


def is_delivery_window_open(
    edition_date: str,
    *,
    now: Optional[datetime] = None,
    not_before_hhmm: Optional[str] = None,
    not_after_hhmm: Optional[str] = None,
) -> bool:
    """Return True iff 06:00:00 IST <= current IST time < 07:00:00 IST for edition_date."""
    allowed, _ = delivery_window_status(
        edition_date,
        now=now,
        not_before_hhmm=not_before_hhmm,
        not_after_hhmm=not_after_hhmm,
    )
    return allowed


def is_generation_cutoff_passed(
    edition_date: str,
    *,
    now: Optional[datetime] = None,
    cutoff_hhmm: Optional[str] = None,
) -> bool:
    """Return True when wall clock (IST) is strictly past the edition's generation cutoff (06:00 IST)."""
    if cutoff_hhmm is None:
        cutoff_hhmm = os.getenv("ALP_GENERATION_CUTOFF", os.getenv("ALP_DAILY_CUTOFF", "06:00"))
    cutoff = ist_datetime_for(edition_date, cutoff_hhmm, (6, 0))
    cur = (now or datetime.now(IST)).astimezone(IST)
    return cur >= cutoff


def deterministic_run_id(job_id: str, edition_date: str, run_attempt: int = 1) -> str:
    """Stable run key tying edition date, job_id, and attempt together."""
    digest = hashlib.sha256(f"{job_id}|{edition_date}|{int(run_attempt)}".encode("utf-8")).hexdigest()[:12]
    return f"{job_id}--a{int(run_attempt)}--{digest}"


def deterministic_artifact_id(job_id: str, pdf_sha256: str = "") -> str:
    """Deterministic artifact identifier bound to job_id and optional PDF digest."""
    if pdf_sha256:
        return f"art-{job_id}-{pdf_sha256[:12]}"
    return f"art-{job_id}-pending"


def lifecycle_for_stage(stage_name: str, *, fallback: str = "PROCESSING") -> str:
    return STAGE_TO_LIFECYCLE.get(stage_name, fallback)


def infer_lifecycle(entry: Dict[str, Any]) -> str:
    """Infer canonical lifecycle state for legacy or current state/jobs.json entries."""
    explicit = entry.get("lifecycle_state")
    if isinstance(explicit, str) and explicit in LIFECYCLE_STATES:
        return explicit
    status = str(entry.get("status") or "").lower()
    if entry.get("missed_delivery_window"):
        return "MISSED_DELIVERY_WINDOW"
    if entry.get("recovery_blocked"):
        return "MANUAL_REVIEW_REQUIRED"
    if status == "success":
        return "DELIVERED"
    if status == "awaiting_publish":
        return "READY_FOR_DELIVERY"
    if status == "failed":
        return "FAILED"
    last_stage = str(entry.get("last_success_stage") or "")
    if last_stage:
        if last_stage == "19_pdf_qa":
            return "READY_FOR_DELIVERY"
        return lifecycle_for_stage(last_stage, fallback="PROCESSING")
    if status == "running":
        return "FETCHING"
    return "SCHEDULED"


def mark_missed_delivery_window(
    entry: Dict[str, Any],
    *,
    reason: str = "missed 06:00-07:00 IST delivery window",
    run_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Record terminal MISSED_DELIVERY_WINDOW state so delayed runners never auto-deliver later."""
    cur_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    entry["missed_delivery_window"] = True
    entry["missed_delivery_at"] = cur_utc.isoformat()
    entry["status"] = "failed"
    entry["error"] = reason
    entry["updated_at"] = cur_utc.isoformat()
    return record_lifecycle_transition(
        entry,
        "MISSED_DELIVERY_WINDOW",
        reason=reason,
        run_id=run_id,
        now=cur_utc,
        strict=False,
    )


def validate_transition(prev_state: Optional[str], next_state: str, *, strict: bool = False) -> bool:
    if next_state not in LIFECYCLE_STATES:
        if strict:
            raise ValueError(f"Unknown lifecycle state: {next_state!r}")
        return False
    if not prev_state or prev_state not in LIFECYCLE_STATES:
        return True
    ok = next_state in ALLOWED_TRANSITIONS.get(prev_state, frozenset())
    if not ok and strict:
        raise ValueError(f"Illegal lifecycle transition: {prev_state} -> {next_state}")
    return ok


def record_lifecycle_transition(
    entry: Dict[str, Any],
    next_state: str,
    *,
    reason: str = "",
    run_id: Optional[str] = None,
    now: Optional[datetime] = None,
    strict: bool = False,
) -> Dict[str, Any]:
    """Advance entry['lifecycle_state'] safely and append to bounded state_history."""
    prev_state = infer_lifecycle(entry) if entry.get("lifecycle_state") or entry.get("status") else None
    if not validate_transition(prev_state, next_state, strict=strict):
        # Allow recovery transitions while still recording unexpected jumps
        if strict:
            raise ValueError(f"Illegal transition {prev_state} -> {next_state}")
    ts = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    entry["lifecycle_state"] = next_state
    hist = list(entry.get("state_history") or [])
    if prev_state != next_state or reason:
        hist.append({
            "from": prev_state,
            "to": next_state,
            "at": ts,
            "run_id": run_id or os.getenv("GITHUB_RUN_ID") or entry.get("deterministic_run_id") or "",
            "reason": str(reason or "")[:200],
        })
    entry["state_history"] = hist[-_HISTORY_LIMIT:]
    return entry


# ---------------------------------------------------------------------------
# Stale-lock lease management (crash-safe cross-run recovery)
# ---------------------------------------------------------------------------

def _lease_path(root: Path, job_id: str) -> Path:
    return Path(root) / "state" / "locks" / f"{job_id}.lease.json"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def acquire_run_lease(
    root: Path,
    job_id: str,
    *,
    owner_run_id: Optional[str] = None,
    ttl_seconds: int = 2700,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Acquire or reclaim a persistent lease for `job_id`.

    If an existing lease is active (not expired and process alive on the same
    host with a different owner_run_id), raises BlockingIOError.
    If an existing lease is stale (expired TTL or dead local PID), reclaims it
    atomically and marks `reclaimed_from` in the returned lease record.
    """
    cur = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    owner = str(owner_run_id or os.getenv("GITHUB_RUN_ID") or f"local-{os.getpid()}")
    host = socket.gethostname()
    pid = os.getpid()
    lp = _lease_path(root, job_id)
    lp.parent.mkdir(parents=True, exist_ok=True)
    lock_guard = lp.parent / f"{job_id}.lease.lock"

    with file_lock(lock_guard):
        reclaimed_from = None
        if lp.is_file():
            try:
                existing = json.loads(lp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                existing = None
            if isinstance(existing, dict):
                ex_owner = str(existing.get("owner_run_id") or "")
                ex_hb_raw = existing.get("heartbeat_at") or existing.get("acquired_at") or ""
                ex_ttl = int(existing.get("ttl_seconds") or ttl_seconds)
                ex_host = str(existing.get("host") or "")
                ex_pid = int(existing.get("owner_pid") or 0)
                expired = True
                try:
                    ex_hb = datetime.fromisoformat(str(ex_hb_raw).replace("Z", "+00:00"))
                    if ex_hb.tzinfo is None:
                        ex_hb = ex_hb.replace(tzinfo=timezone.utc)
                    expired = cur >= (ex_hb + timedelta(seconds=ex_ttl))
                except ValueError:
                    expired = True
                same_host_dead = (ex_host == host and ex_pid > 0 and not _pid_alive(ex_pid))
                if ex_owner == owner:
                    reclaimed_from = None
                elif not expired and not same_host_dead:
                    raise BlockingIOError(
                        f"active run lease held by {ex_owner} (host={ex_host}, pid={ex_pid})"
                    )
                else:
                    reclaimed_from = {
                        "owner_run_id": ex_owner,
                        "expired": expired,
                        "same_host_dead": same_host_dead,
                        "previous_heartbeat": ex_hb_raw,
                    }

        lease = {
            "job_id": job_id,
            "owner_run_id": owner,
            "owner_pid": pid,
            "host": host,
            "acquired_at": cur.isoformat(),
            "heartbeat_at": cur.isoformat(),
            "ttl_seconds": int(ttl_seconds),
            "expires_at": (cur + timedelta(seconds=int(ttl_seconds))).isoformat(),
            "reclaimed_from": reclaimed_from,
        }
        write_json_atomic(lp, lease)
        return lease


def heartbeat_run_lease(
    root: Path,
    job_id: str,
    *,
    owner_run_id: Optional[str] = None,
    ttl_seconds: Optional[int] = None,
    now: Optional[datetime] = None,
) -> Optional[Dict[str, Any]]:
    lp = _lease_path(root, job_id)
    if not lp.is_file():
        return None
    cur = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    lock_guard = lp.parent / f"{job_id}.lease.lock"
    with file_lock(lock_guard):
        try:
            lease = json.loads(lp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(lease, dict):
            return None
        if owner_run_id and lease.get("owner_run_id") != owner_run_id:
            return None
        ttl = int(ttl_seconds or lease.get("ttl_seconds") or 2700)
        lease["heartbeat_at"] = cur.isoformat()
        lease["ttl_seconds"] = ttl
        lease["expires_at"] = (cur + timedelta(seconds=ttl)).isoformat()
        write_json_atomic(lp, lease)
        return lease


def release_run_lease(root: Path, job_id: str, *, owner_run_id: Optional[str] = None) -> bool:
    lp = _lease_path(root, job_id)
    if not lp.is_file():
        return False
    lock_guard = lp.parent / f"{job_id}.lease.lock"
    with file_lock(lock_guard):
        try:
            lease = json.loads(lp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            lp.unlink(missing_ok=True)
            return True
        if owner_run_id and isinstance(lease, dict) and lease.get("owner_run_id") != owner_run_id:
            return False
        lp.unlink(missing_ok=True)
        return True
