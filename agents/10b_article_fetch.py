# -*- coding: utf-8 -*-
"""P6 STAGE 10b — ARTICLE BODY FETCH & EVIDENCE ASSESSMENT.

Runs after 10_final_news_selection and before 11/12.  Fetches article bodies
for selected stories + reserves (SSRF-safe, robots-aware, cached, tiered —
see pipeline/article_fetcher.py and docs/P6_ARTICLE_FETCHER_DESIGN.md), then:

  1. writes the evidence artifact data/article_evidence/{job_id}.json
     (per-story records + article_acquisition metrics for the edition report),
  2. patches data/selected/{job_id}.json IN PLACE (atomic): items/reserves
     whose fetched body beats the RSS evidence gain `raw_facts` (which
     pipeline.artifacts.normalize_item prefers over `summary`) plus a light
     `article_evidence` summary.  `summary` is never modified — RSS
     provenance stays intact.  Failed/denied fetches leave items untouched
     (RSS_ONLY), so downstream behavior is exactly the P5 behavior.

Design notes (audit RC1/RC5): reserves are fetched on the FIRST pass because
STORY_RECOVERY repair rewinds target 12_content_editor, never this stage —
promoted reserves must already carry evidence.  Dry-run fetching is OFF
unless ALP_FETCH_IN_DRY_RUN=1 (same opt-in convention as
ALP_IMAGES_IN_DRY_RUN).  This stage makes no AI calls and never fabricates
content: extraction failures are recorded, not papered over.
"""
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

