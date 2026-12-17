#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Owner-Authorized Controlled Recovery for MISSED_DELIVERY_WINDOW Daily Editions.

This module provides a narrowly scoped, auditable one-time recovery path for
daily editions that missed the ``[06:00, 07:00)`` IST delivery window and landed
in ``MISSED_DELIVERY_WINDOW`` without weakening or modifying the ordinary
``daily.yml`` / ``daily-deliver.yml`` schedule policy.

Safety invariants (all fail-closed):
  1. Requires explicit owner authorization confirmation, non-empty recovery
     reason, and non-empty approving owner identity.
  2. Permits recovery ONLY when the target edition is genuinely in
     ``MISSED_DELIVERY_WINDOW`` (and not ``MANUAL_REVIEW_REQUIRED`` or
     ``recovery_blocked`` or ``dry_run``).
  3. Requires the exact original PDF artifact (no regeneration) matching the
     recorded (and optional expected) SHA-256 and original ``checkpoint_run_id``.
  4. Requires original QA ``passed=true``, ``visual_qa.passed=true``, and live
     HMAC verification using ``ALP_RELEASE_SIGNING_SECRET``.
  5. Checks ``published_events.json``, ``published_jobs.json``, and
     ``pin_verification.json`` before sending; refuses uncertain states and
     never sends duplicates if already delivered and pin-verified.
  6. Atomically acquires a persistent run lease and records
     ``recovery_in_progress`` before invoking Telegram delivery/pin stages.
  7. Preserves original ``missed_delivery_window`` flag, ``missed_delivery_at``
     timestamp, and full ``state_history`` without falsifying history.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Any, Dict, Optional, Tuple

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
from pipeline.persistence import (  # noqa: E402
    file_lock,
    install_secret_log_filter,
    write_json_atomic,
)
from pipeline.publication import (  # noqa: E402
    PIN_LEDGER,
    PUBLICATION_LEDGER,
    positive_message_id,
    publication_issues,
    records_at,
)
from pipeline.release_signing import (  # noqa: E402
    canonical_qa_report_sha256,
    verify_release_hmac,
)
from pipeline.run_state_machine import (  # noqa: E402
    acquire_run_lease,
    record_lifecycle_transition,
    release_run_lease,
)
from pipeline.supervisor import verify_release_approval  # noqa: E402

install_secret_log_filter()


