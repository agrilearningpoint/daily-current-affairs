"""Source-text sanitizer (2026-11-11 PDF review + D1/N1 production hardening).

Deterministic line/sentence/markup surgery applied at content build time, before
any translation or PDF rendering request is spent on junk or broken fragments.
"""
from __future__ import annotations

import html as _html
import logging
import re
from typing import List

logger = logging.getLogger("pipeline.content_sanitizer")

# Paywall / engagement boilerplate, English and Hindi.
PAYWALL_RE = re.compile(
    r"(premium article|gifted to you|subscribe to|sign up for|newsletter|cookie policy|"
    r"privacy policy|read the full|full story here|click here|follow us on|download the app|"
    r"प्रीमियम लेख|उपहार में दिया|सब्सक्राइब करें|न्यूज़लेटर)",
    re.I)

# A line that is nothing but a photo/source credit, a bare domain, or a bare
# attribution ("DD News", "Ministry of External Affairs") - none of these is a fact.
BARE_SOURCE_RE = re.compile(
    r"^(?:photo|image|picture|source|credit|representational image)[:\s-]*.*$|"
    r"^(?:www\.)?[A-Za-z0-9.-]+\.(?:gov\.in|nic\.in|com|co\.in|org|net|in|io)$|"
    r"^(?:ministry|department) of [a-z0-9 &'()-]+$|"
    r"^[a-z]{2,10} (?:news|live|now|today|desk|bureau)$",
    re.I)

# A trailing bare-domain token glued onto an otherwise real sentence.
TRAILING_SOURCE_RE = re.compile(
    r"\s+(?:www\.)?[A-Za-z0-9-]+\.(?:gov\.in|nic\.in|com|co\.in|org|net|in|io)\.?[।]?\s*$",
    re.I)

TRUNCATED_DOMAIN_RE = re.compile(
    r"(?:^|\s)(?:www\.)?[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*"
    r"\.(?:gov|nic|co|com|org|net|ac|edu|in)\.?[।]?\s*$",
    re.I)

TRAILING_PUBLISHER_RE = re.compile(
    r"(?<=\S)(?:\s*[|–—-]\s*|\s+)(?:"
    r"Reuters|PTI|ANI|IANS|UNI|DD\s+News|PIB|"
    r"Press\s+Information\s+Bureau|Ministry\s+of\s+External\s+Affairs|"
    r"All\s+India\s+Radio|Newsonair|Hindustan\s+Times|Economic\s+Times|"
    r"Business\s+Standard|ThePrint|The\s+Hindu|LiveMint|Mint|"
    r"Indian\s+Express|Times\s+of\s+India|NDTV|"
    r"पत्र\s+सूचना\s+कार्यालय|विदेश\s+मंत्रालय"
    r")(?:\s*(?:\.{3}|…|[.।]))?\s*$",
    re.I,
)

_ATTR_LABEL_TAIL_RE = re.compile(
    r"(?:source|sources|स्रोत|via|from|report(?:ed)?\s+by|जारीकर्ता|photo|image|picture|graphic|credit)\s*[:–—-]\s*$", re.I)

MIDTEXT_DOMAIN_RE = re.compile(
    r"(?<![A-Za-z0-9.@-])(?:www\.)?[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*"
    r"\.(?:gov\.in|nic\.in|co\.in|com|org|net|gov|nic|ac|edu|co|in)(?![A-Za-z0-9.\u0964-])",
    re.I)

WEBSITE_CREDIT_RE = re.compile(
    r"^(?:official\s+)?(?:website|web\s*site|site|link|url)\s*[:–—-]*\s*\S+\s*$|"
    r"^(?:वेबसाइट|वेबसाईट)\s*(?:डोमेन)?\s*[:–—-]*\s*\S+\s*$", re.I)

ATTRIBUTION_LABEL_RE = re.compile(
    r"^(?:source|sources|स्रोत|report(?:ed)?\s+by|जारीकर्ता|via|from)\s*[:–—-]\s*\S", re.I)

_FRAGMENT_ALLOW_RE = re.compile(r"\b(?:e-nam|e-shram|mygov)\b", re.I)

_TERMINALS = (".", "!", "?", "…", "।", '"', "'", ")")


def _strip_trailing_publisher(t: str) -> str:
    m = TRAILING_PUBLISHER_RE.search(t)
    if not m:
        return t
    if _ATTR_LABEL_TAIL_RE.search(t[:m.start()]):
        return t
    return TRAILING_PUBLISHER_RE.sub("", t).strip()


def strip_source_fragments(text: str) -> str:
    """Remove glued/truncated source-domain fragments and trailing wire credits."""
    t = (text or "").strip()
    if ATTRIBUTION_LABEL_RE.match(t):
        return t
    stripped_any = False
    for _ in range(4):
        prev = t
        t = MIDTEXT_DOMAIN_RE.sub(
            lambda mo: " " if not _FRAGMENT_ALLOW_RE.search(mo.group(0)) else mo.group(0), t
        )
        t = re.sub(r"\s{2,}", " ", t).strip()
        t = TRAILING_SOURCE_RE.sub("", t).strip()
        t = TRUNCATED_DOMAIN_RE.sub("", t).strip()
        t = _strip_trailing_publisher(t)
        t = re.sub(r"[\s\u2013\u2014-]+$", "", t)
        if t == prev:
            break
        stripped_any = True
    if stripped_any and t and not t.endswith(_TERMINALS) and not is_dangling_sentence(t):
        t = _finish_clause(t)
    return t


