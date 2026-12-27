from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parent.parent


def test_daily_workflow_supports_cloudflare_scheduled_trigger_and_relaxed_cutoff():
    daily_text = (ROOT / ".github" / "workflows" / "daily.yml").read_text(encoding="utf-8")
    daily_wf = yaml.safe_load(daily_text)
    daily_on = daily_wf.get("on", daily_wf.get(True))
    inputs = daily_on["workflow_dispatch"]["inputs"]

    assert "scheduled_trigger" in inputs
    assert inputs["scheduled_trigger"]["type"] == "boolean"
    assert inputs["scheduled_trigger"]["default"] is False
    assert daily_wf["env"]["ALP_GENERATION_CUTOFF"] == "13:30"
    assert daily_wf["env"]["ALP_DAILY_CUTOFF"] == "06:00"
    assert "github.event.inputs.scheduled_trigger == 'true'" in daily_text
    assert "github.event.inputs.scheduled_trigger != 'true'" in daily_text


def test_cloudflare_worker_files_and_crons_exist():
    worker_js = (ROOT / "cloudflare-worker" / "worker.js").read_text(encoding="utf-8")
    wrangler_toml = (ROOT / "cloudflare-worker" / "wrangler.toml").read_text(encoding="utf-8")

    assert 'name = "daily-ca-scheduler"' in wrangler_toml
    for cron in (
        "0 19 * * *",   # 00:30 IST
        "30 20 * * *",  # 02:00 IST
        "0 22 * * *",   # 03:30 IST
        "30 23 * * *",  # 05:00 IST
        "28 0 * * *",   # 05:58 IST
        "45 0 * * *",   # 06:15 IST
        "15 1 * * *",   # 06:45 IST
        "0 2 * * *",    # 07:30 IST
        "30 2 * * 0",   # Sunday 08:00 IST (Weekly)
        "0 4 * * 0",    # Sunday 09:30 IST (Weekly retry)
        "30 3 1 * *",   # 1st 09:00 IST (Monthly)
        "30 5 1 * *",   # 1st 11:00 IST (Monthly retry)
    ):
        assert cron in wrangler_toml
    assert 'scheduled_trigger: "true"' in worker_js
    assert '"daily-deliver.yml"' in worker_js
    assert '"daily.yml"' in worker_js
    assert '"weekly.yml"' in worker_js
    assert '"monthly.yml"' in worker_js
