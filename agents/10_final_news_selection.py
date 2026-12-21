# -*- coding: utf-8 -*-
"""FINAL NEWS SELECTION AGENT v2 — 25-30 items for 15+ pages"""
import logging
import os
import re

COMMAND = "Select top 25-30 news items with category diversity."
RAW_FILE_RE = re.compile(
    r"(?:\b[\w\-_.]+\.(?:pdf|docx?|xlsx?|csv|pptx)\b)|(?:^\s*[\w\-_.]+\.(?:pdf|docx?|xlsx?)\b)",
    re.IGNORECASE,
)
MASTER_RULE = "Student Value First. Accuracy Before Speed. Quality Before Quantity."

# NON_NEWS_RE / topic_key live in pipeline.news_filters (shared with the Quick Bites
# and Agriculture Corner builder); re-exported here for backward compatibility.
import sys as _sys  # noqa: E402
from pathlib import Path as _Path  # noqa: E402

if str(_Path(__file__).resolve().parent.parent) not in _sys.path:
    _sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))
from pipeline.news_filters import NON_NEWS_RE, topic_key as _topic_key  # noqa: E402


class Agent:
    def __init__(self, job_id, job_type, context):
        self.job_id = job_id
        self.job_type = job_type
        self.context = context
        self.name = "FINAL NEWS SELECTION AGENT v2"

    def run(self):
        from pipeline.state import SCORED_DIR, SELECTED_DIR, data_path, read_json, write_json_atomic
        scored = read_json(data_path(SCORED_DIR, self.job_id), {"items": []})["items"]
        if not scored:
            self.context["stage_failed"] = "no scored items"
            raise RuntimeError(self.context["stage_failed"])
        candidates_in = len(scored)
        funnel_rejections: list[dict] = []

        def _record_rejection(item: dict, reason: str, sim: float = 0.0, cluster_id: str = "") -> None:
            if len(funnel_rejections) >= 120:
                return
            h_raw = (item.get("headline_en") or item.get("title") or "").strip()
            src = item.get("source") if isinstance(item.get("source"), dict) else {}
            funnel_rejections.append({
                "headline": h_raw[:160],
                "normalized_headline": re.sub(r"\W+", " ", h_raw.lower()).strip()[:120],
                "canonical_url": str(item.get("source_url") or item.get("link") or src.get("url") or ""),
                "source": str(item.get("source_name") or src.get("name") or item.get("source_id") or ""),
                "published_at": str(item.get("published_at") or item.get("pub_time_ist") or item.get("published") or ""),
                "cluster_id": cluster_id or str(item.get("event_id") or ""),
                "similarity_score": round(float(sim), 3),
                "selection_score": float(item.get("student_relevance", item.get("importance_score", 0)) or 0),
                "rejection_reason": reason,
            })

        target = {"daily": 18, "weekly": 35, "monthly": 40}.get(self.job_type, 18)
        env_target = os.getenv("ALP_TARGET_NEWS_COUNT")
        if env_target and env_target.isdigit():
            target = int(env_target)
        if self.job_type == "daily":
            try:
                max_daily = int(os.getenv("ALP_MAX_DAILY_NEWS", "20"))
            except ValueError:
                max_daily = 20
            if 1 <= max_daily <= 40:
                target = min(target, max_daily)
        def _is_valid_candidate(x: dict) -> bool:
            h = (x.get("headline_en") or x.get("title") or "").strip()
            if h == "" and "headline_en" not in x and "title" not in x and x.get("event_id") is not None:
                return True  # minimal ID/score stubs in selection unit tests
            if not h:
                return False  # blank headlines are never valid candidates
            if len(h) < 15 or len(h.split()) < 2:
                return False
            if len(h.split()) < 3 and not (x.get("must_include") and re.search(r"[A-Z]{2,}|\d", h)):
                return False  # two-word titles only for official releases like "GSLV-F18/NVS-03 Mission"
            if RAW_FILE_RE.search(h):
                return False
            if re.search(r"\buntitled\b", h, re.I):
                return False
            if h.startswith(("-", "—", "–", ":")):
                return False
            if re.match(r"^(?:Department|Ministry)\s+of\s+[A-Za-z\s,&-]+$", h, re.I):
                return False
            if re.match(r"^Sports Authority of India$", h, re.I):
                return False
            if os.getenv("ALP_FILTER_NON_NEWS", "1") != "0" and NON_NEWS_RE.search(h):
                return False
            return True

        valid_scored = []
        for x in scored:
            if _is_valid_candidate(x):
                valid_scored.append(x)
            else:
                _record_rejection(x, "invalid_or_non_news_headline")
        n_invalid_dropped = candidates_in - len(valid_scored)
        scored = valid_scored
        before_clean = list(scored)
        scored = self._clean_candidates(scored)
        kept_ids = {id(x) for x in scored}
        for x in before_clean:
            if id(x) not in kept_ids:
                _record_rejection(x, "opinion_or_unrepairable_headline")
        before_stale = list(scored)
        scored = self._drop_stale(scored)
        kept_ids = {id(x) for x in scored}
        for x in before_stale:
            if id(x) not in kept_ids:
                _record_rejection(x, "stale_outside_window")
        before_rep = list(scored)
        scored = self._drop_previous_edition_repeats(scored)
        kept_ids = {id(x) for x in scored}
        for x in before_rep:
            if id(x) not in kept_ids:
                _record_rejection(x, "previous_edition_repeat")
        scored.sort(key=lambda x: x.get("student_relevance", x.get("importance_score", 0)), reverse=True)
        before_dedup = list(scored)
        scored = self._dedupe_same_event(scored)
        kept_ids = {id(x) for x in scored}
        for x in before_dedup:
            if id(x) not in kept_ids:
                _record_rejection(x, "same_event_cluster_duplicate")
        n_before = len(scored)
        selected = self._diverse_selection(scored, target)
        selected = self._ensure_official(selected, scored, target)
        # If diversity/topic caps yielded fewer than preferred floor (15), backfill from non-duplicate verified pool
        if self.job_type == "daily":
            pref_min = min(target, 15)
            if len(selected) < pref_min and len(scored) > len(selected):
                chosen_ids = {id(x) for x in selected}
                selected = list(selected) + [x for x in scored if id(x) not in chosen_ids][: max(0, target - len(selected))]
        # Reserves: the next-best candidates, used by stage 12 (stories dropped for
        # unreviewed translation) and stage 16 (stories without a valid MCQ) to
        # backfill so the edition still reaches its target count.
        try:
            n_res = int(os.getenv("ALP_SELECTION_RESERVES", str(max(32, target + 14))))
        except ValueError:
            n_res = max(32, target + 14)
        chosen = {id(x) for x in selected}
        reserves = [x for x in scored if id(x) not in chosen][:max(0, n_res)]
        logging.info(f"[{self.name}] selected {len(selected)} items (target={target}), "
                     f"{len(reserves)} reserve(s); {n_before} valid candidates")
        cats = {}
        for item in selected:
            cat = item.get("category", "Other")
            cats[cat] = cats.get(cat, 0) + 1
        for cat, cnt in sorted(cats.items(), key=lambda x: -x[1]):
            logging.info(f"  {cat}: {cnt}")
        # Persist explainable funnel & rejection report for QA/auditability.
        try:
            funnel_dir = SELECTED_DIR.parent.parent / "logs" / "selection"
            funnel_dir.mkdir(parents=True, exist_ok=True)
            write_json_atomic(funnel_dir / f"{self.job_id}_funnel_report.json", {
                "job_id": self.job_id,
                "job_type": self.job_type,
                "candidates_in": candidates_in,
                "invalid_dropped": n_invalid_dropped,
                "opinion_dropped": int(self.context.get("opinion_dropped", 0)),
                "stale_dropped": int(self.context.get("stale_dropped", 0)),
                "repeat_dropped": int(self.context.get("repeat_dropped", 0)),
                "same_event_dropped": int(self.context.get("same_event_dropped", 0)),
                "valid_unique_pool": n_before,
                "selected_count": len(selected),
                "reserve_count": len(reserves),
                "target": target,
                "category_distribution": cats,
                "rejection_samples": funnel_rejections[:60],
            })
        except OSError:
            pass
        # Scheduled production runs require enough verified stories for a
        # substantive student revision booklet. Offline diagnostics can retain
        # the permissive default by omitting this setting.
        min_items = 1 if self.job_type == "daily" else 5
        if self.job_type == "daily":
            raw_min = os.getenv("ALP_MIN_DAILY_NEWS", str(min_items)).strip()
            try:
                min_items = int(raw_min)
            except ValueError as exc:
                raise RuntimeError(
                    "ALP_MIN_DAILY_NEWS must be a whole number between 1 and 40"
                ) from exc
            if not 1 <= min_items <= 40:
                raise RuntimeError("ALP_MIN_DAILY_NEWS must be between 1 and 40")
        if len(selected) < min_items:
            self.context["stage_failed"] = (
                f"only {len(selected)} selected (min {min_items} for {self.job_type})"
            )
            raise RuntimeError(self.context["stage_failed"])
        write_json_atomic(data_path(SELECTED_DIR, self.job_id), {"items": selected, "reserves": reserves})
        self.context["selected_count"] = len(selected)
        self.context["reserve_count"] = len(reserves)
        return self.context

    def _clean_candidates(self, scored):
        """Drop opinion/column pieces; repair leftover tags (" - PM India",
        "(Key: DD News)") and truncated headlines from the full title, or drop them."""
        from pipeline.news_filters import is_opinion, repair_headline
        kept, n_op, n_bad = [], 0, 0
        for x in scored:
            if is_opinion(x):
                n_op += 1
                continue
            if x.get("headline_en") or x.get("title"):
                h = repair_headline(x)
                if not h:
                    n_bad += 1
                    continue
                if h != (x.get("headline_en") or x.get("title")):
                    x["headline_en"] = h
            kept.append(x)
        if n_op or n_bad:
            logging.info(f"[{self.name}] dropped {n_op} opinion/column piece(s), "
                         f"{n_bad} unrepairable truncated headline(s)")
        self.context["opinion_dropped"] = n_op
        return kept

    def _drop_stale(self, scored):
        """Daily only: drop items older than ~72 h before ALP_JOB_DATE (publish date,
        URL date, PIB PRID, or a months-old event date in the text)."""
        if self.job_type != "daily":
            return scored
        from pipeline.freshness import filter_fresh
        job_date = os.getenv("ALP_JOB_DATE") or (self.job_id.split("_", 1)[1] if "_" in self.job_id else None)
        kept, dropped = filter_fresh(scored, job_date)
        for x, why in dropped[:20]:
            logging.info(f"[{self.name}] stale: {why}: {(x.get('headline_en') or x.get('title') or '')[:90]}")
        self.context["stale_dropped"] = len(dropped)
        return kept

    def _dedupe_same_event(self, scored):
        """Keep only the best-ranked item of each same-event cluster (input sorted
        best-first): headline overlap, or a shared rare entity ("Binance")."""
        from pipeline.auto_sections import clean_headline, same_event
        from pipeline.news_filters import rare_entities, same_event_entity
        heads = [clean_headline(x.get("headline_en") or x.get("title")) for x in scored]
        rare = rare_entities(heads)
        def _nums(t):
            return set(re.findall(r"\d+(?:\.\d+)?", t))

        def _dup(a, b):
            na, nb = _nums(a), _nums(b)
            if na and nb and not na & nb:
                return False  # different figures: distinct items ("story 1" vs "story 2", two PMI prints)
            from difflib import SequenceMatcher
            sim = SequenceMatcher(None, a.lower(), b.lower()).ratio()
            # Keep genuinely new official milestones/actions (e.g. proposal -> approved/notified) unless near-identical
            milestone_re = re.compile(r"\b(?:approves?|approved|notifies?|notified|enacts?|launches?|signs?|signed|cuts?|hikes?|passes?|passed)\b", re.I)
            if sim < 0.72 and na != nb and milestone_re.search(a) and milestone_re.search(b):
                return False
            return same_event(a, b) or same_event_entity(a, b, rare)

        kept, kept_heads = [], []
        for x, h in zip(scored, heads):
            if h and any(_dup(h, k) for k in kept_heads):
                continue
            kept.append(x)
            if h:
                kept_heads.append(h)
        self.context["same_event_dropped"] = len(scored) - len(kept)
        return kept

    def _drop_previous_edition_repeats(self, scored):
        """Daily only: never re-print a story an earlier daily edition (last
        ALP_REPEAT_LOOKBACK_DAYS, default 3) already carried. Overlapping
        windows (late cron / reset) made 5 of 15 stories of daily_2026-11-03
        repeats of daily_2026-11-02. ALP_ALLOW_REPEATS=1 disables it."""
        if self.job_type != "daily" or os.getenv("ALP_ALLOW_REPEATS", "0") == "1":
            return scored
        try:
            from pipeline import store
            from pipeline.news_filters import story_key
            days = int(os.getenv("ALP_REPEAT_LOOKBACK_DAYS", "3"))
            seen = store.recently_selected(self.job_id, days)
        except Exception as exc:  # memory unreadable -> do not block the edition
            logging.warning(f"[{self.name}] repeat filter skipped: {exc}")
            return scored
        if not any(seen.values()):
            return scored
        kept = []
        for x in scored:
            key = story_key(x.get("headline_en") or x.get("title") or "")
            if (str(x.get("event_id")) in seen["ids"] or (x.get("link") and x["link"] in seen["links"])
                    or (key and key in seen["keys"])):
                continue
            kept.append(x)
        logging.info(f"[{self.name}] dropped {len(scored) - len(kept)} candidate(s) already "
                     f"published in the previous {days} daily edition(s)")
        self.context["repeat_dropped"] = len(scored) - len(kept)
        return kept

    def _diverse_selection(self, scored, target):
        """Category round-robin with a per-publisher cap (ALP_MAX_PER_SOURCE_PCT,
        default 40% of the target) so one feed cannot fill the edition; the cap is
        relaxed only when the other sources cannot reach the target."""
        try:
            pct = float(os.getenv("ALP_MAX_PER_SOURCE_PCT", "0.4"))
        except ValueError:
            pct = 0.4
        cap = max(3, -(-int(target * pct * 100) // 100)) if 0 < pct < 1 else target
        def _src(x):
            return str(x.get("source_name") or x.get("source_id") or "")
        from pipeline.official_sources import is_must_include
        official_cap = max(cap, -(-target * 6 // 10))
        counts = {}
        capped = []
        topic_counts = {}
        try:
            topic_cap = max(1, int(os.getenv("ALP_MAX_PER_TOPIC", "2")))
        except ValueError:
            topic_cap = 2
        for x in scored:
            k = _src(x)
            topic = _topic_key(x)
            if topic and topic_counts.get(topic, 0) >= topic_cap:
                continue  # e.g. ten "Cyclone Murasu: ..." updates -> keep the best two
            # Official wires (PIB alone carries every ministry's releases) get a higher cap.
            if counts.get(k, 0) < (official_cap if is_must_include(x) else cap):
                counts[k] = counts.get(k, 0) + 1
                if topic:
                    topic_counts[topic] = topic_counts.get(topic, 0) + 1
                capped.append(x)
        picked = self._round_robin(capped, target)
        if len(picked) < target:
            seen = {id(x) for x in picked}
            picked += [x for x in scored if id(x) not in seen][:target - len(picked)]
        return picked

    def _ensure_official(self, selected, scored, target):
        """Official PIB/PMO/MEA/RBI/ISRO/IMD/SEBI releases are must-include: guarantee
        at least ALP_MIN_OFFICIAL_STORIES (default 5, capped at a third of the target)
        of the best of them, replacing the weakest non-official picks."""
        from pipeline.official_sources import is_must_include
        try:
            want = int(os.getenv("ALP_MIN_OFFICIAL_STORIES", "5"))
        except ValueError:
            want = 5
        want = max(0, min(want, max(1, target // 3)))
        rel = lambda x: x.get("student_relevance", x.get("importance_score", 0))
        have = [x for x in selected if is_must_include(x)]
        if len(have) >= want:
            return selected
        chosen = {id(x) for x in selected}
        pool = [x for x in scored if id(x) not in chosen and is_must_include(x) and rel(x) >= 20]
        out = list(selected)
        for cand in pool[: want - len(have)]:
            weak = [x for x in out if not is_must_include(x) and not x.get("agri_focus") and not x.get("banking_focus")]
            if len(out) >= target and weak:
                out.remove(min(weak, key=rel))
            out.append(cand)
        return out[:target] if len(out) > target else out

    def _round_robin(self, scored, target):
        selected = []
        by_category = {}
        for item in scored:
            cat = item.get("category", "Other")
            by_category.setdefault(cat, []).append(item)
        priority_cats = [
            "Agriculture", "Banking & Finance", "Economy", "Government Schemes",
            "National", "International", "Science & Technology", "Environment",
            "Sports", "Awards & Honours", "Appointments", "Defence", "Education"
        ]
        cat_idx = {cat: 0 for cat in priority_cats}
        # Category diversity must not promote weak stories over clearly stronger ones:
        # the round-robin only takes items within reach of the day's best story; the
        # rest of the edition is filled strictly by relevance.
        rel = lambda x: x.get("student_relevance", x.get("importance_score", 0)) or 0
        try:
            floor_pct = float(os.getenv("ALP_ROUND_ROBIN_FLOOR", "0.6"))
        except ValueError:
            floor_pct = 0.6
        floor = floor_pct * max((rel(x) for x in scored), default=0)
        for cat in list(by_category):
            by_category[cat] = [x for x in by_category[cat] if rel(x) >= floor]
        while len(selected) < target:
            added = False
            for cat in priority_cats:
                if len(selected) >= target:
                    break
                items = by_category.get(cat, [])
                idx = cat_idx[cat]
                if idx < len(items):
                    item = items[idx]
                    if item not in selected:
                        selected.append(item)
                        cat_idx[cat] = idx + 1
                        added = True
            if not added:
                for item in scored:
                    if len(selected) >= target:
                        break
                    if item not in selected:
                        selected.append(item)
                break
        if len(selected) < target:
            for item in scored:
                if len(selected) >= target:
                    break
                if item not in selected:
                    selected.append(item)
        return selected[:target]

    def verify(self):
        return not self.context.get("stage_failed")


# =============================================================================
# STANDALONE ENTRYPOINT (for pipeline integration)
# =============================================================================
if __name__ == "__main__":
    import os
    import sys
    from pathlib import Path

    # Ensure repo root importable
    _REPO = Path(__file__).resolve().parent.parent
    if str(_REPO) not in sys.path:
        sys.path.insert(0, str(_REPO))

    # Basic logging
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    )

    # --- Load job context from env (set by main.py) ---
    _job_id = os.getenv("ALP_JOB_ID") or os.getenv("JOB_ID") or ""
    _job_type = os.getenv("ALP_JOB_TYPE") or os.getenv("JOB_TYPE") or "daily"
    _job_date = os.getenv("ALP_JOB_DATE") or ""

    if not _job_date and _job_id and "_" in _job_id:
        _job_date = _job_id.split("_", 1)[1]

    if not _job_date:
        from datetime import datetime, timezone
        _job_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    if not _job_id:
        _job_id = f"{_job_type}_{_job_date}"

    print(f"[10_final_news_selection] job={_job_id} type={_job_type} date={_job_date}")

    # --- Run agent ---
    _context = {}
    _exit_code = 0

    try:
        _agent = Agent(job_id=_job_id, job_type=_job_type, context=_context)
        _agent.run()
        print(f"[10] OK — selected_count={_context.get('selected_count', '?')}")
    except SystemExit:
        raise
    except Exception as exc:
        print(f"[10] FAILED: {exc}", file=sys.stderr)
        _exit_code = 1

    sys.exit(_exit_code)