# Below this many English words of body text a source cannot support a story.
SHALLOW_RAW_WORDS = 20

# D1: incomplete sentence / clause endings (EN + HI)
DANGLING_SENTENCE_ENDINGS = re.compile(
    r"(?:worth\s+around\s+Rs\.?|worth\s+Rs\.?|costing\s+Rs\.?|around\s+Rs\.?|"
    r"\b(?:Rs|₹)\.?|(?:(?<=\s)|^)(?:at|in|on|with|by|for|of|to|and|the|a|an)\s*|"
    r"(?-i:\s+[b-hj-z]\s*)|"
    r"लागत\s+लगभग\s+रुपये?|लगभग\s+रुपये?|"
    r"(?:^|\s)(?:रुपये?|के\s+लिए|की\s+योजना|जिसके\s+कारण|में|को|और))\s*$",
    re.IGNORECASE
)

_TRAILING_ORPHAN_HI = re.compile(
    r"(?:^|\s)(?:लागत|लगभग|रुपये?|के\s+लिए|की\s+योजना|जिसके\s+कारण|"
    r"की|के|का|में|को|से|पर|और|एवं|जिसकी|जिनकी|जिसके|जिनके|जिसका|जिनका|"
    r"(?:किए\s+जाने\s+|दिए\s+जाने\s+|जाने\s+|देने\s+|लेने\s+|होने\s+)?(?:वाले|वाला|वाली))\s*$"
)
_HI_KI_VERB_PREFIX_RE = re.compile(
    r"(?:समर्पित|शुरू|जारी|प्रदान|पेश|प्राप्त|घोषणा|स्थापना|समीक्षा|शुरुआत|मंजूरी|स्वीकृति|घोषित|स्थापित|तैयार)\s+की$"
)

_SCALE_WORDS = r"(?:सौ|हजार|हज़ार|लाख|करोड़|अरब|खरब|मिलियन|बिलियन|ट्रिलियन|thousand|million|billion|trillion|crore|lakh)"
_NUMERIC_SCALE_TAIL_RE = re.compile(rf"\d\s*{_SCALE_WORDS}?$", re.IGNORECASE)
_NUMERIC_QTY_TAIL_RE = re.compile(
    r"\d\s*(?:लाख|करोड़|हजार|हज़ार|अरब|million|billion|crore|lakh)?$", re.I
)
_NUMERIC_RUPEE_TAIL_RE = re.compile(rf"(?:^|\s)[\d,]+(?:\.\d+)?\s*{_SCALE_WORDS}?\s*रुपये?$", re.IGNORECASE)
_RUPEE_WORD_TAIL_RE = re.compile(r"(?:^|\s)रुपये?\s*$")
_HI_FINITE_VERB_TAIL_RE = re.compile(
    r"(?:^|\s)(?:किया|की|हुई|हुआ|हुए|हैं|है|था|थी|थे|गया|गई|गए|दी|दिया|दिए|ली|लिया|"
    r"रहा|रही|रहे|होगा|होगी|होंगे|करेंगे|करेगा|करेगी|मिली|मिला|मिले|बना|बनी|बने|रखी|रखा|रखे|"
    r"बताया|कहा|जताया|पाया|गईं|कीं|बनाई|बनाया|बनाए|बढ़ी|बढ़ा|बढ़े|चला|चली|चले)$"
)

_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_MIN_REPAIRED_CHARS = 12
_MIN_KEEP_RATIO = 0.6


def _finish_clause(repaired: str) -> str:
    end_mark = "।" if _DEVANAGARI_RE.search(repaired) else "."
    return repaired.rstrip(".,।") + end_mark


def _acceptable_repair(repaired: str, clean_tail: str) -> bool:
    if not repaired or _NUMERIC_QTY_TAIL_RE.search(repaired):
        return False
    if len(repaired) > 25:
        return True
    keep = len(repaired) / max(1, len(clean_tail))
    return len(repaired) >= _MIN_REPAIRED_CHARS and keep >= _MIN_KEEP_RATIO


def _same_script(a: str, b: str) -> bool:
    a_hi = bool(_DEVANAGARI_RE.search(a))
    b_hi = bool(_DEVANAGARI_RE.search(b))
    if a_hi or b_hi:
        return a_hi and b_hi
    return bool(_LATIN_RE.search(a)) and bool(_LATIN_RE.search(b))


def is_dangling_sentence(text: str) -> bool:
    """Return True if *text* starts/ends mid-thought on a dangling token or incomplete Hindi ending."""
    if not text or not isinstance(text, str):
        return False
    t = str(text).strip()
    if t.endswith(("…", "...")) or t.startswith(("…", "...")):
        return True
    clean_tail = re.sub(r"[.!?।…|\s]+$", "", t).strip()
    return bool(clean_tail and DANGLING_SENTENCE_ENDINGS.search(clean_tail))


