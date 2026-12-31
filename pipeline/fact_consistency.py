# -*- coding: utf-8 -*-
"""Source Hierarchy & Mandatory Factual Contradiction Detector (Phase 2).

Catches cross-claim inconsistencies before they reach MCQs or the production PDF:
  1. Conflicting policy interest rates / percentages (e.g. RBI 5.25% vs unattributed 6%).
  2. Conflicting deadlines / target dates unless explicitly role-qualified
     (e.g. TRQ registration deadline 31 March 2027 vs permitted import period July 2027).
  3. Conflicting beneficiary counts or financial allocations (e.g. 3 crore scheme
     beneficiaries vs 12.5 crore total population without explicit qualification).
  4. Incorrect nodal ministry / implementing agency (e.g. PM Surya Ghar: Muft Bijli
     Yojana attributed to Ministry of Power instead of MNRE).
  5. Forecast / estimate vs confirmed outcome confusion.
  6. Unrelated cabinet agenda items leaking into a scheme's Static GK
     (e.g. "6.88 MW data centre" inside "CM Kamal Yojana" static GK).
  7. English-to-Hindi figure / currency scale mismatches.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

TIER1_HOST_SUFFIXES = (
    ".gov.in",
    ".nic.in",
    ".res.in",
    "rbi.org.in",
    "sebi.gov.in",
    "nabard.org",
    "npci.org.in",
    "isro.gov.in",
    "icar.org.in",
    "un.org",
    "who.int",
    "worldbank.org",
    "imf.org",
    "fao.org",
    "wto.org",
)

TIER2_HOSTS = {
    "thehindu.com",
    "indianexpress.com",
    "livemint.com",
    "business-standard.com",
    "economictimes.indiatimes.com",
    "financialexpress.com",
    "reuters.com",
    "apnews.com",
    "bbc.com",
    "bbc.co.uk",
    "ptinews.com",
    "ani.in",
}

AUTHORITATIVE_SCHEME_RULES: Dict[str, Dict[str, Any]] = {
    "pm_surya_ghar": {
        "trigger": re.compile(r"\bpm\s+surya\s+ghar\b|सूर्य\s+घर", re.I),
        "canonical_name": "PM Surya Ghar: Muft Bijli Yojana",
        "required_ministry": "Ministry of New and Renewable Energy (MNRE)",
        "forbidden_ministry": re.compile(
            r"\bministry\s+of\s+power\b|मंत्रालय\s+ऊर्जा|ऊर्जा\s+मंत्रालय",
            re.I,
        ),
        "allowed_context": re.compile(r"\b(?:mnre|new\s+and\s+renewable\s+energy|नवीन\s+(?:एवं|और)\s+नवीकरणीय\s+ऊर्जा)\b", re.I),
    },
    "cm_kamal_yojana": {
        "trigger": re.compile(r"\bcm\s+kamal\b|karmasheel\s+atmanirbhar|कमल\s+योजना", re.I),
        "canonical_name": "Mukhyamantri Karmasheel Atmanirbhar Mahila Yojana (CM Kamal Yojana)",
        "unrelated_gk_noise": re.compile(r"\b\d+(?:\.\d+)?\s*mw\s+data\s+cent(?:er|re)\b", re.I),
    },
}

_PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:%|per\s+cent|percent)\b", re.I)
_REPO_PCT_RE = re.compile(
    r"(?:repo\s+rate[^.\n]{0,45}?(\d+(?:\.\d+)?)\s*(?:%|per\s+cent|percent)|"
    r"(\d+(?:\.\d+)?)\s*(?:%|per\s+cent|percent)[^.\n]{0,35}?repo\s+rate)",
    re.I,
)
_PCT_QUALIFIERS_RE = re.compile(
    r"\b(?:inflation|cpi|wpi|gdp|forecast|project\w*|estimate\w*|earlier|previous|prior|was|hike|cut|yield|growth)\b",
    re.I,
)
_MONTH_YEAR_RE = re.compile(
    r"\b(?:(?:\d{1,2}\s+)?(?:january|february|march|april|may|june|july|august|september|october|november|december)\s+(?:\d{1,2},?\s*)?20\d{2}|"
    r"(?:january|february|march|april|may|june|july|august|september|october|november|december)\s+20\d{2})\b",
    re.I,
)
_DATE_SPAN_RE = re.compile(
    r"\b(?:from|between|effective)\s+(?:\d{1,2}\s+)?(?:january|february|march|april|may|june|july|august|september|october|november|december)\s+(?:\d{1,2},?\s*)?20\d{2}"
    r"\s+(?:to|through|till|until|and|–|-|—)\s+"
    r"(?:\d{1,2}\s+)?(?:january|february|march|april|may|june|july|august|september|october|november|december)\s+(?:\d{1,2},?\s*)?20\d{2}\b",
    re.I,
)
_DEADLINE_TOPIC_RE = re.compile(
    r"\b(?:deadline|trq|tariff-?rate|last\s+date|cut-?off|import\s+period|imports?|quota[- ]free|valid\s+(?:till|until)|due\s+date|until\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec))\b",
    re.I,
)
_DATE_ROLE_DEADLINE_RE = re.compile(r"\b(?:trq|deadline|registration|certificate|last\s+date|cut-?off)\b", re.I)
_DATE_ROLE_WINDOW_RE = re.compile(r"\b(?:until|till|permitted\s+import|import\s+period|window|without\s+(?:volume|quantitative)\s+curbs|quota[- ]free)\b", re.I)
_FORECAST_HEAD_RE = re.compile(r"\b(?:likely\s+to|may\s+\w+|expected\s+to|projects?|forecasts?|estimates?|could\s+\w+)\b", re.I)
_CONFIRMED_CLAIM_RE = re.compile(r"\b(?:officially\s+announced|already\s+implemented|has\s+approved|notified\s+today)\b", re.I)
_BEN_COUNT_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s+(crore|lakh|million)\s+(?:women|farmers|households|beneficiaries|people|citizens)\b", re.I)
_BEN_QUAL_POP_RE = re.compile(r"\b(?:total\s+population|population|constituting|overall)\b", re.I)
_BEN_QUAL_TARGET_RE = re.compile(r"\b(?:target\w*|cover\w*|beneficiar\w*|eligible|reach\w*|phase)\b", re.I)


def classify_source_tier(item: Dict[str, Any]) -> str:
    """Return canonical 'tier1', 'tier2', or 'tier3' based on official source hierarchy."""
    src = item.get("source") if isinstance(item.get("source"), dict) else {}
    url = str(item.get("source_url") or item.get("link") or src.get("url") or "").strip()
    host = ""
    if url:
        try:
            host = (urlparse(url).hostname or "").lower().removeprefix("www.")
        except ValueError:
            host = ""
    if host and any(host == suf.lstrip(".") or host.endswith(suf) for suf in TIER1_HOST_SUFFIXES):
        return "tier1"
    raw_tier = str(item.get("source_tier") or src.get("tier") or "").lower().strip()
    level = item.get("source_level")
    if level in (0, 1, 2, 3) and host not in TIER2_HOSTS:
        return "tier1"
    if host in TIER2_HOSTS or raw_tier == "tier2" or level == 4:
        return "tier2"
    if raw_tier in {"tier1", "tier2", "tier3"}:
        return raw_tier
    return "tier3"


def _item_blob(item: Dict[str, Any], mcqs: Optional[Iterable[Dict[str, Any]]] = None) -> str:
    parts = [
        str(item.get("headline_en") or ""),
        str(item.get("summary_en") or ""),
        str(item.get("detailed_explanation_en") or ""),
        " ".join(str(x) for x in (item.get("key_points_en") or [])),
        str(item.get("exam_fact_en") or ""),
        str(item.get("raw_facts") or ""),
    ]
    for q in mcqs or ():
        if isinstance(q, dict):
            parts.extend([
                str(q.get("question_en") or ""),
                str(q.get("explanation_en") or ""),
                " ".join(str(o) for o in (q.get("options") or [])),
            ])
    return "\n".join(p for p in parts if p)


def _norm_date_token(tok: str) -> str:
    return re.sub(r"[,]+", "", re.sub(r"\s+", " ", tok.strip().lower()))


def detect_story_contradictions(
    item: Dict[str, Any],
    mcqs: Optional[Iterable[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Detect mandatory factual contradictions inside a story (+ optional MCQs).

    Returns list of dicts: ``{"code": str, "severity": "error"|"warning", "message": str}``.
    """
    issues: List[Dict[str, Any]] = []
    headline = str(item.get("headline_en") or "")
    mcqs_list = [m for m in (mcqs or ()) if isinstance(m, dict)]
    blob = _item_blob(item, mcqs_list)
    hi_blob = "\n".join([
        str(item.get("headline_hi") or ""),
        str(item.get("summary_hi") or ""),
        str(item.get("detailed_explanation_hi") or ""),
        " ".join(str(x) for x in (item.get("key_points_hi") or [])),
        " ".join(str(m.get("question_hi") or "") + " " + str(m.get("explanation_hi") or "") for m in mcqs_list),
    ])

    # 1. Policy / repo rate contradiction (e.g. RBI 5.25% vs unattributed 6% in explanation)
    repo_vals: List[Tuple[str, str]] = []
    for sent in re.split(r"(?<=[.!?।])\s+|\n", blob):
        m = _REPO_PCT_RE.search(sent)
        if m:
            val = m.group(1) or m.group(2)
            repo_vals.append((val, sent.strip()))
    distinct_repo = {v for v, s in repo_vals if not _PCT_QUALIFIERS_RE.search(s)}
    if len(distinct_repo) > 1:
        issues.append({
            "code": "conflicting_policy_rates",
            "severity": "error",
            "message": f"Conflicting unqualified policy/repo rates in same story: {sorted(distinct_repo)}",
        })
    elif len({v for v, _ in repo_vals}) > 1:
        # e.g., headline says RBI repo rate 5.25%, another sentence mentions 6% in RBI/repo context without forecast/prior tag
        unqualified = [v for v, s in repo_vals if not _PCT_QUALIFIERS_RE.search(s)]
        all_pcts = set(_PCT_RE.findall(blob))
        if len(unqualified) == 1 and any(abs(float(p) - float(unqualified[0])) >= 0.25 for p in all_pcts if re.search(rf"\b{re.escape(p)}\s*%[^.\n]*\b(?:rate|rbi|repo|policy)\b", blob, re.I)):
            for sent in re.split(r"(?<=[.!?।])\s+|\n", blob):
                if re.search(r"\b(?:rbi|repo|policy\s+rate)\b", sent, re.I) and _PCT_RE.search(sent):
                    p = _PCT_RE.search(sent).group(1)
                    if p not in distinct_repo and not _PCT_QUALIFIERS_RE.search(sent):
                        issues.append({
                            "code": "conflicting_policy_rates",
                            "severity": "error",
                            "message": f"Conflicting policy rate figure {p}% vs {sorted(distinct_repo)} without forecast/previous qualification",
                        })
                        break

    # 2. Authoritative scheme ministry & static-GK rules (PM Surya Ghar, CM Kamal Yojana, etc.)
    rule_sg = AUTHORITATIVE_SCHEME_RULES["pm_surya_ghar"]
    if rule_sg["trigger"].search(blob) or rule_sg["trigger"].search(hi_blob):
        combined_text = blob + "\n" + hi_blob
        if rule_sg["forbidden_ministry"].search(combined_text):
            issues.append({
                "code": "incorrect_nodal_ministry",
                "severity": "error",
                "message": "PM Surya Ghar: Muft Bijli Yojana belongs to Ministry of New and Renewable Energy (MNRE), not Ministry of Power.",
            })

    rule_ck = AUTHORITATIVE_SCHEME_RULES["cm_kamal_yojana"]
    if rule_ck["trigger"].search(blob):
        gk_blob = " ".join(
            str(g) for g in (item.get("static_gk_pairs") or []) + (item.get("static_gk") or [])
        )
        for m in mcqs_list:
            gk_blob += " " + " ".join(str(g) for g in (m.get("static_gk") or []))
        if rule_ck["unrelated_gk_noise"].search(gk_blob):
            issues.append({
                "code": "unrelated_static_gk_attached",
                "severity": "error",
                "message": "Unrelated cabinet agenda item (data centre MW figure) attached to CM Kamal Yojana Static GK.",
            })

    # 3. Conflicting deadlines / target dates (e.g. March 31, 2027 vs July 2027 without distinct role labels)
    # Strip explicit tenure/validity ranges ("from 8 December 2026 through 7 December 2027") so
    # clean start-to-end date spans do not falsely trigger deadline ambiguity.
    deadline_blob = _DATE_SPAN_RE.sub(" ", blob)
    from datetime import date as _date
    _MONTH_NUM = {
        "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
        "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
        "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
        "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
    }
    _ref_raw = str(item.get("event_date") or item.get("published_at") or "")[:10]
    try:
        _ref_day = _date.fromisoformat(_ref_raw) if len(_ref_raw) == 10 else _date.today()
    except ValueError:
        _ref_day = _date.today()

    def _is_future_or_current_date(norm_tok: str) -> bool:
        parts = norm_tok.split()
        yr = next((int(p) for p in parts if p.isdigit() and len(p) == 4), None)
        if yr is None:
            return True
        if yr > _ref_day.year:
            return True
        if yr < _ref_day.year:
            return False
        mo = next((_MONTH_NUM[p] for p in parts if p in _MONTH_NUM), None)
        if mo is None:
            return True
        return mo >= _ref_day.month

    dates_found = []
    for tok in _MONTH_YEAR_RE.findall(deadline_blob):
        nt = _norm_date_token(tok)
        if nt not in dates_found and _is_future_or_current_date(nt):
            dates_found.append(nt)
    if len(dates_found) >= 2 and _DEADLINE_TOPIC_RE.search(blob):
        has_deadline_role = bool(_DATE_ROLE_DEADLINE_RE.search(blob))
        has_window_role = bool(_DATE_ROLE_WINDOW_RE.search(blob))
        # Different target dates in headline/MCQs without both roles explained -> ambiguity warning/error
        if not (has_deadline_role and has_window_role):
            issues.append({
                "code": "unqualified_conflicting_dates",
                "severity": "error",
                "message": f"Multiple future dates/deadlines ({dates_found[:3]}) appear without distinguishing registration deadline vs permitted period.",
            })

    # 4. Beneficiary count vs population count conflict (e.g. 3 crore vs 12.5 crore women)
    ben_matches = list(_BEN_COUNT_RE.finditer(blob))
    distinct_ben = {(m.group(1), m.group(2).lower()) for m in ben_matches}
    if len(distinct_ben) >= 2:
        unexplained = []
        for m in ben_matches:
            span = blob[max(0, m.start() - 40): min(len(blob), m.end() + 50)]
            if not (_BEN_QUAL_POP_RE.search(span) or _BEN_QUAL_TARGET_RE.search(span)):
                unexplained.append(m.group(0))
        if unexplained:
            issues.append({
                "code": "conflicting_beneficiary_counts",
                "severity": "warning",
                "message": f"Multiple demographic/beneficiary counts ({sorted(distinct_ben)}) lack clear target vs population qualification.",
            })

    # 5. Forecast vs confirmed outcome confusion
    if _FORECAST_HEAD_RE.search(headline):
        body_no_head = _item_blob({k: v for k, v in item.items() if k != "headline_en"}, mcqs_list)
        if _CONFIRMED_CLAIM_RE.search(body_no_head):
            issues.append({
                "code": "forecast_vs_confirmed_confusion",
                "severity": "warning",
                "message": "Headline states a forecast/projection while body/MCQ claims an officially announced/confirmed outcome.",
            })

    # 6. Financial scale EN vs HI check (crore vs lakh crore)
    if item.get("summary_en") and item.get("summary_hi"):
        has_lakh_crore_en = bool(re.search(r"\blakh\s+crore\b", str(item.get("summary_en")), re.I))
        has_crore_only_en = bool(re.search(r"\d[\d,.]*\s+crore\b", str(item.get("summary_en")), re.I)) and not has_lakh_crore_en
        has_lakh_crore_hi = bool(re.search(r"लाख\s+करोड़", str(item.get("summary_hi"))))
        if has_lakh_crore_en and not has_lakh_crore_hi and "करोड़" in str(item.get("summary_hi")):
            issues.append({
                "code": "hindi_scale_mismatch",
                "severity": "error",
                "message": "English 'lakh crore' rendered without 'लाख करोड़' in Hindi summary.",
            })
        elif has_crore_only_en and has_lakh_crore_hi:
            issues.append({
                "code": "hindi_scale_mismatch",
                "severity": "error",
                "message": "English 'crore' inflated to 'लाख करोड़' in Hindi summary.",
            })

    return issues


