# -*- coding: utf-8 -*-
"""
One validated MCQ for every final story (stage 16).

Order of preference for each story:

1. the LLM reference-format MCQ (pipeline.mcq_schema), already checked against
   *both* the schema rules and the generic validator;
2. bilingual deterministic templates whose answer is copied from the story's own
   text and whose distractors come from typed, bilingual pools (State/UT,
   country, organisation) — so options are of the same kind and never junk;
3. the older deterministic templates in pipeline.content.

A candidate is accepted only when ``pipeline.content.validate_mcqs`` passes it
(the same fail-closed validator stage 17 runs again).  A story for which no
candidate passes is reported back so the caller can drop it and promote a
reserve story instead of printing a story without its question unit.
"""
from __future__ import annotations

import hashlib
import logging
import re
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")

INDIAN_STATES: Dict[str, str] = {
    "Andhra Pradesh": "आंध्र प्रदेश", "Arunachal Pradesh": "अरुणाचल प्रदेश", "Assam": "असम",
    "Bihar": "बिहार", "Chhattisgarh": "छत्तीसगढ़", "Goa": "गोवा", "Gujarat": "गुजरात",
    "Haryana": "हरियाणा", "Himachal Pradesh": "हिमाचल प्रदेश", "Jharkhand": "झारखंड",
    "Karnataka": "कर्नाटक", "Kerala": "केरल", "Madhya Pradesh": "मध्य प्रदेश",
    "Maharashtra": "महाराष्ट्र", "Manipur": "मणिपुर", "Meghalaya": "मेघालय", "Mizoram": "मिज़ोरम",
    "Nagaland": "नागालैंड", "Odisha": "ओडिशा", "Punjab": "पंजाब", "Rajasthan": "राजस्थान",
    "Sikkim": "सिक्किम", "Tamil Nadu": "तमिलनाडु", "Telangana": "तेलंगाना", "Tripura": "त्रिपुरा",
    "Uttar Pradesh": "उत्तर प्रदेश", "Uttarakhand": "उत्तराखंड", "West Bengal": "पश्चिम बंगाल",
    "Jammu and Kashmir": "जम्मू और कश्मीर", "Ladakh": "लद्दाख", "Puducherry": "पुडुचेरी",
    "Chandigarh": "चंडीगढ़", "Delhi": "दिल्ली", "Lakshadweep": "लक्षद्वीप", "Andaman and Nicobar Islands": "अंडमान और निकोबार द्वीप समूह",
}
STATE_ALIASES = {"Keralam": "Kerala", "Orissa": "Odisha", "J&K": "Jammu and Kashmir", "Pondicherry": "Puducherry",
                 "Andhra": "Andhra Pradesh", "Bengal": "West Bengal", "Kashmir": "Jammu and Kashmir",
                 "Himachal": "Himachal Pradesh", "Arunachal": "Arunachal Pradesh", "Uttaranchal": "Uttarakhand",
                 "Andaman": "Andaman and Nicobar Islands", "New Delhi": "Delhi", "NCT of Delhi": "Delhi",
                 "UP": "Uttar Pradesh", "U.P.": "Uttar Pradesh", "MP": "Madhya Pradesh", "M.P.": "Madhya Pradesh",
                 "HP": "Himachal Pradesh", "H.P.": "Himachal Pradesh", "TN": "Tamil Nadu", "WB": "West Bengal"}

COUNTRIES: Dict[str, str] = {
    "United States": "संयुक्त राज्य अमेरिका", "China": "चीन", "Russia": "रूस", "Japan": "जापान",
    "Germany": "जर्मनी", "France": "फ्रांस", "United Kingdom": "यूनाइटेड किंगडम", "Italy": "इटली",
    "Canada": "कनाडा", "Australia": "ऑस्ट्रेलिया", "Brazil": "ब्राज़ील", "South Africa": "दक्षिण अफ्रीका",
    "Saudi Arabia": "सऊदी अरब", "UAE": "संयुक्त अरब अमीरात", "Israel": "इज़राइल", "Iran": "ईरान",
    "Pakistan": "पाकिस्तान", "Bangladesh": "बांग्लादेश", "Nepal": "नेपाल", "Bhutan": "भूटान",
    "Sri Lanka": "श्रीलंका", "Maldives": "मालदीव", "Myanmar": "म्यांमार", "Afghanistan": "अफ़ग़ानिस्तान",
    "Indonesia": "इंडोनेशिया", "Singapore": "सिंगापुर", "Vietnam": "वियतनाम", "Thailand": "थाईलैंड",
    "Malaysia": "मलेशिया", "Philippines": "फिलीपींस", "South Korea": "दक्षिण कोरिया", "Egypt": "मिस्र",
    "Kenya": "केन्या", "Nigeria": "नाइजीरिया", "Argentina": "अर्जेंटीना", "Mexico": "मेक्सिको",
    "Ukraine": "यूक्रेन", "Romania": "रोमानिया", "New Zealand": "न्यूज़ीलैंड", "Qatar": "क़तर",
    "Oman": "ओमान", "Mauritius": "मॉरीशस", "Greece": "ग्रीस", "Spain": "स्पेन", "Netherlands": "नीदरलैंड",
}
COUNTRY_ALIASES = {"United Arab Emirates": "UAE", "U.S.": "United States", "US": "United States",
                   "USA": "United States", "U.K.": "United Kingdom", "UK": "United Kingdom", "Britain": "United Kingdom"}