def _verify_original_bundle(
    root: Path,
    job_id: str,
    entry: Dict[str, Any],
    *,
    expected_run_id: str = "",
    expected_pdf_sha256: str = "",
) -> Tuple[bool, Dict[str, Any], str]:
    """Verify original PDF, QA report, visual QA, and live HMAC binding."""
    orig_run_id = str(entry.get("checkpoint_run_id") or entry.get("github_run_id") or "").strip()
    if not orig_run_id or not orig_run_id.isdigit():
        return False, {}, f"missing valid original checkpoint_run_id for '{job_id}'"
    if expected_run_id and orig_run_id != expected_run_id.strip():
        return False, {}, f"checkpoint_run_id mismatch: recorded={orig_run_id}, expected={expected_run_id}"

    pdf_path = root / "output" / f"{job_id}.pdf"
    qa_path = root / "logs" / "qa" / f"{job_id}_qa.json"
    rel_sup_path = root / "logs" / "qa" / f"{job_id}_release_approval.json"
    rel_qa_path = root / "logs" / "qa" / f"{job_id}_release.json"

    if not pdf_path.is_file():
        return False, {}, f"original PDF missing at {pdf_path}"
    if not qa_path.is_file():
        return False, {}, f"original QA report missing at {qa_path}"

    try:
        pdf_bytes = pdf_path.read_bytes()
        if not pdf_bytes.startswith(b"%PDF-"):
            return False, {}, "file is not a valid PDF"
        pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()
        qa_bytes = qa_path.read_bytes()
        qa_raw_sha = hashlib.sha256(qa_bytes).hexdigest()
        qa = json.loads(qa_bytes.decode("utf-8"))
    except (OSError, ValueError) as exc:
        return False, {}, f"unreadable PDF/QA bundle: {exc}"

    recorded_pdf_sha = str(entry.get("pdf_sha256") or "").strip()
    if recorded_pdf_sha and recorded_pdf_sha != pdf_sha:
        return False, {}, f"PDF SHA-256 mismatch vs state/jobs.json ({pdf_sha[:12]} != {recorded_pdf_sha[:12]})"
    if expected_pdf_sha256 and expected_pdf_sha256.strip().lower() != pdf_sha.lower():
        return False, {}, f"PDF SHA-256 mismatch vs expected ({pdf_sha[:12]} != {expected_pdf_sha256.strip()[:12]})"

    if qa.get("passed") is not True or qa.get("job_id") != job_id or qa.get("file_sha256") != pdf_sha:
        return False, {}, "QA report failed, wrong job_id, or file_sha256 mismatch"

    visual_qa = qa.get("visual_qa")
    if not isinstance(visual_qa, dict) or visual_qa.get("passed") is not True:
        return False, {}, "visual QA missing or did not pass"

    expected_qa_sha = canonical_qa_report_sha256(qa)
    app = qa.get("release_approval")
    if not isinstance(app, dict) and rel_qa_path.is_file():
        try:
            rel_qa = json.loads(rel_qa_path.read_text(encoding="utf-8"))
            if rel_qa.get("job_id") == job_id and rel_qa.get("file_sha256") == pdf_sha:
                app = rel_qa
        except (OSError, ValueError):
            return False, {}, "release approval file unreadable"

    if not isinstance(app, dict) or app.get("approved") is not True:
        return False, {}, "release approval missing or not approved"
    if app.get("visual_passed") is not True:
        return False, {}, "release approval visual_passed is not true"

    recorded_qa_sha = str(app.get("qa_report_sha256") or qa.get("qa_report_sha256") or "")
    if recorded_qa_sha != expected_qa_sha:
        return False, {}, "canonical QA report SHA-256 mismatch"

    ok_hmac, hmac_err = verify_release_hmac(
        app.get("signature"),
        job_id,
        pdf_sha,
        expected_qa_sha,
        bool(qa.get("passed")),
        bool(app.get("visual_passed", True)),
    )
    if not ok_hmac:
        return False, {}, f"live HMAC verification failed: {hmac_err}"

    if rel_sup_path.is_file():
        ok_sup, sup_err = verify_release_approval(
            root,
            job_id,
            pdf_sha,
            qa_raw_sha,
            require_approval_file=True,
        )
        if not ok_sup:
            return False, {}, f"supervisor release approval verification failed: {sup_err}"

    return True, {
        "original_run_id": orig_run_id,
        "pdf_sha256": pdf_sha,
        "qa_raw_sha256": qa_raw_sha,
        "qa_canonical_sha256": expected_qa_sha,
        "visual_qa_passed": True,
        "hmac_verified": True,
    }, "ok"


