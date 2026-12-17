# -*- coding: utf-8 -*-
"""Content Completeness Validator for Agri Learning Point Current Affairs.

Verifies the educational depth, field presence, bilingual consistency, and
factual completeness of selected news items before PDF rendering.
Enforces Master Rule: Never publish empty, half-translated, or ungrounded stories.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Set

DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
NUMBER_RE = re.compile(r"\b\d+(?:,\d+)*(?:\.\d+)?\b")
_CORRUPT_HI_RE = re.compile(
    r"[\ufffd\uFFFE\uFFFF]|(?:^|(?<=[\s(\"'.,।!?/\-]))[\u093E-\u094D\u0955-\u0957\u0962\u0963\u0902\u0901\u0903]"
)
_BROKEN_MATRA_WORDS = ("वषिय", "मलिते", "महत्वपूरण", "स्थैतकि", "वकिल्प", "बदिु", "वयाख्या")


@dataclass
class CompletenessIssue:
    severity: str  # "error" | "warning" | "info"
    code: str
    message: str
    item_id: str = ""
    details: Dict[str, Any] = field(default_factory=dict)


@dataclass
class CompletenessReport:
    total_items: int = 0
    complete_items: int = 0
    items_with_detailed_explanation: int = 0
    items_with_static_gk: int = 0
    items_with_sources: int = 0
    average_words_en: float = 0.0
    average_words_hi: float = 0.0
    educational_score: float = 0.0
    scraping_artifact_count: int = 0
    issues: List[CompletenessIssue] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not any(i.severity == "error" for i in self.issues)

    def add(self, severity: str, code: str, message: str, item_id: str = "", **details: Any) -> None:
        self.issues.append(CompletenessIssue(severity, code, message, item_id, details))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total_items": self.total_items,
            "complete_items": self.complete_items,
            "items_with_detailed_explanation": self.items_with_detailed_explanation,
            "items_with_static_gk": self.items_with_static_gk,
            "items_with_sources": self.items_with_sources,
            "average_words_en": round(self.average_words_en, 1),
            "average_words_hi": round(self.average_words_hi, 1),
            "educational_score": round(self.educational_score, 1),
            "scraping_artifact_count": self.scraping_artifact_count,
            "passed": self.passed,
            "issues": [
                {
                    "severity": i.severity,
                    "code": i.code,
                    "message": i.message,
                    "item_id": i.item_id,
                    "details": i.details,
                }
                for i in self.issues
            ],
        }


def extract_numbers_from_text(text: str) -> Set[str]:
    """Find all numeric strings in text for cross-lingual validation."""
    return set(NUMBER_RE.findall(text or ""))


def validate_item_completeness(item: Dict[str, Any], report: CompletenessReport) -> bool:
    """Validate a single story against educational completeness standards."""
    event_id = str(item.get("event_id") or "unknown")
    headline_en = (item.get("headline_en") or "").lstrip("> ").strip()
    headline_hi = (item.get("headline_hi") or "").lstrip("> ").strip()

    # 1. Headline validation
    if not headline_en or len(headline_en) < 15 or len(headline_en.split()) < 3:
        report.add("error", "invalid_headline_en", f"English headline is empty or too short: {headline_en!r}", event_id)
        return False
    if not headline_hi or not DEVANAGARI_RE.search(headline_hi):
        report.add("error", "missing_headline_hi", "Hindi headline is missing or lacks Devanagari script", event_id)
        return False

    # 2. Key Points / Detailed Analysis
    kps_en = item.get("key_points_en") or []
    kps_hi = item.get("key_points_hi") or []
    det_en = item.get("detailed_explanation_en") or ""
    det_hi = item.get("detailed_explanation_hi") or ""

    # A list of empty strings ([""] * n) is truthy; count only real text.
    kps_en = [k for k in kps_en if isinstance(k, str) and k.strip()]
    kps_hi = [k for k in kps_hi if isinstance(k, str) and k.strip()]
    det_en = det_en.strip() if isinstance(det_en, str) else ""
    det_hi = det_hi.strip() if isinstance(det_hi, str) else ""

    if not kps_en and not det_en:
        report.add("error", "missing_content_en", "Item has neither key points nor detailed explanation in English", event_id)
        return False
    if not kps_hi and not det_hi:
        report.add("error", "missing_content_hi", "Item has neither key points nor detailed explanation in Hindi", event_id)
        return False

    # 2b. Broken / malformed Hindi Unicode guard (replacement chars, isolated matras, broken matra words)
    hi_fields = [headline_hi, det_hi] + kps_hi
    if any(_CORRUPT_HI_RE.search(f) or any(w in f for w in _BROKEN_MATRA_WORDS) for f in hi_fields if f):
        report.add("error", "corrupt_hindi_unicode", "Hindi text contains replacement characters or broken Devanagari matras", event_id)
        return False

    # 2c. Raw scraping / wire dateline / social chrome guard (fail closed)
    from pipeline.content_sanitizer import has_scraping_artifacts
    en_fields = [headline_en, det_en] + kps_en
    for f_txt in en_fields:
        arts = has_scraping_artifacts(f_txt)
        if arts:
            report.scraping_artifact_count += 1
            report.add(
                "error",
                "scraping_artifact_leak",
                f"Story contains raw scraping/portal artifact ({arts[0]}): {f_txt[:80]!r}",
                event_id,
                artifact=arts[0],
            )
            return False

    # Word count estimation
    full_en = (headline_en + " " + " ".join(kps_en) + " " + det_en).strip()
    full_hi = (headline_hi + " " + " ".join(kps_hi) + " " + det_hi).strip()
    words_en = len(full_en.split())
    words_hi = len(full_hi.split())

    if words_en < 25:
        report.add("warning", "shallow_story_en", f"English text is very brief ({words_en} words)", event_id, words=words_en)
    if words_hi < 20:
        report.add("warning", "shallow_story_hi", f"Hindi text is very brief ({words_hi} words)", event_id, words=words_hi)

    # 3. Numeric consistency between English and Hindi
    nums_en = extract_numbers_from_text(full_en)
    nums_hi = extract_numbers_from_text(full_hi)
    # Any two-or-more-digit figure present in English but absent from Hindi is a
    # likely translation drift (exam figures must survive translation unchanged).
    missing_nums = {
        n for n in nums_en
        if n not in nums_hi
        and n.replace(",", "") not in full_hi
        and len(n.replace(",", "").replace(".", "")) >= 2
    }
    if missing_nums:
        report.add("info", "numeric_divergence",
                   f"Numbers {sorted(missing_nums)[:3]} in EN not found in HI text", event_id)

    # 4. Static GK & Background
    static_facts = item.get("static_facts") or {}
    if static_facts:
        report.items_with_static_gk += 1

    # 5. Source attribution
    src = item.get("source") or {}
    src_url = src.get("url") or item.get("source_url") or ""
    if src_url or src.get("name") or item.get("source_name"):
        report.items_with_sources += 1
    else:
        report.add("warning", "missing_source_attribution", "Item has no verified source name or URL", event_id)

    if bool(det_en):
        report.items_with_detailed_explanation += 1

    return True


def score_item_educational_quality(item: Dict[str, Any]) -> Dict[str, Any]:
    """Compute a transparent 0-100 educational completeness score for one story.

    Dimensions (100 pts total):
      - event_clarity (20): clear headline + substantive verified event account
      - background_context (15): institutional/scheme background or Static GK
      - concept_depth (20): conceptual explanation or multi-angle educational prose
      - verified_details (15): source attribution + claim traceability / grounded figures
      - exam_perspective (10): exam focus / key takeaway distinct from headline
      - bilingual_parity (10): Devanagari coverage + numeric parity EN<->HI
      - artifact_hygiene (10): zero scraping artifacts / zero corrupt Hindi
    """
    from pipeline.content_sanitizer import has_scraping_artifacts

    hl_en = str(item.get("headline_en") or "").lstrip("> ").strip()
    hl_hi = str(item.get("headline_hi") or "").lstrip("> ").strip()
    kps_en = [str(k).strip() for k in (item.get("key_points_en") or []) if str(k).strip()]
    kps_hi = [str(k).strip() for k in (item.get("key_points_hi") or []) if str(k).strip()]
    det_en = str(item.get("detailed_explanation_en") or "").strip()
    det_hi = str(item.get("detailed_explanation_hi") or "").strip()
    edu = item.get("educational_sections") if isinstance(item.get("educational_sections"), dict) else {}

    full_en = " ".join([hl_en] + kps_en + [det_en]).strip()
    full_hi = " ".join([hl_hi] + kps_hi + [det_hi]).strip()
    words_en = len(full_en.split())
    words_hi = len(full_hi.split())

    # 1. Event clarity (20)
    event_pts = 0
    if len(hl_en.split()) >= 4:
        event_pts += 8
    if words_en >= 45:
        event_pts += 12
    elif words_en >= 25:
        event_pts += 8
    elif words_en >= 15:
        event_pts += 4

    # 2. Background / Static GK (15)
    bg_pts = 0
    sf = item.get("static_facts") if isinstance(item.get("static_facts"), dict) else {}
    if sf.get("pairs") or edu.get("background_context_en"):
        bg_pts = 15
    elif sf:
        bg_pts = 10

    # 3. Concept / subject depth (20)
    concept_pts = 0
    if edu.get("understand_concept_en") or "concept:" in det_en.lower():
        concept_pts = 20
    elif len(det_en.split()) >= 40 or len(kps_en) >= 3:
        concept_pts = 16
    elif len(det_en.split()) >= 20 or len(kps_en) >= 2:
        concept_pts = 10

    # 4. Verified details & source traceability (15)
    src = item.get("source") if isinstance(item.get("source"), dict) else {}
    has_src = bool(src.get("url") or item.get("source_url") or src.get("name") or item.get("source_name"))
    trace = item.get("claim_traceability") if isinstance(item.get("claim_traceability"), dict) else {}
    detail_pts = (10 if has_src else 0) + (5 if trace or edu.get("important_details_en") else 0)

    # 5. Exam perspective / takeaway (10)
    exam_pts = 0
    if edu.get("exam_perspective_en") or edu.get("key_takeaways_en") or item.get("exam_fact_en"):
        exam_pts = 10

    # 6. Bilingual parity (10)
    bi_pts = 0
    if DEVANAGARI_RE.search(hl_hi) and DEVANAGARI_RE.search(full_hi) and words_hi >= 15:
        bi_pts += 6
        nums_en = extract_numbers_from_text(full_en)
        nums_hi = extract_numbers_from_text(full_hi)
        missing = {n for n in nums_en if n not in nums_hi and n.replace(",", "") not in full_hi and len(n.replace(",", "").replace(".", "")) >= 2}
        if not missing:
            bi_pts += 4
        else:
            bi_pts += 2

    # 7. Artifact hygiene (10)
    hyg_pts = 10
    if any(has_scraping_artifacts(f) for f in [hl_en, det_en] + kps_en if f):
        hyg_pts = 0
    elif any(_CORRUPT_HI_RE.search(f) or any(w in f for w in _BROKEN_MATRA_WORDS) for f in [hl_hi, det_hi] + kps_hi if f):
        hyg_pts = 0

    total = event_pts + bg_pts + concept_pts + detail_pts + exam_pts + bi_pts + hyg_pts
    return {
        "total": total,
        "event_clarity": event_pts,
        "background_context": bg_pts,
        "concept_depth": concept_pts,
        "verified_details": detail_pts,
        "exam_perspective": exam_pts,
        "bilingual_parity": bi_pts,
        "artifact_hygiene": hyg_pts,
    }


def validate_content_completeness(
    content: Dict[str, Any],
    *,
    strict_educational: bool = False,
    min_educational_score: float = 85.0,
) -> CompletenessReport:
    """Validate all stories in a content payload before passing to PDF renderer."""
    report = CompletenessReport()
    items = content.get("items") or []
    report.total_items = len(items)

    if not items:
        report.add("error", "zero_items", "Content payload contains 0 news items; refusing to render empty edition")
        return report

    total_words_en = 0
    total_words_hi = 0
    valid_count = 0

    for it in items:
        en_text = (it.get("headline_en", "") + " " + " ".join(it.get("key_points_en", [])) + " " + (it.get("detailed_explanation_en") or "")).strip()
        hi_text = (it.get("headline_hi", "") + " " + " ".join(it.get("key_points_hi", [])) + " " + (it.get("detailed_explanation_hi") or "")).strip()
        total_words_en += len(en_text.split())
        total_words_hi += len(hi_text.split())

        if validate_item_completeness(it, report):
            valid_count += 1

    report.complete_items = valid_count
    report.average_words_en = total_words_en / len(items) if items else 0.0
    report.average_words_hi = total_words_hi / len(items) if items else 0.0

    scores = [score_item_educational_quality(it)["total"] for it in items if isinstance(it, dict)]
    report.educational_score = (sum(scores) / len(scores)) if scores else 0.0
    if strict_educational and report.educational_score < min_educational_score:
        report.add(
            "error",
            "educational_score_below_threshold",
            f"Average educational completeness score {report.educational_score:.1f} is below required {min_educational_score:.1f}",
            details={"educational_score": round(report.educational_score, 1), "threshold": min_educational_score},
        )

    return report
