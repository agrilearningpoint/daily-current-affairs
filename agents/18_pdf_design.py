#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Agent 18: PDF Design & Publishing Layout Engine
================================================
Orchestrates the creation of the Exam Genius-grade Daily Current Affairs PDF booklet.
Reads:
  - data/content/{job_id}.json (stories, facts, bilingual summaries)
  - data/content/mcqs_{job_id}.json (validated MCQs, options, answers)
Writes:
  - output/{job_id}.pdf (production publication PDF)
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.generate_pdf import generate_pdf, get_shaping_diagnostics

LOGS_DIR = ROOT / "logs"
LOGS_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(str(LOGS_DIR / "pdf_design.log"), encoding="utf-8"),
    ],
)
logger = logging.getLogger("agent.18_pdf_design")


def attach_news_photos(content: Dict[str, Any], job_id: str, content_file: Path) -> int:
    """Download + validate + compress photos for the most important stories
    (data/images/<job_id>/), set item image_path, and persist the content.
    Fail-soft: any problem leaves the edition without (some) photos, never fails it."""
    try:
        from pipeline.news_images import attach_images, fill_category_graphics, real_photo_count
        items = content.get("items") or []
        stats = attach_images(items, job_id, ROOT / "data" / "images")
        real = real_photo_count(items)
        target = int(os.getenv("ALP_IMAGE_TARGET", "10") or 10)
        if real < target:
            # Fail open: a photo shortfall only logs a warning, it never blocks the edition.
            logger.warning("News photos: only %d real photo(s) (target %d); edition continues", real, target)
            try:
                stats["category_graphics"] = fill_category_graphics(
                    items, job_id, ROOT / "data" / "images", real, target)
            except Exception as exc:  # pragma: no cover - fail soft
                logger.warning("Category graphics skipped: %s", exc)
        stats["real_photos"] = real
        for it in items:
            p = it.get("image_path")
            if p:
                try:
                    it["image_path"] = str(Path(p).resolve().relative_to(ROOT))
                except ValueError:
                    pass
        from pipeline.persistence import write_json_atomic
        content["image_stats"] = stats
        write_json_atomic(content_file, content)
        logger.info("News photos: %d attached (%s)", stats.get("attached", 0), stats)
        return int(stats.get("attached", 0))
    except Exception as exc:  # pragma: no cover - fail soft
        logger.warning("News photos skipped: %s", exc)
        return 0


def _populate_magazine_extras(content: Dict[str, Any], mcqs: List[Dict[str, Any]], date_str: str) -> None:
    """Attach Previous Class Revision (10-12 bilingual items from previous verified daily edition)
    and 2 unanswered Homework practice tasks from unused reserve facts (never fabricated)."""
    if not content.get("previous_revision"):
        prev_rev: List[Dict[str, str]] = []
        content_dir = ROOT / "data" / "content"
        cur_day = str(date_str or "")[:10]
        if content_dir.is_dir():
            candidates = sorted(
                [p for p in content_dir.glob("daily_*.json")
                 if p.stem.startswith("daily_") and len(p.stem) == 16 and (not cur_day or p.stem[6:] < cur_day)],
                reverse=True,
            )
            for cand in candidates[:3]:
                try:
                    prev_data = json.loads(cand.read_text(encoding="utf-8"))
                except Exception:
                    continue
                for ol in prev_data.get("one_liners") or []:
                    if not isinstance(ol, dict):
                        continue
                    en = str(ol.get("text_en") or ol.get("en") or "").strip()
                    hi = str(ol.get("text_hi") or ol.get("hi") or "").strip()
                    if en and len(en) > 15:
                        prev_rev.append({"en": en, "hi": hi})
                    if len(prev_rev) >= 12:
                        break
                if len(prev_rev) < 10:
                    for it in prev_data.get("items") or []:
                        if not isinstance(it, dict):
                            continue
                        en = str(it.get("headline_en") or "").lstrip("> ").strip()
                        hi = str(it.get("headline_hi") or "").lstrip("> ").strip()
                        if en and not any(x["en"] == en for x in prev_rev):
                            prev_rev.append({"en": en, "hi": hi})
                        if len(prev_rev) >= 12:
                            break
                if prev_rev:
                    break
        if prev_rev:
            content["previous_revision"] = prev_rev[:12]

    if not content.get("homework_questions"):
        hw: List[Dict[str, str]] = []
        used_eids = {str(m.get("event_id") or "") for m in (mcqs or []) if isinstance(m, dict)}
        for res in content.get("reserve_items") or []:
            if not isinstance(res, dict):
                continue
            eid = str(res.get("event_id") or "")
            if eid and eid in used_eids:
                continue
            hl_en = str(res.get("headline_en") or "").lstrip("> ").strip()
            hl_hi = str(res.get("headline_hi") or "").lstrip("> ").strip()
            if hl_en and len(hl_en) > 20:
                hw.append({
                    "en": f"Which ministry/organisation or key initiative is linked to: '{hl_en}'?",
                    "hi": f"निम्नलिखित समाचार किस मंत्रालय/संगठन या प्रमुख पहल से संबंधित है: '{hl_hi or hl_en}'?",
                })
            if len(hw) >= 2:
                break
        if hw:
            content["homework_questions"] = hw[:2]


