# -*- coding: utf-8 -*-
"""Programmatic MCQ 85/5/5/5 Category Distribution & Reserve Pool.

Enforces target competitive-exam category distribution:
  - current_affairs : 85%
  - static_gk       :  5%
  - agriculture     :  5%
  - quick_bites     :  5%

Uses Hamilton (largest-remainder) rounding with a deterministic tie-breaker and
emits a transparent accounting ledger (target_counts, actual_counts,
actual_ratios, deviations, reserve_pool_counts). Every generated MCQ still
passes `pipeline.content.validate_mcqs` and `pipeline.mcq_examiner.examine_mcq`.
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

TARGET_RATIOS: Dict[str, float] = {
    "current_affairs": 0.85,
    "static_gk": 0.05,
    "agriculture": 0.05,
    "quick_bites": 0.05,
}

# Deterministic tie-breaker order for Hamilton remainder allocation
CATEGORY_PRIORITY: Tuple[str, ...] = (
    "current_affairs",
    "agriculture",
    "static_gk",
    "quick_bites",
)

_AGRI_RE = re.compile(
    r"\b(?:agricultur(?:e|al)|farmer|farmers|crop|crops|kharif|rabi|zaid|msp|"
    r"minimum\s+support\s+price|icar|nabard|pm-kisan|fpo|horticultur|fisheries|"
    r"dairy|animal\s+husbandry|livestock|irrigation|fertilizer|urea|soil\s+health|"
    r"wheat|paddy|rice|sugarcane|cotton|oilseed|pulses|millet|mandi|kisan)\b",
    re.I,
)

_HQ_CITIES: Dict[str, str] = {
    "New Delhi": "नई दिल्ली",
    "Mumbai": "मुंबई",
    "Bengaluru": "बेंगलुरु",
    "Hyderabad": "हैदराबाद",
    "Chennai": "चेन्नई",
    "Kolkata": "कोलकाता",
    "Pune": "पुणे",
    "Lucknow": "लखनऊ",
    "Ahmedabad": "अहमदाबाद",
    "Jaipur": "जयपुर",
}

_STATIC_YEARS: Tuple[str, ...] = (
    "1929", "1935", "1955", "1958", "1964", "1969", "1975", "1982", "1988", "1992", "1999", "2015",
)


def compute_category_quotas(total: int) -> Dict[str, Any]:
    """Allocate `total` MCQs across 85/5/5/5 using Hamilton largest-remainder rounding."""
    n = max(0, int(total or 0))
    if n == 0:
        return {
            "total": 0,
            "rounding_method": "largest_remainder_hamilton",
            "target_ratios": dict(TARGET_RATIOS),
            "raw_targets": {k: 0.0 for k in CATEGORY_PRIORITY},
            "target_counts": {k: 0 for k in CATEGORY_PRIORITY},
            "remainders": {k: 0.0 for k in CATEGORY_PRIORITY},
        }
    raw = {k: n * TARGET_RATIOS[k] for k in CATEGORY_PRIORITY}
    floors = {k: int(math.floor(raw[k])) for k in CATEGORY_PRIORITY}
    remainders = {k: round(raw[k] - floors[k], 6) for k in CATEGORY_PRIORITY}
    leftover = n - sum(floors.values())
    ranked = sorted(
        CATEGORY_PRIORITY,
        key=lambda k: (-remainders[k], CATEGORY_PRIORITY.index(k)),
    )
    for k in ranked[:leftover]:
        floors[k] += 1
    return {
        "total": n,
        "rounding_method": "largest_remainder_hamilton",
        "tie_break_order": list(CATEGORY_PRIORITY),
        "target_ratios": dict(TARGET_RATIOS),
        "raw_targets": {k: round(raw[k], 4) for k in CATEGORY_PRIORITY},
        "target_counts": floors,
        "remainders": remainders,
    }


def is_agriculture_item(ci: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(ci, dict):
        return False
    cat = str(ci.get("category") or "").strip().lower()
    if "agri" in cat or "rural" in cat or "farm" in cat:
        return True
    tags = " ".join(str(t) for t in (ci.get("domain_tags") or ci.get("tags") or []))
    if _AGRI_RE.search(tags):
        return True
    blob = " ".join(str(ci.get(k) or "") for k in ("headline_en", "summary_en", "detailed_explanation_en"))
    return bool(_AGRI_RE.search(blob))


def classify_mcq_category(mcq: Dict[str, Any], item: Optional[Dict[str, Any]] = None) -> str:
    explicit = str(mcq.get("mcq_category") or "").strip().lower()
    if explicit in TARGET_RATIOS:
        return explicit
    mtype = str(mcq.get("type") or "").strip().lower()
    if mtype == "static-gk":
        return "static_gk"
    if mtype == "quick-bite":
        return "quick_bites"
    if mtype == "agriculture" or (item and is_agriculture_item(item)):
        return "agriculture"
    return "current_affairs"


def _salt_pick(options: Iterable[str], salt: str, limit: int) -> List[str]:
    ranked = sorted(
        options,
        key=lambda val: hashlib.sha1(f"{salt}|{val}".encode("utf-8")).hexdigest(),
    )
    return ranked[:limit]


def build_static_gk_candidate(
    ci: Dict[str, Any],
    evidence: str,
    seen_q: Set[str],
    validator_fn: Callable[[Dict[str, Any], Dict[str, Any], Set[str]], bool],
) -> Optional[Dict[str, Any]]:
    """Build a verified bilingual Static GK MCQ from static_gk_db / item static_gk_pairs."""
    from pipeline.static_gk_db import lookup_static_gk_for_text

    pairs: List[Tuple[str, str]] = []
    for p in (ci.get("static_gk_pairs") or []):
        if isinstance(p, dict) and p.get("en"):
            pairs.append((str(p["en"]).strip(), str(p.get("hi") or "").strip()))
        elif isinstance(p, (list, tuple)) and len(p) >= 2:
            pairs.append((str(p[0]).strip(), str(p[1]).strip()))
    pairs.extend(lookup_static_gk_for_text(evidence))

    ev_low = evidence.lower()
    eid = str(ci.get("event_id") or "")
    hl_en = str(ci.get("headline_en") or "").strip()

    for en_fact, hi_fact in pairs:
        if not en_fact or not hi_fact:
            continue
        # Pattern 1: "<ORG> is headquartered in <City>[, <State>]."
        m_hq = re.match(
            r"^(?P<org>[A-Za-z0-9().,&\-\s]{3,80}?)\s+is\s+headquartered\s+in\s+(?P<city>[A-Za-z ]{3,30})(?:,|\.)",
            en_fact,
        )
        if m_hq:
            org = m_hq.group("org").strip()
            city = m_hq.group("city").strip()
            city_hi = _HQ_CITIES.get(city)
            if city_hi and city.lower() not in hl_en.lower():
                distractors = [
                    (c, _HQ_CITIES[c])
                    for c in _HQ_CITIES
                    if c != city and c.lower() not in ev_low and c.lower() not in en_fact.lower()
                ]
                picked = _salt_pick([d[0] for d in distractors], f"hq|{eid}|{org}", 4)
                if len(picked) == 4:
                    opts_pairs = [(city, city_hi)] + [(c, _HQ_CITIES[c]) for c in picked]
                    shift = int(hashlib.sha1(f"{eid}|{city}".encode("utf-8")).hexdigest(), 16) % 5
                    opts_pairs = opts_pairs[shift:] + opts_pairs[:shift]
                    ans_letter = "ABCDE"[opts_pairs.index((city, city_hi))]
                    cand = {
                        "type": "static-gk",
                        "mcq_category": "static_gk",
                        "question_en": f"Where is the headquarters of {org} located?",
                        "question_hi": f"{org} का मुख्यालय कहाँ स्थित है?",
                        "options": [f"{e} / {h}" for e, h in opts_pairs],
                        "correct": ans_letter,
                        "explanation_en": en_fact,
                        "explanation_hi": hi_fact,
                        "exam_point": f"{org} HQ: {city}",
                        "event_id": eid,
                        "source_url": (ci.get("source") or {}).get("url", "") if isinstance(ci.get("source"), dict) else "",
                    }
                    # Ensure verified DB fact is present in item's exam_fact_en so evidence checks stay grounded
                    orig_exam_fact = str(ci.get("exam_fact_en") or "")
                    if en_fact not in orig_exam_fact and en_fact.lower() not in ev_low:
                        ci["exam_fact_en"] = (orig_exam_fact + " " + en_fact).strip()
                    if validator_fn(cand, ci, seen_q):
                        return cand
                    ci["exam_fact_en"] = orig_exam_fact

        # Pattern 2: "<ORG> was established on/in ... <YEAR>."
        m_yr = re.match(
            r"^(?P<org>[A-Za-z0-9().,&\-\s]{3,80}?)\s+was\s+(?:established|founded|set\s+up)\s+.*?\b(?P<year>(?:19|20)\d{2})\b",
            en_fact,
        )
        if m_yr:
            org = m_yr.group("org").strip()
            year = m_yr.group("year")
            if year not in hl_en:
                yr_pool = [y for y in _STATIC_YEARS if y != year and y not in ev_low and y not in en_fact]
                picked = _salt_pick(yr_pool, f"yr|{eid}|{org}", 4)
                if len(picked) == 4:
                    opts_pairs = [(year, year)] + [(y, y) for y in picked]
                    shift = int(hashlib.sha1(f"{eid}|{year}".encode("utf-8")).hexdigest(), 16) % 5
                    opts_pairs = opts_pairs[shift:] + opts_pairs[:shift]
                    ans_letter = "ABCDE"[opts_pairs.index((year, year))]
                    cand = {
                        "type": "static-gk",
                        "mcq_category": "static_gk",
                        "question_en": f"In which year was {org} established?",
                        "question_hi": f"{org} की स्थापना किस वर्ष हुई थी?",
                        "options": [f"{e} / {h}" for e, h in opts_pairs],
                        "correct": ans_letter,
                        "explanation_en": en_fact,
                        "explanation_hi": hi_fact,
                        "exam_point": f"{org} estd. {year}",
                        "event_id": eid,
                        "source_url": (ci.get("source") or {}).get("url", "") if isinstance(ci.get("source"), dict) else "",
                    }
                    orig_exam_fact = str(ci.get("exam_fact_en") or "")
                    if en_fact not in orig_exam_fact and en_fact.lower() not in ev_low:
                        ci["exam_fact_en"] = (orig_exam_fact + " " + en_fact).strip()
                    if validator_fn(cand, ci, seen_q):
                        return cand
                    ci["exam_fact_en"] = orig_exam_fact
    return None


def enforce_mcq_distribution(
    mcqs: List[Dict[str, Any]],
    final_items: List[Dict[str, Any]],
    reserves: List[Dict[str, Any]],
    *,
    target_total: Optional[int] = None,
    evidence_fn: Callable[[Dict[str, Any]], str],
    candidates_fn: Callable[[Dict[str, Any], str], List[Dict[str, Any]]],
    validator_fn: Callable[[Dict[str, Any], Dict[str, Any], Set[str]], bool],
    qkey_fn: Callable[[Any], str],
    pools_items: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
    """Rebalance MCQs toward 85/5/5/5 (CA / Static GK / Agriculture / Quick Bites).

    Never lowers quality or emits unvalidated MCQs. Any spare validated MCQs
    are kept in `reserve_pool` in the distribution ledger.
    """
    work_mcqs = [dict(m) for m in (mcqs or []) if isinstance(m, dict)]
    work_items = list(final_items or [])
    work_reserves = list(reserves or [])
    ci_by_id = {str(ci.get("event_id") or ""): ci for ci in work_items if isinstance(ci, dict)}
    seen_q: Set[str] = {qkey_fn(m.get("question_en")) for m in work_mcqs if m.get("question_en")}

    # Tag initial MCQs cleanly
    for m in work_mcqs:
        ci = ci_by_id.get(str(m.get("event_id") or ""))
        m["mcq_category"] = classify_mcq_category(m, ci)

    goal = max(len(work_mcqs), int(target_total or len(work_mcqs) or 0))
    quotas = compute_category_quotas(goal)
    target_counts = quotas["target_counts"]

    reserve_pool: Dict[str, List[Dict[str, Any]]] = {k: [] for k in CATEGORY_PRIORITY}

    def _counts() -> Dict[str, int]:
        c = {k: 0 for k in CATEGORY_PRIORITY}
        for m in work_mcqs:
            cat = m.get("mcq_category", "current_affairs")
            c[cat] = c.get(cat, 0) + 1
        return c

    def _can_replace_ca_slot() -> Optional[int]:
        """Find a replaceable extra current_affairs MCQ (preferring stories that already have >1 MCQ)."""
        counts = _counts()
        if counts["current_affairs"] <= target_counts["current_affairs"] and len(work_mcqs) < goal:
            return None
        per_event: Dict[str, int] = {}
        for m in work_mcqs:
            eid = str(m.get("event_id") or "")
            per_event[eid] = per_event.get(eid, 0) + 1
        # First prefer second questions on a story so every story retains >=1 MCQ
        for idx in range(len(work_mcqs) - 1, -1, -1):
            m = work_mcqs[idx]
            if m.get("mcq_category") == "current_affairs" and per_event.get(str(m.get("event_id") or ""), 0) > 1:
                return idx
        # Otherwise only drop a CA slot if CA exceeds its quota AND overall count exceeds goal
        if counts["current_affairs"] > target_counts["current_affairs"] and len(work_mcqs) >= goal:
            for idx in range(len(work_mcqs) - 1, -1, -1):
                if work_mcqs[idx].get("mcq_category") == "current_affairs":
                    return idx
        return None

    def _add_or_swap(new_mcq: Dict[str, Any], cat: str) -> bool:
        new_mcq["mcq_category"] = cat
        qk = qkey_fn(new_mcq.get("question_en"))
        if qk in seen_q:
            return False
        if len(work_mcqs) < goal:
            seen_q.add(qk)
            work_mcqs.append(new_mcq)
            return True
        rep_idx = _can_replace_ca_slot()
        if rep_idx is not None:
            removed = work_mcqs[rep_idx]
            reserve_pool["current_affairs"].append(removed)
            seen_q.add(qk)
            work_mcqs[rep_idx] = new_mcq
            return True
        return False

    # 1. Fill agriculture quota from agri items or agri reserves
    counts = _counts()
    if counts["agriculture"] < target_counts["agriculture"]:
        # First try promoting an agriculture reserve story if one exists
        rem_reserves = []
        for res in work_reserves:
            if _counts()["agriculture"] < target_counts["agriculture"] and is_agriculture_item(res):
                ev = evidence_fn(res)
                added = False
                for cand in candidates_fn(res, ev):
                    cand_copy = dict(cand)
                    cand_copy["mcq_category"] = "agriculture"
                    if qkey_fn(cand_copy.get("question_en")) not in seen_q and validator_fn(cand_copy, res, seen_q):
                        if str(res.get("event_id") or "") not in ci_by_id:
                            work_items.append(res)
                            ci_by_id[str(res.get("event_id") or "")] = res
                        if _add_or_swap(cand_copy, "agriculture"):
                            added = True
                            break
                if added:
                    continue
            rem_reserves.append(res)
        work_reserves = rem_reserves

        # Next try secondary candidate on existing agri stories
        for ci in list(work_items):
            if _counts()["agriculture"] >= target_counts["agriculture"]:
                break
            if not is_agriculture_item(ci):
                continue
            ev = evidence_fn(ci)
            for cand in candidates_fn(ci, ev):
                cand_copy = dict(cand)
                cand_copy["mcq_category"] = "agriculture"
                if qkey_fn(cand_copy.get("question_en")) not in seen_q and validator_fn(cand_copy, ci, seen_q):
                    if _add_or_swap(cand_copy, "agriculture"):
                        break

    # 2. Fill static_gk quota using verified static_gk_db / item static_gk_pairs
    for ci in list(work_items):
        if _counts()["static_gk"] >= target_counts["static_gk"]:
            break
        ev = evidence_fn(ci)
        sgk = build_static_gk_candidate(ci, ev, seen_q, validator_fn)
        if sgk is not None:
            _add_or_swap(sgk, "static_gk")

    # 3. Fill quick_bites quota using reserve items or concise secondary candidates
    rem_reserves = []
    for res in work_reserves:
        if _counts()["quick_bites"] < target_counts["quick_bites"]:
            ev = evidence_fn(res)
            added = False
            for cand in candidates_fn(res, ev):
                cand_copy = dict(cand)
                cand_copy["type"] = "quick-bite"
                cand_copy["mcq_category"] = "quick_bites"
                if qkey_fn(cand_copy.get("question_en")) not in seen_q and validator_fn(cand_copy, res, seen_q):
                    if str(res.get("event_id") or "") not in ci_by_id:
                        work_items.append(res)
                        ci_by_id[str(res.get("event_id") or "")] = res
                    if _add_or_swap(cand_copy, "quick_bites"):
                        added = True
                        break
            if added:
                continue
        rem_reserves.append(res)
    work_reserves = rem_reserves

    if _counts()["quick_bites"] < target_counts["quick_bites"]:
        for ci in list(work_items):
            if _counts()["quick_bites"] >= target_counts["quick_bites"]:
                break
            ev = evidence_fn(ci)
            for cand in candidates_fn(ci, ev):
                cand_copy = dict(cand)
                cand_copy["type"] = "quick-bite"
                cand_copy["mcq_category"] = "quick_bites"
                if qkey_fn(cand_copy.get("question_en")) not in seen_q and validator_fn(cand_copy, ci, seen_q):
                    if _add_or_swap(cand_copy, "quick_bites"):
                        break

    # 4. Collect spare validated candidates into reserve_pool for Stage 17 resilience
    for ci in list(work_items):
        ev = evidence_fn(ci)
        for cand in candidates_fn(ci, ev)[:2]:
            cat = classify_mcq_category(cand, ci)
            if len(reserve_pool[cat]) >= 5:
                continue
            qk = qkey_fn(cand.get("question_en"))
            if qk not in seen_q and validator_fn(cand, ci, seen_q):
                c_copy = dict(cand)
                c_copy["mcq_category"] = cat
                reserve_pool[cat].append(c_copy)

    # Compute final transparent accounting ledger
    final_counts = _counts()
    actual_total = max(1, len(work_mcqs))
    actual_ratios = {k: round(final_counts[k] / actual_total, 4) for k in CATEGORY_PRIORITY}
    final_quotas = compute_category_quotas(len(work_mcqs))
    deviations = {
        k: final_counts[k] - final_quotas["target_counts"][k]
        for k in CATEGORY_PRIORITY
    }
    max_dev_pct = max(
        round(abs(actual_ratios[k] - TARGET_RATIOS[k]) * 100.0, 2)
        for k in CATEGORY_PRIORITY
    )

    report = {
        "dimension": "content_category",
        "total_mcqs": len(work_mcqs),
        "rounding_method": final_quotas["rounding_method"],
        "tie_break_order": final_quotas["tie_break_order"],
        "target_ratios": dict(TARGET_RATIOS),
        "target_counts": final_quotas["target_counts"],
        "actual_counts": final_counts,
        "actual_ratios": actual_ratios,
        "count_deviations": deviations,
        "max_ratio_deviation_pct": max_dev_pct,
        "reserve_pool_counts": {k: len(v) for k, v in reserve_pool.items()},
    }
    return work_mcqs, work_items, work_reserves, report


# ---------------------------------------------------------------------------
# Dimension B: Independent Question Format Distribution (85 / 5 / 5 / 5)
#   - straight          : 85%
#   - statement_based   :  5%
#   - correctly_matched :  5%
#   - not_incorrect     :  5%
# ---------------------------------------------------------------------------

VALID_QUESTION_FORMATS: Tuple[str, ...] = (
    "straight",
    "statement_based",
    "correctly_matched",
    "not_incorrect",
)

FORMAT_TARGET_RATIOS: Dict[str, float] = {
    "straight": 0.85,
    "statement_based": 0.05,
    "correctly_matched": 0.05,
    "not_incorrect": 0.05,
}

FORMAT_PRIORITY: Tuple[str, ...] = VALID_QUESTION_FORMATS

_MATCH_STEM_RE = re.compile(
    r"(?:\bcorrectly\s+matched\b|\bmatch\s+the\s+following\b|\bmatched\s+pair|\bpair(?:s)?\s+(?:is|are)\s+correctly\b|सही\s+सुमेलित|सुमेलित\s+युग्म)",
    re.I,
)
_NOT_INCORRECT_STEM_RE = re.compile(
    r"(?:\bwhich\s+of\s+the\s+following\b.*\bnot\b|\bis\s+not\s+(?:correct|true|associated|mentioned|part\s+of)\b|\bare\s+not\s+(?:correct|true)\b|\bincorrectly\b|\bnot\s+true\b|सही\s+नहीं|संबद्ध\s+नहीं|उल्लिखित\s+नहीं|असत्य)",
    re.I,
)
_STATEMENT_STEM_RE = re.compile(
    r"(?:\bconsider\s+the\s+following\s+statements\b|\bstatement\s*(?:1|2|i|ii)\b|निम्नलिखित\s+कथनों\s+पर\s+विचार\s+करें|कथन\s*(?:\(I\)|\(II\)|1|2))",
    re.I,
)


def compute_format_quotas(total: int) -> Dict[str, Any]:
    """Allocate `total` MCQs across 85/5/5/5 question formats via Hamilton rounding."""
    n = max(0, int(total or 0))
    if n == 0:
        return {
            "dimension": "question_format",
            "total": 0,
            "rounding_method": "largest_remainder_hamilton",
            "tie_break_order": list(FORMAT_PRIORITY),
            "target_ratios": dict(FORMAT_TARGET_RATIOS),
            "raw_targets": {k: 0.0 for k in FORMAT_PRIORITY},
            "target_counts": {k: 0 for k in FORMAT_PRIORITY},
            "remainders": {k: 0.0 for k in FORMAT_PRIORITY},
            "small_sample_note": "empty_set",
        }
    raw = {k: n * FORMAT_TARGET_RATIOS[k] for k in FORMAT_PRIORITY}
    floors = {k: int(math.floor(raw[k])) for k in FORMAT_PRIORITY}
    remainders = {k: round(raw[k] - floors[k], 6) for k in FORMAT_PRIORITY}
    leftover = n - sum(floors.values())
    ranked = sorted(
        FORMAT_PRIORITY,
        key=lambda k: (-remainders[k], FORMAT_PRIORITY.index(k)),
    )
    for k in ranked[:leftover]:
        floors[k] += 1
    note = (
        f"small_sample_n={n} (<20): 5% raw target={round(n * 0.05, 2)} rounded via Hamilton largest-remainder"
        if n < 20
        else f"n={n}: Hamilton largest-remainder rounding applied"
    )
    return {
        "dimension": "question_format",
        "total": n,
        "rounding_method": "largest_remainder_hamilton",
        "tie_break_order": list(FORMAT_PRIORITY),
        "target_ratios": dict(FORMAT_TARGET_RATIOS),
        "raw_targets": {k: round(raw[k], 4) for k in FORMAT_PRIORITY},
        "target_counts": floors,
        "remainders": remainders,
        "small_sample_note": note,
    }


def infer_stem_question_format(mcq: Dict[str, Any]) -> str:
    """Mutually exclusive stem classifier into one of VALID_QUESTION_FORMATS."""
    q_en = str(mcq.get("question_en") or "")
    q_hi = str(mcq.get("question_hi") or "")
    blob = f"{q_en} {q_hi}"
    if _NOT_INCORRECT_STEM_RE.search(blob):
        return "not_incorrect"
    if _MATCH_STEM_RE.search(blob):
        return "correctly_matched"
    if _STATEMENT_STEM_RE.search(blob):
        return "statement_based"
    return "straight"


def classify_question_format(mcq: Dict[str, Any]) -> str:
    """Return the single canonical question format for `mcq`.

    Stem cues take precedence for structured formats (not_incorrect,
    correctly_matched, statement_based) so a mis-tagged question is never
    counted twice or misclassified.
    """
    stem_fmt = infer_stem_question_format(mcq)
    if stem_fmt != "straight":
        return stem_fmt
    explicit = str(mcq.get("question_type") or "").strip().lower()
    if explicit in VALID_QUESTION_FORMATS:
        return explicit
    return "straight"


def validate_question_formats(
    mcqs: List[Dict[str, Any]],
    *,
    strict: bool = False,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
    """Validate `question_type` on every MCQ and produce non-overlapping format metrics.

    - Every valid MCQ is counted in EXACTLY ONE format bucket.
    - Rejects any MCQ with an invalid `question_type` value or mismatched stem tag.
    - When `strict=True`, rejects MCQs missing `question_type`.
    """
    valid: List[Dict[str, Any]] = []
    rejected: List[Dict[str, Any]] = []
    counts: Dict[str, int] = {k: 0 for k in FORMAT_PRIORITY}

    for m in (mcqs or []):
        if not isinstance(m, dict):
            continue
        errs: List[str] = []
        raw_qt = m.get("question_type")
        qt = str(raw_qt or "").strip().lower()
        stem_fmt = infer_stem_question_format(m)

        if not raw_qt:
            if strict:
                errs.append("missing question_type")
            qt = stem_fmt
        elif qt not in VALID_QUESTION_FORMATS:
            errs.append(f"invalid question_type={raw_qt!r}")
        elif stem_fmt != "straight" and qt != stem_fmt:
            errs.append(f"question_type={qt!r} contradicts stem format={stem_fmt!r}")

        if errs:
            rejected.append({**m, "errors": list(m.get("errors") or []) + errs})
            continue
        counts[qt] = counts.get(qt, 0) + 1
        valid.append(m)

    assert sum(counts.values()) == len(valid), "Format counts must partition valid MCQs with zero overlap"

    n_valid = len(valid)
    denom = max(1, n_valid)
    actual_ratios = {k: round(counts[k] / denom, 4) for k in FORMAT_PRIORITY}
    quotas = compute_format_quotas(n_valid)
    deviations = {k: counts[k] - quotas["target_counts"][k] for k in FORMAT_PRIORITY}
    max_dev_pct = max(
        round(abs(actual_ratios[k] - FORMAT_TARGET_RATIOS[k]) * 100.0, 2)
        for k in FORMAT_PRIORITY
    )

    report = {
        "dimension": "question_format",
        "total_mcqs": n_valid,
        "rejected_count": len(rejected),
        "rounding_method": quotas["rounding_method"],
        "tie_break_order": quotas["tie_break_order"],
        "target_ratios": dict(FORMAT_TARGET_RATIOS),
        "raw_targets": quotas["raw_targets"],
        "target_counts": quotas["target_counts"],
        "actual_counts": counts,
        "actual_ratios": actual_ratios,
        "count_deviations": deviations,
        "max_ratio_deviation_pct": max_dev_pct,
        "small_sample_note": quotas["small_sample_note"],
    }
    return valid, rejected, report


def _headline_clean(ci: Dict[str, Any]) -> Tuple[str, str]:
    en = re.sub(r"^\s*>>\s*", "", str(ci.get("headline_en") or "")).strip()
    hi = re.sub(r"^\s*>>\s*", "", str(ci.get("headline_hi") or "")).strip()
    return en, hi


def build_statement_based_from_mcq(
    base_mcq: Dict[str, Any],
    ci: Dict[str, Any],
    seen_q: Set[str],
    validator_fn: Callable[[Dict[str, Any], Dict[str, Any], Set[str]], bool],
) -> Optional[Dict[str, Any]]:
    """Transform a validated straight MCQ into a grounded `statement_based` MCQ without inventing facts."""
    if not isinstance(base_mcq, dict) or not isinstance(ci, dict):
        return None
    opts = list(base_mcq.get("options") or [])
    letter = str(base_mcq.get("correct") or "")
    if len(opts) != 5 or letter not in "ABCDE":
        return None
    ans_en = str(opts["ABCDE".index(letter)]).split(" / ")[0].strip()

    kps_en = [str(p).strip() for p in (ci.get("key_points_en") or []) if str(p).strip()]
    kps_hi = [str(p).strip() for p in (ci.get("key_points_hi") or []) if str(p).strip()]
    fact1_en = ""
    fact1_hi = ""
    for idx_k, kp in enumerate(kps_en):
        if len(kp) >= 25 and ans_en.lower() not in kp.lower():
            fact1_en = kp.rstrip(".")
            if idx_k < len(kps_hi) and re.search(r"[\u0900-\u097F]", kps_hi[idx_k]) and ans_en.lower() not in kps_hi[idx_k].lower():
                fact1_hi = kps_hi[idx_k].rstrip("।.")
            break
    if not fact1_en:
        hl_en, hl_hi = _headline_clean(ci)
        if len(hl_en) >= 20 and ans_en.lower() not in hl_en.lower():
            fact1_en = hl_en.rstrip(".")
            fact1_hi = hl_hi.rstrip("।.") if re.search(r"[\u0900-\u097F]", hl_hi) and ans_en.lower() not in hl_hi.lower() else ""
    if not fact1_en or not fact1_hi:
        return None

    from pipeline.text_normalize import clip_words as _clip_words
    f1_en = _clip_words(fact1_en, 130).rstrip(".,;:- ")
    f1_hi = _clip_words(fact1_hi, 140).rstrip("।.,;:- ")
    q2_en = _clip_words(str(base_mcq.get("question_en") or "").strip(), 130)
    q2_hi = _clip_words(str(base_mcq.get("question_hi") or "").strip(), 140)
    if not f1_en or not f1_hi or not q2_en or not q2_hi:
        return None
    if not q2_en.endswith("?"):
        q2_en = q2_en.rstrip(".") + "?"
    if not q2_hi.endswith("?"):
        q2_hi = q2_hi.rstrip("।.") + "?"

    cand = dict(base_mcq)
    cand["question_type"] = "statement_based"
    cand["question_en"] = (
        f"Consider the following statements: (I) {f1_en}. "
        f"(II) Which option correctly completes the associated detail: {q2_en}"
    )
    cand["question_hi"] = (
        f"निम्नलिखित कथनों पर विचार करें: (I) {f1_hi}। "
        f"(II) इससे जुड़ा सही विवरण चुनें: {q2_hi}"
    )
    if cand["question_en"] == base_mcq.get("question_en"):
        return None
    if validator_fn(cand, ci, seen_q):
        return cand
    return None


def build_correctly_matched_from_mcq(
    base_mcq: Dict[str, Any],
    ci: Dict[str, Any],
    seen_q: Set[str],
    validator_fn: Callable[[Dict[str, Any], Dict[str, Any], Set[str]], bool],
) -> Optional[Dict[str, Any]]:
    """Transform a validated straight MCQ into a grounded `correctly_matched` MCQ."""
    if not isinstance(base_mcq, dict) or not isinstance(ci, dict):
        return None
    opts = list(base_mcq.get("options") or [])
    letter = str(base_mcq.get("correct") or "")
    if len(opts) != 5 or letter not in "ABCDE":
        return None
    ans_en = str(opts["ABCDE".index(letter)]).split(" / ")[0].strip()
    hl_en, hl_hi = _headline_clean(ci)
    if len(hl_en) < 20 or not re.search(r"[\u0900-\u097F]", hl_hi):
        return None
    if ans_en.lower() in hl_en.lower():
        return None

    from pipeline.text_normalize import clip_words as _clip_words
    hl_en_c = _clip_words(hl_en, 110).rstrip(".,;:- ")
    hl_hi_c = _clip_words(hl_hi, 120).rstrip("।.,;:- ")
    if re.search(r"\b(?:of|for|with|in|on|at|to|by|and|the|a|an)$", hl_en_c, re.I):
        hl_en_c = re.sub(r"\s+(?:of|for|with|in|on|at|to|by|and|the|a|an)$", "", hl_en_c, flags=re.I).strip()
    if len(hl_en_c) < 16 or not hl_hi_c:
        return None

    cand = dict(base_mcq)
    cand["question_type"] = "correctly_matched"
    cand["question_en"] = (
        f"With reference to the development '{hl_en_c}', which of the following is correctly matched as the associated entity/value?"
    )
    cand["question_hi"] = (
        f"घटनाक्रम '{hl_hi_c}' के संदर्भ में निम्नलिखित में से कौन-सा सही सुमेलित है?"
    )
    if validator_fn(cand, ci, seen_q):
        return cand
    return None


def build_not_incorrect_from_item(
    ci: Dict[str, Any],
    evidence: str,
    seen_q: Set[str],
    validator_fn: Callable[[Dict[str, Any], Dict[str, Any], Set[str]], bool],
) -> Optional[Dict[str, Any]]:
    """Build a grounded `not_incorrect` MCQ ONLY if >=4 same-type entities appear in `evidence`.

    Never fabricates facts: if fewer than 4 real entities of the same typed pool
    (Indian States/UTs or Countries) are present in the item's evidence text,
    returns None rather than inventing statements.
    """
    from pipeline.mcq_builder import COUNTRIES, COUNTRY_ALIASES, INDIAN_STATES, STATE_ALIASES, _all_named

    if not isinstance(ci, dict) or not evidence:
        return None
    hl_en, hl_hi = _headline_clean(ci)
    if len(hl_en) < 20 or not re.search(r"[\u0900-\u097F]", hl_hi):
        return None

    ev_low = evidence.lower()
    for table, aliases in ((INDIAN_STATES, STATE_ALIASES), (COUNTRIES, COUNTRY_ALIASES)):
        present = sorted(_all_named(evidence, table, aliases))
        if len(present) < 4:
            continue
        absent = [
            name for name in table
            if name not in present
            and name.lower() not in ev_low
            and not any(a.lower() in ev_low for a, canon in aliases.items() if canon == name)
        ]
        if not absent:
            continue
        eid = str(ci.get("event_id") or "")
        picked_true = _salt_pick(present, f"notinc-t|{eid}", 4)
        outlier = _salt_pick(absent, f"notinc-f|{eid}", 1)[0]
        if any(p.lower() in hl_en.lower() for p in picked_true) or outlier.lower() in hl_en.lower():
            continue
        opts_pairs = [(outlier, table[outlier])] + [(p, table[p]) for p in picked_true]
        shift = int(hashlib.sha1(f"notinc|{eid}|{outlier}".encode("utf-8")).hexdigest(), 16) % 5
        opts_pairs = opts_pairs[shift:] + opts_pairs[:shift]
        ans_letter = "ABCDE"[opts_pairs.index((outlier, table[outlier]))]
        cand = {
            "type": "not-incorrect",
            "question_type": "not_incorrect",
            "mcq_category": "agriculture" if is_agriculture_item(ci) else "current_affairs",
            "question_en": f"Which of the following is NOT mentioned or associated with the report '{hl_en[:105]}'?",
            "question_hi": f"निम्नलिखित में से कौन-सा रिपोर्ट '{hl_hi[:105]}' में उल्लिखित या उससे संबद्ध नहीं है?",
            "options": [f"{e} / {h}" for e, h in opts_pairs],
            "correct": ans_letter,
            "explanation_en": (
                f"{outlier} is not mentioned in this report; {', '.join(picked_true)} are referenced in the verified text."
            ),
            "explanation_hi": (
                f"{table[outlier]} का इस रिपोर्ट में उल्लेख नहीं है; सत्यापित पाठ में {', '.join(table[p] for p in picked_true)} का उल्लेख है।"
            ),
            "exam_point": f"Not associated: {outlier}",
            "event_id": eid,
            "source_url": (ci.get("source") or {}).get("url", "") if isinstance(ci.get("source"), dict) else "",
        }
        if validator_fn(cand, ci, seen_q):
            return cand
    return None


def enforce_format_distribution(
    mcqs: List[Dict[str, Any]],
    items: List[Dict[str, Any]],
    *,
    evidence_fn: Callable[[Dict[str, Any]], str],
    validator_fn: Callable[[Dict[str, Any], Dict[str, Any], Set[str]], bool],
    qkey_fn: Callable[[Any], str],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Enforce 85/5/5/5 question-format targets independently of `mcq_category`.

    - Stamps `question_type` on every MCQ via `classify_question_format`.
    - Preserves `mcq_category` on every slot (never substitutes a content category
      for a question format).
    - Converts eligible `straight` current_affairs/item slots only when a
      grounded, validator-approved format candidate succeeds; invalid questions
      are NEVER fabricated to force a quota.
    """
    work_mcqs = [dict(m) for m in (mcqs or []) if isinstance(m, dict)]
    ci_by_id = {str(ci.get("event_id") or ""): ci for ci in (items or []) if isinstance(ci, dict)}
    seen_q: Set[str] = set()

    for m in work_mcqs:
        m["question_type"] = classify_question_format(m)
        if m.get("question_en"):
            seen_q.add(qkey_fn(m["question_en"]))

    quotas = compute_format_quotas(len(work_mcqs))
    target_counts = quotas["target_counts"]

    def _fmt_counts() -> Dict[str, int]:
        c = {k: 0 for k in FORMAT_PRIORITY}
        for m in work_mcqs:
            fmt = classify_question_format(m)
            c[fmt] = c.get(fmt, 0) + 1
        return c

    used_indices: Set[int] = set()

    def _eligible_straight_indices() -> List[int]:
        counts = _fmt_counts()
        if counts["straight"] <= target_counts["straight"] and target_counts["straight"] >= len(work_mcqs):
            return []
        return [
            idx for idx, m in enumerate(work_mcqs)
            if idx not in used_indices and m.get("question_type") == "straight"
        ]

    # 1. Fill statement_based quota from grounded straight MCQs (preserving mcq_category)
    for idx in _eligible_straight_indices():
        if _fmt_counts()["statement_based"] >= target_counts["statement_based"]:
            break
        m = work_mcqs[idx]
        ci = ci_by_id.get(str(m.get("event_id") or ""))
        if not ci:
            continue
        cand = build_statement_based_from_mcq(m, ci, seen_q, validator_fn)
        if cand is not None:
            cand["mcq_category"] = m.get("mcq_category", classify_mcq_category(m, ci))
            seen_q.add(qkey_fn(cand["question_en"]))
            work_mcqs[idx] = cand
            used_indices.add(idx)

    # 2. Fill correctly_matched quota from grounded straight MCQs (preserving mcq_category)
    for idx in _eligible_straight_indices():
        if _fmt_counts()["correctly_matched"] >= target_counts["correctly_matched"]:
            break
        m = work_mcqs[idx]
        ci = ci_by_id.get(str(m.get("event_id") or ""))
        if not ci:
            continue
        cand = build_correctly_matched_from_mcq(m, ci, seen_q, validator_fn)
        if cand is not None:
            cand["mcq_category"] = m.get("mcq_category", classify_mcq_category(m, ci))
            seen_q.add(qkey_fn(cand["question_en"]))
            work_mcqs[idx] = cand
            used_indices.add(idx)

    # 3. Fill not_incorrect quota ONLY from genuinely grounded negative-set items (no fabrication)
    for idx in _eligible_straight_indices():
        if _fmt_counts()["not_incorrect"] >= target_counts["not_incorrect"]:
            break
        m = work_mcqs[idx]
        ci = ci_by_id.get(str(m.get("event_id") or ""))
        if not ci:
            continue
        cand = build_not_incorrect_from_item(ci, evidence_fn(ci), seen_q, validator_fn)
        if cand is not None:
            cand["mcq_category"] = m.get("mcq_category", classify_mcq_category(m, ci))
            seen_q.add(qkey_fn(cand["question_en"]))
            work_mcqs[idx] = cand
            used_indices.add(idx)

    _, _, report = validate_question_formats(work_mcqs, strict=True)
    return work_mcqs, report