def has_critical_contradictions(item: Dict[str, Any], mcqs: Optional[Iterable[Dict[str, Any]]] = None) -> Tuple[bool, List[Dict[str, Any]]]:
    issues = detect_story_contradictions(item, mcqs)
    crit = [i for i in issues if i.get("severity") == "error"]
    return bool(crit), issues


def enrich_provenance_and_contradictions(
    item: Dict[str, Any],
    mcqs: Optional[Iterable[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Ensure canonical source hierarchy & verification provenance fields are stored on *item*."""
    src = item.get("source") if isinstance(item.get("source"), dict) else {}
    tier = classify_source_tier(item)
    src_name = str(item.get("source_name") or src.get("name") or "").strip()
    src_url = str(item.get("source_url") or item.get("link") or src.get("url") or "").strip()
    pub_at = str(item.get("published_at") or item.get("pub_time_ist") or src.get("date") or "").strip()
    ev_date = str(item.get("event_date") or (pub_at[:10] if len(pub_at) >= 10 else "")).strip()

    issues = detect_story_contradictions(item, mcqs)
    crit = [i for i in issues if i.get("severity") == "error"]

    item["source_tier"] = tier
    if src_name:
        item["source_name"] = src_name
    if src_url:
        item["source_url"] = src_url
    if pub_at:
        item["published_at"] = pub_at
    if ev_date:
        item["event_date"] = ev_date
    item["source"] = {"name": src_name, "url": src_url, "tier": tier, "date": pub_at or ev_date}

    ver_status = str(item.get("verification_status") or "").upper().strip()
    if crit:
        ver_status = "CONTRADICTED"
    elif not ver_status:
        ver_status = "VERIFIED" if (item.get("is_verified") is True and item.get("provenance_verified") is True) else (
            "PARTIAL" if (src_url and item.get("raw_facts")) else "UNVERIFIED"
        )
    item["verification_status"] = ver_status
    conf = item.get("verification_confidence", item.get("confidence", 0.9 if ver_status == "VERIFIED" else 0.5))
    try:
        item["confidence"] = round(max(0.0, min(1.0, float(conf))), 3)
    except (TypeError, ValueError):
        item["confidence"] = 0.0
    item["contradictions"] = issues
    if isinstance(item.get("claim_details"), list):
        item["claim_details"] = item["claim_details"]
    else:
        item["claim_details"] = [
            {"value": n, "kind": "number_or_date"} for n in (item.get("important_numbers") or [])
        ]
    return item
