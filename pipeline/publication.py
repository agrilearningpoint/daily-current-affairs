"""Shared publication evidence contract; never treat stale/dry-run receipts as live proof."""
import json
from pathlib import Path

PUBLICATION_LEDGER = "published_events.json"
PIN_LEDGER = "pin_verification.json"


def positive_message_id(value):
    return type(value) is int and value > 0


def resolve_publish_hold(env=None):
    """Parse ALP_HOLD_PUBLISH fail-closed.

    Returns (hold_active: bool, error: str | None).
    Unrecognized/malformed values fail closed (hold_active=True, error=...) so
    contradictory configuration never silently dispatches to Telegram.
    """
    import os
    source = os.environ if env is None else env
    raw = source.get("ALP_HOLD_PUBLISH")
    if raw is None:
        return False, None
    norm = str(raw).strip().lower()
    if norm in {"", "0", "false", "no"}:
        return False, None
    if norm in {"1", "true", "yes"}:
        return True, None
    return True, f"invalid ALP_HOLD_PUBLISH={raw!r}; failing closed to block Telegram publication"


def records_at(path: Path):
    """Missing ledgers are empty; malformed existing ledgers must fail closed."""
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or not isinstance(value.get("records"), dict):
        raise ValueError(f"invalid record map in {path.name}")
    if any(not isinstance(record, dict) for record in value["records"].values()):
        raise ValueError(f"invalid record in {path.name}")
    return value["records"]


def publication_issues(root: Path, job_id: str, pdf_sha256: str, chat_id=None):
    """Require a receipt for this PDF and a pin receipt for that same message/chat."""
    try:
        published = records_at(root / "state" / PUBLICATION_LEDGER)
        pinned = records_at(root / "state" / PIN_LEDGER)
    except (OSError, ValueError) as exc:
        return [str(exc)]
    matches = [record for record in published.values()
               if record.get("job_id") == job_id and record.get("status") == "success"
               and not record.get("dry_run") and record.get("file_sha256") == pdf_sha256
               and positive_message_id(record.get("message_id")) and record.get("chat_id")
               and (not chat_id or str(record["chat_id"]) == str(chat_id))]
    if not matches:
        return ["no live publication receipt for the exact PDF/job/chat"]
    for record in matches:
        if any(pin.get("status") == "verified" and not pin.get("dry_run")
               and pin.get("job_id") == job_id
               and positive_message_id(pin.get("message_id"))
               and pin.get("message_id") == record["message_id"]
               and positive_message_id(pin.get("pinned_message_id"))
               and pin.get("pinned_message_id") == record["message_id"]
               and str(pin.get("chat_id")) == str(record["chat_id"])
               for pin in pinned.values()):
            return []
    return ["no verified pin receipt for this published message/job/chat"]