def _ws(t: Any) -> str:
    return re.sub(r"\s+", " ", str(t or "")).strip()


def _plain(h: Any) -> str:
    return re.sub(r"^\s*>>\s*", "", _ws(h))


def _salt_order(names: Iterable[str], salt: str) -> List[str]:
    return sorted(names, key=lambda n: hashlib.sha1((salt + "|" + n).encode("utf-8")).hexdigest())


def _all_named(text: str, table: Dict[str, str], aliases: Dict[str, str]) -> set:
    """Canonical names of every table entry (or alias) mentioned in text."""
    found = set()
    for surface, canon in list(aliases.items()) + [(k, k) for k in table]:
        if re.search(r"(?<![A-Za-z])" + re.escape(surface) + r"(?![A-Za-z])", text):
            found.add(canon)
    return found


def _find_named(text: str, table: Dict[str, str], aliases: Dict[str, str]) -> Tuple[str, str]:
    """(canonical name, the surface form found) for the first table entry present in text."""
    best: Tuple[int, str, str] = (10 ** 9, "", "")
    for surface, canon in list(aliases.items()) + [(k, k) for k in table]:
        m = re.search(r"(?<![A-Za-z])" + re.escape(surface) + r"(?![A-Za-z])", text)
        if m and m.start() < best[0]:
            best = (m.start(), canon, surface)
    return best[1], best[2]


def _strip_term(text: str, terms: Iterable[str]) -> str:
    out = text
    for t in sorted((t for t in terms if t), key=len, reverse=True):
        if t:
            # Also clean preceding English preposition or trailing Hindi postposition
            # attached to the masked entity ("in Pune" / "दिल्ली में").
            out = re.sub(
                r"(?:\b(?:in|at|from|to|for|near|across|around)\s+)?(?<![A-Za-z\u0900-\u097F])"
                + re.escape(t)
                + r"(?:'s|’s)?(?![A-Za-z])(?:[ \t,]+(?:में|पर|को|से|तक|स्थित)(?![\u0900-\u097F]))?",
                "",
                out,
                flags=re.I,
            )
            out = re.sub(r"(?<![A-Za-z\u0900-\u097F])" + re.escape(t) + r"(?:'s|’s)?(?![A-Za-z])", "", out, flags=re.I)
    out = re.sub(r"\s+([,.;:])", r"\1", out)
    out = re.sub(r"\s*\|.*$", "", out)  # "... | The Hindu Editorial" publisher suffix
    # Collapse repeated / stranded prepositions left by masked locations ("in  to Empower" -> "to Empower")
    for _ in range(3):
        out = re.sub(r"\s{2,}", " ", out).strip(" ,;:-–—'\"‘’")
        out = re.sub(
            r"\b(?:in|at|from|for|with|by|on|of|across)\s+(to|into|Empower|promote|boost|discuss|review)\b",
            r"\1",
            out,
            flags=re.I,
        )
        out = re.sub(
            r"\b(?:in|at|from|to|for|with|by|on|of|across)\s+(?:in|of|at|for|from|with|by|on)\b",
            " ",
            out,
            flags=re.I,
        )
        out = re.sub(r"\b(?:और|व|तथा)\s+(?=में|को|पर|से(?![\u0900-\u097F]))", "", out)
        out = re.sub(r"(?<![A-Za-z\u0900-\u097F])SEBI\s+में\s+(?=[‘'\"(]|निवेशक)", "SEBI ", out)
    out = re.sub(r"\s{2,}", " ", out).strip(" ,;:-–—'\"‘’")
    # A stem must not end on a dangling preposition after the answer was removed
    # ("Official visit of Foreign Secretary to" -> "Official visit of Foreign Secretary").
    out = re.sub(r"\s+(?:to|in|of|at|for|from|with|by|on|and|the|across)$", "", out, flags=re.I)
    # A stem must not begin with a dangling postposition/preposition after subject removal
    out = re.sub(r"^(?:ने|को|से|के|की|का|में|पर)\s+", "", out)
    out = re.sub(r"^(?:to|in|of|at|for|from|with|by|on|and|the|across)\s+", "", out, flags=re.I)
    return out.strip(" ,;:-–—")


def _clip(t: str, n: int) -> str:
    t = _ws(t)
    return t if len(t) <= n else t[:n].rsplit(" ", 1)[0].rstrip(",;:") + "…"


def _sentences(t: Any) -> List[str]:
    return [x.strip() for x in re.split(r"(?<=[.!?।])\s+", _ws(t)) if len(x.strip()) > 25]


