# -*- coding: utf-8 -*-
"""Cryptographic HMAC-SHA256 Release Approval Signing & Verification.

Prevents forgery of release approval records from public artifacts (PDF bytes,
QA report JSON, or job_id). Every signature binds:
  - edition / job_id
  - PDF SHA-256 digest
  - QA report SHA-256 digest (canonical body excluding release_approval)
  - QA passed verdict (bool)
  - visual QA passed verdict (bool)

Requires a dedicated signing secret in ``ALP_RELEASE_SIGNING_SECRET``.
Missing or empty secrets ALWAYS fail closed.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from typing import Any, Dict, Mapping, Optional, Tuple

SIGNING_SECRET_ENV = "ALP_RELEASE_SIGNING_SECRET"
SIGNATURE_VERSION = "alp-release-hmac-v2"


class MissingReleaseSigningSecret(RuntimeError):
    """Raised when ALP_RELEASE_SIGNING_SECRET is missing or empty."""


def get_release_signing_secret(env: Optional[Mapping[str, str]] = None) -> str:
    """Return the dedicated release signing secret, or raise if missing/empty."""
    src = os.environ if env is None else env
    secret = str(src.get(SIGNING_SECRET_ENV) or "").strip()
    if not secret:
        raise MissingReleaseSigningSecret(
            f"{SIGNING_SECRET_ENV} is not configured; refusing to sign or trust release approval"
        )
    return secret


def canonical_qa_report_sha256(qa_data: Dict[str, Any]) -> str:
    """Stable SHA-256 of the QA report content excluding the embedded release_approval block."""
    body = {k: v for k, v in (qa_data or {}).items() if k not in {"release_approval", "qa_report_sha256"}}
    serialized = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _canonical_message(
    job_id: str,
    pdf_sha256: str,
    qa_report_sha256: str,
    passed: bool,
    visual_passed: bool,
    *,
    extra: str = "",
) -> bytes:
    base = (
        f"{SIGNATURE_VERSION}|{job_id}|{pdf_sha256}|{qa_report_sha256}|"
        f"{bool(passed)}|{bool(visual_passed)}"
    )
    if extra:
        base = f"{base}|{extra}"
    return base.encode("utf-8")


def sign_release_approval(
    job_id: str,
    pdf_sha256: str,
    qa_report_sha256: str,
    passed: bool,
    visual_passed: bool,
    *,
    env: Optional[Mapping[str, str]] = None,
    extra: str = "",
) -> str:
    """Compute HMAC-SHA256 signature for release approval (fails closed if secret missing)."""
    secret = get_release_signing_secret(env)
    msg = _canonical_message(
        job_id, pdf_sha256, qa_report_sha256, passed, visual_passed, extra=extra
    )
    return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def verify_release_hmac(
    signature: Any,
    job_id: str,
    pdf_sha256: str,
    qa_report_sha256: str,
    passed: bool,
    visual_passed: bool,
    *,
    env: Optional[Mapping[str, str]] = None,
    extra: str = "",
) -> Tuple[bool, str]:
    """Constant-time HMAC-SHA256 verification. Never falls back to unkeyed SHA-256."""
    if not isinstance(signature, str) or len(signature) != 64:
        return False, "release approval signature missing or malformed"
    try:
        expected = sign_release_approval(
            job_id,
            pdf_sha256,
            qa_report_sha256,
            passed,
            visual_passed,
            env=env,
            extra=extra,
        )
    except MissingReleaseSigningSecret as exc:
        return False, str(exc)
    if not hmac.compare_digest(signature.lower(), expected.lower()):
        return False, "release approval HMAC signature verification failed"
    return True, "ok"


def verify_qa_release_bundle(
    qa_data: Dict[str, Any],
    *,
    pdf_path: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[bool, str]:
    """Verify full release bundle: passed flags, PDF bytes SHA-256, QA report SHA-256, and HMAC."""
    if not isinstance(qa_data, dict):
        return False, "QA report missing or malformed"
    job_id = str(qa_data.get("job_id") or "")
    passed = bool(qa_data.get("passed"))
    ra = qa_data.get("release_approval")
    if not isinstance(ra, dict) or not ra.get("approved") or not passed:
        return False, "release approval not granted"
    pdf_sha = str(qa_data.get("file_sha256") or "")
    if not pdf_sha:
        return False, "QA report missing file_sha256"
    if pdf_path is not None:
        from pathlib import Path
        p = Path(pdf_path)
        if not p.is_file():
            return False, f"PDF missing: {p}"
        actual_pdf_sha = hashlib.sha256(p.read_bytes()).hexdigest()
        if actual_pdf_sha != pdf_sha:
            return False, f"PDF bytes hash mismatch ({actual_pdf_sha[:12]} != {pdf_sha[:12]})"
    qa_sha = str(ra.get("qa_report_sha256") or qa_data.get("qa_report_sha256") or "")
    expected_qa_sha = canonical_qa_report_sha256(qa_data)
    if not qa_sha or qa_sha != expected_qa_sha:
        return False, "QA report hash mismatch (report modified or rebuilt without re-signing)"
    visual_passed = bool(ra.get("visual_passed", passed))
    sig = ra.get("signature")
    return verify_release_hmac(
        sig,
        job_id,
        pdf_sha,
        qa_sha,
        passed,
        visual_passed,
        env=env,
    )
