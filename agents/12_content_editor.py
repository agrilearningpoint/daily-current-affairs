# -*- coding: utf-8 -*-
"""
Content Editor Module
---------------------
Yeh module verified news articles ko edit karta hai:
- Grammar/spelling correction
- Readability improvement
- Tone consistency (formal, news-style)
- Length normalization (title/summary limits)
- Optional LLM-based rewriting with fallback

Production features:
- Pydantic validation (no malformed output)
- Retry with exponential backoff for LLM calls
- Graceful degradation (LLM fail → rule-based editing)
- Idempotent (same input → same output)
- Structured logging
"""

import os
import re
import sys
import json
import time
import inspect
import hashlib
import logging
from pathlib import Path
from datetime import datetime
from typing import List, Dict, Any, Optional

from pydantic import BaseModel, Field, ValidationError, field_validator

# ------------------------------------------------------------------
# Logging
# ------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("logs/content_editor.log", encoding="utf-8"),
    ],
)
logger = logging.getLogger(__name__)

# ------------------------------------------------------------------
# Constants
# ------------------------------------------------------------------
INPUT_DIR = "data/verified"
OUTPUT_DIR = "data/edited"
MAX_TITLE_LEN = 120
MAX_SUMMARY_LEN = 500
MIN_SUMMARY_LEN = 80

# ------------------------------------------------------------------
# Pydantic Models (Output Contract)
# ------------------------------------------------------------------
class EditedArticle(BaseModel):
    """Structured, validated representation of an edited article."""
    article_id: str
    title: str = Field(..., min_length=5, max_length=MAX_TITLE_LEN)
    summary: str = Field(..., min_length=MIN_SUMMARY_LEN, max_length=MAX_SUMMARY_LEN)
    link: str
    source_feed: str
    confidence_score: float = Field(..., ge=0.0, le=1.0)
    edited_at: str
    editor_method: str  # "llm" | "rule_based" | "hybrid"
    change_log: List[str] = Field(default_factory=list)

    @field_validator("title", "summary")
    @classmethod
    def no_double_spaces(cls, v: str) -> str:
        return re.sub(r"\s+", " ", v).strip()

    @field_validator("link")
    @classmethod
    def valid_url(cls, v: str) -> str:
        if not v.startswith(("http://", "https://")):
            raise ValueError(f"Invalid URL: {v}")
        return v


# ------------------------------------------------------------------
# Rule-Based Editing (Fallback — always available)
# ------------------------------------------------------------------
def clean_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def fix_common_typos(text: str) -> str:
    """Fix common typos."""
    replacements = {
        r"\bteh\b": "the",
        r"\brecieve\b": "receive",
        r"\boccured\b": "occurred",
        r"\bseperate\b": "separate",
        r"\bdefinately\b": "definitely",
        r"\bgoverment\b": "government",
        r"\boccassion\b": "occasion",
        r"\bwich\b": "which",
    }
    for pattern, repl in replacements.items():
        text = re.sub(pattern, repl, text, flags=re.IGNORECASE)
    return text


def trim_title(title: str, max_len: int = MAX_TITLE_LEN) -> str:
    """Trim title at word boundary."""
    title = clean_whitespace(title)
    if len(title) <= max_len:
        return title
    trimmed = title[:max_len].rsplit(" ", 1)[0]
    return trimmed.rstrip(".,;:") + "..."


def trim_summary(summary: str, max_len: int = MAX_SUMMARY_LEN) -> str:
    """Trim summary at sentence boundary if possible."""
    summary = clean_whitespace(summary)
    if len(summary) <= max_len:
        return summary
    trimmed = summary[:max_len]
    last_period = trimmed.rfind(". ")
    if last_period > MIN_SUMMARY_LEN:
        return trimmed[: last_period + 1].strip()
    return trimmed.rsplit(" ", 1)[0].rstrip(".,;:") + "..."


def rule_based_edit(article: Dict[str, Any]) -> Dict[str, Any]:
    """Apply rule-based editing. Always succeeds."""
    change_log: List[str] = []

    original_title = article.get("title", "")
    original_summary = article.get("summary", "")

    title = fix_common_typos(clean_whitespace(original_title))
    if title != original_title:
        change_log.append("typo_fix_title")

    trimmed_title = trim_title(title)
    if trimmed_title != title:
        change_log.append("title_trimmed")
    title = trimmed_title

    summary = fix_common_typos(clean_whitespace(original_summary))
    if summary != original_summary:
        change_log.append("typo_fix_summary")

    trimmed_summary = trim_summary(summary)
    if trimmed_summary != summary:
        change_log.append("summary_trimmed")
    summary = trimmed_summary

    return {
        "title": title,
        "summary": summary,
        "change_log": change_log,
    }


