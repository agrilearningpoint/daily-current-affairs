#!/usr/bin/env python3
"""Separated Lightweight Telegram Delivery Runner (06:00-07:00 IST window).

Delivers an already-generated, QA-verified, SHA-approved daily PDF without
re-running collection, AI editing, MCQ generation, or PDF rendering.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from main import (  # noqa: E402
    JOBS_STATE_PATH,
    job_context_env,
    load_jobs_state,
    log,
    log_err,
    run_stage,
    save_jobs_state,
    update_job,
)
from pipeline.checkpoints import capture  # noqa: E402
from pipeline.persistence import file_lock  # noqa: E402
from pipeline.publication import (  # noqa: E402
    publication_issues,
    records_at,
    resolve_publish_hold,
)
from pipeline.run_state_machine import (  # noqa: E402
    acquire_run_lease,
    is_delivery_window_open,
    release_run_lease,
)

IST = ZoneInfo("Asia/Kolkata")


def _verify_release_bundle(root: Path, job_id: str) -> tuple[bool, str, str]:
    """Verify PDF + QA + signed release approval exist and match by SHA-256."""
    pdf_path = root / "output" / f"{job_id}.pdf"
    qa_path = root / "logs" / "qa" / f"{job_id}_qa.json"
    rel_path = root / "logs" / "qa" / f"{job_id}_release_approval.json"
    if not pdf_path.is_file():
        return False, "", f"missing PDF at {pdf_path}"
    if not qa_path.is_file():
        return False, "", f"missing QA report at {qa_path}"
    try:
        pdf_sha = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
        qa = json.loads(qa_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return False, "", f"unreadable PDF/QA: {exc}"

    if qa.get("passed") is not True or qa.get("job_id") != job_id or qa.get("file_sha256") != pdf_sha:
        return False, pdf_sha, "QA gate rejected or PDF SHA-256 mismatch"

    app = qa.get("release_approval")
    if rel_path.is_file():
        try:
            rel_data = json.loads(rel_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False, pdf_sha, "release approval file unreadable"
        if rel_data.get("job_id") != job_id or rel_data.get("file_sha256") != pdf_sha:
            return False, pdf_sha, "release approval SHA-256 mismatch"
        if not app:
            app = rel_data

    if not isinstance(app, dict) or app.get("approved") is not True:
        return False, pdf_sha, "release approval missing or not approved"
    expected_sig = hashlib.sha256(
        f"alp-release-v1|{job_id}|{pdf_sha}|{bool(qa.get('passed'))}|{bool(app.get('visual_passed', True))}".encode("utf-8")
    ).hexdigest()
    if app.get("signature") != expected_sig:
        return False, pdf_sha, "release approval signature mismatch"
    return True, pdf_sha, "ok"


def _has_uncertain_ledger(root: Path, job_id: str, chat_id: str) -> bool:
    try:
        records = records_at(root / "state" / "published_events.json")
    except (OSError, ValueError):
        return True
    allow_rev = os.getenv("ALP_ALLOW_EDITION_REVISION", "0") == "1"
    for rec in records.values():
        if rec.get("job_id") != job_id:
            continue
        if chat_id and str(rec.get("chat_id")) != str(chat_id):
            continue
        st = rec.get("status")
        if st in {"sending", "uncertain"}:
            return True
        if st == "blocked_revision" and not allow_rev:
            return True
    return False


def deliver_edition(edition_date: str | None = None, *, now: datetime | None = None) -> int:
    ctx = job_context_env("daily", edition_date)
    job_id = ctx["ALP_JOB_ID"]
    ed_date = ctx["ALP_JOB_DATE"]
    root = JOBS_STATE_PATH.parent.parent

    hold_active, hold_error = resolve_publish_hold()
    if hold_error or hold_active:
        log_err(f"delivery blocked for '{job_id}': {hold_error or 'ALP_HOLD_PUBLISH=1'}")
        return 1

    if os.getenv("DRY_RUN", "0") != "1" and not is_delivery_window_open(ed_date, now=now):
        log(f"delivery skipped for '{job_id}': before 06:00 IST delivery window")
        return 0

    state = load_jobs_state(strict=False)
    entry = state.get(job_id) or {}
    if not entry:
        log_err(f"delivery skipped/failed for '{job_id}': no generated edition in state/jobs.json")
        return 1

    if entry.get("recovery_blocked"):
        log_err(f"delivery refused for '{job_id}': recovery_blocked ({entry.get('recovery_blocked')})")
        return 1

    if entry.get("publish_hold") == "review" and os.getenv("ALP_ALLOW_RELEASE_FROM_HOLD", "0") != "1":
        log(f"delivery skipped for '{job_id}': held for human review (publish_hold=review)")
        return 0

    ok_bundle, pdf_sha, reason = _verify_release_bundle(root, job_id)
    if not ok_bundle:
        log_err(f"delivery blocked for '{job_id}': {reason}")
        update_job(job_id, status="failed", error=f"delivery_gate: {reason}",
                   lifecycle_state="FAILED", lifecycle_reason=reason, record_attempt=False)
        return 1

    chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
    if entry.get("status") == "success" and not entry.get("dry_run"):
        issues = publication_issues(root, job_id, pdf_sha, chat_id or None)
        if not issues:
            log(f"'{job_id}' already delivered and pin-verified (DELIVERED); skipping")
            return 0

    if _has_uncertain_ledger(root, job_id, chat_id):
        msg = "publication ledger has uncertain/sending/blocked_revision state; manual review required"
        log_err(f"delivery refused for '{job_id}': {msg}")
        with file_lock(JOBS_STATE_PATH.parent / "locks" / "state.lock"):
            st = load_jobs_state(strict=True)
            st.setdefault(job_id, {})["recovery_blocked"] = msg
            save_jobs_state(st)
        update_job(job_id, status="failed", error=msg,
                   lifecycle_state="MANUAL_REVIEW_REQUIRED", lifecycle_reason=msg,
                   record_attempt=False)
        return 1

    lease = acquire_run_lease(root, job_id)
    try:
        artifacts = dict(entry.get("artifacts") or {})
        if isinstance(entry.get("window"), dict) and entry["window"].get("start") and entry["window"].get("end"):
            ctx["ALP_WINDOW_START"] = entry["window"]["start"]
            ctx["ALP_WINDOW_END"] = entry["window"]["end"]
        update_job(job_id, status="running", pdf_sha256=pdf_sha,
                   lifecycle_state="DELIVERING", lifecycle_reason="separated_delivery_started",
                   record_attempt=False)

        delivery_stages = (
            ("22_telegram_publisher", "agents/22_telegram_publisher.py", True),
            ("23_telegram_pin_verifier", "agents/23_telegram_pin_verifier.py", True),
            ("24_final_health_audit", "agents/24_final_health_audit.py", True),
        )
        for st_name, st_script, critical in delivery_stages:
            ok, msg = run_stage(st_name, st_script, critical, extra_env=ctx)
            if not ok:
                is_uncertain = _has_uncertain_ledger(root, job_id, chat_id)
                lc = "MANUAL_REVIEW_REQUIRED" if is_uncertain else "FAILED"
                if is_uncertain:
                    with file_lock(JOBS_STATE_PATH.parent / "locks" / "state.lock"):
                        st = load_jobs_state(strict=True)
                        st.setdefault(job_id, {})["recovery_blocked"] = f"{st_name} uncertain outcome"
                        save_jobs_state(st)
                update_job(job_id, status="failed", error=f"{st_name}: {msg}",
                           lifecycle_state=lc, lifecycle_reason=f"{st_name} failed",
                           record_attempt=False)
                with file_lock(JOBS_STATE_PATH.parent / "locks" / "state.lock"):
                    st = load_jobs_state(strict=True)
                    st[job_id]["failed_stage"] = st_name
                    save_jobs_state(st)
                log_err(f"delivery failed at {st_name} for '{job_id}': {msg}")
                return 1
            try:
                artifacts = capture(root, job_id, st_name, artifacts)
            except (ValueError, OSError) as exc:
                log_err(f"delivery artifact capture warning at {st_name}: {exc}")
            update_job(job_id, status="running", last_stage=st_name, artifacts=artifacts,
                       lifecycle_state=("DELIVERED" if st_name == "24_final_health_audit" else "DELIVERING"),
                       record_attempt=False)

        with file_lock(JOBS_STATE_PATH.parent / "locks" / "state.lock"):
            st = load_jobs_state(strict=True)
            st[job_id].pop("publish_hold", None)
            st[job_id]["delivered_at"] = datetime.now(timezone.utc).isoformat()
            save_jobs_state(st)
        update_job(job_id, status="success", pdf_sha256=pdf_sha,
                   lifecycle_state="DELIVERED", lifecycle_reason="telegram_delivered_and_pin_verified",
                   record_attempt=False)
        log(f"delivery SUCCESS for '{job_id}' (DELIVERED)")
        return 0
    finally:
        release_run_lease(root, job_id, owner_run_id=lease.get("owner_run_id"))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Deliver QA-verified daily edition to Telegram (06:00-07:00 IST)")
    p.add_argument("--date", default=None, help="Edition date (YYYY-MM-DD, default today IST)")
    args = p.parse_args(argv)
    return deliver_edition(args.date)


if __name__ == "__main__":
    raise SystemExit(main())
