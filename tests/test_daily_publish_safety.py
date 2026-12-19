"""Regression tests for Daily workflow publish=false safety & fail-closed Telegram hold."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest
import yaml

import main
from pipeline.publication import resolve_publish_hold

ROOT = Path(__file__).resolve().parent.parent


def _load_agent(rel_path: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _eval_hold_expr(expr: str, event_name: str, publish_val) -> str:
    """Evaluate the GitHub Actions ternary ALP_HOLD_PUBLISH expression deterministically."""
    if "inputs.publish != 'true'" in expr:
        cond = (event_name == "workflow_dispatch") and (publish_val != "true")
    elif "inputs.publish == 'false'" in expr:
        cond = (event_name == "workflow_dispatch") and (publish_val == "false")
    else:
        raise AssertionError(f"Unexpected ALP_HOLD_PUBLISH expression: {expr}")
    return "1" if cond else "0"


def test_daily_workflow_has_boolean_publish_input_default_true_and_schedules():
    wf = yaml.safe_load((ROOT / ".github/workflows/daily.yml").read_text(encoding="utf-8"))
    on_block = wf.get("on") or wf.get(True)
    inputs = on_block["workflow_dispatch"]["inputs"]
    assert "publish" in inputs
    pub = inputs["publish"]
    assert pub["type"] == "boolean"
    assert pub["required"] is False
    assert pub["default"] is True

    # Generation runs on 01:00-05:00 IST crons; delivery runs on 06:00-06:50 IST crons
    crons = [c["cron"] for c in on_block["schedule"]]
    assert crons == [
        "47 18 * * *",  # 00:17 IST (early off-minute wave)
        "30 19 * * *",  # 01:00 IST
        "0 21 * * *",   # 02:30 IST
        "30 22 * * *",  # 04:00 IST
        "30 23 * * *",  # 05:00 IST
    ]
    deliver_wf = yaml.safe_load((ROOT / ".github/workflows/daily-deliver.yml").read_text(encoding="utf-8"))
    deliver_on = deliver_wf.get("on") or deliver_wf.get(True)
    deliver_crons = [c["cron"] for c in deliver_on["schedule"]]
    assert deliver_crons == [
        "17 22 * * *",  # 03:47 IST (pre-congestion wave #1)
        "47 22 * * *",  # 04:17 IST (pre-congestion wave #2)
        "17 23 * * *",  # 04:47 IST (pre-congestion wave #3)
        "47 23 * * *",  # 05:17 IST (pre-congestion wave #4)
        "30 0 * * *",   # 06:00 IST
        "45 0 * * *",   # 06:15 IST
        "0 1 * * *",    # 06:30 IST
        "20 1 * * *",   # 06:50 IST
    ]

    # Pipeline env wires ALP_HOLD_PUBLISH, artifact upload still runs with publish=false,
    # and secondary appleboy/telegram-action notifications stay disabled.
    steps = next(iter(wf["jobs"].values()))["steps"]
    pipe_step = next(s for s in steps if s.get("id") == "pipeline")
    expr = pipe_step["env"]["ALP_HOLD_PUBLISH"]
    assert _eval_hold_expr(expr, "workflow_dispatch", "false") == "1"
    assert _eval_hold_expr(expr, "workflow_dispatch", "") == "1"
    assert _eval_hold_expr(expr, "workflow_dispatch", "invalid") == "1"
    assert _eval_hold_expr(expr, "workflow_dispatch", "true") == "0"
    assert _eval_hold_expr(expr, "schedule", None) == "0"
    assert _eval_hold_expr(expr, "schedule", "false") == "0"

    ckpt_step = next(s for s in steps if s.get("id") == "checkpoint_upload")
    assert "always()" in ckpt_step["if"]
    assert "steps.edition.outputs.skip != 'true'" in ckpt_step["if"]

    for s in steps:
        if s.get("uses", "").startswith("appleboy/telegram-action"):
            assert s.get("if") == "${{ false }}"


def test_weekly_and_monthly_publish_contracts_unchanged():
    for wf_name, expected_crons in (
        ("weekly.yml", ["30 2 * * 0", "30 4 * * 0"]),
        ("monthly.yml", ["30 3 1 * *", "30 5 1 * *"]),
    ):
        wf = yaml.safe_load((ROOT / ".github/workflows" / wf_name).read_text(encoding="utf-8"))
        on_block = wf.get("on") or wf.get(True)
        pub = on_block["workflow_dispatch"]["inputs"]["publish"]
        assert pub["type"] == "boolean"
        assert pub["default"] is True
        assert [c["cron"] for c in on_block["schedule"]] == expected_crons
        steps = next(iter(wf["jobs"].values()))["steps"]
        pipe_step = next(s for s in steps if "ALP_HOLD_PUBLISH" in (s.get("env") or {}))
        assert "ALP_HOLD_PUBLISH" in pipe_step["env"]


def test_daily_publish_false_runs_pdf_qa_parks_and_leaves_journal_unchanged(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "ROOT", tmp_path)
    monkeypatch.setattr(main, "JOBS_STATE_PATH", tmp_path / "state/jobs.json")
    (tmp_path / "state" / "locks").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(main, "validate_settings", lambda *a, **k: None)
    monkeypatch.setattr(main, "resume_after", lambda *a, **k: None)
    monkeypatch.setattr(main, "capture", lambda root, job, stage, previous: dict(previous))
    monkeypatch.setenv("DRY_RUN", "0")
    monkeypatch.setenv("ALP_RELEASE_SIGNING_SECRET", "test-daily-publish-safety-hmac-01")
    monkeypatch.delenv("ALP_PUBLISH_NOT_BEFORE", raising=False)

    monkeypatch.setitem(
        main.STAGES_BY_TYPE,
        "daily",
        [
            ("18_pdf_design", "agents/18_pdf_design.py", True),
            ("19_pdf_qa", "agents/19_pdf_qa.py", True),
            ("22_telegram_publisher", "agents/22_telegram_publisher.py", True),
            ("23_telegram_pin_verifier", "agents/23_telegram_pin_verifier.py", True),
            ("24_final_health_audit", "agents/24_final_health_audit.py", True),
        ],
    )

    executed = []
    monkeypatch.setattr(main, "run_stage", lambda name, *a, **k: executed.append(name) or (True, "ok"))

    ledger_path = tmp_path / "state/published_events.json"
    pin_path = tmp_path / "state/pin_verification.json"
    initial_ledger = {"records": {"existing": {"job_id": "daily_2026-12-14", "status": "success"}}}
    ledger_path.write_text(json.dumps(initial_ledger), encoding="utf-8")

    monkeypatch.setenv("ALP_HOLD_PUBLISH", "1")
    rc = main.execute_job("daily", "2026-12-15")
    assert rc == 0
    assert executed == ["18_pdf_design", "19_pdf_qa"]
    assert "22_telegram_publisher" not in executed
    assert "23_telegram_pin_verifier" not in executed
    entry = main.load_jobs_state()["daily_2026-12-15"]
    assert entry["status"] == "awaiting_publish"
    assert entry["publish_hold"] == "review"
    assert json.loads(ledger_path.read_text(encoding="utf-8")) == initial_ledger
    assert not pin_path.exists()

    # Later publish=true run clears the hold and executes publish + pin + audit.
    monkeypatch.setenv("ALP_HOLD_PUBLISH", "0")
    monkeypatch.setattr(main, "resume_after", lambda *a, **k: "19_pdf_qa")
    executed.clear()
    rc2 = main.execute_job("daily", "2026-12-15")
    assert rc2 == 0
    assert executed == ["22_telegram_publisher", "23_telegram_pin_verifier", "24_final_health_audit"]
    assert main.load_jobs_state()["daily_2026-12-15"]["status"] == "success"
    assert "publish_hold" not in main.load_jobs_state()["daily_2026-12-15"]


def test_direct_publisher_and_pin_verifier_block_send_and_pin_under_hold(tmp_path, monkeypatch):
    pub_mod = _load_agent("agents/22_telegram_publisher.py", "pub22_hold_test")
    pin_mod = _load_agent("agents/23_telegram_pin_verifier.py", "pin23_hold_test")

    out_dir = tmp_path / "output"
    out_dir.mkdir(parents=True)
    (out_dir / "daily_2026-12-15.pdf").write_bytes(b"%PDF-1.4 sample")
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    ledger_path = state_dir / "published_events.json"
    pin_path = state_dir / "pin_verification.json"

    monkeypatch.setattr(pub_mod, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(pub_mod, "INPUT_DIRS", [out_dir])
    monkeypatch.setattr(pub_mod, "LEDGER_FILE", ledger_path)
    monkeypatch.setattr(pub_mod, "TELEGRAM_BOT_TOKEN", "bot-token")
    monkeypatch.setattr(pub_mod, "TELEGRAM_CHAT_ID", "@test_dest")
    monkeypatch.setattr(pub_mod, "DRY_RUN", False)

    monkeypatch.setattr(pin_mod, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(pin_mod, "PUBLISHED_LEDGER", ledger_path)
    monkeypatch.setattr(pin_mod, "PIN_LEDGER", pin_path)
    monkeypatch.setattr(pin_mod, "TELEGRAM_BOT_TOKEN", "bot-token")
    monkeypatch.setattr(pin_mod, "TELEGRAM_CHAT_ID", "@test_dest")
    monkeypatch.setattr(pin_mod, "DRY_RUN", False)

    api_calls = []
    monkeypatch.setattr(pub_mod.requests, "post", lambda *a, **k: api_calls.append(("post", a)) or None)
    monkeypatch.setattr(pin_mod, "_call_api", lambda *a, **k: api_calls.append(("pin", a)) or {})

    for val in ("1", "true", "invalid_contradiction"):
        monkeypatch.setenv("ALP_HOLD_PUBLISH", val)
        assert pub_mod._main_locked() == 1
        assert pin_mod._main_locked() == 1
        assert api_calls == []
        assert not ledger_path.exists()
        assert not pin_path.exists()


@pytest.mark.parametrize(
    "raw,expected_hold,expect_error",
    [
        (None, False, False),
        ("", False, False),
        ("0", False, False),
        ("false", False, False),
        ("1", True, False),
        ("true", True, False),
        ("yes", True, False),
        ("maybe", True, True),
        ("2", True, True),
    ],
)
def test_resolve_publish_hold_fails_closed_on_malformed_values(raw, expected_hold, expect_error):
    env = {} if raw is None else {"ALP_HOLD_PUBLISH": raw}
    held, err = resolve_publish_hold(env)
    assert held is expected_hold
    assert (err is not None) is expect_error


def test_main_fails_closed_on_malformed_hold_env(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "ROOT", tmp_path)
    monkeypatch.setattr(main, "JOBS_STATE_PATH", tmp_path / "state/jobs.json")
    (tmp_path / "state" / "locks").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(main, "validate_settings", lambda *a, **k: None)

    executed = []
    monkeypatch.setattr(main, "run_stage", lambda name, *a, **k: executed.append(name) or (True, "ok"))
    monkeypatch.setenv("ALP_HOLD_PUBLISH", "malformed_value")

    assert main.execute_job("daily", "2026-12-15") == 1
    assert executed == []
    entry = main.load_jobs_state()["daily_2026-12-15"]
    assert entry["status"] == "failed"
    assert "ALP_HOLD_PUBLISH" in (entry.get("last_error") or entry.get("error") or "")


def test_duplicate_prevention_intact_across_republish(tmp_path, monkeypatch):
    pub_mod = _load_agent("agents/22_telegram_publisher.py", "pub22_dedup_test")
    pdf = tmp_path / "output" / "daily_2026-12-15.pdf"
    pdf.parent.mkdir(parents=True)
    pdf_bytes = b"%PDF-1.4 stable-bytes"
    pdf.write_bytes(pdf_bytes)
    sha = hashlib.sha256(pdf_bytes).hexdigest()

    from pipeline.release_signing import canonical_qa_report_sha256, sign_release_approval
    monkeypatch.setenv("ALP_RELEASE_SIGNING_SECRET", "test-daily-publish-safety-hmac-02")
    (tmp_path / "logs" / "qa").mkdir(parents=True)
    qa_doc = {"passed": True, "job_id": "daily_2026-12-15", "file_sha256": sha}
    qa_sha = canonical_qa_report_sha256(qa_doc)
    qa_doc["qa_report_sha256"] = qa_sha
    qa_doc["release_approval"] = {
        "approved": True,
        "visual_passed": True,
        "qa_report_sha256": qa_sha,
        "signature": sign_release_approval("daily_2026-12-15", sha, qa_sha, True, True),
    }
    (tmp_path / "logs" / "qa" / "daily_2026-12-15_qa.json").write_text(
        json.dumps(qa_doc),
        encoding="utf-8",
    )
    (tmp_path / "data" / "content").mkdir(parents=True)
    (tmp_path / "data" / "content" / "daily_2026-12-15.json").write_text(
        json.dumps({"items": [{"headline_en": "Verified", "needs_review": False, "verification_passed": True}]}),
        encoding="utf-8",
    )

    fh = pub_mod.file_hash(pdf)
    key = pub_mod._ledger_key("daily_2026-12-15", "@test_dest", fh)
    ledger = {"records": {key: {"job_id": "daily_2026-12-15", "chat_id": "@test_dest", "file_hash": fh, "status": "success", "message_id": 42}}}

    monkeypatch.setattr(pub_mod, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(pub_mod, "LEDGER_FILE", tmp_path / "state" / "published_events.json")
    monkeypatch.setattr(pub_mod, "TELEGRAM_CHAT_ID", "@test_dest")
    monkeypatch.setattr(pub_mod, "DRY_RUN", False)
    calls = []
    monkeypatch.setattr(pub_mod, "send_document", lambda *a, **k: calls.append(a) or {})

    assert pub_mod.publish_pdf(pdf, ledger) is True
    assert calls == []