def _last_complete_sentence(text: str, min_chars: int = 18) -> str:
    """Return prefix ending at the last complete sentence boundary before a dangling tail."""
    masked = re.sub(r"\b(Rs|Dr|Mr|Mrs|Ms|Prof|Sr|Jr|St|No|vs)\.", lambda m: m.group(1) + "\x00", text)
    masked = re.sub(r"(\d)\.(\d)", lambda m: f"{m.group(1)}\x00{m.group(2)}", masked)
    last_boundary = -1
    for m in re.finditer(r"[।!?](?:\s|$)|\.(?:\s|$)", masked):
        cand = masked[: m.start() + 1].replace("\x00", ".").strip()
        cand_body = re.sub(r"[.!?।]+$", "", cand).strip()
        is_valid_numeric_end = bool(
            cand.endswith(("।", "!", "?", "."))
            and _NUMERIC_RUPEE_TAIL_RE.search(cand_body)
            and not re.search(r"(?:लागत|लगभग)\s+(?:[\d,]+\s*)?रुपये?$", cand_body)
        )
        if len(cand) >= min_chars and (not is_dangling_sentence(cand) or is_valid_numeric_end):
            last_boundary = m.start() + 1
    if last_boundary > 0:
        return masked[:last_boundary].replace("\x00", ".").strip()
    return ""


def _strip_dangling_tail_safely(clean_tail: str) -> tuple[str, bool]:
    """Strip dangling tail tokens while preserving numeric quantity + 'रुपये' pairs."""
    repaired = clean_tail
    hit_numeric = False
    while repaired:
        if _NUMERIC_RUPEE_TAIL_RE.search(repaired):
            hit_numeric = True
            break
        if DANGLING_SENTENCE_ENDINGS.search(repaired):
            candidate = DANGLING_SENTENCE_ENDINGS.sub("", repaired).strip()
            if _RUPEE_WORD_TAIL_RE.search(repaired) and _NUMERIC_SCALE_TAIL_RE.search(candidate):
                hit_numeric = True
                break
        elif _TRAILING_ORPHAN_HI.search(repaired):
            if _HI_KI_VERB_PREFIX_RE.search(repaired):
                break
            candidate = _TRAILING_ORPHAN_HI.sub("", repaired).strip()
            if _RUPEE_WORD_TAIL_RE.search(repaired) and _NUMERIC_SCALE_TAIL_RE.search(candidate):
                hit_numeric = True
                break
        else:
            break
        if candidate == repaired:
            break
        repaired = candidate
    return repaired, hit_numeric


def repair_dangling_sentence(
    text: str,
    fallback_title: str = "",
    *,
    drop_if_unrepairable: bool = False,
) -> str:
    """Detects and repairs truncated sentences ending with dangling currencies, prepositions, or incomplete thoughts."""
    if not text:
        return ""
    t = str(text).strip()
    has_leading_ellipsis = t.startswith(("…", "..."))
    clean_tail = re.sub(r"[.!?।…|\s]+$", "", re.sub(r"^(?:…|\.{3})\s*", "", t)).strip()
    if not clean_tail:
        logger.debug("D1 reject: empty_after_ellipsis_strip input=%r", t[:80])
        return ""

    if has_leading_ellipsis or t.endswith(("…", "...")) or DANGLING_SENTENCE_ENDINGS.search(clean_tail):
        # Leading ellipsis fragment without a valid complete clause (e.g. "…के लिए।", "…की योजना।", "…जिसके कारण।")
        if has_leading_ellipsis and (
            DANGLING_SENTENCE_ENDINGS.search(clean_tail)
            or not _HI_FINITE_VERB_TAIL_RE.search(clean_tail)
        ):
            logger.info("D1 reject: leading_ellipsis_fragment input=%r", t[:80])
            if not drop_if_unrepairable and fallback_title and _same_script(t, fallback_title) and not is_dangling_sentence(fallback_title):
                clean_fb = re.sub(r"^\s*(?:>>|>)\s*", "", fallback_title).strip()
                logger.info("D1 repair: used_same_script_fallback reason=leading_ellipsis_fragment")
                return _finish_clause(clean_fb)
            return ""

        # 1. Prefer clipping back to an earlier complete sentence so valid preceding prose survives intact.
        complete_prefix = _last_complete_sentence(t)
        if complete_prefix:
            logger.info("D1 repair: clipped_to_last_complete_sentence sample=%r", complete_prefix[-60:])
            return complete_prefix

        # 2. Strip dangling tails carefully without severing numeric quantities like "500 रुपये" / "500 करोड़ रुपये".
        repaired, hit_numeric = _strip_dangling_tail_safely(clean_tail)
        is_complete_short_hi = bool(
            not hit_numeric
            and len(repaired.split()) >= 3
            and len(repaired) >= 12
            and _HI_FINITE_VERB_TAIL_RE.search(repaired)
        )
        hi_finite_ok = (not drop_if_unrepairable) or (not _DEVANAGARI_RE.search(repaired)) or bool(_HI_FINITE_VERB_TAIL_RE.search(repaired))
        if (
            not hit_numeric
            and hi_finite_ok
            and (_acceptable_repair(repaired, clean_tail) or is_complete_short_hi)
            and not _NUMERIC_SCALE_TAIL_RE.search(repaired)
            and not DANGLING_SENTENCE_ENDINGS.search(repaired)
        ):
            out = _finish_clause(repaired)
            logger.info("D1 repair: stripped_dangling_tail input=%r output=%r", t[-60:], out[-60:])
            return out

        # 3. Preserve intact numeric quantity tails (e.g. "500 रुपये", "500 करोड़ रुपये") when not dropping.
        if hit_numeric and not re.search(r"(?:जिनकी|जिसकी)\s+लागत\b", repaired):
            if drop_if_unrepairable:
                logger.info("D1 reject: dropped_numeric_stub_strict input=%r", t[:80])
                return ""
            out = repaired if not DANGLING_SENTENCE_ENDINGS.search(repaired) else (repaired + ("।" if t.endswith("।") else ""))
            logger.info("D1 repair: preserved_numeric_quantity output=%r", out[-60:])
            return out

        # 4. Never replace meaningful content with a misleading or cross-script headline;
        #    only use fallback_title when input itself was unrecoverable and fallback matches script.
        if not drop_if_unrepairable and fallback_title and fallback_title.strip():
            clean_fb = re.sub(r"^\s*(?:>>|>)\s*", "", fallback_title).strip()
            if (
                len(clean_fb) > 15
                and _same_script(t, clean_fb)
                and not is_dangling_sentence(clean_fb)
            ):
                logger.info("D1 repair: used_same_script_fallback reason=unrecoverable_input")
                return _finish_clause(clean_fb)

        logger.info("D1 reject: unrecoverable_dangling_fragment input=%r", t[:80])
        return ""
    return t