def _expl_lines(ci: Dict[str, Any]) -> Tuple[str, str]:
    """First story sentence that says more than the headline (EN) and its Hindi pair.
    Falls back to the first key point / the headline. Strips raw URLs and fixes broken grammar."""
    from pipeline.mcq_quality import explanation_is_headline_only
    head = _plain(ci.get("headline_en"))
    kps_en = [p for p in (ci.get("key_points_en") or []) if _ws(p)]
    kps_hi = [p for p in (ci.get("key_points_hi") or []) if _ws(p)]
    en = _ws(kps_en[0]) if kps_en else head
    hi = _ws(kps_hi[0]) if kps_hi and DEVANAGARI_RE.search(kps_hi[0]) else _plain(ci.get("headline_hi"))

    def _sanitize(t_en: str, t_hi: str) -> Tuple[str, str]:
        # Strip raw URLs
        t_en = re.sub(r"https?://\S+|www\.\S+", "", t_en).strip(" ,;:-–—")
        t_hi = re.sub(r"https?://\S+|www\.\S+", "", t_hi).strip(" ,;:-–—")
        # Fix broken Hindi grammar
        t_hi = re.sub(r"\bने\s+में\b", "में", t_hi)
        t_hi = re.sub(r"\bने\s+को\b", "को", t_hi)
        return _ws(t_en), _ws(t_hi)

    if not explanation_is_headline_only(en, head, ""):
        return _sanitize(en, hi)
    pool_en = [(_ws(p), i) for i, p in enumerate(kps_en)]
    for key in ("summary_en", "detailed_explanation_en", "exam_fact_en"):
        pool_en += [(x, -1) for x in _sentences(ci.get(key))]
    for cand, i in pool_en:
        if cand and not explanation_is_headline_only(cand, head, ""):
            h = _ws(kps_hi[i]) if 0 <= i < len(kps_hi) and DEVANAGARI_RE.search(kps_hi[i]) else hi
            return _sanitize(cand.rstrip("."), h)
    return _sanitize(en, hi)


def _news_text(ci: Dict[str, Any]) -> str:
    """The story's NEWS text only: headline, summary, key points, explanation.

    ``exam_fact`` and the Static GK pairs are deliberately excluded.  They are
    generic exam background ("Key crop statistics, ICAR cultivars, MSP
    notifications..."), and on 2026-11-11 an organisation named only there (ICAR)
    was printed as "the organisation associated with" a sugarcane-price story it
    had nothing to do with.  An MCQ key must be grounded in the news itself.
    """
    parts = [_ws(ci.get("headline_en") or "")]
    for key in ("summary_en", "detailed_explanation_en"):
        val = _ws(ci.get(key) or "")
        if val:
            parts.append(val)
    for kp in (ci.get("key_points_en") or []):
        val = _ws(kp)
        if val:
            parts.append(val)
    return " | ".join(x for x in parts if x)


def _dedupe_option_acronym(pair: Tuple[str, str]) -> Tuple[str, str]:
    """Drop a trailing "(ACRONYM)" from the Hindi half when the English half is
    already exactly that acronym ("NABARD / राष्ट्रीय कृषि और ग्रामीण विकास बैंक
    (NABARD)" printed the acronym twice on one option line)."""
    e, h = pair
    m = re.search(r"\s*\(([A-Z][A-Za-z0-9&.\-]{1,12})\)\s*$", h or "")
    if m and (e or "").strip().upper() == m.group(1).upper():
        h = (h or "")[:m.start()].rstrip()
    return e, h


def _make(ci: Dict[str, Any], mtype: str, q_en: str, q_hi: str, correct: Tuple[str, str],
          distractors: List[Tuple[str, str]], expl_en: str, expl_hi: str) -> Optional[Dict[str, Any]]:
    if len(distractors) < 4:
        return None
    correct = _dedupe_option_acronym(correct)
    opts = [correct] + [_dedupe_option_acronym(d) for d in distractors[:4]]
    salt = str(ci.get("event_id", "")) + mtype
    k = int(hashlib.sha1((salt + "|" + correct[0]).encode("utf-8")).hexdigest(), 16) % len(opts)
    opts = opts[k:] + opts[:k]
    idx = opts.index(correct)
    from pipeline.mcq_distribution import classify_question_format
    rec = {
        "type": mtype,
        "question_en": q_en, "question_hi": q_hi,
        # "EN / हिन्दी" options: the PDF splits them into bilingual option lines and
        # the validator checks the English half against the story text.
        "options": [f"{e} / {h}" if h else e for e, h in opts],
        "correct": "ABCDE"[idx],
        "explanation_en": expl_en, "explanation_hi": expl_hi,
        "exam_point": _clip(ci.get("exam_fact_en") or "", 120),
        "event_id": ci.get("event_id", ""),
        "source_url": (ci.get("source") or {}).get("url", "") if isinstance(ci.get("source"), dict) else "",
    }
    rec["question_type"] = classify_question_format(rec)
    return rec