if str(Path(__file__).resolve().parent.parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s")
logger = logging.getLogger("10b_article_fetch")

COMMAND = "Fetch article bodies for selected stories + reserves; attach evidence records."
MASTER_RULE = "Student Value First. Accuracy Before Speed. Quality Before Quantity."


class Agent:
    def __init__(self, job_id, job_type, context):
        self.job_id = job_id
        self.job_type = job_type
        self.context = context
        self.name = "ARTICLE FETCH & EVIDENCE AGENT"

    # -- paths ------------------------------------------------------------- #
    def _evidence_path(self) -> Path:
        from pipeline.agent_context import get_context
        ctx = get_context()
        return ctx.data_dir("article_evidence") / f"{self.job_id}.json"

    # -- run --------------------------------------------------------------- #
    def run(self):
        from pipeline.agent_context import get_context
        from pipeline.artifacts import read_news_items
        from pipeline.state import write_json_atomic
        from pipeline import article_fetcher as af

        ctx = get_context()
        path = ctx.find_input("selected")
        if path is None:
            logger.error("No selected news for %s", ctx.job_id)
            return 1
        path = Path(path)
        raw_sel = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw_sel, dict) or not isinstance(raw_sel.get("items"), list):
            logger.error("Selected artifact malformed: %s", path)
            return 1
        items = read_news_items(path)
        reserves = []
        try:
            from pipeline.artifacts import news_items
            reserves = news_items({"items": raw_sel.get("reserves") or []})
        except Exception as exc:
            logger.warning("[10b] reserves unavailable: %s", exc)

        dry_run = os.getenv("DRY_RUN", "0") == "1"
        fetch_in_dry_run = os.getenv("ALP_FETCH_IN_DRY_RUN", "0") == "1"
        network_disabled = os.getenv("ALP_DISABLE_NETWORK", "0") == "1"
        if dry_run and not fetch_in_dry_run:
            logger.info("[10b] DRY_RUN without ALP_FETCH_IN_DRY_RUN=1 — fetching skipped "
                        "(records marked network_disabled)")

        cfg = af.default_config()
        if (dry_run and not fetch_in_dry_run) or network_disabled:
            cfg["network_disabled"] = True

        result = af.fetch_selected_evidence(items, reserves, ctx.repo_root, cfg=cfg)
        records = result["records"]
        metrics = result["metrics"]
        patches = result["patches"]

        # -- 1. evidence artifact ------------------------------------------- #
        artifact = {
            "job_id": self.job_id,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "dry_run": dry_run,
            "fetch_enabled": not cfg["network_disabled"],
            "schema_version": af.SCHEMA_VERSION,
            "metrics": metrics,
            "records": records,
        }
        ev_path = self._evidence_path()
        ev_path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(ev_path, artifact)

        # -- 2. patch selected file in place (atomic) ------------------------ #
        # read_news_items preserves order, so normalized items/reserves zip
        # 1:1 with the raw buckets — story_ids are computed on the normalized
        # forms exactly as the fetcher saw them (content_hash/event_id rules).
        patched_items = patched_reserves = 0
        if patches:
            raw_reserves = [r for r in (raw_sel.get("reserves") or []) if isinstance(r, dict)]
            for bucket, raw_bucket, norm_bucket in (
                    ("items", [it for it in raw_sel.get("items") or [] if isinstance(it, dict)], items),
                    ("reserves", raw_reserves, reserves)):
                for raw_item, norm_item in zip(raw_bucket, norm_bucket):
                    patch = patches.get(str(af._story_id(norm_item)))
                    if not patch:
                        continue
                    new_facts = str(patch.get("raw_facts") or "")
                    old_facts = str(raw_item.get("raw_facts") or raw_item.get("summary") or "")
                    if len(new_facts) <= len(old_facts.strip()):
                        continue  # never replace richer evidence with poorer
                    raw_item["raw_facts"] = new_facts
                    raw_item["article_evidence"] = patch.get("article_evidence") or {}
                    if bucket == "items":
                        patched_items += 1
                    else:
                        patched_reserves += 1
            if patched_items or patched_reserves:
                write_json_atomic(path, raw_sel)

        metrics["grounded_story_count"] = None   # filled by edition_report from grounding stats
        metrics["patched_items"] = patched_items
        metrics["patched_reserves"] = patched_reserves
        logger.info(
            "[10b] attempted=%s success=%s full=%s partial=%s failed=%s robots=%s unsafe=%s "
            "cache_hits=%s avg_chars=%s reserves_recovered=%s patched=%d+%d (%.1fs)",
            metrics["attempted"], metrics["success"], metrics["full_article"],
            metrics["partial_article"], metrics["fetch_failed"], metrics["robots_denied"],
            metrics["blocked_unsafe"], metrics["cache_hits"], metrics["avg_evidence_chars"],
            metrics["recovered_reserves"], patched_items, patched_reserves,
            metrics["elapsed_ms"] / 1000.0,
        )
        self.context["article_acquisition"] = metrics
        self.context["evidence_path"] = str(ev_path)
        return 0

    def verify(self):
        return self._evidence_path().exists()


if __name__ == "__main__":
    _job_id = os.getenv("ALP_JOB_ID") or os.getenv("JOB_ID") or ""
    _job_type = os.getenv("ALP_JOB_TYPE") or os.getenv("JOB_TYPE") or "daily"
    _job_date = os.getenv("ALP_JOB_DATE") or ""

    if not _job_date and _job_id and "_" in _job_id:
        _job_date = _job_id.split("_", 1)[1]
    if not _job_date:
        _job_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if not _job_id:
        _job_id = f"{_job_type}_{_job_date}"

    print(f"[10b_article_fetch] job={_job_id} type={_job_type} date={_job_date}")

    _context = {}
    _exit_code = 0
    try:
        _agent = Agent(job_id=_job_id, job_type=_job_type, context=_context)
        _exit_code = _agent.run() or 0
        if _exit_code == 0:
            m = _context.get("article_acquisition") or {}
            print(f"[10b] OK — success={m.get('success')} attempted={m.get('attempted')} "
                  f"full={m.get('full_article')} partial={m.get('partial_article')}")
    except SystemExit:
        raise
    except Exception as exc:
        print(f"[10b] FAILED: {exc}", file=sys.stderr)
        _exit_code = 1

    sys.exit(_exit_code)