def clip_dangling(
    text: str,
    fallback_title: str = "",
    *,
    drop_if_unrepairable: bool = False,
) -> str:
    """Never print a sentence that stops mid-thought."""
    t = (text or "").strip()
    if not t:
        return ""
    t = repair_dangling_sentence(t, fallback_title, drop_if_unrepairable=drop_if_unrepairable)
    if not t:
        return ""
    if len(t) < 40 or t.endswith(_TERMINALS):
        return t
    idx = max(t.rfind(". "), t.rfind("। "))
    if idx >= 0.6 * len(t):
        return t[:idx + 1].strip()
    if _NUMERIC_RUPEE_TAIL_RE.search(t):
        return _finish_clause(t)
    from pipeline.text_normalize import strip_dangling_ellipsis_tails
    return strip_dangling_ellipsis_tails(t + "…")


# --- P7: Markdown emphasis stripping -----------------------------------------
_MD_BOLD_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", re.DOTALL)
_MD_UNDER_RE = re.compile(r"__(?=\S)(.+?)(?<=\S)__", re.DOTALL)
_MD_ITALIC_RE = re.compile(r"(?<![\w*])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![\w*])")
_MD_STRAY_RE = re.compile(r"\*\*(?=\s|$)|(?<=\s)\*\*")


def strip_markdown_emphasis(text: str) -> str:
    """Remove Markdown bold/italic markers, keeping the words they wrapped."""
    if not text or not isinstance(text, str) or ("*" not in text and "_" not in text):
        return text or ""
    t = str(text)
    bullet_prefix = ""
    m = re.match(r"^(\s*(?:\*(?=\s)|•|-)\s+)", t)
    if m:
        bullet_prefix, t = m.group(1), t[m.end():]
    t = _MD_BOLD_RE.sub(r"\1", t)
    t = _MD_UNDER_RE.sub(r"\1", t)
    t = _MD_ITALIC_RE.sub(r"\1", t)
    t = _MD_STRAY_RE.sub("", t)
    return (bullet_prefix + t).strip()