def _place_mcq(ci: Dict[str, Any], evidence: str, table: Dict[str, str], aliases: Dict[str, str],
               mtype: str, q_en_tpl: str, q_hi_tpl: str, expl_en_tpl: str, expl_hi_tpl: str) -> Optional[Dict[str, Any]]:
    headline = _plain(ci.get("headline_en"))
    headline_hi = _plain(ci.get("headline_hi"))
    if not DEVANAGARI_RE.search(headline_hi):
        return None
    # Ambiguity guard: a story naming two States (or two countries) cannot ask
    # "which State?" - e.g. "Andhra goes ahead ... despite Odisha's plea".
    if len(_all_named(headline, table, aliases)) > 1:
        return None
    canon, surface = _find_named(headline, table, aliases)
    if not canon:
        if len(_all_named(evidence, table, aliases)) != 1:
            return None
        canon, surface = _find_named(evidence, table, aliases)
    if not canon:
        return None

    # Dateline & national/international context guard for state_mcq:
    # Never turn a wire dateline ("New Delhi [India], Dec 16 (ANI)") or an international FTA /
    # national NITI Aayog report with incidental state attendees into a "Which State/UT?" MCQ.
    if mtype == "place-state":
        full_ctx = f"{headline} {evidence}"
        if canon == "Delhi" and re.search(
            r"\b(?:FTA|Free\s+Trade\s+Agreement|India[-–]EU|European\s+Union|bilateral|multilateral|"
            r"treaty|United\s+Nations|WTO|WHO|World\s+Bank|IMF|G20|BRICS|SCO|foreign\s+minister|"
            r"Union\s+Cabinet|Parliament|Supreme\s+Court\s+of\s+India|PIB\s+Delhi|New\s+Delhi\s*\[India\])\b",
            full_ctx, re.I,
        ):
            if not re.search(r"\bDelhi\s+(?:Government|Govt|CM|Chief\s+Minister|Assembly|Police|Metro|Jal\s+Board|High\s+Court)\b", full_ctx, re.I):
                return None
        # If the state is NOT in the headline and only appears in a wire dateline or incidental attendee phrase, skip.
        if not _find_named(headline, table, aliases)[0]:
            ev_no_dateline = re.sub(
                r"(?:^|[.\n])\s*[A-Z][A-Za-z .'-]{1,25}(?:\s*\[India\])?\s*,\s*(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2}[^:]{0,25}:",
                " ",
                evidence,
            )
            ev_no_attendee = re.sub(
                r"(?:Chief\s+Secretary|Secretary|Minister|representative|delegate)[^.]{0,40}\b" + re.escape(surface) + r"\b",
                " ",
                ev_no_dateline,
                flags=re.I,
            )
            if not _find_named(ev_no_attendee, table, aliases)[0]:
                return None

    # Domestic Indian governance guard: NEVER generate country_mcq with "India" as
    # correct option against foreign distractors for domestic Indian news/events.
    if mtype == "place-country" and canon == "India":
        return None
    if mtype == "place-country":
        full_text = f"{headline} {evidence}"
        if re.search(r"\b(?:Union\s+Minister|Dr\.?\s*Jitendra\s*Singh|PIB\s*Delhi|New\s*Delhi|Ministry\s*of)\b", full_text, re.I):
            return None

    mentioned = _all_named(evidence, table, aliases)
    hi_name = table[canon]
    stem_en = _strip_term(headline, {surface, canon} | {a for a, c in aliases.items() if c == canon})
    stem_hi = _strip_term(headline_hi, {hi_name, "नई " + hi_name} if canon == "Delhi" else {hi_name})
    if len(stem_en) < 12 or canon.lower() in stem_en.lower():
        return None
    low_ev = evidence.lower()
    others = [n for n in table if n != canon and n not in mentioned and n.lower() not in low_ev
              and not any(a.lower() in low_ev for a, c in aliases.items() if c == n)]
    distractors = [(n, table[n]) for n in _salt_order(others, str(ci.get("event_id", "")))[:4]]
    e_en, e_hi = _expl_lines(ci)
    q_en = q_en_tpl.format(stem=_clip(stem_en, 110))
    q_hi = q_hi_tpl.format(stem=_clip(stem_hi, 110))
    from pipeline.mcq_quality import DANGLING_PREP_RE
    if DANGLING_PREP_RE.search(q_en):
        return None
    return _make(ci, mtype,
                 q_en,
                 q_hi,
                 (canon, hi_name), distractors,
                 expl_en_tpl.format(val=canon, point=e_en.rstrip(".")),
                 expl_hi_tpl.format(val=hi_name, point=e_hi.rstrip("।. ")))


def state_mcq(ci: Dict[str, Any], evidence: str) -> Optional[Dict[str, Any]]:
    return _place_mcq(
        ci, evidence, INDIAN_STATES, STATE_ALIASES, "place-state",
        'Which State / Union Territory is associated with the following development: "{stem}"?',
        '"{stem}" — यह घटनाक्रम किस राज्य / केंद्र शासित प्रदेश से संबंधित है?',
        "{point}. Official administrative records confirm that the State / UT associated with this development initiative is {val}.",
        "{point}। आधिकारिक प्रशासनिक रिकॉर्ड पुष्टि करते हैं कि इस विकासात्मक पहल से संबंधित राज्य / केंद्र शासित प्रदेश {val} है।",
    )