def run_stage(job_id: str, date_str: str) -> bool:
    """Execute PDF generation stage for job_id."""
    content_file = ROOT / "data" / "content" / f"{job_id}.json"
    mcq_file = ROOT / "data" / "mcq" / f"{job_id}.json"
    if not mcq_file.is_file():
        mcq_file = ROOT / "data" / "content" / f"mcqs_{job_id}.json"

    if not content_file.is_file():
        logger.error("Content file not found: %s", content_file)
        return False

    try:
        content = json.loads(content_file.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.error("Failed to parse content JSON: %s", exc)
        return False

    mcqs: List[Dict[str, Any]] = []
    if mcq_file.is_file():
        try:
            mcq_data = json.loads(mcq_file.read_text(encoding="utf-8"))
            if isinstance(mcq_data, list):
                mcqs = mcq_data
            elif isinstance(mcq_data, dict):
                mcqs = mcq_data.get("mcqs", [])
        except Exception as exc:
            logger.warning("Could not read MCQs JSON: %s", exc)

    items = content.get("items") or []
    if not items:
        logger.error("Content has zero items. Refusing to generate empty PDF.")
        return False

    output_dir = ROOT / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    out_pdf = output_dir / f"{job_id}.pdf"

    if not job_id.startswith(("weekly_", "monthly_")):
        # Weekly/monthly reuse the daily editions' data as-is: no new photo fetch.
        attach_news_photos(content, job_id, content_file)
        _populate_magazine_extras(content, mcqs, date_str)

    has_shaping, diag = get_shaping_diagnostics()
    logger.info("Devanagari shaping diagnostics: %s", diag)

    logger.info("Generating Exam Genius PDF with %d items and %d MCQs -> %s", len(items), len(mcqs), out_pdf.name)
    try:
        pdf_path = generate_pdf(content, mcqs, output_path=str(out_pdf))
        logger.info("[OK] Exam Genius PDF generated successfully: %s", pdf_path)
        return True
    except Exception as exc:
        logger.exception("Failed to generate PDF: %s", exc)
        return False


def main() -> int:
    job_id = os.getenv("ALP_JOB_ID")
    date_str = os.getenv("ALP_JOB_DATE")

    if not job_id:
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        job_id = f"daily_{date_str or today_str}"
    if not date_str:
        date_str = job_id.replace("daily_", "").replace("weekly_", "").replace("monthly_", "")

    success = run_stage(job_id, date_str)
    return 0 if success else 1


if __name__ == "__main__":
    sys.exit(main())