# --- N1: Scraped HTML, Markdown, URL, tracking & script/iframe junk ----------
_HTML_SCRIPT_STYLE_RE = re.compile(r"<(script|style|iframe|noscript)\b[^>]*>.*?</\1>", re.I | re.S)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MD_LINKED_IMAGE_RE = re.compile(r"\[\s*!\[[^\]\n]*\]\((?:[^()\n]|\([^)\n]*\))*\)\s*\]\((?:[^()\n]|\([^)\n]*\))*\)")
_MD_MEDIA_IMG_RE = re.compile(r"!\[[^\]\n]{0,200}\]\((?:[^()\n]|\([^)\n]*\)){0,400}\)|!\[[^\]\n]{0,200}\]\[[^\]\n]{0,120}\]")
_MD_MEDIA_LINK_RE = re.compile(r"\[([^\]\n]{0,200})\]\((?:[^()\n]|\([^)\n]*\)){0,400}\)")
_MD_MEDIA_JS_RE = re.compile(r"javascript\s*:[^)\s\"']{0,160}(?:\([^)]*\))?", re.I)
_WINDOW_PRINT_RE = re.compile(r"\bwindow\s*\.\s*print\s*\(\s*\)\s*;?", re.I)
_MEDIA_SHORTCODE_RE = re.compile(r"\[/?(?:caption|video|audio|embed|gallery|iframe)[^\]]*\]", re.I)
_MD_MEDIA_BROKEN_TARGET_RE = re.compile(r"\]\s*\([^)\n]{0,300}\)?")
_MD_MEDIA_BROKEN_IMG_RE = re.compile(r"!\[[A-Za-z0-9 :.,;'\"…_/\-]{0,120}")
_MD_MEDIA_PAREN_URL_RE = re.compile(r"\(\s*(?:https?:|www\.)[^)\n]{0,300}\)?", re.I)
_TRACKING_PARAM_URL_RE = re.compile(
    r"https?://\S*?(?:utm_[a-z_]+|fbclid|gclid|mc_cid|mc_eid|yclid)=\S*", re.I
)
_MD_MEDIA_BARE_URL_RE = re.compile(r"(?:https?://|www\.)\S{0,300}", re.I)


def _drop_unbroken_junk_tokens(t: str) -> str:
    """Drop extreme unbroken URL/slug/hash junk tokens (>=60 chars) in prose without harming words."""
    parts = t.split()
    kept: List[str] = []
    for tok in parts:
        if len(tok) >= 60:
            has_url_chars = any(ch in tok for ch in ("/", "=", "?", "&", "_", "%", ":"))
            is_long_ascii = tok.isascii()
            if has_url_chars or is_long_ascii or len(tok) >= 85:
                logger.info("N1 drop: unbroken_junk_token len=%d sample=%r", len(tok), tok[:40])
                continue
        kept.append(tok)
    return " ".join(kept)


def strip_markdown_media(text: str) -> str:
    """Remove markdown image/link markup, script/style/iframe HTML, javascript: & window.print() junk."""
    if not text or not isinstance(text, str):
        return text or ""
    t = str(text)
    has_markup = (
        "![" in t
        or "](" in t
        or "javascript:" in t.lower()
        or "window.print" in t.lower()
        or "<" in t
        or "[" in t
        or "http://" in t.lower()
        or "https://" in t.lower()
        or "www." in t.lower()
    )
    if not has_markup and not any(len(w) >= 60 for w in t.split()):
        return t
    if "<" in t:
        t = _html.unescape(t)
        t = _HTML_SCRIPT_STYLE_RE.sub(" ", t)
        t = _HTML_TAG_RE.sub(" ", t)
    t = _MD_LINKED_IMAGE_RE.sub(" ", t)
    t = _MD_MEDIA_IMG_RE.sub(" ", t)
    t = _MEDIA_SHORTCODE_RE.sub(" ", t)
    t = _MD_MEDIA_LINK_RE.sub(
        lambda m: "" if m.group(1).strip().lower() in {
            "image", "photo", "picture", "video", "audio", "clip", "watch", "thumbnail", "embed", "media", "figure", "img"
        } else m.group(1),
        t,
    )
    t = _MD_MEDIA_JS_RE.sub(" ", t)
    t = _WINDOW_PRINT_RE.sub(" ", t)
    t = _MD_MEDIA_BROKEN_TARGET_RE.sub(" ", t)
    t = _MD_MEDIA_BROKEN_IMG_RE.sub(" ", t)
    t = _MD_MEDIA_PAREN_URL_RE.sub(" ", t)
    t = _TRACKING_PARAM_URL_RE.sub(" ", t)
    t = _MD_MEDIA_BARE_URL_RE.sub(" ", t)
    t = _drop_unbroken_junk_tokens(t)
    return re.sub(r"\s{2,}", " ", t).strip()


def strip_untrusted_markup(text: str) -> str:
    """Full editorial prose cleanup for untrusted HTML/Markdown/URL/emphasis artifacts."""
    return strip_markdown_emphasis(strip_markdown_media(text))


def clean_line(line: str) -> str:
    """One key point / fact line: drop markup, paywall sentences, source fragments, and dangling clips."""
    t = strip_scraping_artifacts(strip_untrusted_markup((line or "").strip()))
    if not t:
        return ""
    t = " ".join(s.strip() for s in re.split(r"(?<=[.!?।])\s+", t) if not PAYWALL_RE.search(s)).strip()
    t = strip_source_fragments(t)
    return clip_dangling(t)


def sanitize_lines(lines: List[str], title: str = "", source: str = "") -> List[str]:
    """Key points list: drop paywall/credit/bare-source lines and near-duplicate headline echoes."""
    title_norm = re.sub(r"\s+", " ", (title or "").strip().lower())
    source_norm = re.sub(r"\s+", " ", (source or "").strip().lower())
    out: List[str] = []
    echo_fallback = ""
    for raw in lines or []:
        line = clean_line(raw)
        if not line or PAYWALL_RE.search(line) or BARE_SOURCE_RE.search(line) or WEBSITE_CREDIT_RE.search(line):
            continue
        low = re.sub(r"\s+", " ", line.lower())
        if source_norm and (low == source_norm or (source_norm in low and len(low) - len(source_norm) < 6)):
            continue
        if title_norm and (low == title_norm or (low.startswith(title_norm) and len(low) - len(title_norm) < 12)):
            echo_fallback = echo_fallback or line.rstrip("…").strip()
            continue
        if line not in out:
            out.append(line)
    return out or ([echo_fallback] if echo_fallback else [])