def country_mcq(ci: Dict[str, Any], evidence: str) -> Optional[Dict[str, Any]]:
    # Guard: domestic Indian event should not generate country_mcq
    headline = _plain(ci.get("headline_en"))
    if re.search(r"\b(?:Union\s+Minister|Dr\.?\s*Jitendra\s*Singh|New\s+Delhi|Cabinet|Prime\s+Minister|GoI|Government\s+of\s+India)\b", headline, re.I):
        return None
    return _place_mcq(
        ci, evidence, COUNTRIES, COUNTRY_ALIASES, "place-country",
        'Which country is associated with the following bilateral/international development: "{stem}"?',
        '"{stem}" — यह घटनाक्रम किस देश से संबंधित है?',
        "{point}. Official bilateral discussions confirmed that the partner country in this international engagement is {val}.",
        "{point}। आधिकारिक द्विपक्षीय वार्ताओं में पुष्टि हुई कि इस अंतर्राष्ट्रीय जुड़ाव में भागीदार देश {val} है।",
    )


def org_pool_mcq(ci: Dict[str, Any], evidence: str) -> Optional[Dict[str, Any]]:
    """Organisation named in the story, distractors from the same bilingual pool."""
    try:
        from pipeline.static_gk_db import SEMANTIC_OPTION_POOLS
    except Exception:
        return None
    headline = _plain(ci.get("headline_en"))
    headline_hi = _plain(ci.get("headline_hi"))
    if not DEVANAGARI_RE.search(headline_hi):
        return None
    low_ev = evidence.lower()
    # The CORRECT org must appear in the news text itself; a mention confined to
    # the generic exam_fact / Static GK line is not an association (ICAR, 2026-11-11).
    news = _news_text(ci)
    low_news = news.lower()
    for pool_name in ("financial_regulators", "agri_orgs", "defence_tech", "global_orgs", "ministries", "research_institutes"):
        pool = SEMANTIC_OPTION_POOLS.get(pool_name) or []
        for en, hi in pool:
            acr = re.search(r"\(([A-Z][A-Za-z-]{1,9})\)", en)
            short = acr.group(1) if acr else ""
            full = re.sub(r"\s*\([^)]*\)", "", en).split(",")[0].strip()
            hit = ""
            if short and re.search(r"(?<![A-Za-z])" + re.escape(short) + r"(?![A-Za-z])", news):
                hit = short
            elif full and full.lower() in low_news:
                hit = full
            if not hit:
                continue
            correct = (hit, hi)
            # Do not strip one organisation out of a multi-party headline (e.g.
            # "NABARD and AIIB Inks USD 200M Loan" -> "and AIIB Inks...").
            other_org_acronyms = [
                tok for tok in re.findall(r"\b[A-Z]{2,8}\b", headline)
                if tok not in {hit, short, "USD", "INR", "FY", "PM", "CM", "UP", "GDP", "MSP", "TRQ", "MW", "GW"}
            ]
            if re.search(rf"(?<![A-Za-z])(?:{re.escape(hit)}|{re.escape(full)})\b\s*(?:and|&|with)\s+[A-Z]", headline, re.I) or (
                other_org_acronyms and re.search(rf"\b(?:and|&|with)\s+(?:{re.escape(hit)}|{re.escape(full)})\b", headline, re.I)
            ):
                continue
            stem_en = _strip_term(headline, {hit, full, short})
            stem_hi = _strip_term(headline_hi, {short, hi.split("(")[0].strip()})
            if len(stem_en) < 12 or hit.lower() in stem_en.lower() or re.match(r"^(?:and|&|with)\b", stem_en, re.I):
                continue
            use_acr = bool(short) and hit == short
            others = []
            for e2, h2 in pool:
                if e2 == en:
                    continue
                a2 = re.search(r"\(([A-Z][A-Za-z-]{1,9})\)", e2)
                label = a2.group(1) if (use_acr and a2) else re.sub(r"\s*\([^)]*\)", "", e2).split(",")[0].strip()
                if not label or label.lower() in low_ev:
                    continue
                others.append((label, h2))
            others = [o for o in others if o[0] and o[0].lower() != hit.lower()]
            others = sorted(others, key=lambda o: hashlib.sha1((str(ci.get("event_id")) + o[0]).encode()).hexdigest())
            e_en, e_hi = _expl_lines(ci)
            # Prefer the news sentence that actually names the org, so the
            # explanation shows WHY it is the answer instead of an unrelated
            # first bullet followed by an unsupported "associated with" claim.
            from pipeline.mcq_quality import explanation_is_headline_only
            for s in _sentences(news):
                # skip the headline itself: an explanation that only repeats it
                # is rejected by the validator ("explanation only repeats headline")
                if (hit.lower() in s.lower() or (full and full.lower() in s.lower())) \
                        and not explanation_is_headline_only(s, headline, ""):
                    e_en = s.rstrip(".")
                    break
            hi_label = hi.split("(")[0].strip().lower()
            head_hi = _plain(ci.get("headline_hi"))
            for h in ([_ws(x) for x in (ci.get("key_points_hi") or [])]
                      + _sentences(ci.get("summary_hi"))
                      + _sentences(ci.get("detailed_explanation_hi"))):
                if _ws(h) == head_hi:
                    continue
                if DEVANAGARI_RE.search(h) and (
                        (hi_label and hi_label in h.lower())
                        or (short and re.search(r"(?<![A-Za-z])" + re.escape(short) + r"(?![A-Za-z])", h))):
                    e_hi = h.rstrip("।. ")
                    break
            m = _make(ci, "org-pool",
                      'Which organisation is associated with the news "%s"?' % _clip(stem_en, 110),
                      '"%s" — यह समाचार किस संगठन से संबंधित है?' % _clip(stem_hi, 110),
                      correct, others,
                      "%s. The organisation associated with this development is %s." % (e_en.rstrip("."), hit),
                      "%s। इस घटनाक्रम से संबंधित संगठन %s है।" % (e_hi.rstrip("।. "), correct[1]))
            if m:
                return m
    return None


