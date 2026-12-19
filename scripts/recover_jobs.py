#!/usr/bin/env python3
"""Dispatch bounded watchdog actions using exact edition dates, not wall-clock today."""

import argparse
from datetime import date, datetime, timezone
import json
from pathlib import Path
import re
import subprocess

WORKFLOWS = {"daily": "daily.yml", "weekly": "weekly.yml", "monthly": "monthly.yml"}


def recovery_actions(plan):
    """Return deduplicated list of (action, job_id) pairs for 'retry' and 'deliver'."""
    actions = plan.get("actions", []) if isinstance(plan, dict) else plan
    if not isinstance(actions, list):
        raise ValueError("recovery actions must be a list")
    items = []
    seen = set()
    for action in actions:
        if isinstance(action, dict) and action.get("action") in {"retry", "deliver"}:
            act_kind = action["action"]
            job = action.get("job_id")
        elif isinstance(action, str):
            act_kind = "retry"
            job = action
        else:
            continue
        if isinstance(job, str) and re.fullmatch(r"(daily|weekly|monthly)_\d{4}-\d{2}-\d{2}", job):
            date.fromisoformat(job.split("_", 1)[1])
            if job not in seen:
                seen.add(job)
                items.append((act_kind, job))
    return items


def recovery_jobs(plan):
    return [job for _, job in recovery_actions(plan)]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", type=Path, default=Path("recovery_plan.json"))
    parser.add_argument("--ref", required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    plan = json.loads(args.plan.read_text(encoding="utf-8"))
    if not args.dry_run:
        if not isinstance(plan, dict) or not isinstance(plan.get("generated_at"), str):
            raise ValueError("fresh timestamped watchdog plan required for dispatch")
        generated = datetime.fromisoformat(plan["generated_at"].replace("Z", "+00:00"))
        if generated.tzinfo is None or not -60 <= (datetime.now(timezone.utc) - generated).total_seconds() <= 900:
            raise ValueError("watchdog plan is stale or has an invalid future timestamp")
    for act_kind, job in recovery_actions(plan):
        kind, ed_date = job.split("_", 1)
        if act_kind == "deliver" and kind == "daily":
            command = ["gh", "workflow", "run", "daily-deliver.yml", "--ref", args.ref, "-f", f"date={ed_date}", "-f", "publish=true"]
        else:
            command = ["gh", "workflow", "run", WORKFLOWS[kind], "--ref", args.ref, "-f", f"date={ed_date}"]
        print("recovery:", " ".join(command), flush=True)
        if not args.dry_run:
            subprocess.run(command, check=True, timeout=60)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