def _inspect_ledgers(root: Path, job_id: str, pdf_sha: str, chat_id: str) -> Tuple[str, Dict[str, Any]]:
    """Inspect all delivery and pin ledgers before sending.

    Returns ``(state, details)`` where ``state`` is one of:
      - ``"clear"``              : safe to proceed with one-time recovery send
      - ``"already_delivered"``  : live delivery + verified pin already exist
      - ``"blocked"``            : uncertain / conflicting / unreadable ledger
    """
    try:
        pub_records = records_at(root / "state" / PUBLICATION_LEDGER)
        pin_records = records_at(root / "state" / PIN_LEDGER)
    except (OSError, ValueError) as exc:
        return "blocked", {"reason": f"unreadable publication/pin ledger: {exc}"}

    pj_path = root / "state" / "published_jobs.json"
    pj_entry: Optional[Dict[str, Any]] = None
    if pj_path.is_file():
        try:
            pj_raw = json.loads(pj_path.read_text(encoding="utf-8"))
            if not isinstance(pj_raw, dict):
                return "blocked", {"reason": "published_jobs.json is not a JSON object"}
            cand = pj_raw.get(job_id)
            if cand is not None:
                if not isinstance(cand, dict):
                    return "blocked", {"reason": f"invalid published_jobs entry for {job_id}"}
                pj_entry = cand
        except (OSError, ValueError) as exc:
            return "blocked", {"reason": f"unreadable published_jobs.json: {exc}"}

    for rec in pub_records.values():
        if rec.get("job_id") != job_id:
            continue
        if chat_id and str(rec.get("chat_id")) != str(chat_id):
            continue
        st = rec.get("status")
        if st in {"sending", "uncertain", "blocked_revision"}:
            return "blocked", {"reason": f"publication ledger has {st} state for {job_id}"}

    live_matches = [
        rec for rec in pub_records.values()
        if rec.get("job_id") == job_id
        and rec.get("status") == "success"
        and not rec.get("dry_run")
        and positive_message_id(rec.get("message_id"))
        and (not chat_id or str(rec.get("chat_id")) == str(chat_id))
    ]
    if live_matches:
        issues = publication_issues(root, job_id, pdf_sha, chat_id or None)
        if not issues:
            rec = live_matches[-1]
            return "already_delivered", {
                "message_id": rec.get("message_id"),
                "chat_id": rec.get("chat_id"),
                "file_sha256": rec.get("file_sha256"),
            }
        return "blocked", {"reason": f"partial/mismatched live publication receipt: {'; '.join(issues)}"}

    if pj_entry is not None:
        return "blocked", {"reason": f"published_jobs.json already records {job_id} without matching verified pin"}

    return "clear", {}


def _extract_delivery_receipts(root: Path, job_id: str, pdf_sha: str, chat_id: str) -> Tuple[Optional[int], Optional[int], str]:
    pub_records = records_at(root / "state" / PUBLICATION_LEDGER)
    pin_records = records_at(root / "state" / PIN_LEDGER)
    msg_id: Optional[int] = None
    pin_id: Optional[int] = None
    dest_chat = chat_id
    for rec in pub_records.values():
        if (
            rec.get("job_id") == job_id
            and rec.get("status") == "success"
            and not rec.get("dry_run")
            and rec.get("file_sha256") == pdf_sha
            and positive_message_id(rec.get("message_id"))
            and (not chat_id or str(rec.get("chat_id")) == str(chat_id))
        ):
            msg_id = int(rec["message_id"])
            dest_chat = str(rec.get("chat_id") or chat_id)
    if msg_id is not None:
        for pin in pin_records.values():
            if (
                pin.get("job_id") == job_id
                and pin.get("status") == "verified"
                and not pin.get("dry_run")
                and pin.get("message_id") == msg_id
                and positive_message_id(pin.get("pinned_message_id"))
                and str(pin.get("chat_id")) == dest_chat
            ):
                pin_id = int(pin["pinned_message_id"])
    return msg_id, pin_id, dest_chat