def sanitize_raw_facts(text: str) -> str:
    """Raw evidence blob: strip untrusted markup/URLs, paywall sentences and bare credits."""
    t = (text or "").strip()
    if not t:
        return t
    t = strip_scraping_artifacts(strip_markdown_media(t))
    kept = []
    for s in re.split(r"(?<=[.!?।])\s+", t):
        s = strip_source_fragments(s.strip())
        if s and not PAYWALL_RE.search(s) and not BARE_SOURCE_RE.search(s) and not WEBSITE_CREDIT_RE.search(s):
            kept.append(s)
    return " ".join(kept)


def raw_word_count(item) -> int:
    """English body words available from the source (headline excluded)."""
    facts = sanitize_raw_facts(item.get("raw_facts") or "") if isinstance(item, dict) else ""
    return len(facts.split())


def _non_headline_body_words(item) -> int:
    """Words in raw_facts that add new information beyond headline_en and publisher tags."""
    if not isinstance(item, dict):
        return 0
    facts = strip_source_fragments(sanitize_raw_facts(item.get("raw_facts") or ""))
    headline = strip_source_fragments(str(item.get("headline_en") or ""))
    if not headline:
        return len(facts.split())
    h_tokens = {w.lower() for w in re.findall(r"[A-Za-z0-9]+", headline) if len(w) > 2}
    b_tokens = [w for w in re.findall(r"[A-Za-z0-9]+", facts) if w.lower() not in h_tokens]
    return len(b_tokens)


def is_shallow(item) -> bool:
    if raw_word_count(item) < SHALLOW_RAW_WORDS:
        return True
    if isinstance(item, dict) and (item.get("headline_en") or "").strip():
        ev = item.get("article_evidence") if isinstance(item.get("article_evidence"), dict) else {}
        if not (ev and (ev.get("body_excerpt") or "").strip()):
            if _non_headline_body_words(item) < 8:
                return True
    return False


MAJOR_INDIAN_CITIES = (
    "Bengaluru|Bangalore|New Delhi|Delhi|Mumbai|Chennai|Kolkata|Calcutta|"
    "Hyderabad|Ahmedabad|Pune|Lucknow|Jaipur|Bhopal|Patna|Chandigarh|Shimla|"
    "Srinagar|Guwahati|Dehradun|Ranchi|Raipur|Bhubaneswar|Thiruvananthapuram|"
    "Gandhinagar|Agartala|Aizawl|Imphal|Kohima|Shillong|Gangtok|Itanagar"
)

DATELINE_SUB_RE = re.compile(
    r"\b(?:Updated|Published|Posted|Reported)\s*[-–—:]*\s*"
    r"(?:(?:January|February|March|April|May|June|July|August|September|October|November|December|"
    r"Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\s+\d{1,2},?\s+\d{4}|"
    r"\d{1,2}\s+(?:January|February|March|April|May|June|July|August|September|October|November|December|"
    r"Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec),?\s+\d{4})\b"
    r"(?:\s*\d{1,2}:\d{2}\s*(?:am|pm)?\s*(?:IST|UTC|GMT)?)?"
    r"(?:\s*[-–—:]\s*(?:" + MAJOR_INDIAN_CITIES + r")\b)?"
    r"\s*[-–—:]*\s*",
    re.I
)

DATELINE_RE = re.compile(
    r"^(?:(?:Updated|Published|Posted|Reported)\s*[-–—:]*\s*)?"
    r"(?:(?:January|February|March|April|May|June|July|August|September|October|November|December|"
    r"Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\s+\d{1,2},?\s+\d{4}|"
    r"\d{1,2}\s+(?:January|February|March|April|May|June|July|August|September|October|November|December|"
    r"Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec),?\s+\d{4})\s*"
    r"(?:\d{1,2}:\d{2}\s*(?:am|pm)?\s*(?:IST|UTC|GMT)?)?\s*"
    r"(?:[-–—:]\s*(?:" + MAJOR_INDIAN_CITIES + r")\b\s*)?",
    re.I
)

TRAILING_CONCLUSION_RE = re.compile(
    r"\s*(?:Therefore|Hence|Thus|As a result|So),?\s+(?:Option\s+[A-E]|.*?\s+is\s+the\s+correct\s+answer)[.!]?\s*$|"
    r"\s*(?:अतः|इसलिए|इस प्रकार),?\s+(?:विकल्प\s+[A-E]|.*?\s+सही\s+उत्तर\s+है)[.।]?\s*$",
    re.I
)