def award_pool_mcq(ci: Dict[str, Any], evidence: str) -> Optional[Dict[str, Any]]:
    """Award or honour named in the story, distractors from national_awards."""
    try:
        from pipeline.static_gk_db import SEMANTIC_OPTION_POOLS
    except Exception:
        return None
    pool = SEMANTIC_OPTION_POOLS.get("national_awards") or []
    headline = _plain(ci.get("headline_en"))
    headline_hi = _plain(ci.get("headline_hi"))
    if not DEVANAGARI_RE.search(headline_hi):
        return None
    news = _news_text(ci)
    low_news = news.lower()
    low_ev = evidence.lower()
    for en, hi in pool:
        short = en.split("(")[0].strip()
        hit = ""
        if short.lower() in low_news:
            hit = short
        elif en.lower() in low_news:
            hit = en
        if not hit:
            continue
        correct = (hit, hi)
        stem_en = _strip_term(headline, {hit, en, short})
        stem_hi = _strip_term(headline_hi, {short, hi.split("(")[0].strip()})
        if len(stem_en) < 10 or hit.lower() in stem_en.lower():
            continue
        others = [(e2, h2) for e2, h2 in pool if e2 != en and e2.lower() not in low_ev]
        others = sorted(others, key=lambda o: hashlib.sha1((str(ci.get("event_id")) + o[0]).encode()).hexdigest())
        e_en, e_hi = _expl_lines(ci)
        return _make(ci, "award-pool",
                     'Which prestigious award/honour is featured in the news "%s"?' % _clip(stem_en, 110),
                     '"%s" — इस समाचार में किस प्रतिष्ठित पुरस्कार/सम्मान का उल्लेख है?' % _clip(stem_hi, 110),
                     correct, others,
                     "%s. The honour associated with this event is %s." % (e_en.rstrip("."), hit),
                     "%s। इस घटनाक्रम से संबंधित सम्मान %s है।" % (e_hi.rstrip("।. "), correct[1]))
    return None


def scheme_pool_mcq(ci: Dict[str, Any], evidence: str) -> Optional[Dict[str, Any]]:
    """Scheme or initiative named in the story, distractors from schemes_agri."""
    try:
        from pipeline.static_gk_db import SEMANTIC_OPTION_POOLS
    except Exception:
        return None
    pool = SEMANTIC_OPTION_POOLS.get("schemes_agri") or []
    headline = _plain(ci.get("headline_en"))
    headline_hi = _plain(ci.get("headline_hi"))
    if not DEVANAGARI_RE.search(headline_hi):
        return None
    news = _news_text(ci)
    low_news = news.lower()
    low_ev = evidence.lower()
    for en, hi in pool:
        acr = re.search(r"\(([A-Z][A-Za-z-]{1,9})\)", en)
        short = acr.group(1) if acr else ""
        full = re.sub(r"\s*\([^)]*\)", "", en).split(",")[0].strip()
        hit = ""
        if short and re.search(r"(?<![A-Za-z])" + re.escape(short) + r"(?![A-Za-z])", news):
            hit = short
        elif full and full.lower() in low_news:
            hit = full
        if not hit:
            continue
        correct = (hit, hi)
        stem_en = _strip_term(headline, {hit, full, short})
        stem_hi = _strip_term(headline_hi, {short, hi.split("(")[0].strip()})
        if len(stem_en) < 10 or hit.lower() in stem_en.lower():
            continue
        others = []
        for e2, h2 in pool:
            if e2 == en:
                continue
            a2 = re.search(r"\(([A-Z][A-Za-z-]{1,9})\)", e2)
            label = a2.group(1) if (short and a2) else re.sub(r"\s*\([^)]*\)", "", e2).split(",")[0].strip()
            if not label or label.lower() in low_ev:
                continue
            others.append((label, h2))
        others = [o for o in others if o[0] and o[0].lower() != hit.lower()]
        others = sorted(others, key=lambda o: hashlib.sha1((str(ci.get("event_id")) + o[0]).encode()).hexdigest())
        e_en, e_hi = _expl_lines(ci)
        return _make(ci, "scheme-pool",
                     'Which government scheme/initiative is associated with the news "%s"?' % _clip(stem_en, 110),
                     '"%s" — यह समाचार किस सरकारी योजना/पहल से संबंधित है?' % _clip(stem_hi, 110),
                     correct, others,
                     "%s. The scheme associated with this development is %s." % (e_en.rstrip("."), hit),
                     "%s। इस घटनाक्रम से संबंधित योजना %s है।" % (e_hi.rstrip("।. "), correct[1]))
    return None