# ------------------------------------------------------------------
# LLM-Based Editing (Optional)
# ------------------------------------------------------------------
def _build_edit_prompt(title: str, summary: str) -> str:
    return (
        "You are an editor for an Indian agriculture current affairs portal. "
        "Improve grammar, readability, and tone of this news item. "
        "Keep it factual. Do NOT add new information. Keep Indian context.\n\n"
        f"Title: {title}\n"
        f"Summary: {summary}\n\n"
        "Return ONLY a JSON object with keys 'title' and 'summary'. No markdown."
    )


def llm_edit(article: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Try to edit with LLM via ai_router."""
    try:
        from pipeline.ai_router import route
        prompt = _build_edit_prompt(article.get("title", ""), article.get("summary", ""))
        resp = route(prompt, task="edit", needs_hindi=False)
        if not resp:
            return None
        resp_clean = resp.strip()
        if resp_clean.startswith("```"):
            resp_clean = re.sub(r"^```(?:json)?\s*|\s*```$", "", resp_clean)
        data = json.loads(resp_clean)
        if "title" in data and "summary" in data:
            return {
                "title": clean_whitespace(data["title"]),
                "summary": clean_whitespace(data["summary"]),
                "change_log": ["llm_rewrite"],
            }
    except Exception as e:
        logger.warning("LLM edit failed: %s, falling back to rule-based", e)
    return None


# ------------------------------------------------------------------
# Hybrid Editor
# ------------------------------------------------------------------
def edit_article(article: Dict[str, Any]) -> EditedArticle:
    """
    Edit a single article using hybrid approach:
    1. Try LLM (if configured)
    2. Always run rule-based cleanup on top
    3. Validate via Pydantic
    """
    method = "rule_based"
    change_log: List[str] = []

    working = dict(article)
    llm_result: Optional[Dict[str, Any]] = None
    from pipeline.ai_router import is_configured
    if is_configured():
        llm_result = llm_edit(article)

    if llm_result:
        working["title"] = llm_result["title"]
        working["summary"] = llm_result["summary"]
        change_log.extend(llm_result["change_log"])
        method = "llm"

    # Always apply rule-based cleanup as safety net
    rule_result = rule_based_edit(working)
    working["title"] = rule_result["title"]
    working["summary"] = rule_result["summary"]
    change_log.extend(rule_result["change_log"])

    if llm_result and rule_result["change_log"]:
        method = "hybrid"

    edited = EditedArticle(
        article_id=article.get("article_id") or _fallback_id(article),
        title=working["title"],
        summary=working["summary"],
        link=article.get("link", ""),
        source_feed=article.get("source_feed", ""),
        confidence_score=float(article.get("confidence_score", 0.0)),
        edited_at=datetime.utcnow().isoformat(),
        editor_method=method,
        change_log=change_log,
    )
    return edited


def _fallback_id(article: Dict[str, Any]) -> str:
    raw = f"{article.get('link', '')}|{article.get('title', '')}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


# ------------------------------------------------------------------
# I/O
# ------------------------------------------------------------------
def load_verified_articles(input_file: str) -> List[Dict[str, Any]]:
    with open(input_file, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, list):
        raise ValueError(f"Expected list in {input_file}")
    return data


def save_edited_articles(articles: List[EditedArticle], output_file: str) -> None:
    os.makedirs(os.path.dirname(output_file), exist_ok=True)
    with open(output_file, "w", encoding="utf-8") as f:
        json.dump([a.model_dump() for a in articles], f, ensure_ascii=False, indent=2)
    logger.info("Saved %d edited articles to %s", len(articles), output_file)


# ------------------------------------------------------------------
# Main
# ------------------------------------------------------------------
def main() -> int:
    env_file = Path(__file__).resolve().parent.parent / ".env"
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip("'\"")
            if k not in os.environ:
                os.environ[k] = v
    from pipeline.agent_context import get_context
    from pipeline.artifacts import read_news_items
    from pipeline.content import build_content
    from pipeline.state import write_json_atomic
    ctx = get_context()
    path = ctx.find_input("selected")
    if path is None:
        logger.error("No selected news for %s", ctx.job_id)
        return 1
    items = read_news_items(path)
    job = {"id": ctx.job_id, "type": ctx.job_type, "date": ctx.job_date,
           "date_display": datetime.strptime(ctx.job_date, "%Y-%m-%d").strftime("%d %B %Y")}
    job["period_start"] = os.getenv("ALP_WINDOW_START", "")
    job["period_end"] = os.getenv("ALP_WINDOW_END", "")
    if ctx.job_type == "monthly" and job["period_start"]:
        job["date_display"] = datetime.fromisoformat(job["period_start"]).strftime("%B %Y")

    # Production editions use strict translation mode
    dry_run = os.getenv("DRY_RUN", "0") == "1"
    allow_fallback = os.getenv("ALP_ALLOW_FALLBACK_TRANSLATION", "0") == "1"
    os.environ["ALP_TRANSLATION_STRICT"] = "0" if (dry_run or allow_fallback) else "1"

    reserves = []
    initial_reserves_count = 0
    try:
        raw_sel = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(raw_sel, dict) and isinstance(raw_sel.get("reserves"), list):
            from pipeline.artifacts import news_items
            reserves = news_items({"items": raw_sel["reserves"]})
            initial_reserves_count = len(reserves)
    except Exception as exc:
        logger.warning("[Content Editor] reserves unavailable: %s", exc)

    out_path = Path(ctx.output_path("content"))
    partial_path = out_path.parent / f".{ctx.job_id}.partial.json"
    existing_by_id: Dict[str, Dict[str, Any]] = {}
    try:
        if partial_path.is_file():
            raw_partial = json.loads(partial_path.read_text(encoding="utf-8"))
            if isinstance(raw_partial, dict) and raw_partial.get("job_id") == ctx.job_id:
                entries = raw_partial.get("entries")
                if isinstance(entries, dict):
                    existing_by_id = {
                        str(k): v for k, v in entries.items()
                        if isinstance(v, dict) and not v.get("translation_incomplete")
                    }
                    if existing_by_id:
                        logger.info("[Content Editor] loaded %d completed cached story entry(ies) from partial checkpoint",
                                    len(existing_by_id))
    except Exception as exc:
        logger.debug("[Content Editor] partial checkpoint load skipped: %s", exc)

    def _save_partial(entry: Dict[str, Any]) -> None:
        if not isinstance(entry, dict) or entry.get("translation_incomplete"):
            return
        eid = str(entry.get("event_id") or "")
        if not eid:
            return
        existing_by_id[eid] = dict(entry)
        try:
            partial_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = partial_path.with_suffix(f".tmp.{os.getpid()}")
            tmp.write_text(
                json.dumps({"job_id": ctx.job_id, "entries": existing_by_id}, ensure_ascii=False),
                encoding="utf-8",
            )
            os.replace(tmp, partial_path)
        except Exception:
            pass

    def _build_compat(batch, job_dict, *, deadline_check=None):
        try:
            params = inspect.signature(build_content).parameters
        except (TypeError, ValueError):
            params = {}
        kwargs: Dict[str, Any] = {}
        if "existing_by_id" in params:
            kwargs["existing_by_id"] = existing_by_id
        if "item_callback" in params:
            kwargs["item_callback"] = _save_partial
        if "deadline_check" in params and deadline_check is not None:
            kwargs["deadline_check"] = deadline_check
        return build_content(batch, job_dict, **kwargs)

    primary_eids = [str(it.get("event_id") or "") for it in items if isinstance(it, dict) and it.get("event_id")]
    primary_rank = {eid: idx for idx, eid in enumerate(primary_eids)}
    primary_set = set(primary_eids)

    content = _build_compat(items, job)
    if not content["items"] and not reserves:
        logger.error("Content builder produced no items")
        return 1

    if allow_fallback:
        for item in content["items"]:
            item["needs_review"] = False

    target = len(items)
    try:
        spares = max(0, int(os.getenv("ALP_CONTENT_SPARES", "14")))
    except ValueError:
        spares = 14
    try:
        reserve_max_items = max(0, int(os.getenv("ALP_RESERVE_MAX_ITEMS", "14")))
    except ValueError:
        reserve_max_items = 14
    try:
        reserve_time_budget = float(os.getenv("ALP_RESERVE_TIME_BUDGET", "240"))
    except ValueError:
        reserve_time_budget = 240.0
    try:
        reserve_shortfall_budget = float(os.getenv("ALP_RESERVE_SHORTFALL_TIME_BUDGET", "240"))
    except ValueError:
        reserve_shortfall_budget = 240.0
    try:
        reserve_min_stage_left = float(os.getenv("ALP_RESERVE_MIN_STAGE_LEFT", "120"))
    except ValueError:
        reserve_min_stage_left = 120.0

    strict = not dry_run and not allow_fallback

    def _clean(entries):
        return [it for it in entries if not (strict and it.get("needs_review"))]

    # Backfill: primary stories get first priority; once primary stories are ready,
    # reserve translation is strictly bounded by item count, reserve wall budget,
    # and remaining stage AI budget so reserves never starve or time out the stage.
    clean = _clean(content["items"])
    flagged = [it for it in content["items"] if strict and it.get("needs_review")]
    seen = {str(it.get("event_id") or "") for it in clean + flagged}

    effective_spares = spares if len(clean) < target else min(spares, reserve_max_items)
    reserve_goal = target + effective_spares
    budget_s = reserve_shortfall_budget if len(clean) < target else reserve_time_budget
    reserve_deadline = time.monotonic() + max(0.0, budget_s)

    def _reserve_deadline_reached() -> bool:
        if time.monotonic() >= reserve_deadline:
            return True
        try:
            from pipeline import ai_router
            left = ai_router.ai_time_left()
            if left is not None and left <= reserve_min_stage_left:
                return True
        except Exception:
            pass
        return False

    rounds = 0
    reserve_stopped_reason = ""
    while reserves and len(clean) < reserve_goal and rounds < 6:
        if _reserve_deadline_reached():
            reserve_stopped_reason = "reserve deadline / stage AI floor reached"
            logger.info("[Content Editor] stopping reserve translation early (%s); keeping %d clean stories",
                        reserve_stopped_reason, len(clean))
            break
        need = reserve_goal - len(clean)
        take = need + (2 if len(clean) < target else 0)
        batch, reserves = reserves[:take], reserves[take:]
        extra = _build_compat(batch, job, deadline_check=_reserve_deadline_reached)
        if allow_fallback:
            for item in extra["items"]:
                item["needs_review"] = False
        for k, v in (extra.get("translation_stats") or {}).items():
            if isinstance(v, (int, float)):
                content["translation_stats"][k] = content["translation_stats"].get(k, 0) + v
        clean_new = []
        for it in _clean(extra["items"]):
            eid = str(it.get("event_id") or "")
            if eid not in seen:
                seen.add(eid)
                clean_new.append(it)
        clean += clean_new
        for it in extra["items"]:
            eid = str(it.get("event_id") or "")
            if strict and it.get("needs_review") and eid not in seen:
                seen.add(eid)
                flagged.append(it)
        rounds += 1
        if (extra.get("translation_stats") or {}).get("stopped_at_deadline"):
            reserve_stopped_reason = "reserve deadline reached mid-batch"
            break
    if rounds or reserve_stopped_reason:
        logger.info("[Content Editor] reserve backfill: %d round(s), %d clean stories available for target %d (goal %d%s)",
                    rounds, len(clean), target, reserve_goal,
                    f", stopped={reserve_stopped_reason}" if reserve_stopped_reason else "")

    # Overflow replenishment from validated Stage 10 scored candidates only when
    # reserve_goal is still unmet AND reserve time/stage budget remains.
    overflow_pool = []
    overflow_used = 0
    if len(clean) < reserve_goal and not _reserve_deadline_reached():
        try:
            scored_path = ctx.find_input("scored")
        except Exception:
            scored_path = None
        if scored_path and str(scored_path) != str(path) and Path(scored_path).is_file():
            try:
                from pipeline.artifacts import news_items as _news_items
                scored_cands = _news_items(json.loads(Path(scored_path).read_text(encoding="utf-8")))
                seen_urls = {str((it.get("source_url") or "")).strip().lower() for it in clean + flagged if it.get("source_url")}
                seen_heads = {str(it.get("headline_en") or "").strip().lower()[:60] for it in clean + flagged}
                for cand in scored_cands:
                    if not isinstance(cand, dict):
                        continue
                    if strict and not (
                        cand.get("is_verified") is True
                        and cand.get("provenance_verified") is True
                        and cand.get("verification_mode") == "live"
                    ):
                        continue
                    ceid = str(cand.get("event_id") or "")
                    curl = str(cand.get("source_url") or "").strip().lower()
                    chead = str(cand.get("headline_en") or "").strip().lower()[:60]
                    if (ceid and ceid in seen) or (curl and curl in seen_urls) or (chead and chead in seen_heads):
                        continue
                    overflow_pool.append(cand)
                    if ceid:
                        seen.add(ceid)
                    if curl:
                        seen_urls.add(curl)
                    if chead:
                        seen_heads.add(chead)
            except Exception as exc:
                logger.warning("[Content Editor] scored overflow unavailable: %s", exc)

    overflow_rounds = 0
    while overflow_pool and len(clean) < reserve_goal and overflow_rounds < 3:
        if _reserve_deadline_reached():
            logger.info("[Content Editor] stopping scored overflow early at reserve deadline (%d clean total)",
                        len(clean))
            break
        need = reserve_goal - len(clean)
        batch, overflow_pool = overflow_pool[:need], overflow_pool[need:]
        overflow_used += len(batch)
        extra = _build_compat(batch, job, deadline_check=_reserve_deadline_reached)
        if allow_fallback:
            for item in extra["items"]:
                item["needs_review"] = False
        for k, v in (extra.get("translation_stats") or {}).items():
            if isinstance(v, (int, float)):
                content["translation_stats"][k] = content["translation_stats"].get(k, 0) + v
        for it in extra["items"]:
            if not (strict and it.get("needs_review")):
                clean.append(it)
            else:
                flagged.append(it)
        overflow_rounds += 1
        if (extra.get("translation_stats") or {}).get("stopped_at_deadline"):
            break
    if overflow_used:
        logger.info("[Content Editor] scored overflow: processed %d extra verified candidate(s), %d clean total",
                    overflow_used, len(clean))

    # Production resilience: unreviewed translations are dropped as long as enough
    # clean verified items (primary + spares) remain. Never un-flag an untranslated
    # story or one that failed provenance verification.
    min_required = int(os.getenv("MIN_VERIFIED_COUNT", "5"))
    floor_required = max(min_required, target)
    reserve_goal = target + spares
    strippable = [
        it for it in flagged
        if not it.get("translation_incomplete") and it.get("verification_passed") is not False
    ]
    untranslated = [it for it in flagged if it.get("translation_incomplete")]
    unverified_flagged = [it for it in flagged if it.get("verification_passed") is False]
    promoted_strippable = 0
    if strippable and len(clean) < reserve_goal:
        needed_primary = max(0, floor_required - len(clean))
        needed_total = reserve_goal - len(clean)
        take_count = min(needed_total, len(strippable))
        if needed_primary:
            logger.warning("[Content Editor] Clean items short of target (%d < %d); stripping the "
                           "provenance flag from %d item(s) with complete Hindi; %d item(s) with "
                           "untranslated Hindi stay excluded", len(clean), floor_required,
                           min(needed_primary, len(strippable)), len(untranslated))
        else:
            logger.info("[Content Editor] Promoting %d complete-Hindi flagged reserve item(s) to sustain "
                        "Stage 16 reserve pool (%d -> %d)", take_count, len(clean), len(clean) + take_count)
        for item in strippable[:take_count]:
            item["needs_review"] = False
            clean.append(item)
            promoted_strippable += 1
    elif flagged:
        logger.warning("[Content Editor] Dropped %d unreviewed item(s); proceeding with %d verified clean items",
                       len(flagged), len(clean))

    if not clean and untranslated:
        logger.error("[Content Editor] AI translation unavailable: none of %d stories has validated "
                     "Hindi (translation_stats=%s). Failing closed — no edition with English in the "
                     "Hindi fields is produced.", len(untranslated), content.get("translation_stats"))
        return 1
    if not clean:
        logger.error("Content builder produced no items")
        return 1
    clean_primary = sorted(
        [it for it in clean if str(it.get("event_id") or "") in primary_set],
        key=lambda it: primary_rank.get(str(it.get("event_id") or ""), 10**9),
    )
    clean_reserves = [it for it in clean if str(it.get("event_id") or "") not in primary_set]

    def _story_has_substantive_body(it: Dict[str, Any]) -> bool:
        if it.get("shallow_source"):
            return False
        def _norm_txt(x: Any) -> str:
            return re.sub(r"[^0-9a-z\u0900-\u097f]+", " ", str(x or "").lower()).strip()
        head_n = _norm_txt(it.get("headline_en"))
        for k in list(it.get("key_points_en") or []) + [it.get("summary_en"), it.get("detailed_explanation_en")]:
            n = _norm_txt(k)
            if n and n != head_n and not head_n.startswith(n) and len(n.split()) >= 4:
                return True
        return False

    # Replace headline-only primary stories with verified full-body reserves when available
    demoted_headline_only: List[Dict[str, Any]] = []
    for idx, p_it in enumerate(list(clean_primary)):
        if not _story_has_substantive_body(p_it):
            rep_idx = next((r_i for r_i, r_it in enumerate(clean_reserves) if _story_has_substantive_body(r_it)), None)
            if rep_idx is not None:
                rep_it = clean_reserves.pop(rep_idx)
                logger.warning(
                    "[Content Editor] replaced headline-only primary story %s with full-body reserve %s",
                    p_it.get("event_id"),
                    rep_it.get("event_id"),
                )
                clean_primary[idx] = rep_it
                demoted_headline_only.append(p_it)
    clean_reserves.extend(demoted_headline_only)
    clean = clean_primary + clean_reserves

    kept_primary_eids = {str(it.get("event_id") or "") for it in clean_primary}
    flagged_by_eid = {str(it.get("event_id") or ""): it for it in flagged if it.get("event_id")}
    for peid in primary_eids:
        if peid not in kept_primary_eids:
            f_it = flagged_by_eid.get(peid)
            reason = (
                "untranslated" if (f_it and f_it.get("translation_incomplete"))
                else ("verification_failed" if (f_it and f_it.get("verification_passed") is False)
                      else ("needs_review" if f_it else "skipped_or_unbuilt"))
            )
            logger.warning("[Content Editor] primary story %s excluded (reason=%s)", peid, reason)

    if len(clean) < target:
        logger.warning("[Content Editor] only %d/%d stories after reserve backfill", len(clean), target)
    content["items"] = clean[:target]
    content["reserve_items"] = clean[target:]
    content["stage12_stats"] = {
        "target": target,
        "spares_target": spares,
        "reserves_initial": initial_reserves_count,
        "overflow_scored_used": overflow_used,
        "strippable_promoted": promoted_strippable,
        "untranslated_excluded": len(untranslated),
        "unverified_excluded": len(unverified_flagged),
        "reserves_available": len(content["reserve_items"]),
    }
    try:
        from pipeline.educational_writer import enrich_edition_educational
        enrich_edition_educational(content)
    except Exception as exc:
        logger.warning("[Content Editor] Educational enrichment skipped: %s", exc)
    try:
        from pipeline.hindi_editor import audit_edition_hindi, edit_edition_hindi
        edit_edition_hindi(content)
        rep = audit_edition_hindi(content)
        content["hindi_quality_report"] = rep
        if strict and not rep.get("passed", True):
            critical_eids = {
                str(f.get("scope") or "").split(":")[1]
                for f in (rep.get("issues") or [])
                if f.get("severity") == "error" and str(f.get("scope") or "").startswith("item:")
            }
            if critical_eids and content["reserve_items"]:
                good_reserves = []
                bad_reserves = []
                for res in content["reserve_items"]:
                    sub = {"items": [res], "one_liners": []}
                    edit_edition_hindi(sub)
                    if audit_edition_hindi(sub).get("passed", True):
                        good_reserves.append(sub["items"][0])
                    else:
                        bad_reserves.append(res)
                replaced = 0
                new_items = []
                for it in content["items"]:
                    if str(it.get("event_id") or "") in critical_eids and good_reserves:
                        new_items.append(good_reserves.pop(0))
                        replaced += 1
                    else:
                        new_items.append(it)
                if replaced:
                    content["items"] = new_items
                    content["reserve_items"] = good_reserves + bad_reserves
                    rep = audit_edition_hindi(content)
                    content["hindi_quality_report"] = rep
                    logger.warning("[Content Editor] Replaced %d item(s) with unresolved Hindi defects using reserves", replaced)
            if not rep.get("passed", True):
                logger.warning("[Content Editor] Hindi quality audit flagged %d unresolved critical defect(s)",
                               rep.get("critical_count", 0))
    except Exception as exc:
        logger.warning("[Content Editor] Hindi audit skipped: %s", exc)
    from pipeline.content import refresh_content_summaries
    refresh_content_summaries(content)
    try:
        from pipeline.completeness import validate_content_completeness
        comp_rep = validate_content_completeness(content)
        content["educational_completeness_report"] = comp_rep.to_dict()
        logger.info(
            "[Content Editor] Educational completeness score=%.1f/100 (passed=%s, complete=%d/%d)",
            comp_rep.educational_score, comp_rep.passed, comp_rep.complete_items, comp_rep.total_items,
        )
    except Exception as exc:
        logger.warning("[Content Editor] Completeness telemetry skipped: %s", exc)

    write_json_atomic(out_path, content)
    try:
        partial_path.unlink(missing_ok=True)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