# --- Scraping / Wire Dateline / Portal Chrome Scrubbing (Content Intelligence Upgrade) ---
_MONTH_WORDS = (
    r"(?:January|February|March|April|May|June|July|August|September|October|November|December|"
    r"Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)"
)
_WEEKDAY_WORDS = r"(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)"

WIRE_DATELINE_RE = re.compile(
    r"^(?:[A-Z][A-Za-z .'-]{1,30}(?:\s*\[[A-Za-z .'-]{2,25}\])?\s*,?\s*"
    r"(?:" + _MONTH_WORDS + r"\s+\d{1,2}(?:,?\s*\d{4})?|\d{1,2}\s+" + _MONTH_WORDS + r"(?:,?\s*\d{4})?)?\s*"
    r"\(\s*(?:ANI|PTI|IANS|UNI|AFP|AP|Reuters|DD\s+News|PIB|ENS|TNN|Agencies)\s*\)\s*[:–—-]*\s*|"
    r"(?:" + MAJOR_INDIAN_CITIES + r")(?:\s*\[India\])?\s*,\s*" + _MONTH_WORDS + r"\s+\d{1,2}(?:,?\s*\d{4})?\s*[:–—-]+\s*)",
    re.I,
)

# Unanchored wire dateline matcher for mid-paragraph or bullet-prefixed datelines
WIRE_DATELINE_MID_RE = re.compile(
    r"(?:^|(?<=[\s•(\[.;:—–-]))(?:" + MAJOR_INDIAN_CITIES + r")\s*(?:\[India\])?\s*,?\s*"
    r"(?:" + _MONTH_WORDS + r"\s+\d{1,2}(?:,?\s*\d{4})?|\d{1,2}\s+" + _MONTH_WORDS + r"(?:,?\s*\d{4})?)?\s*"
    r"\(\s*(?:ANI|PTI|IANS|UNI|AFP|AP|Reuters|DD\s+News|PIB|ENS|TNN|Agencies)\s*\)\s*[:–—-]*\s*|"
    r"(?:^|(?<=[\s•(\[.;:—–-]))[A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,2}\s*\[India\]\s*,?\s*"
    r"(?:" + _MONTH_WORDS + r"\s+\d{1,2}(?:,?\s*\d{4})?|\d{1,2}\s+" + _MONTH_WORDS + r"(?:,?\s*\d{4})?)?\s*"
    r"(?:\(\s*(?:ANI|PTI|IANS|UNI|AFP|AP|Reuters|DD\s+News|PIB|ENS|TNN|Agencies)\s*\))?\s*[:–—-]*\s*"
)

SOCIAL_CHROME_RE = re.compile(
    r"\bTweets?\s+by\s+[A-Za-z0-9_@.-]{2,40}\b|"
    r"\bFollow\s+us\s+on\s+(?:Twitter|X|Facebook|Instagram|Telegram|WhatsApp)\b|"
    r"\b(?:Share|Print)\s+this\s+(?:article|story)\b",
    re.I,
)

PORTAL_BREADCRUMB_RE = re.compile(
    r"\bHome(?:India|National|World|Economy|Business|Agriculture|States|News|Politics|Opinion)"
    r"(?:[A-Z][a-z]+){0,3}(?=\s|[A-Z]|$)|"
    r"(?:^|\s)Home\s*[>»/|]\s*(?:India|National|News|Business|Agriculture|States)(?:\s*[>»/|]\s*[A-Za-z &]+){0,3}",
)

BRACKET_DATE_ARTIFACT_RE = re.compile(
    r"\[\s*" + _WEEKDAY_WORDS + r",?\s*" + _MONTH_WORDS + r"\s+\d{1,2},?\s*\d{4}\.?\]?|"
    r"\[\s*" + _MONTH_WORDS + r"\s+\d{1,2},?\s*\d{4}\.?\]?",
    re.I,
)

INLINE_PHOTO_ARTIFACT_RE = re.compile(
    r"\b(?:Photo|Image|Picture|File\s+Photo|Representational\s+Image)\s*:\s*(?:\.|,|$)|"
    r"\(\s*(?:File\s+Photo|Representational\s+Image|Photo\s+Credit[^)]*)\s*\)",
    re.I,
)


def strip_scraping_artifacts(text: str) -> str:
    """Remove wire datelines, social embeds (Tweets by ...), portal breadcrumbs, and bare photo credits."""
    if not text or not isinstance(text, str):
        return ""
    t = str(text).strip()
    t = WIRE_DATELINE_RE.sub("", t).strip()
    t = WIRE_DATELINE_MID_RE.sub(" ", t).strip()
    t = SOCIAL_CHROME_RE.sub(" ", t)
    t = PORTAL_BREADCRUMB_RE.sub(" ", t)
    t = BRACKET_DATE_ARTIFACT_RE.sub(" ", t)
    t = INLINE_PHOTO_ARTIFACT_RE.sub(" ", t)
    t = re.sub(r"\s{2,}", " ", t).strip()
    t = re.sub(r"^[\[\]|•:–—-]+\s*", "", t).strip()
    return t