def recover_missed_delivery(
    edition_date: str,
    *,
    recovery_reason: str,
    approving_owner: str,
    owner_authorized: bool,
    expected_run_id: str = "",
    expected_pdf_sha256: str = "",
    github_actor: str = "",
    root: Optional[Path] = None,
) -> int:
    """Execute owner-authorized one-time recovery for a MISSED_DELIVERY_WINDOW edition."""
    base_root = Path(root) if root is not None else JOBS_STATE_PATH.parent.parent
    reason_clean = (recovery_reason or "").strip()
    owner_clean = (approving_owner or "").strip()
    if not owner_authorized:
        log_err("missed-edition recovery refused: owner_authorized is not confirmed")
        return 1
    if len(reason_clean) < 6:
        log_err("missed-edition recovery refused: recovery_reason must be descriptive")
        return 1
    if len(owner_clean) < 2:
        log_err("missed-edition recovery refused: approving_owner is required")
        return 1
    if os.getenv("DRY_RUN", "0") == "1":
        log_err("missed-edition recovery refused under DRY_RUN=1")
        return 1

    ctx = job_context_env("daily", edition_date)
    job_id = ctx["ALP_JOB_ID"]

    state = load_jobs_state(strict=True)
    entry = state.get(job_id)
    if not isinstance(entry, dict):
        log_err(f"missed-edition recovery refused for '{job_id}': no entry in state/jobs.json")
        return 1
    if entry.get("dry_run"):
        log_err(f"missed-edition recovery refused for '{job_id}': original run was dry_run")
        return 1
    if entry.get("recovery_blocked") or entry.get("lifecycle_state") == "MANUAL_REVIEW_REQUIRED":
        log_err(f"missed-edition recovery refused for '{job_id}': manual review / recovery_blocked active")
        return 1
    if entry.get("recovery_in_progress"):
        log_err(f"missed-edition recovery refused for '{job_id}': recovery_in_progress already set")
        return 1
    if entry.get("lifecycle_state") != "MISSED_DELIVERY_WINDOW" or not entry.get("missed_delivery_window"):
        log_err(
            f"missed-edition recovery refused for '{job_id}': edition lifecycle_state is "
            f"{entry.get('lifecycle_state')!r} (requires MISSED_DELIVERY_WINDOW)"
        )
        return 1

    ok_bundle, bundle_meta, bundle_err = _verify_original_bundle(
        base_root,
        job_id,
        entry,
        expected_run_id=expected_run_id,
        expected_pdf_sha256=expected_pdf_sha256,
    )
    if not ok_bundle:
        log_err(f"missed-edition recovery blocked for '{job_id}': {bundle_err}")
        return 1

    pdf_sha = bundle_meta["pdf_sha256"]
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not os.getenv("TELEGRAM_BOT_TOKEN", "").strip() or not chat_id:
        log_err(f"missed-edition recovery blocked for '{job_id}': TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID missing")
        return 1

    ledger_status, ledger_info = _inspect_ledgers(base_root, job_id, pdf_sha, chat_id)
    if ledger_status == "already_delivered":
        log(f"'{job_id}' already delivered and pin-verified (message_id={ledger_info.get('message_id')}); no duplicate send")
        return 0
    if ledger_status != "clear":
        msg = str(ledger_info.get("reason") or "ledger check blocked")
        log_err(f"missed-edition recovery blocked for '{job_id}': {msg}")
        with file_lock(JOBS_STATE_PATH.parent / "locks" / "state.lock"):
            st = load_jobs_state(strict=True)
            st_e = st.setdefault(job_id, {})
            st_e["recovery_blocked"] = msg
            record_lifecycle_transition(st_e, "MANUAL_REVIEW_REQUIRED", reason=msg, strict=False)
            save_jobs_state(st)
        return 1

    lease = acquire_run_lease(base_root, job_id)
    orig_missed_at = entry.get("missed_delivery_at")
    started_at = datetime.now(timezone.utc).isoformat()
    recovery_record: Dict[str, Any] = {
        "status": "in_progress",
        "recovery_reason": reason_clean,
        "approving_owner": owner_clean,
        "github_actor": github_actor or os.getenv("GITHUB_ACTOR", ""),
        "recovery_workflow_run_id": os.getenv("GITHUB_RUN_ID", ""),
        "original_run_id": bundle_meta["original_run_id"],
        "pdf_sha256": pdf_sha,
        "qa_raw_sha256": bundle_meta["qa_raw_sha256"],
        "qa_canonical_sha256": bundle_meta["qa_canonical_sha256"],
        "visual_qa_passed": True,
        "hmac_verified": True,
        "original_missed_delivery_window": True,
        "original_missed_delivery_at": orig_missed_at,
        "started_at": started_at,
    }

    try:
        # Atomically record recovery-in-progress state BEFORE calling Telegram while
        # preserving original missed-window audit fields & history.
        with file_lock(JOBS_STATE_PATH.parent / "locks" / "state.lock"):
            st = load_jobs_state(strict=True)
            st_e = st[job_id]
            if st_e.get("recovery_in_progress"):
                log_err(f"concurrent recovery detected for '{job_id}'; aborting")
                return 1
            st_e["recovery_in_progress"] = True
            st_e["missed_delivery_window"] = True
            if orig_missed_at:
                st_e["missed_delivery_at"] = orig_missed_at
            st_e["missed_window_recovery"] = dict(recovery_record)
            st_e["status"] = "running"
            st_e["updated_at"] = started_at
            record_lifecycle_transition(
                st_e,
                "DELIVERING",
                reason=f"owner_authorized_missed_window_recovery:{reason_clean}",
                run_id=os.getenv("GITHUB_RUN_ID") or None,
                strict=False,
            )
            save_jobs_state(st)

        artifacts = dict(entry.get("artifacts") or {})
        if isinstance(entry.get("window"), dict) and entry["window"].get("start") and entry["window"].get("end"):
            ctx["ALP_WINDOW_START"] = entry["window"]["start"]
            ctx["ALP_WINDOW_END"] = entry["window"]["end"]
        ctx["ALP_HOLD_PUBLISH"] = "0"
        ctx["ALP_ALLOW_EDITION_REVISION"] = "0"
        ctx["DRY_RUN"] = "0"

        stages = (
            ("22_telegram_publisher", "agents/22_telegram_publisher.py", True),
            ("23_telegram_pin_verifier", "agents/23_telegram_pin_verifier.py", True),
            ("24_final_health_audit", "agents/24_final_health_audit.py", True),
        )
        for st_name, st_script, critical in stages:
            ok, msg = run_stage(st_name, st_script, critical, extra_env=ctx)
            if not ok:
                post_status, post_info = _inspect_ledgers(base_root, job_id, pdf_sha, chat_id)
                uncertain = post_status == "blocked"
                with file_lock(JOBS_STATE_PATH.parent / "locks" / "state.lock"):
                    st = load_jobs_state(strict=True)
                    st_e = st[job_id]
                    st_e.pop("recovery_in_progress", None)
                    st_e["missed_delivery_window"] = True
                    if orig_missed_at:
                        st_e["missed_delivery_at"] = orig_missed_at
                    st_e["missed_window_recovery"]["status"] = "blocked_uncertain" if uncertain else "failed"
                    st_e["missed_window_recovery"]["failed_stage"] = st_name
                    st_e["missed_window_recovery"]["error"] = str(msg)[:500]
                    st_e["missed_window_recovery"]["finished_at"] = datetime.now(timezone.utc).isoformat()
                    if uncertain:
                        st_e["recovery_blocked"] = f"missed-window recovery {st_name} uncertain outcome"
                    st_e["status"] = "failed"
                    st_e["failed_stage"] = st_name
                    st_e["error"] = f"{st_name}: {msg}"
                    record_lifecycle_transition(
                        st_e,
                        "MANUAL_REVIEW_REQUIRED" if uncertain else "FAILED",
                        reason=f"recovery_{st_name}_failed",
                        run_id=os.getenv("GITHUB_RUN_ID") or None,
                        strict=False,
                    )
                    save_jobs_state(st)
                log_err(f"missed-edition recovery failed at {st_name} for '{job_id}': {msg}")
                return 1
            try:
                artifacts = capture(base_root, job_id, st_name, artifacts)
            except (ValueError, OSError) as exc:
                log_err(f"recovery artifact capture warning at {st_name}: {exc}")
            with file_lock(JOBS_STATE_PATH.parent / "locks" / "state.lock"):
                st = load_jobs_state(strict=True)
                st_e = st[job_id]
                st_e["last_success_stage"] = st_name
                st_e["artifacts"] = artifacts
                st_e["updated_at"] = datetime.now(timezone.utc).isoformat()
                save_jobs_state(st)

        issues = publication_issues(base_root, job_id, pdf_sha, chat_id or None)
        if issues:
            raise RuntimeError(f"post-delivery verification failed: {'; '.join(issues)}")

        msg_id, pin_id, dest_chat = _extract_delivery_receipts(base_root, job_id, pdf_sha, chat_id)
        if not positive_message_id(msg_id) or not positive_message_id(pin_id):
            raise RuntimeError("missing verified Telegram message_id or pinned_message_id")

        delivered_at = datetime.now(timezone.utc).isoformat()
        recovery_record.update({
            "status": "completed",
            "delivered_at": delivered_at,
            "chat_id": dest_chat,
            "telegram_message_id": msg_id,
            "pinned_message_id": pin_id,
            "pin_status": "verified",
        })

        # Update published_jobs.json atomically alongside jobs.json
        pj_path = base_root / "state" / "published_jobs.json"
        with file_lock(JOBS_STATE_PATH.parent / "locks" / "state.lock"):
            pj_data: Dict[str, Any] = {}
            if pj_path.is_file():
                pj_data = json.loads(pj_path.read_text(encoding="utf-8"))
            pj_data[job_id] = {
                "chat_id": dest_chat,
                "file_sha256": pdf_sha,
                "message_id": msg_id,
                "pinned_message_id": pin_id,
                "published_at": delivered_at,
                "status": "PUBLISHED",
                "recovery_reason": reason_clean,
                "approving_owner": owner_clean,
            }
            write_json_atomic(pj_path, pj_data)

            st = load_jobs_state(strict=True)
            st_e = st[job_id]
            st_e.pop("recovery_in_progress", None)
            st_e.pop("publish_hold", None)
            st_e["artifacts"] = artifacts
            st_e["pdf_sha256"] = pdf_sha
            st_e["status"] = "success"
            st_e["delivered_at"] = delivered_at
            st_e["missed_delivery_window"] = True
            if orig_missed_at:
                st_e["missed_delivery_at"] = orig_missed_at
            st_e["missed_window_recovery"] = recovery_record
            st_e["updated_at"] = delivered_at
            record_lifecycle_transition(
                st_e,
                "DELIVERED",
                reason=f"missed_window_recovery_delivered:{reason_clean}",
                run_id=os.getenv("GITHUB_RUN_ID") or None,
                strict=False,
            )
            save_jobs_state(st)

        audit_path = base_root / "logs" / "qa" / f"{job_id}_recovery_audit.json"
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(audit_path, {"job_id": job_id, **recovery_record})
        log(
            f"missed-edition recovery SUCCESS for '{job_id}': message_id={msg_id}, "
            f"pinned_message_id={pin_id}, reason={reason_clean!r}, owner={owner_clean!r}"
        )
        return 0
    finally:
        release_run_lease(base_root, job_id, owner_run_id=lease.get("owner_run_id"))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Owner-authorized recovery for a MISSED_DELIVERY_WINDOW daily edition")
    p.add_argument("--date", required=True, help="Edition date (YYYY-MM-DD)")
    p.add_argument("--recovery-reason", required=True, help="Explicit audit recovery reason")
    p.add_argument("--approving-owner", required=True, help="Approving owner name/handle")
    p.add_argument("--owner-authorized", action="store_true", help="Explicit owner authorization flag")
    p.add_argument("--expected-run-id", default="", help="Optional original generation run ID guard")
    p.add_argument("--expected-pdf-sha256", default="", help="Optional original PDF SHA-256 guard")
    args = p.parse_args(argv)
    return recover_missed_delivery(
        args.date,
        recovery_reason=args.recovery_reason,
        approving_owner=args.approving_owner,
        owner_authorized=bool(args.owner_authorized),
        expected_run_id=args.expected_run_id,
        expected_pdf_sha256=args.expected_pdf_sha256,
    )


if __name__ == "__main__":
    raise SystemExit(main())