BILINGUAL_TEMPLATES: List[Callable[[Dict[str, Any], str], Optional[Dict[str, Any]]]] = [
    state_mcq, country_mcq, org_pool_mcq, award_pool_mcq, scheme_pool_mcq,
]


def candidates_for_item(ci: Dict[str, Any], evidence: str, pools: Dict[str, Any],
                        all_items: List[Dict[str, Any]], llm_mcq: Optional[Dict[str, Any]] = None,
                        variant_ctx: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """All MCQ candidates for one story, best first (LLM, bilingual templates, legacy templates)."""
    from pipeline.content import _build_item_candidates
    from pipeline.mcq_quality import concept_mcqs
    out: List[Dict[str, Any]] = []
    if llm_mcq:
        out.append(llm_mcq)
    try:
        out.extend(concept_mcqs(ci, evidence, variant_ctx))
    except Exception:
        logger.exception("[MCQ builder] concept candidates failed for %s", ci.get("event_id"))
    for fn in BILINGUAL_TEMPLATES:
        try:
            m = fn(ci, evidence)
        except Exception:
            logger.exception("[MCQ builder] %s failed for %s", fn.__name__, ci.get("event_id"))
            m = None
        if m:
            out.append(m)
    try:
        for m in _build_item_candidates(ci, pools, all_items):
            m = _legacy_fix(m, ci)
            if m is not None and _legacy_ok(m):
                out.append(_bilingualize(m))
    except Exception:
        logger.exception("[MCQ builder] legacy candidates failed for %s", ci.get("event_id"))
    from pipeline.mcq_distribution import classify_question_format
    for cand in out:
        if isinstance(cand, dict) and not cand.get("question_type"):
            cand["question_type"] = classify_question_format(cand)
    return out


_LEGACY_EXPL = {
    "static-number": "{point}. The figure reported is {val}.",
    "scheme-ministry": "{point}. The ministry / organisation involved is {val}.",
    "report-rank": "{point}. The rank / position reported is {val}.",
    "who-org": "{point}. The institution featured is {val}.",
}
_LEGACY_EXPL_HI = {
    "static-number": "{point}। रिपोर्ट किया गया आंकड़ा {val} है।",
    "scheme-ministry": "{point}। संबंधित मंत्रालय/संगठन {val} है।",
    "report-rank": "{point}। रिपोर्ट की गई रैंक/स्थिति {val} है।",
    "who-org": "{point}। संबंधित संस्था {val} है।",
}


def _legacy_fix(m: Dict[str, Any], ci: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Legacy templates: drop number questions whose number was cut out of the headline
    (the stem then reads "could cover of exports"), and replace the
    "headline + source name" explanation with the story's first key point."""
    opts = m.get("options") or []
    letter = str(m.get("correct") or "")
    if len(letter) != 1 or "ABCDE".find(letter) < 0 or "ABCDE".find(letter) >= len(opts):
        return None
    ans = str(opts["ABCDE".index(letter)]).split(" / ")[0].strip()
    mtype = m.get("type")
    if mtype == "static-number":
        digits = re.findall(r"\d+(?:[.,]\d+)*", ans)
        if any(d in _plain(ci.get("headline_en")) for d in digits):
            return None
    tpl = _LEGACY_EXPL.get(mtype)
    if not tpl:
        return m
    p_en, p_hi = _expl_lines(ci)
    if not p_en or p_en == _plain(ci.get("headline_en")):
        return None  # nothing beyond the headline to explain with
    out = dict(m)
    out["explanation_en"] = tpl.format(point=p_en.rstrip("."), val=ans)
    if p_hi and DEVANAGARI_RE.search(p_hi):
        out["explanation_hi"] = _LEGACY_EXPL_HI[mtype].format(point=p_hi.rstrip("।. "), val=ans)
    return out


_ORG_WORD_RE = re.compile(r"\b(?:Ministry|Department|Commission|Bank|Authority|Council|Board|Corporation|"
                          r"Organisation|Organization|Institute|Agency|Federation|Court|Tribunal|Bureau|Mission)\b")


def _legacy_ok(m: Dict[str, Any]) -> bool:
    """Legacy entity templates pair any capitalised phrase with fixed organisation
    distractors ("PM", "What India", "CEO John Ternus" vs NABARD/FCI) - keep them
    only when the answer really is an organisation of the same kind."""
    if m.get("type") == "statement":
        # number-mutated statements produce junk such as "November 1.5, 2026"
        return False
    if m.get("type") not in ("who-org", "scheme-ministry"):
        return True
    opts = m.get("options") or []
    letter = str(m.get("correct") or "")
    if len(letter) != 1 or "ABCDE".find(letter) >= len(opts):
        return False
    ans = str(opts["ABCDE".index(letter)]).split(" / ")[0].strip()
    if _ORG_WORD_RE.search(ans):
        return True
    return bool(re.fullmatch(r"[A-Z]{3,8}", ans)) and ans in _bilingual_lookup()


_LOOKUP: Dict[str, str] = {}


def _bilingual_lookup() -> Dict[str, str]:
    if not _LOOKUP:
        try:
            from pipeline.static_gk_db import SEMANTIC_OPTION_POOLS
            for pool in SEMANTIC_OPTION_POOLS.values():
                for en, hi in pool:
                    _LOOKUP[en] = hi
                    _LOOKUP[re.sub(r"\s*\([^)]*\)", "", en).split(",")[0].strip()] = hi
                    acr = re.search(r"\(([A-Z][A-Za-z-]{1,9})\)", en)
                    if acr:
                        _LOOKUP[acr.group(1)] = hi
        except Exception:
            pass
        _LOOKUP.update(INDIAN_STATES)
        _LOOKUP.update(COUNTRIES)
    return _LOOKUP


def _bilingualize(m: Dict[str, Any]) -> Dict[str, Any]:
    """Add Hindi to legacy text options ("EN / हिन्दी") when every option has a known
    Hindi name; numbers and statements are left as they are."""
    opts = [str(o) for o in (m.get("options") or [])]
    if not opts or any(" / " in o for o in opts):
        return m
    table = _bilingual_lookup()
    his = []
    for o in opts:
        val = o.strip()
        h = table.get(val)
        if not h:
            for tk, tv in table.items():
                if tk.lower() == val.lower():
                    h = tv
                    break
        if not h and re.search(r"\d", val):
            h = val
        his.append(h)
    if not all(his):
        return m
    out = dict(m)
    out["options"] = [f"{o} / {h}" if h != o else o for o, h in zip(opts, his)]
    return out


def _org_grounded(m: Dict[str, Any], ci: Dict[str, Any]) -> bool:
    """Backstop for org-pool keys: the option marked correct must name an
    organisation the NEWS text mentions (not just the exam_fact/Static GK line)."""
    letter = str(m.get("correct", ""))
    if letter not in "ABCDE":
        return False
    opts = m.get("options") or []
    idx = "ABCDE".index(letter)
    if idx >= len(opts):
        return False
    en_lab = str(opts[idx]).split(" / ")[0].strip()
    acr = re.search(r"\(([A-Z][A-Za-z0-9&.\-]{1,12})\)$", en_lab)
    tokens = [acr.group(1)] if acr else []
    tokens.append(re.sub(r"\s*\([^)]*\)", "", en_lab).split(",")[0].strip())
    news = _news_text(ci).lower()
    return any(t and t.lower() in news for t in tokens)


def first_valid(cands: List[Dict[str, Any]], ci: Dict[str, Any], seen_q: set) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """First candidate that passes the fail-closed validator and is not a repeated question."""
    from pipeline.content import _qkey, validate_mcqs
    from pipeline.mcq_examiner import examine_mcq
    from pipeline.mcq_quality import answer_in_headline, hindi_errors
    reasons: List[str] = []
    # Prefer questions the headline does not answer (static / body facts); stable order otherwise.
    # LLM (when the headline does not answer it) > concept > LLM > other templates.
    def _rank(c):
        hl = answer_in_headline(c, ci)
        if c.get("type") == "llm-schema":
            return 2 if hl else 0
        if c.get("type") == "concept":
            return 1
        return 4 if hl else 3
    cands = sorted(cands, key=_rank)
    for c in cands:
        if _qkey(c.get("question_en")) in seen_q:
            reasons.append(f"{c.get('type')}: duplicate question")
            continue
        ok, rej = validate_mcqs([c], [ci])
        if ok:
            hi_errs = hindi_errors(ok[0])   # printed MCQs carry a Hindi stem and Hindi options
            if hi_errs:
                reasons.append(f"{c.get('type')}: {hi_errs[0]}")
                continue
            if c.get("type") == "org-pool" and not _org_grounded(ok[0], ci):
                reasons.append(f"{c.get('type')}: correct organisation not grounded in the story news text")
                continue
            verdict = examine_mcq(ok[0], ci, blind_verify=False)
            if not verdict.get("passed", True):
                reasons.append(f"{c.get('type')}: {', '.join(verdict.get('critical_errors', [])[:2])}")
                continue
            return ok[0], reasons
        reasons.append(f"{c.get('type')}: {', '.join(rej[0].get('errors', [])[:3])}")
    return None, reasons