def has_scraping_artifacts(text: str) -> List[str]:
    """Return list of scraping artifact codes found in *text* (empty when clean)."""
    if not text or not isinstance(text, str):
        return []
    t = str(text)
    found: List[str] = []
    if WIRE_DATELINE_RE.search(t.strip()) or WIRE_DATELINE_MID_RE.search(t):
        found.append("wire_dateline")
    if SOCIAL_CHROME_RE.search(t):
        found.append("social_chrome")
    if PORTAL_BREADCRUMB_RE.search(t):
        found.append("portal_breadcrumb")
    if BRACKET_DATE_ARTIFACT_RE.search(t):
        found.append("bracket_date_artifact")
    if INLINE_PHOTO_ARTIFACT_RE.search(t):
        found.append("inline_photo_artifact")
    return found


def clean_explanation_text(text: str) -> str:
    """Scrub news timestamps, datelines, untrusted markup, raw URLs and boilerplate."""
    if not text or not isinstance(text, str):
        return ""
    t = strip_scraping_artifacts(strip_untrusted_markup(text.strip()))
    t = DATELINE_SUB_RE.sub("", t).strip()
    t = DATELINE_RE.sub("", t).strip()
    t = re.sub(
        r"^(?:Updated|Published|Posted|Reported)\s*[-–—:]*\s*[A-Za-z]+\s+\d{1,2},\s*\d{4}\s*",
        "", t, flags=re.I
    ).strip()
    t = re.sub(r"^[-–—:]\s*", "", t).strip()
    t = re.sub(r"–\s*–", "–", t).strip()
    t = TRAILING_CONCLUSION_RE.sub("", t).strip()
    t = re.sub(r"https?://\S+|www\.\S+", "", t).strip()
    t = strip_source_fragments(t)
    t = strip_scraping_artifacts(t)
    return t


# --- P3: deterministic English/Hindi field audit ------------------------------
_AUDITED_FIELDS = (
    "headline_en", "headline_hi", "summary_en", "summary_hi",
    "exam_fact_en", "exam_fact_hi", "detailed_explanation_en", "detailed_explanation_hi",
)

_FRAGMENT_LEAK_RE = re.compile(
    r"(?:www\.[A-Za-z0-9.-]*)|"
    r"(?:\b[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.(?:gov|nic|co|com|org|net|ac|edu|in)\.?\b)",
    re.I)


def audit_item_fields(item: dict) -> List[dict]:
    """Deterministic per-item English/Hindi field audit."""
    issues: List[dict] = []
    eid = str(item.get("event_id") or "")[:16]
    for field in _AUDITED_FIELDS:
        text = str(item.get(field) or "")
        if not text:
            continue
        for mo in _FRAGMENT_LEAK_RE.finditer(text):
            frag = mo.group(0)
            if _FRAGMENT_ALLOW_RE.search(frag):
                continue
            issues.append({"severity": "error", "scope": f"item:{eid}:{field}",
                           "code": "source_fragment_leak", "sample": text[:120]})
            break
        artifacts = has_scraping_artifacts(text)
        if artifacts:
            issues.append({"severity": "error", "scope": f"item:{eid}:{field}",
                           "code": f"scraping_artifact:{artifacts[0]}", "sample": text[:120]})
    for kp in item.get("key_points_en") or []:
        kp_artifacts = has_scraping_artifacts(str(kp))
        if kp_artifacts:
            issues.append({"severity": "error", "scope": f"item:{eid}:key_points_en",
                           "code": f"scraping_artifact:{kp_artifacts[0]}", "sample": str(kp)[:120]})
            break
        if _FRAGMENT_LEAK_RE.search(str(kp)) and not _FRAGMENT_ALLOW_RE.search(str(kp)):
            issues.append({"severity": "error", "scope": f"item:{eid}:key_points_en",
                           "code": "source_fragment_leak", "sample": str(kp)[:120]})
            break
    det = str(item.get("detailed_explanation_en") or "").strip()
    hl = re.sub(r"^\s*(?:>>|>)\s*", "", str(item.get("headline_en") or "")).strip()
    if det and hl:
        det_core = det.rstrip(".").lower()
        hl_core = hl.rstrip(".").lower()
        words = len(det.split())
        if words < 8 or det_core == hl_core or (det_core.startswith(hl_core) and words - len(hl.split()) < 4):
            issues.append({"severity": "warning", "scope": f"item:{eid}:detailed_explanation_en",
                           "code": "headline_only_explanation", "sample": det[:120]})
    return issues


def audit_content_quality(content: dict) -> dict:
    """Edition-level report over items."""
    issues: List[dict] = []
    items = list((content or {}).get("items") or [])
    for it in items:
        if isinstance(it, dict):
            issues.extend(audit_item_fields(it))
    critical = [i for i in issues if i.get("severity") == "error"]
    return {
        "passed": not critical,
        "critical_count": len(critical),
        "warning_count": len(issues) - len(critical),
        "checked_items": len(items),
        "critical_item_ids": sorted({str(i["scope"]).split(":")[1] for i in critical}),
        "issues": issues[:50],
    }
