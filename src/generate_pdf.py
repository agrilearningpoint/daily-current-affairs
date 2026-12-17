#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AGRI LEARNING POINT — Exam Genius Style Daily Current Affairs PDF Generator
==========================================================================
Modern, mobile-first, student-centric current affairs publishing engine.
Engineered for competitive-exam coaching standards:
UPSSSC AGTA, IBPS AFO, ICAR, NABARD, FCI, State PCS, UPSC.

Key Architecture (Exam Genius Benchmark):
- Self-Contained Educational Units: Each topic combines Question, 5 Options,
  Answer Callout, In-Depth Bilingual Explanation, and Static GK Box.
- Mobile-First Layout: Clean single-column vertical flow, generous margins,
  high readability on smartphones and tablets.
- Dual-Layer Devanagari Typography: HarfBuzz + FreeType vector text shaping
  with selectable PDF text layer.
- Zero clutter, professional branding, and 100% verified exam facts.
"""

from __future__ import annotations

import html
import io
import logging
import math
import os
import re
import sys
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("src.generate_pdf")

from reportlab import rl_config
rl_config.useA85 = 0  # raw binary streams: ASCII85 inflated the PDF by ~25%
from reportlab.lib.pagesizes import A4, letter as LETTER
from reportlab.lib.units import mm, inch
pt = 1
from reportlab.lib.colors import HexColor, Color
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT, TA_JUSTIFY
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle,
    PageBreak, CondPageBreak, KeepTogether, HRFlowable, Image, Flowable
)

from PIL import Image as PILImage, ImageDraw, ImageFont, features as PILFeatures

_ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT_DIR not in sys.path:
    sys.path.insert(0, _ROOT_DIR)
from pipeline.text_normalize import clip_words, normalise_money, strip_source_tags, tidy  # noqa: E402
from pipeline.content_sanitizer import clean_explanation_text  # noqa: E402

# --- HARFBUZZ + FREETYPE CHECK ---
try:
    import uharfbuzz as hb
    import freetype
    _HAS_HB_FT = True
except ImportError:
    _HAS_HB_FT = False

# --- PATHS & CONFIGURATION ---
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PDF_FONT_DIR = os.getenv("PDF_FONT_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts"))
FONTS_DIR = PDF_FONT_DIR
OUTPUT_DIR = os.path.join(BASE_DIR, "output")
os.makedirs(OUTPUT_DIR, exist_ok=True)

PDF_MARGIN_PT = float(os.getenv("PDF_MARGIN_PT", "36"))
PDF_MAX_MCQS = int(os.getenv("PDF_MAX_MCQS", "20"))
PDF_PAGE_SIZE = os.getenv("PDF_PAGE_SIZE", "A4")
PDF_TITLE = os.getenv("PDF_TITLE", "AGRI LEARNING POINT")
CURRENT_COVER_DATE = ""
# Running-header label; the weekly/monthly layouts (src/period_pdf.py) swap it
# for their own edition name while they build, daily keeps this text.
DAILY_HEADER_LABEL = "AGRI LEARNING POINT  |  DAILY CURRENT AFFAIRS"
HEADER_LABEL = DAILY_HEADER_LABEL


def get_shaping_diagnostics() -> tuple[bool, str]:
    has_raqm = bool(PILFeatures.check("raqm"))
    if has_raqm:
        return True, "Pillow RAQM shaping is available."
    if _HAS_HB_FT:
        return True, "HarfBuzz + FreeType complex text shaping is available."
    return False, "Neither Pillow RAQM nor uharfbuzz+freetype is available."


_HAS_SHAPING, _SHAPING_DIAGNOSTIC = get_shaping_diagnostics()
_ALLOW_UNSHAPED_DEV = os.getenv("ALP_ALLOW_UNSHAPED_DEV_PDF", "0") == "1"

if not _HAS_SHAPING and not _ALLOW_UNSHAPED_DEV:
    raise RuntimeError(f"FATAL: {_SHAPING_DIAGNOSTIC}")

# --- COLOR PALETTE (Modern Exam Genius Theme — backed by config/branding.py) ---
try:
    from config.branding import BRAND_PALETTE as _BRAND_PALETTE
except Exception:  # pragma: no cover - standalone fallback
    _BRAND_PALETTE = {
        "primary": "#0B4F35", "primary_dark": "#063322", "secondary": "#14532D",
        "accent_green": "#15803D", "light_green_bg": "#ECFDF5", "border_green": "#6EE7B7",
        "badge_bg": "#FEF3C7", "badge_text": "#92400E", "dark_text": "#0F172A",
        "body_text": "#1E293B", "body_hindi": "#1E293B", "muted_text": "#475569",
        "border_light": "#CBD5E1", "card_bg": "#F8FAF9", "card_border": "#BBF7D0",
        "gold_accent": "#D97706", "white": "#FFFFFF",
    }

COLORS = {k: HexColor(v) for k, v in _BRAND_PALETTE.items()}

def resolve_pagesize(name: str = "") -> Tuple[float, float]:
    """Authoritative PDF page-size policy (A4 production default, LETTER if explicitly requested)."""
    val = str(name or os.getenv("PDF_PAGE_SIZE", "A4") or "A4").strip().upper()
    if val in ("LETTER", "US_LETTER", "US-LETTER"):
        return LETTER
    return A4


PAGE_SIZE_TUPLE = resolve_pagesize(PDF_PAGE_SIZE)
PAGE_W, PAGE_H = PAGE_SIZE_TUPLE
PRINT_W = PAGE_W - 72 * pt  # 523.28 pt printable width on A4 (36pt margins left/right)
PRINT_FRAME_H = PAGE_H - 120 * pt  # usable frame height inside 62pt top + 44pt bottom + padding


# --- FONT REGISTRATION ---
def register_fonts() -> bool:
    try:
        pdfmetrics.registerFont(TTFont("Poppins", os.path.join(FONTS_DIR, "Poppins-Regular.ttf")))
        pdfmetrics.registerFont(TTFont("Poppins-SemiBold", os.path.join(FONTS_DIR, "Poppins-SemiBold.ttf")))
        pdfmetrics.registerFont(TTFont("Poppins-Bold", os.path.join(FONTS_DIR, "Poppins-Bold.ttf")))
        pdfmetrics.registerFont(TTFont("Mukta", os.path.join(FONTS_DIR, "Mukta-Regular.ttf")))
        pdfmetrics.registerFont(TTFont("Mukta-SemiBold", os.path.join(FONTS_DIR, "Mukta-SemiBold.ttf")))
        pdfmetrics.registerFont(TTFont("Mukta-Bold", os.path.join(FONTS_DIR, "Mukta-Bold.ttf")))
        return True
    except Exception as exc:
        raise RuntimeError(f"FATAL: Required fonts failed to register from {FONTS_DIR}: {exc}")


FONTS_OK = register_fonts()
FONT_REGULAR = "Poppins"
FONT_SEMI = "Poppins-SemiBold"
FONT_BOLD = "Poppins-Bold"
FONT_HINDI = "Mukta"
FONT_HINDI_SEMI = "Mukta-SemiBold"
FONT_HINDI_BOLD = "Mukta-Bold"


# --- GLYPH SUPPORT & SANITIZATION ---
# Hyphen look-alikes LLMs emit (U+2010 hyphen, U+2011 non-breaking hyphen, U+2012 figure dash,
# U+2212 minus) are always folded to ASCII '-' before the glyph check: the bundled fonts lack
# U+2011, and dropping it glued words together ("part‑time" -> "parttime", "net‑zero" -> "netzero").
_HYPHEN_FOLD = str.maketrans({"\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2043": "-", "\u2212": "-",
                              "\ufe63": "-", "\uff0d": "-", "\u00ad": None})
_SYMBOL_FALLBACK = {
    "\u2013": "-",
    "\u2014": "-",
    "\u2015": "-",
    "\u25b6": "\u00bb",
    "\u25b8": "\u00bb",
    "\u2794": "\u00bb",
    "\u2192": "\u00bb",
    "\u2714": "\u00b7",
    "\u2713": "\u00b7",
    "\u258c": "",
    "\u258d": "", "\u258e": "", "\u258f": "", "\u2588": "",
    "\u2605": "\u00b7",
    "\u25cf": "\u00b7",
    "\u25a0": "\u00b7",
    "\U0001F4CC": "\u00b7",
    "\U0001F4DD": "\u00b7",
    "\U0001F3AF": "\u00bb",
    "\U0001F680": "\u00bb",
    "\u2705": "\u00b7",
    "\u274C": "\u00b7",
}

_GLYPH_CACHE: Dict[str, bool] = {}
_COVERAGE_FACES: Any = None


def _coverage_faces() -> list:
    global _COVERAGE_FACES
    if _COVERAGE_FACES is None:
        faces: list = []
        try:
            import freetype
            for fname in ("Poppins-Regular.ttf", "Mukta-Regular.ttf"):
                fp = os.path.join(FONTS_DIR, fname)
                if os.path.exists(fp):
                    faces.append(freetype.Face(fp))
        except Exception:
            faces = []
        _COVERAGE_FACES = faces
    return _COVERAGE_FACES


def glyph_supported(ch: str) -> bool:
    """True when at least one bundled font has a glyph for ``ch``."""
    cached = _GLYPH_CACHE.get(ch)
    if cached is not None:
        return cached
    faces = _coverage_faces()
    ok = True if not faces else any(f.get_char_index(ord(ch)) != 0 for f in faces)
    _GLYPH_CACHE[ch] = ok
    return ok


def sanitize_glyphs(text: str) -> str:
    """Replace/drop codepoints the bundled fonts cannot render (tofu guard)."""
    if not text:
        return text
    text = text.translate(_HYPHEN_FOLD)
    out: List[str] = []
    for ch in text:
        if ord(ch) < 128 or glyph_supported(ch):
            out.append(ch)
        else:
            out.append(_SYMBOL_FALLBACK.get(ch, ""))
    return "".join(out)


def _safe(text: Any) -> str:
    if text is None:
        return ""
    s = html.unescape(str(text))
    s = s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    s = s.replace("\u00a0", " ")
    s = sanitize_glyphs(s)
    return s


_PAREN_URL_CHARS = r"(?:[^()]|\([^)]*\))*"
_MD_LINKED_IMAGE_RE = re.compile(rf"\[\s*!\[[^\]]*\]\({_PAREN_URL_CHARS}\)\s*\]\({_PAREN_URL_CHARS}\)")
_MD_IMAGE_RE = re.compile(rf"!\[[^\]]*\]\({_PAREN_URL_CHARS}\)|!\[[^\]]*\]\[[^\]]*\]")
_MD_MEDIA_LINK_RE = re.compile(
    rf"\[\s*(?:image|photo|picture|video|audio|clip|watch|thumbnail|embed|media|figure|img)\s*\]\({_PAREN_URL_CHARS}\)",
    re.IGNORECASE,
)
_MD_LINK_RE = re.compile(rf"\[([^\]]+)\]\((?:https?://|www\.|/){_PAREN_URL_CHARS}\)")
_MEDIA_SHORTCODE_RE = re.compile(r"\[/?(?:caption|video|audio|embed|gallery|iframe)[^\]]*\]", re.IGNORECASE)


def strip_markdown_media(text: Any) -> str:
    """Strip Markdown image/media embed artifacts without altering emphasis or prose."""
    if text is None:
        return ""
    s = str(text)
    s = _MD_LINKED_IMAGE_RE.sub(" ", s)
    s = _MD_IMAGE_RE.sub(" ", s)
    s = _MD_MEDIA_LINK_RE.sub(" ", s)
    s = _MD_LINK_RE.sub(r"\1", s)
    s = _MEDIA_SHORTCODE_RE.sub(" ", s)
    return re.sub(r"[ \t]{2,}", " ", s)


def _strip_html(text: Any, *, preserve_newlines: bool = False) -> str:
    if text is None:
        return ""
    s = html.unescape(str(text))
    s = strip_markdown_media(s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = s.replace("\u00a0", " ")
    if preserve_newlines:
        lines = [re.sub(r"[ \t\f\v]+", " ", ln).strip() for ln in s.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
        s = "\n".join(ln for ln in lines if ln)
    else:
        s = re.sub(r"\s+", " ", s).strip()
    s = sanitize_glyphs(s)
    # Prevent whitespace between a Devanagari consonant/base and a combining mark
    # (e.g. HTML tag stripping "मे<b>ं</b>" -> "मे ं") and strip any mid-sentence orphan marks.
    s = re.sub(
        r"(?<=[\u0915-\u0939\u0958-\u095F])[ \t]+(?=[\u093E-\u094D\u0955-\u0957\u0962\u0963])",
        "",
        s,
    )
    s = re.sub(
        r"(?<=[\u0904-\u094C\u0958-\u0961\u0972-\u097F])[ \t]+(?=[\u0901-\u0903\u093C])",
        "",
        s,
    )
    s = re.sub(r"(?:^|(?<=\s))[\u093C\u093E-\u094D\u0955-\u0957\u0962\u0963\u0901-\u0903]+", "", s)
    return re.sub(r"[ \t]{2,}", " ", s).strip()


def _clean_text_for_display(t: Any) -> str:
    if not t:
        return ""
    s = strip_markdown_media(t)
    s = _strip_html(s).strip()
    s = clean_explanation_text(s)
    s = re.sub(r'^(?:Topic\s*:\s*)?(?:&gt;|>>|>|\s)+', '', s, flags=re.IGNORECASE)
    s = re.sub(r'^(?:Ques|Question)\s*[:.-]*\s*', '', s, flags=re.IGNORECASE)
    s = re.sub(r'\bWatch\s*[-:]*\s*', '', s, flags=re.IGNORECASE)
    s = re.sub(r'&gt;&gt;|&gt;|>>|>', '', s)
    s = re.sub(r'\s+', ' ', s).strip()
    # Typography + money + trailing outlet tags (EN and HI): "?." -> "?", "Rs 5" -> "₹5", "- पीएम इंडिया".
    return tidy(normalise_money(strip_source_tags(s), hindi=False))


DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")


# --- KEY-FACT HIGHLIGHTING (numbers, amounts, dates) for quick mobile revision ---
PDF_HIGHLIGHT = os.getenv("ALP_PDF_HIGHLIGHT", "1") != "0"
HIGHLIGHT_HEX = os.getenv("ALP_PDF_HIGHLIGHT_COLOR", "#B42318")
_MONTHS_EN = "January|February|March|April|May|June|July|August|September|October|November|December"
_MONTHS_HI = "जनवरी|फरवरी|मार्च|अप्रैल|मई|जून|जुलाई|अगस्त|सितंबर|अक्टूबर|नवंबर|दिसंबर"
_UNITS = (r"st|nd|rd|th|%|per cent|lakh crore|crore|lakh tonnes|lakh metric tonnes|lakh|million tonnes|million|billion|trillion|"
          r"LMT|tonnes|km|kg|MW|GW|"
          r"लाख करोड़|लाख मीट्रिक टन|लाख टन|करोड़|लाख|प्रतिशत|मिलियन टन|मिलियन|अरब|टन|किलो")
KEYFACT_RE = re.compile(
    r"(?<![A-Za-z0-9\-/\u0900-\u097F])(?:₹\s?|\$\s?|Rs\.?\s?)?\d[\d,]*(?:\.\d+)?"
    r"(?:\s?(?:" + _UNITS + r")(?![A-Za-z\u0900-\u097F]))?"
    r"(?:\s(?:" + _MONTHS_EN + "|" + _MONTHS_HI + r")(?![A-Za-z\u0900-\u097F])(?:,?\s\d{4})?)?"
    r"(?![A-Za-z0-9\-])"
)


def highlight_segments(text: str) -> List[Tuple[str, bool]]:
    """Split text into (chunk, is_key_fact) runs."""
    out: List[Tuple[str, bool]] = []
    pos = 0
    for m in KEYFACT_RE.finditer(text):
        if m.start() == 0 and text[m.end():m.end() + 1] == ".":
            continue  # list numbering such as "12." is not a key fact
        if m.start() > pos:
            out.append((text[pos:m.start()], False))
        out.append((m.group(0), True))
        pos = m.end()
    if pos < len(text):
        out.append((text[pos:], False))
    return out or [(text, False)]


def highlight_markup(text: str) -> str:
    """ReportLab markup for Latin text with key facts bold + accent colour (input is plain text)."""
    if not PDF_HIGHLIGHT:
        return _safe(text)
    parts = []
    for chunk, hl in highlight_segments(text):
        if hl:
            parts.append(f'<font name="{FONT_BOLD}" color="{HIGHLIGHT_HEX}">{_safe(chunk)}</font>')
        else:
            parts.append(_safe(chunk))
    return "".join(parts)


# --- SHAPED HINDI FLOWABLE WITH DUAL VECTOR-TEXT LAYER ---
def _encode_pil_png(pil_img: PILImage.Image) -> io.BytesIO:
    buf = io.BytesIO()
    pil_img.save(buf, format="PNG", optimize=True)
    buf.seek(0)
    return buf


def _find_clean_split_y(
    pil_img: PILImage.Image,
    nominal_y: int,
    line_h_px: float,
    bg_rgb: Optional[Tuple[int, int, int]] = None,
) -> int:
    """Locate an ink-free horizontal scanline near *nominal_y* to avoid 1-2px glyph clipping."""
    h = pil_img.height
    w = pil_img.width
    if h < 4 or w < 1:
        return max(1, min(nominal_y, h - 1))
    radius = max(4, int(round(line_h_px * 0.14)))
    lo = max(1, nominal_y - radius)
    hi = min(h - 1, nominal_y + radius)
    if lo > hi:
        return max(1, min(nominal_y, h - 1))

    is_rgba = pil_img.mode == "RGBA"
    bg = bg_rgb or (255, 255, 255)
    raw = pil_img.tobytes()
    stride = w * (4 if is_rgba else 3)

    def _row_ink(y: int) -> int:
        row = raw[y * stride:(y + 1) * stride]
        if is_rgba:
            return sum(1 for a in row[3::4] if a > 8)
        r0, g0, b0 = bg
        ink = 0
        for off in range(0, stride, 3):
            if abs(row[off] - r0) > 6 or abs(row[off + 1] - g0) > 6 or abs(row[off + 2] - b0) > 6:
                ink += 1
        return ink

    scores = [(y, _row_ink(y)) for y in range(lo, hi + 1)]
    clean_rows = [y for y, ink in scores if ink == 0]
    if clean_rows:
        # Pick the center of the widest contiguous zero-ink band nearest nominal_y
        bands: List[Tuple[int, int]] = []
        start = prev = clean_rows[0]
        for y in clean_rows[1:]:
            if y == prev + 1:
                prev = y
            else:
                bands.append((start, prev))
                start = prev = y
        bands.append((start, prev))
        best_band = min(bands, key=lambda b: (abs((b[0] + b[1]) / 2.0 - nominal_y), -(b[1] - b[0])))
        return max(1, min((best_band[0] + best_band[1]) // 2, h - 1))

    best_y, _ = min(scores, key=lambda item: (item[1], abs(item[0] - nominal_y)))
    return max(1, min(best_y, h - 1))


class _HindiTextFlowable(Flowable):
    """Renders pixel-perfect HarfBuzz-shaped Devanagari while preserving vector text."""
    def __init__(self, img_flowable: Image, layer: Dict[str, Any], pil: Optional[PILImage.Image] = None):
        super().__init__()
        self.img = img_flowable
        self.layer = layer
        self._pil = pil
        self._w = img_flowable.drawWidth
        self._h = img_flowable.drawHeight

    def wrap(self, availWidth, availHeight):
        w, h = self.img.wrap(availWidth, availHeight)
        self._w, self._h = w, h
        return w, h

    def split(self, availWidth, availHeight):
        _, h_pt = self.wrap(availWidth, availHeight)
        if h_pt <= availHeight or self._pil is None:
            return []
        lines = list(self.layer.get("lines") or [])
        n = len(lines)
        if n < 2 or availHeight <= 0 or self._pil.height < 2:
            return []
        scale = float(self.layer.get("scale") or (self._pil.height / h_pt if h_pt > 0 else HINDI_DPI / 72.0))
        line_h_px = float(self.layer.get("line_h_px") or (self._pil.height / float(n)))
        if line_h_px <= 0:
            line_h_px = self._pil.height / float(n)
        bg_rgb = self.layer.get("bg_rgb")
        # Clamp k to [0, n - 1] so neither slice is ever empty across nested splits.
        k = min(max(0, int((availHeight * scale) // line_h_px)), n - 1)
        if k <= 0:
            return []
        split_y = _find_clean_split_y(self._pil, int(round(k * line_h_px)), line_h_px, bg_rgb=bg_rgb)
        while k > 0 and (split_y / scale) > availHeight:
            k -= 1
            if k <= 0:
                return []
            split_y = _find_clean_split_y(self._pil, int(round(k * line_h_px)), line_h_px, bg_rgb=bg_rgb)

        out: List[Flowable] = []
        for band, sub_lines in (
            (self._pil.crop((0, 0, self._pil.width, split_y)), lines[:k]),
            (self._pil.crop((0, split_y, self._pil.width, self._pil.height)), lines[k:]),
        ):
            sub_h = band.height / scale
            sub_img = Image(_encode_pil_png(band), width=self._w, height=sub_h)
            sub_layer = dict(self.layer, lines=list(sub_lines), path=(self._w, sub_h))
            out.append(_HindiTextFlowable(sub_img, sub_layer, pil=band))
        return out

    def drawOn(self, canvas_obj, x, y, _sW=0):
        self.img.drawOn(canvas_obj, x, y, _sW)
        L = self.layer
        w_pt, h_pt = L["path"]
        size = L["size_pt"]
        n = max(len(L["lines"]), 1)
        slot = h_pt / n
        canvas_obj.saveState()
        canvas_obj.setFont(L["font_name"], size)
        for i, line in enumerate(L["lines"]):
            clean_l = _strip_html(line)
            lw = stringWidth(clean_l, L["font_name"], size)
            if L["align"] == "center":
                tx = x + (w_pt - lw) / 2
            elif L["align"] == "right":
                tx = x + w_pt - lw - 6
            else:
                tx = x + L["left_pad_mm"] * mm + 2
            ty = y + h_pt - (i + 1) * slot + slot * 0.16
            # Invisible vector text for QA & search; squeeze it to the image width
            # (unshaped Devanagari measures wider than the shaped line).
            avail = w_pt - (tx - x) - 2
            t = canvas_obj.beginText(tx, ty)
            t.setTextRenderMode(3)
            t.setFont(L["font_name"], size)
            if lw > avail > 0:
                t.setHorizScale(100.0 * avail / lw)
            t.textOut(clean_l)
            canvas_obj.drawText(t)
        canvas_obj.restoreState()

    def draw(self):
        self.drawOn(self.canv, 0, 0)


HINDI_DPI = int(os.getenv("ALP_PDF_HINDI_DPI", "200"))
HINDI_OPAQUE = os.getenv("ALP_PDF_HINDI_OPAQUE", "1") != "0"
_HB_CACHE: Dict[Tuple[str, float, int], Tuple[Any, Any]] = {}


def _hb_font_pair(font_path: str, font_size_pt: float, dpi: int) -> Tuple[Any, Any]:
    key = (font_path, round(font_size_pt, 3), dpi)
    if key not in _HB_CACHE:
        face = freetype.Face(font_path)
        face.set_char_size(int(font_size_pt * 64), 0, dpi, dpi)
        with open(font_path, "rb") as f:
            font_data = f.read()
        hb_font = hb.Font(hb.Face(hb.Blob(font_data)))
        hb_font.scale = (face.size.x_ppem * 64, face.size.y_ppem * 64)
        _HB_CACHE[key] = (face, hb_font)
    return _HB_CACHE[key]


def _render_hindi_hb_ft(
    text: str,
    font_path: str,
    font_size_pt: float,
    width_px: int,
    avail_w_px: int,
    left_padding_mm: float,
    color_rgb: Tuple[int, int, int],
    bg_rgb: Tuple[int, int, int],
    line_spacing: float,
    align: str,
    dpi: int,
    highlight_rgb: Optional[Tuple[int, int, int]] = None,
    highlight_font_path: Optional[str] = None,
) -> Tuple[PILImage.Image, List[str], int, int]:
    base = _hb_font_pair(font_path, font_size_pt, dpi)
    hl_font = _hb_font_pair(highlight_font_path or font_path, font_size_pt, dpi) if highlight_rgb else base

    def shape_runs(txt: str, pair) -> Tuple[List[Any], List[Any]]:
        _face, hb_font = pair
        all_infos = []
        all_pos = []
        tokens = re.split(r'([ऀ-ॿ‌‍]+)', txt)
        for tok in tokens:
            if not tok:
                continue
            is_deva = bool(re.search(r'[ऀ-ॿ]', tok))
            buf = hb.Buffer()
            buf.add_str(tok)
            if is_deva:
                buf.script = 'Deva'
                buf.language = 'hi'
            else:
                buf.script = 'Latn'
                buf.language = 'en'
            buf.direction = 'ltr'
            hb.shape(hb_font, buf, {'liga': True, 'kern': True})
            all_infos.extend(buf.glyph_infos)
            all_pos.extend(buf.glyph_positions)
        return all_infos, all_pos

    def segments(txt: str) -> List[Tuple[str, bool]]:
        return highlight_segments(txt) if highlight_rgb else [(txt, False)]

    def measure_text(txt: str) -> int:
        w = 0
        for chunk, hl in segments(txt):
            _, positions = shape_runs(chunk, hl_font if hl else base)
            w += sum(pos.x_advance for pos in positions) // 64
        return w

    def split_clusters(tok: str) -> List[str]:
        clusters: List[str] = []
        i = 0
        while i < len(tok):
            buf = tok[i]
            i += 1
            while i < len(tok):
                ch = tok[i]
                cat = unicodedata.category(ch)
                if cat.startswith("M") or ch in ("\u200c", "\u200d"):
                    buf += ch
                    i += 1
                elif buf.endswith(("\u094d", "\u200d")):
                    buf += ch
                    i += 1
                else:
                    break
            clusters.append(buf)
        return clusters or [tok]

    def hard_wrap_token(tok: str) -> List[str]:
        if avail_w_px <= 0 or measure_text(tok) <= avail_w_px:
            return [tok]
        pieces: List[str] = []
        acc = ""
        for cl in split_clusters(tok):
            cand = acc + cl
            if not acc or measure_text(cand) <= avail_w_px:
                acc = cand
            else:
                pieces.append(acc)
                acc = cl
        if acc:
            pieces.append(acc)
        # Fallback if a single conjunct cluster still exceeds avail_w_px: split at codepoint/combining marks.
        final_pieces: List[str] = []
        for p in pieces:
            if measure_text(p) <= avail_w_px or len(p) <= 1:
                final_pieces.append(p)
                continue
            sub_acc = ""
            for ch in p:
                if (
                    not sub_acc
                    or unicodedata.category(ch).startswith("M")
                    or ch in ("\u200c", "\u200d")
                    or sub_acc.endswith(("\u094d", "\u200d"))
                    or measure_text(sub_acc + ch) <= avail_w_px
                ):
                    sub_acc += ch
                else:
                    final_pieces.append(sub_acc)
                    sub_acc = ch
            if sub_acc:
                final_pieces.append(sub_acc)
        return final_pieces or [tok]

    lines: List[str] = []
    para_lines = text.splitlines() if "\n" in text else [text]
    for para in para_lines:
        words = para.split()
        if not words:
            continue
        current = ""
        for word in words:
            test = current + " " + word if current else word
            if measure_text(test) <= avail_w_px:
                current = test
            else:
                if current:
                    lines.append(current)
                    current = ""
                if measure_text(word) <= avail_w_px:
                    current = word
                else:
                    broken = hard_wrap_token(word)
                    lines.extend(broken[:-1])
                    current = broken[-1]
        if current:
            lines.append(current)
    # Prevent short terminal postpositions/particles ("में।", "को।", "है।") from
    # being stranded alone on the final wrapped line when the previous line can share a word.
    if len(lines) >= 2:
        last_parts = lines[-1].split()
        prev_parts = lines[-2].split()
        if (
            len(last_parts) == 1
            and len(last_parts[0]) <= 6
            and last_parts[0].endswith(("।", ".", "!", "?"))
            and len(prev_parts) >= 3
        ):
            shifted = f"{prev_parts[-1]} {lines[-1]}"
            if measure_text(shifted) <= avail_w_px:
                lines[-2] = " ".join(prev_parts[:-1])
                lines[-1] = shifted
    if not lines:
        lines = [text]
    # Mukta's hhea ascender/descender span ~1.7 em, which made every Hindi line
    # about twice as tall as its English partner.  Use em-based metrics instead:
    # upper matras/reph reach ~1.0 em above the baseline, lower matras ~0.4 em below.
    em_px = font_size_pt * dpi / 72.0
    ascender = int(round(em_px * 1.05))
    line_h = int(round(em_px * max(line_spacing, 1.0) * 1.12))
    total_h = line_h * (len(lines) - 1) + ascender + int(round(em_px * 0.45)) + int(2 * dpi / 72)

    img = PILImage.new("RGBA", (width_px, max(total_h, 1)), (bg_rgb[0], bg_rgb[1], bg_rgb[2], 0 if bg_rgb == (255, 255, 255) else 255))

    for i, line in enumerate(lines):
        line_w = measure_text(line)
        if align == "center":
            pen_x = (width_px - line_w) // 2
        elif align == "right":
            pen_x = width_px - line_w - int(left_padding_mm * dpi / 25.4)
        else:
            pen_x = int(left_padding_mm * dpi / 25.4)
        base_y = i * line_h + ascender

        for chunk, hl in segments(line):
            pair = hl_font if hl else base
            face = pair[0]
            rgb = highlight_rgb if hl else color_rgb
            infos, positions = shape_runs(chunk, pair)
            for info, pos in zip(infos, positions):
                gid = info.codepoint
                face.load_glyph(gid, freetype.FT_LOAD_RENDER | freetype.FT_LOAD_TARGET_NORMAL)
                bm = face.glyph.bitmap
                if bm.width > 0 and bm.rows > 0:
                    gm = PILImage.frombytes("L", (bm.width, bm.rows), bytes(bm.buffer))
                    tint = PILImage.new("RGBA", (bm.width, bm.rows), (*rgb, 255))
                    tint.putalpha(gm)
                    gx = pen_x + pos.x_offset // 64 + face.glyph.bitmap_left
                    gy = base_y - (pos.y_offset // 64 + face.glyph.bitmap_top)
                    img.alpha_composite(tint, (gx, gy))
                pen_x += pos.x_advance // 64

    return img, lines, width_px, total_h


def render_hindi_flowable(
    text: str,
    font_size_pt: float = 10.0,
    width_pt: float = 523.0,
    is_bold: bool = False,
    color_rgb: Tuple[int, int, int] = (15, 23, 42),
    bg_rgb: Tuple[int, int, int] = (255, 255, 255),
    align: str = "left",
    left_padding_mm: float = 0.0,
    highlight: bool = False,
) -> Flowable:
    """Return a Flowable containing shaped Hindi with underlying selectable text."""
    clean = _strip_html(text, preserve_newlines=True)
    if not clean:
        return Spacer(width_pt, 2 * pt)

    fname = "Mukta-Bold.ttf" if is_bold else "Mukta-Regular.ttf"
    fpath = os.path.join(FONTS_DIR, fname)
    dpi = HINDI_DPI
    scale = dpi / 72.0
    w_px = int(width_pt * scale)
    pad_px = int(left_padding_mm * mm * scale)
    avail_w = w_px - pad_px * 2

    img, lines, iw, ih = _render_hindi_hb_ft(
        clean, fpath, font_size_pt, w_px, avail_w,
        left_padding_mm, color_rgb, bg_rgb, 1.35, align, dpi,
        highlight_rgb=_rgb(HexColor(HIGHLIGHT_HEX)) if (highlight and PDF_HIGHLIGHT) else None,
        highlight_font_path=os.path.join(FONTS_DIR, "Mukta-Bold.ttf"),
    )
    em_px = font_size_pt * dpi / 72.0
    line_h_px = int(round(em_px * 1.35 * 1.12))

    buf = io.BytesIO()
    if HINDI_OPAQUE:
        # Flatten onto the known background: no alpha SMask in the PDF, which
        # roughly halves file size (faster Telegram downloads on mobile).
        flat = PILImage.new("RGB", img.size, bg_rgb)
        flat.paste(img, mask=img.split()[3])
        flat.save(buf, format="PNG", optimize=True)
        pil_img = flat
    else:
        img.save(buf, format="PNG")
        pil_img = img
    buf.seek(0)

    draw_w = width_pt
    draw_h = ih / scale

    img_f = Image(buf, width=draw_w, height=draw_h)
    layer = {
        "lines": lines,
        "path": (draw_w, draw_h),
        "size_pt": font_size_pt,
        "font_name": "Mukta-Bold" if is_bold else "Mukta",
        "align": align,
        "left_pad_mm": left_padding_mm,
        "line_h_px": line_h_px,
        "scale": scale,
        "bg_rgb": bg_rgb,
    }
    return _HindiTextFlowable(img_f, layer, pil=pil_img)


# --- DYNAMIC IMPORTANT DAYS DATABASE (12 MONTHS) ---
IMPORTANT_DAYS_BY_MONTH: Dict[str, List[str]] = {
    "january": [
        "9 January: Pravasi Bharatiya Divas (Non-Resident Indian Day)",
        "10 January: World Hindi Day (Vishwa Hindi Diwas)",
        "12 January: National Youth Day (Swami Vivekananda Jayanti)",
        "15 January: Indian Army Day",
        "24 January: National Girl Child Day",
        "25 January: National Voters' Day",
        "26 January: Republic Day of India / International Customs Day",
        "30 January: Martyrs' Day (Shaheed Diwas - Mahatma Gandhi Smriti)",
    ],
    "february": [
        "2 February: World Wetlands Day (Ramsar Convention)",
        "4 February: World Cancer Day",
        "10 February: World Pulses Day (FAO)",
        "13 February: National Women's Day (Sarojini Naidu)",
        "24 February: Central Excise Day / PM-KISAN Launch Anniversary",
        "28 February: National Science Day (Raman Effect)",
    ],
    "march": [
        "3 March: World Wildlife Day",
        "8 March: International Women's Day",
        "15 March: World Consumer Rights Day",
        "21 March: International Day of Forests",
        "22 March: World Water Day (Leveraging Water for Peace)",
        "23 March: World Meteorological Day / Shaheed Diwas",
        "24 March: World Tuberculosis (TB) Day",
    ],
    "april": [
        "7 April: World Health Day (WHO Foundation 1948)",
        "14 April: Dr. B.R. Ambedkar Jayanti / National Water Day",
        "18 April: World Heritage Day",
        "21 April: National Civil Services Day",
        "22 April: Earth Day (International Mother Earth Day)",
        "24 April: National Panchayati Raj Day (73rd Amendment)",
    ],
    "may": [
        "1 May: International Labour Day",
        "3 May: World Press Freedom Day",
        "11 May: National Technology Day (Pokhran-II)",
        "20 May: World Bee Day (FAO)",
        "22 May: International Day for Biological Diversity",
        "31 May: World No Tobacco Day",
    ],
    "june": [
        "1 June: World Milk Day (FAO)",
        "5 June: World Environment Day (UNEP)",
        "7 June: World Food Safety Day (FAO/WHO)",
        "17 June: World Day to Combat Desertification and Drought",
        "21 June: International Day of Yoga (UN)",
        "23 June: United Nations Public Service Day",
        "29 June: National Statistics Day (Prof. P.C. Mahalanobis)",
    ],
    "july": [
        "1 July: National Doctor's Day / GST Day / SBI Foundation Day",
        "11 July: World Population Day",
        "12 July: NABARD Foundation Day (Established 12 July 1982)",
        "16 July: ICAR Foundation Day (Established 16 July 1929)",
        "20 July: World Chess Day / International Moon Day",
        "26 July: Kargil Vijay Diwas",
        "28 July: World Nature Conservation Day / World Hepatitis Day",
        "29 July: International Tiger Day",
    ],
    "august": [
        "7 August: National Handloom Day / National Javelin Day",
        "9 August: International Day of the World's Indigenous Peoples",
        "10 August: World Biofuel Day",
        "12 August: International Youth Day",
        "15 August: Independence Day of India",
        "20 August: Sadbhavana Diwas",
        "23 August: National Space Day (Chandrayaan-3 Landing)",
        "29 August: National Sports Day (Major Dhyan Chand)",
    ],
    "september": [
        "1-7 September: National Nutrition Week (Rashtriya Poshan Maah)",
        "5 September: National Teachers' Day (Dr. S. Radhakrishnan)",
        "8 September: International Literacy Day (UNESCO)",
        "14 September: National Hindi Diwas",
        "15 September: Engineers' Day (M. Visvesvaraya) / International Democracy Day",
        "16 September: World Ozone Day (Montreal Protocol)",
        "21 September: International Day of Peace",
        "27 September: World Tourism Day",
        "28 September: World Rabies Day",
    ],
    "october": [
        "1 October: International Day of Older Persons / National Voluntary Blood Donation Day",
        "2 October: Gandhi Jayanti / Lal Bahadur Shastri Jayanti / International Day of Non-Violence",
        "4 October: World Animal Day",
        "5 October: World Teachers' Day / National Dolphin Day",
        "7 October: World Cotton Day",
        "8 October: Indian Air Force Day (IAF)",
        "9 October: World Post Day",
        "11 October: International Day of the Girl Child",
        "15 October: World Students' Day (Dr. A.P.J. Abdul Kalam) / National Women Farmers Day",
        "16 October: World Food Day (FAO Foundation Day, 1945)",
        "20 October: National Solidarity Day / World Statistics Day",
        "24 October: United Nations Day / World Polio Day / ITBP Raising Day",
        "31 October: National Unity Day (Rashtriya Ekta Diwas - Sardar Vallabhbhai Patel)",
    ],
    "november": [
        "5 November: World Tsunami Awareness Day",
        "7 November: National Cancer Awareness Day",
        "9 November: National Legal Services Day",
        "11 November: National Education Day (Maulana Abul Kalam Azad)",
        "14 November: Children's Day / World Diabetes Day",
        "15 November: Janjatiya Gaurav Divas (Bhagwan Birsa Munda)",
        "19 November: World Toilet Day / National Integration Day",
        "21 November: World Fisheries Day",
        "26 November: Constitution Day (Samvidhan Divas) / National Milk Day (Dr. Verghese Kurien)",
    ],
    "december": [
        "1 December: World AIDS Day",
        "2 December: National Pollution Control Day / World Computer Literacy Day",
        "3 December: International Day of Persons with Disabilities / National Agricultural Education Day",
        "4 December: Indian Navy Day",
        "5 December: World Soil Day (FAO)",
        "7 December: Armed Forces Flag Day",
        "10 December: Human Rights Day",
        "14 December: National Energy Conservation Day",
        "18 December: Minorities Rights Day",
        "22 December: National Mathematics Day (Srinivasa Ramanujan)",
        "23 December: Kisan Diwas (National Farmers' Day - Chaudhary Charan Singh)",
        "24 December: National Consumer Rights Day",
        "25 December: Good Governance Day (Sushasan Divas - Atal Bihari Vajpayee)",
    ],
}


def get_important_days_for_date(date_str: str) -> List[str]:
    d_low = str(date_str or "").lower()
    for month_name, days in IMPORTANT_DAYS_BY_MONTH.items():
        if month_name in d_low:
            return days
    m_iso = re.search(r"-(0[1-9]|1[0-2])-", d_low)
    if m_iso:
        months_list = list(IMPORTANT_DAYS_BY_MONTH.keys())
        idx = int(m_iso.group(1)) - 1
        if 0 <= idx < len(months_list):
            return IMPORTANT_DAYS_BY_MONTH[months_list[idx]]
    return IMPORTANT_DAYS_BY_MONTH["october"]


# --- TWO-PASS CANVAS FOR HEADERS, FOOTERS & RUNNING METADATA ---
class ExamGeniusCanvas(canvas.Canvas):
    """Draws running header, divider, and footer across all pages except the cover."""
    _footer_link_seq = 0
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._saved_page_states: List[Dict[str, Any]] = []
        self._page_marks: List[Tuple[str, str, int, float]] = []

    def showPage(self):
        self._saved_page_states.append(dict(self.__dict__))
        self._page_marks = []
        self._startPage()

    def save(self):
        num_pages = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            if self._pageNumber == 1:
                if not state.get("_magazine_cover"):
                    self.draw_cover_decorations()  # classic cover (fallback)
            else:
                self.draw_page_decorations(num_pages)
            # Destinations/outline must be registered on the real page (two-pass canvas).
            for key, title, level, y in state.get("_page_marks") or []:
                _register_destination(self, key, y)
                if title:
                    self.addOutlineEntry(title, key, level=level, closed=level == 0 and False)
            canvas.Canvas.showPage(self)
        canvas.Canvas.save(self)

    def draw_cover_decorations(self):
        """Draw the full-bleed branded cover used by the supplied reference."""
        self.saveState()
        w, h = PAGE_W, PAGE_H
        self.setFillColor(HexColor("#E7F4FC"))
        self.rect(0, 0, w, h, stroke=0, fill=1)
        self.setFillColor(HexColor("#74BDF0"))
        p = self.beginPath()
        p.moveTo(0, h); p.lineTo(w, h); p.lineTo(w, h * .54)
        p.curveTo(w * .70, h * .49, w * .27, h * .49, 0, h * .82); p.close()
        self.drawPath(p, stroke=0, fill=1)
        self.setFillColor(HexColor("#083B82"))
        p = self.beginPath()
        p.moveTo(0, 0); p.lineTo(w, 0); p.lineTo(w, h * .54)
        p.curveTo(w * .69, h * .48, w * .32, h * .39, 0, h * .22); p.close()
        self.drawPath(p, stroke=0, fill=1)
        self.setFillColor(HexColor("#103F7B")); self.setFont(FONT_BOLD, 22)
        self.drawCentredString(w / 2, h - 68, "AGRI LEARNING POINT")
        self.setFont(FONT_BOLD, 13); self.setFillColor(HexColor("#E51D3E"))
        self.drawCentredString(w / 2, h - 92, "BY SATYAM SIR & TEAM")
        self.setFillColor(HexColor("#0953A2")); self.setFont(FONT_BOLD, 31)
        for y, line in ((h - 154, "AGRI"), (h - 198, "CURRENT"), (h - 242, "AFFAIRS")):
            self.drawCentredString(w / 2, y, line)
        self.setFillColor(HexColor("#E51D3E")); self.setFont(FONT_BOLD, 18)
        self.drawCentredString(w / 2, h - 282, "In Bilingual")
        self.setFillColor(HexColor("#103F7B")); self.setFont(FONT_BOLD, 14)
        self.drawCentredString(w / 2, h - 310, CURRENT_COVER_DATE)
        logo = os.path.join(BASE_DIR, "assets", "logo.png")
        if os.path.isfile(logo):
            try:
                self.setFillColor(COLORS["white"]); self.circle(w / 2, h * .43, 68, stroke=0, fill=1)
                self.drawImage(logo, w / 2 - 54, h * .43 - 54, 108, 108,
                               preserveAspectRatio=True, mask="auto")
            except Exception:
                pass
        badges = ("UPSC / PCS", "IBPS AFO", "NABARD", "ICAR / JRF", "STATE AGRI")
        x = 27
        for label in badges:
            self.setFillColor(HexColor("#D5ECFF")); self.roundRect(x, 135, 102, 26, 13, stroke=0, fill=1)
            self.setStrokeColor(COLORS["white"]); self.setLineWidth(1.5)
            self.roundRect(x, 135, 102, 26, 13, stroke=1, fill=0)
            self.setFillColor(HexColor("#103F7B")); self.setFont(FONT_SEMI, 7.6)
            self.drawCentredString(x + 51, 145, label); x += 108
        # Clickable channel pills on the cover.
        pills = (("YouTube: Agri Learning Point", LINK_YOUTUBE), ("Telegram: @agrilearningpoint", LINK_TELEGRAM),
                 ("Daily Quiz: @agriquizworld", LINK_TELEGRAM_QUIZ))
        self.setFont(FONT_BOLD, 10.5)
        widths = [self.stringWidth(l, FONT_BOLD, 10.5) + 24 for l, _ in pills]
        gap = 10
        x = (w - (sum(widths) + gap * (len(widths) - 1))) / 2
        for (label, url), pw in zip(pills, widths):
            self.setFillColor(COLORS["white"]); self.roundRect(x, 80, pw, 26, 13, stroke=0, fill=1)
            self.setFillColor(HexColor("#0B57D0")); self.drawCentredString(x + pw / 2, 89, label)
            ExamGeniusCanvas._footer_link_seq += 1
            self._annotationCount = 100000 + ExamGeniusCanvas._footer_link_seq
            self.linkURL(url, (x, 80, x + pw, 106), relative=0)
            x += pw + gap
        self.setFillColor(HexColor("#1262B9")); self.rect(0, 0, w, 30, stroke=0, fill=1)
        self.setFillColor(COLORS["white"]); self.setFont(FONT_SEMI, 9)
        self.drawCentredString(w / 2, 11, "Achieve Success with Agri Learning Point - Your Ultimate Guide to Agriculture & Govt. Exams")
        self.restoreState()

    def draw_page_decorations(self, total_pages: int):
        self.saveState()
        w = PAGE_W
        h = PAGE_H
        left_m = 36 * pt
        right_m = w - 36 * pt

        # Reference-style blue running header.
        self.setFillColor(HexColor("#65B4EB"))
        self.rect(0, h - 50 * pt, w, 50 * pt, stroke=0, fill=1)
        self.setStrokeColor(HexColor("#103F7B"))
        self.setLineWidth(1.25)
        self.line(0, h - 43 * pt, w, h - 43 * pt)
        header_y = h - 28 * pt
        self.setFont(FONT_BOLD, FS_CHROME)
        self.setFillColor(HexColor("#103F7B"))
        self.drawString(left_m, header_y, HEADER_LABEL)

        self.setFont(FONT_SEMI, FS_FOOTER)
        self.setFillColor(HexColor("#103F7B"))
        if PDF_SHOW_TOC and getattr(self, "_has_contents", False):
            pill_txt = "INDEX"
            pw = self.stringWidth(pill_txt, FONT_BOLD, FS_FOOTER) + 18
            px, py = right_m - pw, header_y - 6
            self.setFillColor(HexColor("#103F7B"))
            self.roundRect(px, py, pw, 19, 9.5, stroke=0, fill=1)
            self.setFillColor(COLORS["white"])
            self.setFont(FONT_BOLD, FS_FOOTER)
            self.drawCentredString(px + pw / 2, py + 6, pill_txt)
            # Whole top-right header corner is the tap target (>= MIN_TAP_PT tall).
            goto_link(self, "contents", px - 10, h - 50 * pt + 4, right_m + 8, h - 4)
            self.setFont(FONT_SEMI, FS_FOOTER)
            self.setFillColor(HexColor("#103F7B"))
            self.drawRightString(px - 14, header_y, "BY SATYAM SIR & TEAM  •  AGTA • AFO")
        else:
            self.drawRightString(right_m, header_y, "BY SATYAM SIR & TEAM  •  AGTA • AFO • ICAR • NABARD")

        # Top hairline divider.
        self.setStrokeColor(HexColor("#B6DDF7"))
        self.setLineWidth(0.75)
        self.line(left_m, header_y - 4 * pt, right_m, header_y - 4 * pt)

        # Discreet watermark plus the reference's black social footer.
        watermark = os.path.join(BASE_DIR, "assets", "watermark_logo.png")
        if os.path.isfile(watermark):
            try:
                self.setFillAlpha(0.08)
                self.drawImage(watermark, w / 2 - 105, h / 2 - 105, 210, 210,
                               preserveAspectRatio=True, mask="auto")
                self.setFillAlpha(1)
            except Exception:
                pass

        footer_h = 34 * pt
        footer_y = 13 * pt
        self.setFillColor(HexColor("#111111"))
        self.rect(0, 0, w, footer_h, stroke=0, fill=1)

        fs = FS_FOOTER
        link_col = HexColor("#7CC4FF")
        items = [("YouTube", LINK_YOUTUBE), ("@agrilearningpoint", LINK_TELEGRAM), ("@agriquizworld", LINK_TELEGRAM_QUIZ)]
        x = left_m
        self.setFont(FONT_SEMI, fs)
        for i, (label, url) in enumerate(items):
            # "▶ " looked like a play icon but the glyph is missing from the
            # embedded font subsets and extracted as U+0000 on every page.
            prefix = "" if i == 0 else ("Telegram: " if i == 1 else "  |  ")
            self.setFillColor(COLORS["white"])
            self.drawString(x, footer_y, prefix)
            x += self.stringWidth(prefix, FONT_SEMI, fs)
            self.setFillColor(link_col)
            self.drawString(x, footer_y, label)
            lw = self.stringWidth(label, FONT_SEMI, fs)
            self.setStrokeColor(link_col); self.setLineWidth(0.5)
            self.line(x, footer_y - 1.5, x + lw, footer_y - 1.5)
            # Page states are replayed in save(), which rewinds reportlab's
            # annotation counter; use a private, monotonic range for footer links.
            ExamGeniusCanvas._footer_link_seq += 1
            self._annotationCount = 100000 + ExamGeniusCanvas._footer_link_seq
            self.linkURL(url, (x - 2, footer_y - 5, x + lw + 2, footer_y + fs + 2), relative=0)
            x += lw + (14 if i == 0 else 0)

        page_str = f"Page {self._pageNumber} of {total_pages}"
        self.setFont(FONT_SEMI, fs)
        self.setFillColor(COLORS["white"])
        self.drawRightString(right_m, footer_y, page_str)

        self.restoreState()


# --- STYLESHEET SETUP ---
# Final rendered type sizes (pt). Scaled 1.5x for mobile-first readability on A4:
#   main title 24-28 | module heading 25.5-28.5 | chapter heading 21-22.5 | body 16.5-17.25
#   table text 14.25-16.0 | footer & single-line chrome 8.0-10.5.
# tests/test_pdf_v5_layout.py asserts every style lands in its range.
FS_MAIN_TITLE = 28.0   # cover masthead "CURRENT AFFAIRS" (disjoint from module range)
FS_MODULE = 25.5       # section titles (~1.42x, fits single-line headings within PRINT_W)
FS_CHAPTER = 21.75     # each story / question headline (14.5 * 1.5)
FS_QUESTION = 21.0     # question stem (14.0 * 1.5, chapter range)
FS_BODY = 16.88        # explanations, options, one-liners, boxes (11.25 * 1.5)
FS_TABLE = 15.0        # Static GK tables, contents rows, gallery cards, labels (10.0 * 1.5)
FS_QUICK_BITE = 15.75  # quick-bite table rows (10.5 * 1.5)
FS_CHROME = 10.0       # fixed-width single-line chrome (running header, cover badges/pills)
FS_FOOTER = 8.5        # running footer, captions
TYPE_RANGES = {        # role -> (min, max) final size (strictly disjoint)
    "main_title": (27.0, 30.0), "module": (24.0, 26.5), "chapter": (21.0, 22.5),
    "body": (16.5, 17.25), "table": (14.25, 16.0), "footer": (8.0, 10.5),
}
# Mukta's x-height is ~12% smaller than Poppins', so a Devanagari line may be
# set up to this much larger than its English partner to look the same size.
HINDI_VISUAL_ALLOWANCE_PT = 2.0


def _lead(size: float, k: float = 1.38) -> float:
    return round(size * k, 2)


def get_pdf_styles() -> Dict[str, ParagraphStyle]:
    styles = getSampleStyleSheet()
    N = styles["Normal"]

    def ps(name, font, size, color, align=TA_LEFT, k=1.38, **kw):
        return ParagraphStyle(name, parent=N, fontName=font, fontSize=size, leading=_lead(size, k),
                              textColor=color, alignment=align, **kw)

    return {
        "cover_super": ps("CoverSuper", FONT_SEMI, FS_BODY, COLORS["secondary"], TA_CENTER),
        "cover_title": ps("CoverTitle", FONT_BOLD, FS_MAIN_TITLE, COLORS["primary"], TA_CENTER, 1.15),
        "cover_sub": ps("CoverSub", FONT_SEMI, FS_MODULE, COLORS["accent_green"], TA_CENTER, 1.25),
        "cover_date": ps("CoverDate", FONT_BOLD, FS_CHAPTER, COLORS["white"], TA_CENTER, 1.25),
        "cover_badge": ps("CoverBadge", FONT_SEMI, FS_TABLE, COLORS["primary"], TA_CENTER),
        "cover_bullet": ps("CoverBullet", FONT_REGULAR, FS_TABLE, COLORS["dark_text"]),

        "section_tag": ps("SectionTag", FONT_BOLD, FS_TABLE, COLORS["badge_text"], k=1.3),
        "topic_headline": ps("TopicHeadline", FONT_BOLD, FS_CHAPTER, COLORS["secondary"], k=1.32),

        "ques_en": ps("QuesEN", FONT_BOLD, FS_QUESTION, COLORS["dark_text"], k=1.36),
        "option_text": ps("OptionText", FONT_REGULAR, FS_BODY, COLORS["body_text"]),
        "answer_text": ps("AnswerText", FONT_BOLD, FS_BODY, HexColor("#065F46"), k=1.3),

        "block_head": ps("BlockHead", FONT_BOLD, FS_BODY, COLORS["primary"]),
        "bullet_en": ps("BulletEN", FONT_REGULAR, FS_BODY, COLORS["body_text"], k=1.42),
        "static_fact_en": ps("StaticFactEN", FONT_REGULAR, FS_TABLE, COLORS["body_text"], leftIndent=6, k=1.28),

        "index_title": ps("IndexTitle", FONT_BOLD, FS_MODULE, COLORS["primary"], TA_CENTER, 1.25),
        "index_col_head": ps("IndexColHead", FONT_BOLD, FS_TABLE, COLORS["white"], TA_CENTER, 1.3),
        "index_cell": ps("IndexCell", FONT_REGULAR, FS_TABLE, COLORS["body_text"], k=1.3),
        "index_cell_c": ps("IndexCellC", FONT_SEMI, FS_TABLE, COLORS["primary"], TA_CENTER, 1.3),

        "box_title": ps("BoxTitle", FONT_BOLD, FS_BODY, HexColor("#0B3D7A")),
        "box_text": ps("BoxText", FONT_REGULAR, FS_BODY, COLORS["body_text"]),
        "ques_hi": ps("QuesHI", FONT_BOLD, FS_QUESTION, COLORS["dark_text"], k=1.36),
        "hi_body": ps("HiBody", FONT_REGULAR, FS_BODY, COLORS["body_hindi"], k=1.42),
        "oneliner_title": ps("OneLinerTitle", FONT_BOLD, FS_MODULE, HexColor("#0B3D7A"), TA_CENTER, 1.3),
        "oneliner": ps("OneLiner", FONT_REGULAR, FS_BODY, COLORS["body_text"], k=1.42),
        "key_cell": ps("KeyCell", FONT_SEMI, FS_TABLE, COLORS["body_text"], TA_CENTER, 1.3),
        "key_cell_bold": ps("KeyCellBold", FONT_BOLD, FS_TABLE, COLORS["accent_green"], TA_CENTER, 1.3),
        # v5 additions
        "toc_en": ps("TocEN", FONT_SEMI, FS_TABLE, COLORS["primary"], k=1.32),
        "toc_hi": ps("TocHI", FONT_REGULAR, FS_TABLE, COLORS["body_hindi"], k=1.32),
        "toc_num": ps("TocNum", FONT_BOLD, FS_TABLE, COLORS["white"], TA_CENTER, 1.3),
        "qb_text": ps("QBText", FONT_REGULAR, FS_QUICK_BITE, COLORS["body_text"], k=1.4),
        "qb_band": ps("QBBand", FONT_BOLD, FS_QUICK_BITE, COLORS["white"], k=1.3),
        "caption": ps("Caption", FONT_REGULAR, FS_FOOTER, COLORS["muted_text"], TA_RIGHT, 1.25),
        "gallery_head": ps("GalleryHead", FONT_SEMI, FS_TABLE, COLORS["primary"], k=1.3),
        "gallery_tag": ps("GalleryTag", FONT_BOLD, FS_TABLE, COLORS["badge_text"], k=1.2),
    }


# Style name -> type role (for the size contract and its test).
STYLE_ROLES = {
    "cover_title": "main_title", "cover_sub": "module", "index_title": "module", "oneliner_title": "module",
    "topic_headline": "chapter", "ques_en": "chapter", "ques_hi": "chapter", "cover_date": "chapter",
    "option_text": "body", "answer_text": "body", "block_head": "body", "bullet_en": "body",
    "box_title": "body", "box_text": "body", "hi_body": "body", "oneliner": "body", "cover_super": "body",
    "static_fact_en": "table", "index_col_head": "table", "index_cell": "table", "index_cell_c": "table",
    "key_cell": "table", "key_cell_bold": "table", "section_tag": "table", "cover_badge": "table",
    "cover_bullet": "table", "toc_en": "table", "toc_hi": "table", "toc_num": "table", "qb_text": "table",
    "qb_band": "table", "gallery_head": "table", "gallery_tag": "table", "caption": "footer",
}


# The sizes above are final.  ALP_PDF_FONT_SCALE (default 1.0) remains an
# emergency override for all non-cover text; leave it unset to stay in range.
PDF_FONT_SCALE = float(os.getenv("ALP_PDF_FONT_SCALE", "1.0"))
_UNSCALED_STYLES = {"cover_super", "cover_title", "cover_sub", "cover_date", "cover_badge", "cover_bullet"}


def _scale_styles(styles: Dict[str, ParagraphStyle], scale: float) -> Dict[str, ParagraphStyle]:
    if abs(scale - 1.0) < 1e-6:
        return styles
    for name, st in styles.items():
        if name in _UNSCALED_STYLES:
            continue
        st.fontSize = round(st.fontSize * scale, 2)
        st.leading = round(st.leading * scale, 2)
    return styles


def hindi_font_size(en_size: float) -> float:
    """Final Devanagari size for a line set in *en_size*: visually matched, never past
    the role's maximum by more than HINDI_VISUAL_ALLOWANCE_PT."""
    target = en_size * HINDI_SIZE_SCALE
    for lo, hi in TYPE_RANGES.values():
        if lo - 1e-6 <= en_size <= hi + 1e-6:
            return round(min(target, hi + HINDI_VISUAL_ALLOWANCE_PT), 2)
    return round(target, 2)


STYLES = _scale_styles(get_pdf_styles(), PDF_FONT_SCALE)

# Clickable channel links (footer on every page, cover, closing page).
LINK_YOUTUBE = os.getenv("ALP_LINK_YOUTUBE", "https://www.youtube.com/@agrilearningpoint")
LINK_TELEGRAM = os.getenv("ALP_LINK_TELEGRAM", "https://t.me/agrilearningpoint")
LINK_TELEGRAM_QUIZ = os.getenv("ALP_LINK_TELEGRAM_QUIZ", "https://t.me/agriquizworld")


# --- STORY HELPER FUNCTIONS ---
# --- EXPLANATION / STATIC GK EXTRACTION ---
MAX_EXPLANATION_POINTS = 5
MAX_STATIC_GK_POINTS = 6
_HI_SENT_SPLIT_RE = re.compile(r"(?<=[।!?])\s+|(?<=\.)\s+(?=[\u0900-\u097F])")
_EN_SENT_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9₹\"'(])")


def _split_en(text: str) -> List[str]:
    return [s.strip() for s in _EN_SENT_SPLIT_RE.split(text or "") if s.strip()]


def _split_hi(text: str) -> List[str]:
    return [s.strip() for s in _HI_SENT_SPLIT_RE.split(text or "") if s.strip()]


def _hi_or_blank(text: Any) -> str:
    c = _clean_text_for_display(text)
    return c if DEVANAGARI_RE.search(c) else ""


def _extract_explanation_points(item: Dict[str, Any], mcq: Dict[str, Any]) -> List[Tuple[str, str]]:
    """Up to 5 bilingual explanation sentences (EN line + its HI line).

    Prefers the MCQ's own ``explanation_pairs`` (LLM schema, already validated in
    stage 17); otherwise builds them from the item's key points, the detailed
    explanation (sentence-aligned when EN/HI sentence counts match) and finally
    the MCQ's one-line explanation.  No more 2-point cap and no 'मुख्य बिंदु' prefix.
    """
    pairs: List[Tuple[str, str]] = []
    seen: List[str] = []

    def _toks(txt: str) -> set:
        return set(re.findall(r"[a-z0-9₹]+", txt.lower())) - {"the", "a", "an", "of", "for", "and", "in", "to", "is", "at", "on", "by", "will", "be"}

    def is_dup(txt: str) -> bool:
        low = txt.lower()
        t = _toks(low)
        for s in seen:
            if low in s or s in low:
                return True
            st = _toks(s)
            if t and st and len(t & st) / min(len(t), len(st)) >= 0.6:
                return True
        return False

    def add(en: Any, hi: Any, min_len: int = 20) -> None:
        en_c = _clean_text_for_display(en)
        if not en_c or len(en_c) < min_len or is_dup(en_c) or len(pairs) >= MAX_EXPLANATION_POINTS:
            return
        seen.append(en_c.lower())
        pairs.append((en_c, _hi_or_blank(hi)))

    # The MCQ's own pairs were validated in stage 17: keep them as written
    # (only exact repeats dropped), no similarity de-duplication.
    for p in (mcq or {}).get("explanation_pairs") or []:
        if isinstance(p, dict):
            en_c = _clean_text_for_display(p.get("en", ""))
            if en_c and en_c.lower() not in seen and len(pairs) < MAX_EXPLANATION_POINTS:
                seen.append(en_c.lower())
                pairs.append((en_c, _hi_or_blank(p.get("hi", ""))))
    if pairs:
        return pairs

    kp_ens = item.get("key_points_en") or []
    kp_his = item.get("key_points_hi") or []
    for idx, kpe in enumerate(kp_ens):
        add(kpe, kp_his[idx] if idx < len(kp_his) else "")

    det_en = _clean_text_for_display(item.get("detailed_explanation_en", ""))
    det_hi = _clean_text_for_display(item.get("detailed_explanation_hi", ""))
    en_s, hi_s = _split_en(det_en), _split_hi(det_hi)
    if en_s and len(en_s) == len(hi_s):
        for e, h in zip(en_s, hi_s):
            add(e, h)
    elif det_en and len(pairs) < MAX_EXPLANATION_POINTS:
        add(det_en, det_hi, min_len=30)

    if mcq:
        add(mcq.get("explanation_en", ""), mcq.get("explanation_hi", ""))
    return pairs[:MAX_EXPLANATION_POINTS]


BANNED_STATIC_GK_RE = re.compile(
    r"\b(?:key statutory bodies|implementing ministries|financial outlays|macroeconomic indicators|"
    r"key crop statistics|multilateral summits|defence procurements|ecological conservation treaties|"
    r"national and international sports championships|key entities, regulatory authorities|"
    r"pib headquarters|press information bureau|government of india established|president of india presents|"
    r"country\s*[-–]\s*india|capital\s*[-–]\s*new delhi|official language\s*[-–]\s*hindi|"
    r"currency\s*[-–]\s*(?:indian\s+rupee|inr|₹)|headquarters\s*[-–]\s*new delhi|"
    r"year of independence\s*[-–]\s*1947|देश\s*[-–]\s*भारत|राजधानी\s*[-–]\s*नई दिल्ली|"
    r"मुद्रा\s*[-–]\s*भारतीय\s+रुपया|स्वतंत्रता वर्ष\s*[-–]\s*1947|आधिकारिक भाषा\s*[-–]\s*हिन्दी|"
    r"key name\s*[-–]|first/unique\s*[-–])\b|"
    r"(?:worth\s+around\s+Rs\.?|worth\s+Rs\.?|around\s+Rs\.?|लागत\s+लगभग\s+रुपये?|रुपये\s*)$",
    re.I,
)


def _is_edition_gk_dup(cand: str, seen_edition_facts: List[str]) -> bool:
    norm = re.sub(r"[^0-9a-z]+", " ", (cand or "").lower()).strip()
    if not norm:
        return True
    toks = {w for w in norm.split() if len(w) >= 2}
    for prev in seen_edition_facts:
        if prev == norm:
            return True
        p_toks = {w for w in prev.split() if len(w) >= 2}
        if toks and p_toks and (len(toks & p_toks) / len(toks | p_toks)) >= 0.80:
            return True
    return False


def _extract_static_gk_pairs(
    item: Dict[str, Any],
    mcq: Optional[Dict[str, Any]] = None,
    *,
    seen_edition_facts: Optional[List[str]] = None,
) -> List[Tuple[str, str]]:
    """Up to 6 Static GK pairs as ('Label – Value', 'लेबल – मान').

    Strict Priority Order:
    1. Verified entity facts from pipeline.static_gk_db (authoritative database), skipped
       when builder already curated/deduplicated `static_gk_deduped=True`.
    2. Item's verified static_gk_pairs.
    3. Supplement from MCQ's static_gk only if genuine, non-generic, and non-filler.
    Never outputs bare Fact 1/2/3, generic capital/currency facts, truncated sentences,
    or duplicate facts across the same edition when ``seen_edition_facts`` is supplied.
    """
    pairs: List[Tuple[str, str]] = []
    seen: set = set()

    def _add(en: Any, hi: Any) -> None:
        en_c = _clean_text_for_display(en)
        if not en_c or en_c.lower() in seen or len(pairs) >= MAX_STATIC_GK_POINTS:
            return
        if en_c.startswith("[") or en_c.startswith("("):  # stringified list/tuple
            return
        if BANNED_STATIC_GK_RE.search(en_c):
            return
        clean_tail = re.sub(r"[.!?।|\s]+$", "", en_c).strip()
        if re.search(r"\b(?:worth\s+around\s+Rs\.?|worth\s+Rs\.?|around\s+Rs\.?|Rs\.?|₹)$", clean_tail, re.I):
            return
        if seen_edition_facts is not None and _is_edition_gk_dup(en_c, seen_edition_facts):
            return
        seen.add(en_c.lower())
        if seen_edition_facts is not None:
            seen_edition_facts.append(re.sub(r"[^0-9a-z]+", " ", en_c.lower()).strip())
        pairs.append((en_c, _hi_or_blank(hi)))

    # 1. Primary: Look up verified entity facts from static_gk_db (unless already builder-deduped)
    if not item.get("static_gk_deduped"):
        try:
            from pipeline.static_gk_db import lookup_static_gk_for_text
            story_text = f"{item.get('headline_en', '')} {item.get('summary_en', '')} {item.get('raw_facts', '')}"
            for db_en, db_hi in lookup_static_gk_for_text(story_text):
                _add(db_en, db_hi)
        except Exception:
            pass

    # 2. Check item's static_gk_pairs (direct)
    curated_pairs = item.get("static_gk_pairs") or []
    for p in curated_pairs:
        if isinstance(p, dict):
            _add(p.get("en", ""), p.get("hi", ""))
        elif isinstance(p, (list, tuple)) and p:
            _add(p[0], p[1] if len(p) > 1 else "")
        elif isinstance(p, str):
            _add(p, "")

    # 3. Fallback to static_facts if no pairs found yet (skips private underscore keys)
    if not pairs:
        sf = item.get("static_facts") or {}
        if isinstance(sf, dict):
            for k, v in sf.items():
                if not isinstance(k, str) or k.startswith("_") or not isinstance(v, (str, int, float)):
                    continue
                k_clean = _clean_text_for_display(k)
                v_clean = _clean_text_for_display(v)
                if k_clean and v_clean and not BANNED_STATIC_GK_RE.search(k_clean):
                    _add(f"{k_clean} – {v_clean}", "")

    # 3. Supplement from MCQ schema static_gk only if still sparse (< 4 pairs)
    if len(pairs) < 4:
        for g in (mcq or {}).get("static_gk") or []:
            if isinstance(g, dict) and g.get("label_en") and g.get("value_en"):
                lbl = str(g.get("label_en") or "").lower().strip()
                val = str(g.get("value_en") or "").lower().strip()
                # Strict ban on generic filler
                if any(w in lbl for w in ("capital", "currency", "language", "independence", "pmo", "prime minister's office")):
                    continue
                if any(w in val for w in ("new delhi", "indian rupee", "hindi and english")):
                    continue
                hi = ""
                if g.get("label_hi") and g.get("value_hi"):
                    hi = f"{g['label_hi']} – {g['value_hi']}"
                _add(f"{g['label_en']} – {g['value_en']}", hi)

    # 4. Optional Exam Fact only if complete, non-dangling, and not headline echo
    if len(pairs) < 4:
        ef_en = _clean_text_for_display(item.get("exam_fact_en", ""))
        clean_headline = _clean_text_for_display(re.sub(r"^\s*(?:>>|>)\s*", "", item.get("headline_en", "")))
        if ef_en and len(ef_en) > 15 and not BANNED_STATIC_GK_RE.search(ef_en):
            # Must not be a verbatim echo of headline
            if ef_en.strip().lower() != clean_headline.strip().lower():
                hi = _hi_or_blank(item.get("exam_fact_hi", ""))
                clean_hi_tail = re.sub(r"[.!?।|\s]+$", "", hi).strip()
                if not re.search(r"(?:लागत\s+लगभग\s+रुपये?|रुपये\s*)$", clean_hi_tail):
                    hi_val = hi if hi.startswith("परीक्षा तथ्य") else f"परीक्षा तथ्य – {hi}" if hi else ""
                    _add(f"Exam Fact – {ef_en}", hi_val)

    return pairs[:MAX_STATIC_GK_POINTS]


# --- BILINGUAL RENDERING HELPERS ---
# ReportLab's Paragraph cannot shape Devanagari (the ि matra lands after the
# consonant: विषय -> वषिय).  Every string containing Devanagari therefore goes
# through render_hindi_flowable (HarfBuzz) via text_flowable()/bi_line().
PDF_SHOW_ANSWER_KEY = os.getenv("ALP_PDF_ANSWER_KEY", "0").strip().lower() in ("1", "true", "yes", "on")
PDF_STATIC_HEADLINE_BOXES = os.getenv("ALP_PDF_STATIC_HEADLINE_BOXES", "0").strip().lower() in ("1", "true", "yes", "on")

HINDI_SIZE_SCALE = float(os.getenv("ALP_PDF_HINDI_SCALE", "1.12"))
HEADLINE_BOX_BG = HexColor("#DCEBFB")
HEADLINE_BOX_BORDER = HexColor("#9CC3EE")
HEADLINE_BOX_RADIUS = 14 * pt
_LETTERS = ["A", "B", "C", "D", "E"]
_NONE_OF_ABOVE_RE = re.compile(r"none of (the )?(above|these)|उपर्युक्त में से कोई नहीं", re.IGNORECASE)


def _rgb(color: Color) -> Tuple[int, int, int]:
    return (int(round(color.red * 255)), int(round(color.green * 255)), int(round(color.blue * 255)))


def text_flowable(text: str, style: ParagraphStyle, width: float = PRINT_W,
                  bg: Color = COLORS["white"], left_pad_mm: float = 0.0,
                  markup: Optional[str] = None, highlight: bool = False) -> Flowable:
    """Paragraph for Latin-only text, HarfBuzz-shaped image+text layer for anything with Devanagari.

    ``markup`` is optional ReportLab markup used only on the Latin path (e.g. <b>).
    """
    clean = _clean_text_for_display(text)
    if DEVANAGARI_RE.search(clean):
        align = {TA_CENTER: "center", TA_RIGHT: "right"}.get(style.alignment, "left")
        # Mukta's x-height is ~12% smaller than Poppins', so scale Hindi up to
        # look the same size as its English partner line (as in the reference).
        return render_hindi_flowable(
            clean, font_size_pt=hindi_font_size(style.fontSize), width_pt=width,
            is_bold=style.fontName == FONT_BOLD or (markup or "").startswith("<b>"),
            color_rgb=_rgb(style.textColor), bg_rgb=_rgb(bg), align=align,
            left_padding_mm=left_pad_mm, highlight=highlight,
        )
    if markup is None:
        markup = highlight_markup(clean) if highlight else _safe(clean)
    return Paragraph(markup, style)


def bi_line(en: str, hi: str, style_en: ParagraphStyle, style_hi: Optional[ParagraphStyle] = None,
            width: float = PRINT_W, bg: Color = COLORS["white"], bullet: str = "• ",
            hi_pad_mm: float = 2.5, highlight: bool = False) -> List[Flowable]:
    """One bilingual fact: the English line, then its Hindi line underneath."""
    out: List[Flowable] = []
    en_c = _clean_text_for_display(en)
    if en_c:
        out.append(text_flowable(bullet + en_c, style_en, width=width, bg=bg,
                                 markup=f"{_safe(bullet)}{highlight_markup(en_c) if highlight else _safe(en_c)}"))
    hi_c = _hi_or_blank(hi)
    if hi_c:
        out.append(text_flowable(hi_c, style_hi or style_en, width=width, bg=bg, left_pad_mm=hi_pad_mm,
                                 highlight=highlight))
    return out


class RoundedBox(Flowable):
    """Light-blue rounded panel ('Recent News Headlines Related to ...'), splittable across pages."""

    def __init__(self, children: List[Flowable], width: float = PRINT_W, bg: Color = HEADLINE_BOX_BG,
                 border: Color = HEADLINE_BOX_BORDER, radius: float = HEADLINE_BOX_RADIUS,
                 pad: float = 12 * pt, gap: float = 3 * pt):
        super().__init__()
        self.children = children
        self.width = width
        self.bg, self.border, self.radius, self.pad, self.gap = bg, border, radius, pad, gap
        self._sizes: List[Tuple[float, float]] = []

    def _inner_w(self) -> float:
        return self.width - 2 * self.pad

    def wrap(self, availWidth, availHeight):
        self._sizes = [c.wrap(self._inner_w(), availHeight) for c in self.children]
        h = sum(s[1] for s in self._sizes) + self.gap * max(len(self.children) - 1, 0) + 2 * self.pad
        self.height = h
        return self.width, h

    def split(self, availWidth, availHeight):
        if availHeight <= 2 * self.pad + 8.0:
            return []
        if not self._sizes:
            self.wrap(availWidth, availHeight)
        if self.height <= availHeight or not self.children:
            return []
        mk = lambda kids: RoundedBox(kids, self.width, self.bg, self.border, self.radius, self.pad, self.gap)
        if len(self.children) == 1:
            parts = self.children[0].split(self._inner_w(), max(1.0, availHeight - 2 * self.pad))
            return [mk([p]) for p in parts] if len(parts) >= 2 else []
        used, cut = 2 * self.pad, 0
        for i, (_, ch) in enumerate(self._sizes):
            if used + ch > availHeight:
                break
            used += ch + self.gap
            cut = i + 1
        if cut == 0:
            parts = self.children[0].split(self._inner_w(), max(1.0, availHeight - 2 * self.pad))
            if len(parts) >= 2:
                return [mk([parts[0]]), mk(list(parts[1:]) + list(self.children[1:]))]
            return []
        if cut >= len(self.children):
            return []
        return [mk(self.children[:cut]), mk(self.children[cut:])]

    def draw(self):
        if not self._sizes:
            self.wrap(self.width, PAGE_H)
        c = self.canv
        c.saveState()
        c.setFillColor(self.bg)
        c.setStrokeColor(self.border)
        c.setLineWidth(0.8)
        c.roundRect(0, 0, self.width, self.height, self.radius, stroke=1, fill=1)
        c.restoreState()
        y = self.height - self.pad
        for child, (_, ch) in zip(self.children, self._sizes):
            y -= ch
            child.drawOn(c, self.pad, y)
            y -= self.gap


# =========================================================================
# NEWS PHOTOS ("News in Pictures | चित्रों में खबरें" + one photo per story unit)
# =========================================================================
PDF_INLINE_PHOTOS = os.getenv("ALP_PDF_INLINE_PHOTOS", "1") != "0"
PDF_PHOTO_GALLERY = os.getenv("ALP_PDF_GALLERY", "1") != "0"
PDF_GALLERY_MIN = int(os.getenv("ALP_PDF_GALLERY_MIN", "3"))
PHOTO_RADIUS = 7 * pt
PHOTO_BORDER = HexColor("#CBD5E1")


def _photo_path(it: Dict[str, Any]) -> str:
    """Local, readable photo for a story ('' when none). Never raises."""
    p = str((it or {}).get("image_path") or "").strip()
    if not p:
        return ""
    cand = p if os.path.isabs(p) else os.path.join(BASE_DIR, p)
    try:
        if os.path.isfile(cand) and os.path.getsize(cand) > 0:
            with PILImage.open(cand) as im:
                im.verify()
            return cand
    except Exception:
        return ""
    return ""


class NewsPhoto(Flowable):
    """A news photo scaled to fit (width x max_h), clipped to a rounded frame with a hairline border."""

    def __init__(self, path: str, width: float, max_h: float, align: str = "center", box_w: Optional[float] = None):
        super().__init__()
        self.path = path
        with PILImage.open(path) as im:
            iw, ih = im.size
        scale = min(width / float(iw), max_h / float(ih))
        self.img_w, self.img_h = iw * scale, ih * scale
        self.box_w = box_w if box_w is not None else width
        self.align = align

    def wrap(self, availWidth, availHeight):
        self.box_w = min(self.box_w, availWidth)
        return self.box_w, self.img_h

    def draw(self):
        c = self.canv
        x = {"left": 0, "right": self.box_w - self.img_w}.get(self.align, (self.box_w - self.img_w) / 2.0)
        c.saveState()
        path = c.beginPath()
        path.roundRect(x, 0, self.img_w, self.img_h, PHOTO_RADIUS)
        c.clipPath(path, stroke=0, fill=0)
        c.drawImage(self.path, x, 0, width=self.img_w, height=self.img_h, preserveAspectRatio=False, mask=None)
        c.restoreState()
        c.saveState()
        c.setStrokeColor(PHOTO_BORDER)
        c.setLineWidth(0.8)
        c.roundRect(x, 0, self.img_w, self.img_h, PHOTO_RADIUS, stroke=1, fill=0)
        c.restoreState()


def _real_photo_path(it: Dict[str, Any]) -> str:
    """Like _photo_path, but '' for category graphics (they never headline the cover or the gallery)."""
    if (it or {}).get("image_placeholder"):
        return ""
    return _photo_path(it)


_CREDIT_PREFIX_RE = re.compile(r"^(?:photo|image|graphic|credit)\s*:", re.I)


def _photo_credit(it: Dict[str, Any]) -> str:
    """Full credit line printed under a photo, e.g. 'Image: The Hindu', 'Photo: PIB',
    'Photo: <author> / Wikimedia Commons, CC BY-SA 4.0', 'Graphic: Economy (illustration...)'."""
    src = it.get("source") if isinstance(it.get("source"), dict) else {}
    name = _clean_text_for_display(it.get("image_credit") or src.get("name") or it.get("source_name") or "")
    name = re.sub(r"https?://\S+", "", name).strip(" -|")
    if not name:
        return ""
    return name if _CREDIT_PREFIX_RE.match(name) else f"Image: {name}"


def _caption_style(align=TA_RIGHT) -> ParagraphStyle:
    return ParagraphStyle("PhotoCaption", parent=STYLES["caption"], alignment=align)


def _unit_photo_block(it: Dict[str, Any]) -> List[Flowable]:
    """Framed story photo + small 'Image: <source>' credit, or [] when the story has no photo."""
    if not PDF_INLINE_PHOTOS:
        return []
    path = _photo_path(it)
    if not path:
        return []
    try:
        w = PRINT_W * 0.6
        photo = NewsPhoto(path, w, 165 * pt, align="center", box_w=PRINT_W)
        out: List[Flowable] = [photo]
        credit = _photo_credit(it)
        if credit:
            pad = (PRINT_W - photo.img_w) / 2.0
            cap = Paragraph(f"<i>{_safe(credit)}</i>", _caption_style(TA_RIGHT))
            cap_t = Table([[cap]], colWidths=[PRINT_W])
            cap_t.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), pad), ("RIGHTPADDING", (0, 0), (-1, -1), pad),
                                       ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 0)]))
            out.append(cap_t)
        out.append(Spacer(PRINT_W, 6 * pt))
        return out
    except Exception:
        return []  # a bad photo must never break the edition


def _calculate_gallery_grid(n: int) -> Tuple[int, int]:
    """Calculate balanced (columns, rows) for n cards to prevent orphan empty slots."""
    if n <= 2:
        return (n, 1)
    if n in (3, 4, 5):
        return (2, 2)
    if n == 6:
        return (3, 2)
    if n in (7, 8):
        return (2, 2)
    return (3, (n + 2) // 3)


def _build_gallery_table(cards_slice: List[Any], ncol: int) -> Table:
    gap = 8 * pt
    col_w = (PRINT_W - gap * (ncol - 1)) / float(ncol)
    inner = col_w - 10 * pt
    real = len(cards_slice)
    padded = list(cards_slice)
    while len(padded) % ncol:
        padded.append([Spacer(inner, 1)])
    rows = []
    for i in range(0, len(padded), ncol):
        row: List[Any] = []
        for j in range(ncol):
            row.append(padded[i + j])
            if j < ncol - 1:
                row.append("")
        rows.append(row)
    widths: List[float] = []
    for j in range(ncol):
        widths.append(col_w)
        if j < ncol - 1:
            widths.append(gap)
    grid = Table(rows, colWidths=widths)
    styles_ = [("VALIGN", (0, 0), (-1, -1), "TOP"),
               ("LEFTPADDING", (0, 0), (-1, -1), 5), ("RIGHTPADDING", (0, 0), (-1, -1), 5),
               ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]
    for c_idx in range(1, ncol * 2 - 1, 2):
        styles_.extend([("LEFTPADDING", (c_idx, 0), (c_idx, -1), 0),
                        ("RIGHTPADDING", (c_idx, 0), (c_idx, -1), 0)])
    for k in range(real):
        r, c = divmod(k, ncol)
        styles_.append(("BOX", (c * 2, r), (c * 2, r), 0.6, COLORS["card_border"]))
    grid.setStyle(TableStyle(styles_))
    return grid


def _news_in_pictures_story(units) -> List[Flowable]:
    """'News in Pictures | चित्रों में खबरें': responsive, balanced photo cards.

    Cards are balanced across pages so no page is left nearly empty (e.g. 8 cards
    are arranged as 4 on page 1 and 4 on page 2 in balanced 2x2 grids, never
    6 on page 1 and an orphan 2 on page 2).
    """
    if not PDF_PHOTO_GALLERY:
        return []
    cards_src = [(i, it) for i, (it, _ms) in enumerate(units, 1) if _real_photo_path(it)]
    if len(cards_src) < PDF_GALLERY_MIN:
        return []

    head_st = STYLES["gallery_head"]
    hi_st = STYLES["toc_hi"]
    tag_st = STYLES["gallery_tag"]
    cap_st = _caption_style(TA_LEFT)

    def _short(t: str, n: int) -> str:
        clipped = t if len(t) <= n else t[:n].rsplit(" ", 1)[0].rstrip(",;:-") + "…"
        return _clean_teaser_ellipsis(clipped)

    # Determine optimal column layout
    n_total = len(cards_src)
    use_2col = True
    default_ncol = 2 if use_2col else 3
    col_w = (PRINT_W - (8 * pt) * (default_ncol - 1)) / float(default_ncol)
    inner = col_w - 10 * pt
    photo_h = 105 * pt if default_ncol == 2 else 92 * pt

    cards = []
    for n, it in cards_src:
        try:
            en = _short(_clean_text_for_display(it.get("headline_en", "")), 88)
            hi = _short(_hi_or_blank(it.get("headline_hi", "")), 80)
            cat_tag = f"{str(it.get('category', 'National')).upper()}  •  Q{n}  ›"
            kids: List[Flowable] = [NewsPhoto(_real_photo_path(it), inner, photo_h, align="center", box_w=inner),
                                    Spacer(inner, 3 * pt),
                                    text_flowable(cat_tag, tag_st, width=inner),
                                    text_flowable(en, head_st, width=inner)]
            if hi:
                kids.append(text_flowable(hi, hi_st, width=inner))
            credit = _photo_credit(it)
            if credit:
                kids.append(text_flowable(credit, cap_st, width=inner, markup=f"<i>{_safe(credit)}</i>"))
            cards.append([LinkTo(Stack(kids, gap=1.5 * pt), f"u{n}", full_width=True)])
        except Exception:
            continue
    if len(cards) < PDF_GALLERY_MIN:
        return []

    out: List[Flowable] = [
        Anchor("pics", "News in Pictures | चित्रों में खबरें", 0),
        Paragraph("<b>NEWS IN PICTURES</b>", STYLES["oneliner_title"]),
        text_flowable("चित्रों में खबरें  •  पूरी खबर के लिए फोटो या शीर्षक पर टैप करें", STYLES["cover_super"]),
        Spacer(PRINT_W, 8 * pt),
    ]

    n = len(cards)
    if n <= 6:
        if n == 5:
            # 5 cards in 3 cols leaves an awkward orphan slot on row 2;
            # selecting the top 4 verified photo cards renders a clean balanced 2x2 grid.
            cards = cards[:4]
            ncol = 2
        else:
            ncol = 2 if n <= 4 else 3
        out.append(_build_gallery_table(cards, ncol))
        out.append(PageBreak())
    elif n <= 8:
        # Two balanced pages: 4 cards on page 1 (2x2) and remainder on page 2 (2x2)
        p1_cards = cards[:4]
        p2_cards = cards[4:]
        out.append(_build_gallery_table(p1_cards, 2))
        out.append(PageBreak())
        out.append(Paragraph("<b>NEWS IN PICTURES (Continued)</b>", STYLES["oneliner_title"]))
        out.append(text_flowable("चित्रों में खबरें (क्रमशः)  •  पूरी खबर के लिए फोटो पर टैप करें", STYLES["cover_super"]))
        out.append(Spacer(PRINT_W, 8 * pt))
        out.append(_build_gallery_table(p2_cards, 2))
        out.append(PageBreak())
    else:
        # 9 or 10 cards: 6 on page 1 (3x2), remainder on page 2 (2 or 3 cols)
        p1_cards = cards[:6]
        p2_cards = cards[6:]
        out.append(_build_gallery_table(p1_cards, 3))
        out.append(PageBreak())
        out.append(Paragraph("<b>NEWS IN PICTURES (Continued)</b>", STYLES["oneliner_title"]))
        out.append(text_flowable("चित्रों में खबरें (क्रमशः)  •  पूरी खबर के लिए फोटो पर टैप करें", STYLES["cover_super"]))
        out.append(Spacer(PRINT_W, 8 * pt))
        ncol2 = 2 if len(p2_cards) <= 4 else 3
        out.append(_build_gallery_table(p2_cards, ncol2))
        out.append(PageBreak())

    return out


def _join_us_box() -> Flowable:
    """Clickable YouTube / Telegram links that close the edition."""
    st = ParagraphStyle("JoinLink", parent=STYLES["box_text"], fontName=FONT_SEMI,
                        fontSize=STYLES["box_text"].fontSize, leading=STYLES["box_text"].leading * 1.2)
    rows = [
        ("YouTube:", LINK_YOUTUBE, "Agri Learning Point"),
        ("Telegram:", LINK_TELEGRAM, "@agrilearningpoint"),
        ("Daily Quiz:", LINK_TELEGRAM_QUIZ, "@agriquizworld"),
    ]
    kids: List[Flowable] = [Paragraph("<b>Join Us for Daily Current Affairs &amp; Quizzes</b>", STYLES["box_title"])]
    for lbl, url, txt in rows:
        kids.append(Paragraph(f'<b>{_safe(lbl)}</b> <a href="{url}" color="#0B57D0"><u>{_safe(txt)}</u></a>', st))
    return RoundedBox(kids)


QUICK_BITE_BAND = HexColor("#0B3D7A")

PDF_SHOW_TOC = os.getenv("ALP_PDF_TOC", "1") != "0"
AGRI_GREEN = HexColor("#1B5E20")
AGRI_BG = HexColor("#EAF6EA")
AGRI_BORDER = HexColor("#8BC58F")


# =========================================================================
# INTERNAL LINKS (mobile-safe)
# -------------------------------------------------------------------------
# Every internal link is a Link annotation with an explicit GoTo *action*
# (/A << /S /GoTo /D [<page ref> /XYZ 0 top 0] >>) - not a named destination -
# because several phone viewers (Telegram's in-app viewer, Android PDF apps)
# ignore /Dest names.  Targets are registered on the real page by the two-pass
# canvas; each annotation gets a unique name, so replaying page states in
# save() can never overwrite or duplicate another page's links; tap areas are
# whole rows / cards and at least MIN_TAP_PT tall.
# =========================================================================
from reportlab.pdfbase import pdfdoc as _pdfdoc  # noqa: E402

MIN_TAP_PT = 30.0
_LINK_SEQ = [0]


class _GoToLinkAnnotation(_pdfdoc.LinkAnnotation):
    """Link annotation whose target is a GoTo action with an explicit page destination."""

    def Dict(self):
        d = dict(self.otherkw)
        d["Border"] = self.Border
        d["Rect"] = self.Rect
        d["Contents"] = self.Contents
        d["Subtype"] = "/Link"
        d["A"] = _pdfdoc.PDFDictionary({"S": _pdfdoc.PDFName("GoTo"), "D": self.Destination})
        return self.AnnotationDict(**d)


def _register_destination(canv, key: str, y: float) -> None:
    """Bind *key* to the current page: [page /XYZ 0 top 0] - keep the reader's zoom, anchor at top.
    (/XYZ is resolved by every viewer incl. MuPDF/PDFium/PDFKit as a plain page jump.)"""
    canv.bookmarkHorizontal(key, 0, min(PAGE_H, y + 14))


def goto_link(canv, key: str, x1: float, y1: float, x2: float, y2: float) -> None:
    """Add a GoTo link over the rectangle (x1, y1)-(x2, y2) given in the CURRENT user space."""
    rect = tuple(round(v, 2) for v in canv._absRect((x1, y1, x2, y2), relative=1))
    dest = canv._bookmarkReference(key)  # bound to its page when the anchor is registered
    ann = _GoToLinkAnnotation(Rect=rect, Contents="", Destination=dest,
                              Border=_pdfdoc.PDFArray([0, 0, 0]))
    _LINK_SEQ[0] += 1
    name = f"ALPGOTO{_LINK_SEQ[0]}"
    canv._doc.addAnnotation(name, ann)
    canv._annotatePage(name)


class Anchor(Flowable):
    """Zero-size flowable: a destination (and optional outline entry) at this spot."""

    def __init__(self, key: str, title: str = "", level: int = 0):
        super().__init__()
        self.key, self.title, self.level = key, title, level
        self.width = self.height = 0

    def wrap(self, availWidth, availHeight):
        return 0, 0

    def draw(self):
        _x, y = self.canv.absolutePosition(0, 0)
        marks = getattr(self.canv, "_page_marks", None)
        if marks is not None:
            marks.append((self.key, self.title, self.level, y))
        else:  # plain canvas
            _register_destination(self.canv, self.key, y)
            if self.title:
                self.canv.addOutlineEntry(self.title, self.key, level=self.level)
        if self.key == "contents":
            self.canv._has_contents = True


class MinHeight(Flowable):
    """Pads a flowable to at least *min_h* points (vertically centred) - a full-size tap target."""

    def __init__(self, child: Flowable, min_h: float = MIN_TAP_PT):
        super().__init__()
        self.child, self.min_h = child, min_h
        self._ch = 0.0

    def wrap(self, availWidth, availHeight):
        w, h = self.child.wrap(availWidth, availHeight)
        self._ch = h
        self.width, self.height = w, max(h, self.min_h)
        return self.width, self.height

    def draw(self):
        self.child.drawOn(self.canv, 0, (self.height - self._ch) / 2.0)


class Stack(Flowable):
    """Vertical stack of flowables drawn as one block (used for one-link photo cards)."""

    def __init__(self, children: List[Flowable], gap: float = 0.0):
        super().__init__()
        self.children, self.gap = [c for c in children if c is not None], gap
        self._sizes: List[Tuple[float, float]] = []

    def wrap(self, availWidth, availHeight):
        self._sizes = [c.wrap(availWidth, availHeight) for c in self.children]
        self.width = max([w for w, _h in self._sizes] + [0])
        self.height = sum(h for _w, h in self._sizes) + self.gap * max(0, len(self.children) - 1)
        return self.width, self.height

    def draw(self):
        y = self.height
        for c, (_w, h) in zip(self.children, self._sizes):
            y -= h
            c.drawOn(self.canv, 0, y)
            y -= self.gap


class LinkTo(Flowable):
    """Makes any flowable (incl. shaped-Hindi images, whole table rows, photo cards) one tap
    target that jumps to an internal destination; the tap area is at least MIN_TAP_PT tall."""

    def __init__(self, child: Flowable, key: str, min_h: float = 0.0, full_width: bool = False):
        super().__init__()
        self.child = MinHeight(child, min_h) if min_h else child
        self.key, self.full_width = key, full_width
        self._avail_w = 0.0

    def wrap(self, availWidth, availHeight):
        self._avail_w = availWidth
        self.width, self.height = self.child.wrap(availWidth, availHeight)
        if self.full_width:
            self.width = max(self.width, availWidth)
        return self.width, self.height

    def split(self, availWidth, availHeight):
        return []

    def draw(self):
        self.child.drawOn(self.canv, 0, 0)
        goto_link(self.canv, self.key, 0, 0, self.width, self.height)


TOC_LINK_KEYS: set = set()
COVER_LINK_KEYS: set = set()


def _row_table(cells: List[Any], widths: List[float], style_cmds: List[Tuple], min_h: float = MIN_TAP_PT + 2) -> Table:
    """One-row table whose height is at least *min_h* (a whole-row tap target)."""
    t = Table([cells], colWidths=widths)
    t.setStyle(TableStyle(style_cmds))
    _w, h = t.wrap(sum(widths), PAGE_H)
    if h < min_h:
        t = Table([cells], colWidths=widths, rowHeights=[min_h])
        t.setStyle(TableStyle(style_cmds))
    return t


def _toc_story(units, content: Dict[str, Any], date_display: str) -> List[Flowable]:
    """Clickable contents page: every MCQ topic (EN + HI) and every section.

    When up to 16 units are present, compact typography and dynamic padding keep
    the entire Table of Contents cleanly on Page 2, preventing an orphan near-empty
    page.  When >16 units are present, the index is split evenly across two balanced
    pages.
    """
    TOC_LINK_KEYS.clear()
    out: List[Flowable] = [Anchor("contents", "Contents | विषय-सूची", 0)]
    out.append(Paragraph("<b>TODAY'S CONTENTS</b>", STYLES["oneliner_title"]))
    out.append(text_flowable("आज की विषय-सूची  •  किसी भी विषय पर टैप करें", STYLES["cover_super"]))
    out.append(Spacer(PRINT_W, 5 * pt))
    num_w = 46 * pt
    txt_w = PRINT_W - num_w - 14 * pt
    st_en, st_hi, st_num = STYLES["toc_en"], STYLES["toc_hi"], STYLES["toc_num"]

    n_units = len(units)
    is_split = n_units > 9
    split_at = (n_units + 1) // 2 if is_split else n_units
    row_min_h = MIN_TAP_PT

    for i, (it, _ms) in enumerate(units, 1):
        if is_split and i == split_at + 1:
            out.append(PageBreak())
            out.append(Paragraph("<b>TODAY'S CONTENTS (Continued)</b>", STYLES["oneliner_title"]))
            out.append(text_flowable("आज की विषय-सूची (क्रमशः)  •  किसी भी विषय पर टैप करें", STYLES["cover_super"]))
            out.append(Spacer(PRINT_W, 5 * pt))

        en = _clean_teaser_ellipsis(clip_words(_clean_text_for_display(it.get("headline_en", "")), 82))
        hi = _clean_teaser_ellipsis(clip_words(_hi_or_blank(it.get("headline_hi", "")), 75))
        row_bg = COLORS["white"] if i % 2 else HexColor("#F3F7FC")
        cell: List[Flowable] = [text_flowable(en, st_en, width=txt_w, bg=row_bg)]
        if hi:
            cell.append(text_flowable(hi, st_hi, width=txt_w, bg=row_bg))
        row = _row_table([Paragraph(f"Q{i}", st_num), cell], [num_w, PRINT_W - num_w], [
            ("BACKGROUND", (0, 0), (0, 0), COLORS["primary"]),
            ("BACKGROUND", (1, 0), (1, 0), COLORS["white"] if i % 2 else HexColor("#F3F7FC")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LINEBELOW", (0, 0), (-1, -1), 0.5, COLORS["border_light"]),
            ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
            ("LEFTPADDING", (0, 0), (0, 0), 2), ("LEFTPADDING", (1, 0), (1, 0), 7), ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ], min_h=row_min_h)
        out.append(LinkTo(row, f"u{i}", full_width=True))

    TOC_LINK_KEYS.update(f"u{i}" for i in range(1, len(units) + 1))
    out.append(PageBreak())
    return out
def _quick_bite_categories(content: Dict[str, Any]) -> List[Tuple[str, str]]:
    seen: List[Tuple[str, str]] = []
    for b in content.get("quick_bites") or []:
        if not isinstance(b, dict) or not _clean_text_for_display(b.get("en")):
            continue
        k = str(b.get("category_en") or "General")
        if k not in [x[0] for x in seen]:
            seen.append((k, _hi_or_blank(b.get("category_hi"))))
    return seen


def _previous_revision_story(content: Dict[str, Any]) -> List[Flowable]:
    """Previous Class Revision: 10-12 bilingual one-liners from the previous verified edition."""
    rev = [x for x in (content.get("previous_revision") or []) if isinstance(x, dict) and _clean_text_for_display(x.get("en"))][:12]
    if not rev:
        return []
    inner = PRINT_W - 20 * pt
    head_st = ParagraphStyle("PrevRevHead", parent=STYLES["oneliner_title"], textColor=COLORS["white"])
    band = Table(
        [
            [Paragraph("<b>PREVIOUS CLASS REVISION (QUICK RECALL)</b>", head_st)],
            [text_flowable("पिछली कक्षा का रिवीजन  •  महत्वपूर्ण बिंदु", ParagraphStyle(
                "PrevRevSub", parent=STYLES["cover_super"], textColor=COLORS["white"]), width=PRINT_W - 12, bg=COLORS["primary"])],
        ],
        colWidths=[PRINT_W],
    )
    band.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), COLORS["primary"]),
        ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("LEFTPADDING", (0, 0), (-1, -1), 8), ("RIGHTPADDING", (0, 0), (-1, -1), 8),
    ]))
    out: List[Flowable] = [Anchor("prev_rev", "Previous Class Revision | पिछली कक्षा का रिवीजन", 0), band, Spacer(PRINT_W, 6 * pt)]
    for idx, item in enumerate(rev, 1):
        en = _clean_text_for_display(item.get("en"))
        hi = _hi_or_blank(item.get("hi"))
        row_bg = COLORS["white"] if idx % 2 else COLORS["card_bg"]
        kids: List[Flowable] = [text_flowable(
            f"{idx}. {en}",
            STYLES["bullet_en"],
            width=inner,
            bg=row_bg,
            markup=f"<b>{idx}.</b> {highlight_markup(en)}",
        )]
        if hi:
            kids.append(Spacer(inner, 2 * pt))
            kids.append(text_flowable(hi, STYLES["hi_body"], width=inner, bg=row_bg, highlight=True))
        card = _row_table([kids], [PRINT_W], [
            ("BACKGROUND", (0, 0), (-1, -1), row_bg),
            ("BOX", (0, 0), (-1, -1), 0.5, COLORS["border_light"]),
            ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("LEFTPADDING", (0, 0), (-1, -1), 8), ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ])
        out.append(card)
        out.append(Spacer(PRINT_W, 3 * pt))
    out.append(Spacer(PRINT_W, 8 * pt))
    return out


def _homework_story(content: Dict[str, Any]) -> List[Flowable]:
    """2 unanswered bilingual practice tasks for student engagement (never matches MCQ_Q_RE)."""
    hw = [x for x in (content.get("homework_questions") or []) if isinstance(x, dict) and _clean_text_for_display(x.get("en"))][:2]
    if not hw:
        return []
    inner = PRINT_W - 20 * pt
    head_st = ParagraphStyle("HwHead", parent=STYLES["oneliner_title"], textColor=COLORS["white"])
    band = Table(
        [
            [Paragraph("<b>HOMEWORK PRACTICE TASKS (SELF-CHECK)</b>", head_st)],
            [text_flowable("दैनिक अभ्यास कार्य  •  कमेंट में उत्तर दें (@agriquizworld)", ParagraphStyle(
                "HwSub", parent=STYLES["cover_super"], textColor=COLORS["white"]), width=PRINT_W - 12, bg=HexColor("#92400E"))],
        ],
        colWidths=[PRINT_W],
    )
    band.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), HexColor("#92400E")),
        ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("LEFTPADDING", (0, 0), (-1, -1), 8), ("RIGHTPADDING", (0, 0), (-1, -1), 8),
    ]))
    out: List[Flowable] = [CondPageBreak(PAGE_H * 0.35), Anchor("homework", "Practice Tasks | दैनिक अभ्यास", 0), band, Spacer(PRINT_W, 6 * pt)]
    for idx, item in enumerate(hw, 1):
        en = _clean_text_for_display(item.get("en"))
        hi = _hi_or_blank(item.get("hi"))
        kids: List[Flowable] = [text_flowable(
            f"Practice Task {idx}: {en}",
            STYLES["ques_en"],
            width=inner,
            bg=COLORS["badge_bg"],
            markup=f"<b>Practice Task {idx}:</b> {_safe(en)}",
        )]
        if hi:
            kids.append(Spacer(inner, 2 * pt))
            kids.append(text_flowable(f"अभ्यास कार्य {idx}: {hi}", STYLES["ques_hi"], width=inner, bg=COLORS["badge_bg"]))
        box = Table([[kids]], colWidths=[PRINT_W])
        box.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), COLORS["badge_bg"]),
            ("BOX", (0, 0), (-1, -1), 0.75, COLORS["gold_accent"]),
            ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ("LEFTPADDING", (0, 0), (-1, -1), 10), ("RIGHTPADDING", (0, 0), (-1, -1), 10),
        ]))
        out.append(KeepTogether([box]))
        out.append(Spacer(PRINT_W, 5 * pt))
    return out


def _agri_corner_story(content: Dict[str, Any]) -> List[Flowable]:
    """'Agriculture Corner': farm-sector news for AGTA / IBPS AFO / ICAR / NABARD aspirants."""
    ac = content.get("agri_corner") or {}
    items = [x for x in (ac.get("items") or []) if isinstance(x, dict) and _clean_text_for_display(x.get("en"))]
    if not items:
        return []
    inner = PRINT_W - 24 * pt
    head_st = ParagraphStyle("AgriHead", parent=STYLES["oneliner_title"], textColor=COLORS["white"])
    band = Table([[Paragraph("<b>AGRICULTURE CORNER</b>", head_st)],
                  [text_flowable("कृषि एवं ग्रामीण विकास विशेष  •  UPSSSC AGTA | IBPS AFO | ICAR | NABARD | FCI", ParagraphStyle(
                      "AgriSub", parent=STYLES["cover_super"], textColor=COLORS["white"]), width=PRINT_W - 12, bg=AGRI_GREEN)]],
                 colWidths=[PRINT_W])
    band.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), AGRI_GREEN),
        ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    out: List[Flowable] = [CondPageBreak(PAGE_H * 0.45), Anchor("agri", "Agriculture Corner | कृषि कॉर्नर", 0), band,
                           Spacer(PRINT_W, 8 * pt)]
    num_st = ParagraphStyle("AgriEN", parent=STYLES["bullet_en"])
    for n, x in enumerate(items, 1):
        en = _clean_text_for_display(x.get("en"))
        kids: List[Flowable] = [text_flowable(
            f"{n}. {en}",
            num_st,
            width=inner,
            bg=AGRI_BG,
            markup=f'<font name="{FONT_BOLD}" color="#1B5E20">{n}.</font> {highlight_markup(en)}',
            highlight=True,
        )]
        hi = _hi_or_blank(x.get("hi"))
        if hi:
            kids.append(text_flowable(hi, STYLES["hi_body"], width=inner, bg=AGRI_BG, left_pad_mm=2.5, highlight=True))
        out.append(RoundedBox(kids, bg=AGRI_BG, border=AGRI_BORDER, radius=10 * pt, pad=10 * pt, gap=2 * pt))
        out.append(Spacer(PRINT_W, 6 * pt))
    gk = [g for g in (ac.get("static_gk") or []) if isinstance(g, dict) and _clean_text_for_display(g.get("en"))]
    if gk:
        kids = [text_flowable("Agri Static GK | कृषि स्थैतिक सामान्य ज्ञान", STYLES["box_title"], width=inner, bg=HexColor("#FFF7E0"))]
        for g in gk:
            kids.extend(bi_line(g.get("en"), g.get("hi"), STYLES["static_fact_en"], STYLES["hi_body"],
                                width=inner, bg=HexColor("#FFF7E0")))
        out.append(Spacer(PRINT_W, 4 * pt))
        out.append(RoundedBox(kids, bg=HexColor("#FFF7E0"), border=COLORS["gold_accent"], radius=10 * pt))
    return out



def _quick_bites_story(content: Dict[str, Any]) -> List[Flowable]:
    """'Quick Bites' section: short bilingual news grouped by exam category (content['quick_bites']),
    set as compact numbered table rows (EN line + Hindi line)."""
    bites = [b for b in (content.get("quick_bites") or []) if isinstance(b, dict) and _clean_text_for_display(b.get("en"))]
    if not bites:
        return []
    out: List[Flowable] = [CondPageBreak(PAGE_H * 0.45), Anchor("qb", "Quick Bites | क्विक बाइट्स", 0),
                           Paragraph("<b>QUICK BITES: Other Important News</b>", STYLES["oneliner_title"]),
                           text_flowable("क्विक बाइट्स: अन्य महत्वपूर्ण समाचार", STYLES["oneliner_title"]),
                           Spacer(PRINT_W, 8 * pt)]
    band_st = STYLES["qb_band"]
    txt_st = STYLES["qb_text"]
    num_st = ParagraphStyle("QBNum", parent=txt_st, fontName=FONT_BOLD, textColor=QUICK_BITE_BAND, alignment=TA_CENTER)
    num = 0
    order: List[str] = []
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for b in bites:
        k = str(b.get("category_en") or "General")
        if k not in groups:
            order.append(k)
        groups.setdefault(k, []).append(b)
    num_w = 38 * pt
    txt_w = PRINT_W - num_w - 14 * pt
    zebra = (COLORS["white"], HexColor("#F3F7FC"))
    for ci, k in enumerate(order):
        rows = groups[k]
        cat_hi = _hi_or_blank(rows[0].get("category_hi"))
        band_txt = f"{k}  |  {cat_hi}" if cat_hi else k
        band = Table([[text_flowable(band_txt, band_st, width=PRINT_W - 16 * pt, bg=QUICK_BITE_BAND,
                                     markup=f"<b>{_safe(k)}</b>")]], colWidths=[PRINT_W])
        band.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), QUICK_BITE_BAND),
            ("LEFTPADDING", (0, 0), (-1, -1), 8), ("RIGHTPADDING", (0, 0), (-1, -1), 8),
            ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        first = True
        for b in rows:
            num += 1
            bg = zebra[num % 2]
            en = _clean_text_for_display(b.get("en"))
            cell: List[Flowable] = [text_flowable(en, txt_st, width=txt_w, bg=bg, highlight=True)]
            hi = _hi_or_blank(b.get("hi"))
            if hi:
                cell.append(text_flowable(hi, txt_st, width=txt_w, bg=bg, highlight=True))
            row = Table([[Paragraph(str(num), num_st), cell]], colWidths=[num_w, PRINT_W - num_w])
            row.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), bg), ("BACKGROUND", (0, 0), (0, 0), HexColor("#E3EDFA")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"), ("LINEBELOW", (0, 0), (-1, -1), 0.4, COLORS["border_light"]),
                ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ("LEFTPADDING", (0, 0), (0, 0), 2), ("LEFTPADDING", (1, 0), (1, 0), 8), ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ]))
            if first:
                out.append(Spacer(PRINT_W, 6 * pt))
                out.append(KeepTogether([Anchor(f"qb{ci}", k, 1), band, row]))
                first = False
            else:
                out.append(row)
    return out


def _headline_box(title: str, rows: List[Tuple[str, str]]) -> Optional[RoundedBox]:
    rows = [(e, h) for e, h in rows if _clean_text_for_display(e)]
    if not rows:
        return None
    inner = PRINT_W - 24 * pt
    kids: List[Flowable] = [text_flowable(title, STYLES["box_title"], width=inner, bg=HEADLINE_BOX_BG,
                                          markup=f"<b>{_safe(title)}</b>")]
    for en, hi in rows:
        kids.extend(bi_line(en, hi, STYLES["box_text"], width=inner, bg=HEADLINE_BOX_BG))
    return RoundedBox(kids)


def _unit_theme(item: Dict[str, Any], mcq: Dict[str, Any]) -> str:
    theme = _clean_text_for_display((mcq or {}).get("theme") or item.get("theme") or item.get("category") or "")
    return theme or "National"


def _clean_one_liner_str(text: Any) -> str:
    s = _clean_text_for_display(text)
    if not s:
        return ""
    # Strip leading >>
    s = re.sub(r"^\s*>>\s*", "", s)
    # Strip (Key: ...)
    s = re.sub(r"\s*\(Key\s*:[^)]*\)", "", s, flags=re.I)
    # Strip generic boilerplate
    s = re.sub(r"\s*(?:encompasses|outlines its)\s+implementing\s+ministries.*", "", s, flags=re.I)
    return s.strip()


def _one_liner_for(item: Dict[str, Any], mcq: Dict[str, Any], content: Dict[str, Any]) -> Tuple[str, str]:
    headline_clean = _clean_one_liner_str(re.sub(r"^\s*(?:>>|>)\s*", "", item.get("headline_en", ""))).lower()
    
    # 1. Check explicit one_liner in mcq
    ol = (mcq or {}).get("one_liner") or {}
    if isinstance(ol, dict) and ol.get("en"):
        en_clean = _clean_one_liner_str(ol.get("en"))
        hi_clean = _clean_one_liner_str(ol.get("hi"))
        if en_clean and en_clean.lower() != headline_clean and len(en_clean) >= 25:
            return en_clean, hi_clean

    # 2. Check content-level one_liners
    for row in content.get("one_liners") or []:
        if isinstance(row, dict) and row.get("event_id") and row.get("event_id") == item.get("event_id"):
            en_clean = _clean_one_liner_str(row.get("text_en") or row.get("en", ""))
            hi_clean = _clean_one_liner_str(row.get("text_hi") or row.get("hi", ""))
            if en_clean and en_clean.lower() != headline_clean and len(en_clean) >= 25:
                return en_clean, hi_clean

    # 3. Derive rapid-revision point from summary/key points to avoid headline echo
    from pipeline.content import split_sentences
    from pipeline.content_sanitizer import repair_dangling_sentence

    summary_en = _clean_one_liner_str(item.get("summary_en", ""))
    summary_hi = _clean_one_liner_str(item.get("summary_hi", ""))
    if summary_en and summary_en.lower() != headline_clean and len(summary_en) >= 30:
        sents_en = [repair_dangling_sentence(s, drop_if_unrepairable=True) for s in split_sentences(summary_en)]
        sents_en = [s for s in sents_en if s and len(s) >= 20]
        first_s_en = (sents_en[0].rstrip(".") + ".") if sents_en else ""
        sents_hi = [
            repair_dangling_sentence(s.strip(), drop_if_unrepairable=True)
            for s in re.split(r"(?<=[।!?])\s+", summary_hi or "")
            if s.strip()
        ]
        sents_hi = [s for s in sents_hi if s]
        first_s_hi = (sents_hi[0].rstrip("।.") + "।") if sents_hi else repair_dangling_sentence(summary_hi, drop_if_unrepairable=True)
        if first_s_en and first_s_en.lower() != headline_clean:
            return first_s_en, first_s_hi

    kps_en = item.get("key_points_en") or []
    kps_hi = item.get("key_points_hi") or []
    if kps_en and len(kps_en[0]) >= 30 and kps_en[0].lower() != headline_clean:
        en_kp = repair_dangling_sentence(_clean_one_liner_str(kps_en[0]), drop_if_unrepairable=True)
        hi_kp = repair_dangling_sentence(_clean_one_liner_str(kps_hi[0] if kps_hi else ""), drop_if_unrepairable=True)
        if en_kp:
            return en_kp, hi_kp

    return (_clean_one_liner_str(item.get("headline_en", "")),
            repair_dangling_sentence(_clean_one_liner_str(item.get("headline_hi", "")), drop_if_unrepairable=False))


def _plan_headline_boxes(units, content) -> Dict[int, RoundedBox]:
    """Group today's units by theme; after the last unit of a theme with 2+ stories, place its box.

    Built from the edition's own verified stories.  The curated (dated) entries in
    pipeline.static_gk_db.RECENT_HEADLINES_BILINGUAL_DB are only used when
    ALP_PDF_STATIC_HEADLINE_BOXES=1, because they are not tied to this edition's window.
    """
    groups: Dict[str, List[int]] = {}
    for idx, (it, ms) in enumerate(units):
        groups.setdefault(_unit_theme(it, ms[0]).lower(), []).append(idx)
    boxes: Dict[int, RoundedBox] = {}
    for key, idxs in groups.items():
        theme = _unit_theme(units[idxs[0]][0], units[idxs[0]][1][0])
        box = None
        if len(idxs) >= 2:
            rows = [_one_liner_for(units[i][0], units[i][1][0], content) for i in idxs]
            box = _headline_box(f"Recent News Headlines Related to {theme} :", rows)
        elif PDF_STATIC_HEADLINE_BOXES:
            try:
                from pipeline.static_gk_db import lookup_recent_headlines_box
                it = units[idxs[0]][0]
                db = lookup_recent_headlines_box(str(it.get("headline_en", "")), str(it.get("category", "")))
                if db:
                    box = _headline_box(db.get("box_title", ""), [(h.get("en", ""), h.get("hi", "")) for h in db.get("headlines", [])])
            except Exception:
                box = None
        if box is not None:
            boxes[idxs[-1]] = box
    return boxes


def _bilingual_options(m: Dict[str, Any]) -> List[Tuple[str, str]]:
    """Five (en, hi) options.  Never pads with 'None of the above'."""
    out: List[Tuple[str, str]] = []
    raw = m.get("options_bi")
    if isinstance(raw, list) and raw and isinstance(raw[0], dict):
        out = [(_clean_text_for_display(o.get("en")), _hi_or_blank(o.get("hi"))) for o in raw]
    else:
        opts = m.get("options") or []
        his = m.get("options_hi") or []
        for i, o in enumerate(opts):
            if isinstance(o, dict):
                out.append((_clean_text_for_display(o.get("en")), _hi_or_blank(o.get("hi"))))
                continue
            raw_hi = his[i] if isinstance(his, (list, tuple)) and i < len(his) else ""
            if isinstance(raw_hi, dict):
                raw_hi = raw_hi.get("hi", "")
            en, hi = _clean_text_for_display(o), _clean_text_for_display(raw_hi)
            if not hi and " / " in en:
                left, right = en.split(" / ", 1)
                if DEVANAGARI_RE.search(right):
                    en, hi = left.strip(), right
            out.append((en, _hi_or_blank(hi)))
    return [(e, h) for e, h in out if e and not _NONE_OF_ABOVE_RE.search(e)][:5]


def _option_line(letter: str, en: str, hi: str) -> Flowable:
    if hi and _canon_cmp(hi) != _canon_cmp(en):
        return text_flowable(f"{letter}) {en} / {hi}", STYLES["option_text"], left_pad_mm=1.5)
    return text_flowable(f"{letter}) {en}", STYLES["option_text"], markup=f"<b>{letter})</b> {_safe(en)}")


def _canon_cmp(s: str) -> str:
    return re.sub(r"\s+", "", str(s or "")).lower()


def _pair_units(items: List[Dict[str, Any]], mcqs: List[Dict[str, Any]]) -> List[Tuple[Dict[str, Any], List[Dict[str, Any]]]]:
    """One unit per news item, carrying that item's own MCQs.

    MCQs are matched to items by ``event_id``; when MCQs carry no event ids
    they are paired one-to-one by position.  Items are never recycled (no
    modulo wrap-around), so a headline can never appear under another story's
    question, and an item with no MCQ is skipped.
    """
    items = [i for i in (items or []) if isinstance(i, dict)]
    mcqs = [m for m in (mcqs or []) if isinstance(m, dict) and m]
    by_event: Dict[str, List[Dict[str, Any]]] = {}
    for m in mcqs:
        ev = str(m.get("event_id") or "")
        if ev:
            by_event.setdefault(ev, []).append(m)
    units: List[Tuple[Dict[str, Any], List[Dict[str, Any]]]] = []
    if by_event:
        for it in items:
            ms = by_event.get(str(it.get("event_id") or ""))
            if ms:
                units.append((it, ms))
    else:
        for it, m in zip(items, mcqs):
            units.append((it, [m]))
    return units


def _format_display_date(date_str: str | None) -> str:
    if not date_str:
        return datetime.now().strftime("%d %B %Y")
    clean = str(date_str).replace("daily_", "").replace("weekly_", "").replace("monthly_", "").strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d %B %Y"):
        try:
            dt = datetime.strptime(clean, fmt)
            return dt.strftime("%d %B %Y").lstrip("0")
        except ValueError:
            continue
    return clean



def _png_indexed_parts(img, colors: int):
    """Quantize to a small palette and return (PLTE rgb bytes, IDAT zlib stream, bit depth)."""
    import struct
    q = img.convert("RGB").quantize(colors=colors, method=PILImage.Quantize.MEDIANCUT, dither=PILImage.Dither.NONE)
    bits = 4 if colors <= 16 else 8
    b = io.BytesIO()
    q.save(b, format="PNG", optimize=True, bits=bits)
    data = b.getvalue()
    pos, plte, idat, depth = 8, b"", b"", 8
    while pos < len(data):
        ln = struct.unpack(">I", data[pos:pos + 4])[0]
        typ = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + ln]
        if typ == b"IHDR":
            depth = body[8]
        elif typ == b"PLTE":
            plte = body
        elif typ == b"IDAT":
            idat += body
        pos += 12 + ln
    if not plte or not idat:
        return None
    return plte, idat, depth


def compact_pdf_images(path: str, colors: int = 16):
    """Re-encode the shaped-Hindi raster images as small indexed-colour PNG streams.

    Text images hold 1-2 ink colours on one background, so a 16-colour palette is
    visually lossless while cutting the file size several-fold (mobile/Telegram).
    """
    import fitz  # PyMuPDF
    before = os.path.getsize(path)
    doc = fitz.open(path)
    for xref in range(1, doc.xref_length()):
        try:
            if doc.xref_get_key(xref, "Subtype")[1] != "/Image":
                continue
            if doc.xref_get_key(xref, "SMask")[0] != "null":
                continue  # keep alpha images (logos) untouched
            if doc.xref_get_key(xref, "ColorSpace")[1] != "/DeviceRGB":
                continue
            if "DCTDecode" in doc.xref_get_key(xref, "Filter")[1]:
                continue  # JPEG news photos: already compressed, must keep full colour
            pix = fitz.Pixmap(doc, xref)
            if pix.n != 3 or pix.width < 50:
                continue
            img = PILImage.frombytes("RGB", (pix.width, pix.height), pix.samples)
            parts = _png_indexed_parts(img, colors)
            if not parts:
                continue
            plte, idat, depth = parts
            if len(idat) >= len(doc.xref_stream_raw(xref) or b""):
                continue
            ncol = len(plte) // 3
            doc.update_stream(xref, idat, compress=False)
            doc.xref_set_key(xref, "Filter", "/FlateDecode")
            doc.xref_set_key(xref, "BitsPerComponent", str(depth))
            doc.xref_set_key(xref, "ColorSpace", f"[/Indexed /DeviceRGB {ncol - 1} <{plte.hex()}>]")
            doc.xref_set_key(xref, "DecodeParms",
                             f"<</Predictor 15 /Colors 1 /BitsPerComponent {depth} /Columns {pix.width}>>")
        except Exception as exc:  # pragma: no cover - optimisation only
            print("compact skip", xref, exc)
            continue
    tmp = path + ".tmp"
    doc.save(tmp, garbage=3, deflate=True)
    doc.close()
    os.replace(tmp, path)
    return before, os.path.getsize(path)


def _pdf_page_count(path: str) -> int:
    try:
        import fitz  # PyMuPDF
        with fitz.open(path) as d:
            return d.page_count
    except Exception as fitz_exc:
        try:
            from pypdf import PdfReader
            return len(PdfReader(path).pages)
        except Exception as pypdf_exc:
            logger.warning(
                "Unable to count PDF pages for %s (fitz=%s; pypdf=%s); returning 0.",
                path,
                fitz_exc,
                pypdf_exc,
            )
            return 0


# =========================================================================
# MAGAZINE COVER (v5)
# -------------------------------------------------------------------------
# Masthead + date/edition line, the top story's photo as hero (typographic
# hero when no photo), 3-5 bilingual cover lines linked to their stories, an
# "Inside" strip linked to the sections, and the channel handles.  Drawn in
# absolute page coordinates by one flowable that fills page 1; if anything
# fails the canvas falls back to the classic branded cover.
# =========================================================================
COVER_NAVY = COLORS["primary"]
COVER_RED = HexColor("#B45309")
COVER_INK = COLORS["dark_text"]
COVER_MUTED = COLORS["muted_text"]
COVER_MARGIN = 28 * pt


def _cover_photo_reader(path: str, box_w: float, box_h: float):
    """Centre-crop the photo to the hero box aspect ratio; returns an ImageReader (or None)."""
    try:
        from reportlab.lib.utils import ImageReader
        with PILImage.open(path) as im:
            im = im.convert("RGB")
            iw, ih = im.size
            target = box_w / float(box_h)
            if iw / float(ih) > target:      # too wide -> crop sides
                nw = int(ih * target)
                x0 = (iw - nw) // 2
                im = im.crop((x0, 0, x0 + nw, ih))
            else:                            # too tall -> crop top/bottom (keep upper part: faces)
                nh = int(iw / target)
                y0 = max(0, (ih - nh) // 3)
                im = im.crop((0, y0, iw, y0 + nh))
            max_w = 1400
            if im.size[0] > max_w:
                im = im.resize((max_w, int(max_w / target)), PILImage.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=82, optimize=True)
            buf.seek(0)
            return ImageReader(buf)
    except Exception:
        return None
_TEASER_DANGLING_TAIL_RE = re.compile(
    r"(?:^|[ \t]+)(?:के[ \t]+लिए|में|को|और|का|की|के|से|पर)[ \t]*$"
)
_TEASER_RUPEE_TAIL_RE = re.compile(
    r"(?:^|[ \t]+)(?:(?:लगभग|करीब)[ \t]+)?(?:[\d,]+(?:\.\d+)?[ \t]*(?:सौ|हजार|हज़ार|लाख|करोड़|अरब|खरब|मिलियन|बिलियन|ट्रिलियन)?[ \t]*)?रुपये?[ \t]*$"
)


def _clean_teaser_ellipsis(t: str) -> str:
    """Avoid terminating cover/TOC/gallery teasers right after a dangling postposition/rupee stub + ellipsis."""
    if not t or not t.endswith("…"):
        return t
    body = t[:-1].rstrip(" ,;:-")
    while body:
        if _TEASER_DANGLING_TAIL_RE.search(body):
            nxt = _TEASER_DANGLING_TAIL_RE.sub("", body).rstrip(" ,;:-")
        elif _TEASER_RUPEE_TAIL_RE.search(body):
            nxt = _TEASER_RUPEE_TAIL_RE.sub("", body).rstrip(" ,;:-")
        else:
            break
        if not nxt or nxt == body or len(nxt) < 15:
            break
        body = nxt
    return body + "…"


def _short_text(t: str, n: int) -> str:
    t = _clean_text_for_display(t)
    clipped = t if len(t) <= n else t[:n].rsplit(" ", 1)[0].rstrip(",;:-") + "…"
    return _clean_teaser_ellipsis(clipped)


class MagazineCover(Flowable):
    """Full-page magazine cover drawn on page 1 (see module comment above)."""

    def __init__(self, units, content: Dict[str, Any], date_display: str, sections: List[Tuple[str, str]]):
        super().__init__()
        self.units, self.content, self.date_display, self.sections = units, content, date_display, sections

    def wrap(self, availWidth, availHeight):
        self.width, self.height = availWidth, availHeight
        return availWidth, availHeight

    # -- helpers ----------------------------------------------------------
    def _para(self, text, style, x, y_top, w, link=None, max_h=None):
        """Draw a paragraph/Hindi block with its TOP at y_top; returns its height."""
        f = text if isinstance(text, Flowable) else Paragraph(text, style)
        _w, h = f.wrapOn(self.canv, w, max_h or PAGE_H)
        f.drawOn(self.canv, x, y_top - h)
        if link:
            goto_link(self.canv, link, x, y_top - h, x + w, y_top)
        return h

    def draw(self):
        c = self.canv
        x0, y0 = c.absolutePosition(0, 0)
        c.saveState()
        c.translate(-x0, -y0)  # draw in page coordinates
        try:
            self._draw_cover(c)
            c._magazine_cover = True
        except Exception as exc:  # fail-soft: the classic cover is painted over it in save()
            sys.stderr.write(f"[generate_pdf] magazine cover failed, using classic cover: {exc}\n")
        finally:
            c.restoreState()

    def _draw_cover(self, c):
        W, H, M = PAGE_W, PAGE_H, COVER_MARGIN
        inner_w = W - 2 * M
        units = self.units
        # Background + top rule
        c.setFillColor(COLORS["white"]); c.rect(0, 0, W, H, stroke=0, fill=1)
        c.setFillColor(COVER_RED); c.rect(0, H - 7, W, 7, stroke=0, fill=1)

        # ---- Masthead ----------------------------------------------------
        c.setFillColor(COVER_RED); c.setFont(FONT_BOLD, FS_CHROME)
        c.drawString(M, H - 30, "AGRI LEARNING POINT")
        c.setFillColor(COVER_NAVY); c.setFont(FONT_BOLD, 8.5)
        c.drawString(M + c.stringWidth("AGRI LEARNING POINT", FONT_BOLD, FS_CHROME) + 8, H - 30, "•  BY SATYAM SIR & TEAM")
        c.setFillColor(COVER_MUTED); c.setFont(FONT_SEMI, FS_FOOTER)
        c.drawRightString(W - M, H - 30, "DAILY EDITION  •  BILINGUAL (HINDI + ENGLISH)")
        c.setFillColor(COVER_NAVY); c.setFont(FONT_BOLD, FS_MAIN_TITLE)
        c.drawString(M - 1, H - 64, "CURRENT AFFAIRS")
        # date block (right)
        try:
            dt = datetime.strptime(self.date_display, "%d %B %Y")
            weekday = dt.strftime("%A").upper()
        except Exception:
            weekday = "DAILY"
        c.setFillColor(COVER_RED); c.setFont(FONT_BOLD, FS_FOOTER)
        c.drawRightString(W - M, H - 48, weekday)
        c.setFillColor(COVER_NAVY); c.setFont(FONT_BOLD, 15.5)
        c.drawRightString(W - M, H - 66, self.date_display.strip())
        c.setStrokeColor(COVER_NAVY); c.setLineWidth(2.4); c.line(M, H - 78, W - M, H - 78)
        c.setStrokeColor(HexColor("#EAB308")); c.setLineWidth(1.2); c.line(M, H - 82, W - M, H - 82)
        c.setFillColor(COVER_MUTED); c.setFont(FONT_SEMI, FS_FOOTER)
        left_sub = "UNIVERSAL EXAM EDITION"
        n_q = sum(len(ms) for _it, ms in units)
        right_sub = f"UPSC • PCS • SSC • Banking • Railway • UPSSSC • FCI • NABARD • ICAR  •  {len(units)} stories  •  {n_q} MCQs"
        if c.stringWidth(left_sub, FONT_SEMI, FS_FOOTER) + 16 + c.stringWidth(right_sub, FONT_SEMI, FS_FOOTER) > inner_w:
            right_sub = f"UPSC • PCS • SSC • Banking • Railway • Agri Exams  •  {len(units)} stories  •  {n_q} MCQs"
        c.drawString(M, H - 96, left_sub)
        c.drawRightString(W - M, H - 96, right_sub)

        # ---- Hero (top story) -----------------------------------------------
        hero_idx = 0
        for i, (it, _ms) in enumerate(units[:4]):
            if _real_photo_path(it):
                hero_idx = i
                break
        hero_it = units[hero_idx][0] if units else {}
        # The photo-less page-cap fallback (no inline photos, no gallery) drops the cover photo too.
        photo = _real_photo_path(hero_it) if units and (PDF_INLINE_PHOTOS or PDF_PHOTO_GALLERY) else ""
        top = H - 106
        hero_key = f"u{hero_idx + 1}" if units else "contents"
        if photo:
            ph_h = 200 * pt
            reader = _cover_photo_reader(photo, inner_w, ph_h)
        else:
            reader, ph_h = None, 0
        if reader is not None:
            c.saveState()
            path = c.beginPath(); path.roundRect(M, top - ph_h, inner_w, ph_h, 10)
            c.clipPath(path, stroke=0, fill=0)
            c.drawImage(reader, M, top - ph_h, inner_w, ph_h)
            c.restoreState()
            credit = _photo_credit(hero_it)
            if credit:
                c.setFont(FONT_REGULAR, FS_FOOTER); c.setFillColor(COLORS["white"])
                credit = _short_text(credit, 46)
                cw = c.stringWidth(credit, FONT_REGULAR, FS_FOOTER) + 10
                c.setFillAlpha(0.55); c.setFillColor(HexColor("#000000"))
                c.roundRect(W - M - cw - 6, top - ph_h + 6, cw, 14, 4, stroke=0, fill=1)
                c.setFillAlpha(1); c.setFillColor(COLORS["white"])
                c.drawRightString(W - M - 11, top - ph_h + 10, credit)
            band_top = top - ph_h + 10   # navy band overlaps the photo's rounded bottom
        else:
            band_top = top
        # TOP STORY band
        en = _short_text(hero_it.get("headline_en", "") if units else "Today's exam-focused current affairs", 130)
        hi = _short_text(_hi_or_blank(hero_it.get("headline_hi", "")) if units else "", 120)
        head_st = ParagraphStyle("CoverHero", parent=STYLES["oneliner_title"], textColor=COLORS["white"],
                                 alignment=TA_LEFT, fontSize=FS_QUESTION, leading=_lead(FS_QUESTION, 1.2))
        hi_st = ParagraphStyle("CoverHeroHI", parent=STYLES["hi_body"], textColor=HexColor("#ECFDF5"),
                               fontSize=FS_BODY, fontName=FONT_SEMI)
        pad = 14
        tw = inner_w - 2 * pad
        p_en = text_flowable(en, head_st, width=tw, bg=COVER_NAVY, markup=f"<b>{_safe(en)}</b>")
        _w, h_en = p_en.wrapOn(c, tw, 200)
        f_hi = text_flowable(hi, hi_st, width=tw, bg=COVER_NAVY) if hi else None
        h_hi = f_hi.wrapOn(c, tw, 200)[1] if f_hi else 0
        kicker_h = 20
        band_h = pad + kicker_h + h_en + (6 + h_hi if f_hi else 0) + pad
        if reader is None:
            band_h = max(band_h, 150)
        c.setFillColor(COVER_NAVY)
        c.roundRect(M, band_top - band_h, inner_w, band_h, 10, stroke=0, fill=1)
        if reader is not None:  # square off the join with the photo
            c.rect(M, band_top - 12, inner_w, 12, stroke=0, fill=1)
        y = band_top - pad
        c.setFillColor(COVER_RED); c.roundRect(M + pad, y - 15, 74, 15, 3, stroke=0, fill=1)
        c.setFillColor(COLORS["white"]); c.setFont(FONT_BOLD, FS_FOOTER)
        c.drawCentredString(M + pad + 37, y - 11, "TOP STORY")
        cat = _clean_text_for_display(str(hero_it.get("category") or "")).upper() if units else ""
        if cat:
            c.setFillColor(HexColor("#FDE68A")); c.drawString(M + pad + 84, y - 11, cat)
        y -= kicker_h
        p_en.drawOn(c, M + pad, y - h_en)
        y -= h_en
        if f_hi:
            y -= 6
            f_hi.drawOn(c, M + pad, y - h_hi)
            y -= h_hi
        hero_bottom = band_top - band_h
        goto_link(c, hero_key, M, hero_bottom, W - M, top)

        # ---- Cover lines (teasers) ----------------------------------------------
        y = hero_bottom - 14
        c.setFillColor(COVER_RED); c.setFont(FONT_BOLD, FS_CHROME)
        c.drawString(M, y - 10, "ALSO IN THIS EDITION")
        lab_w = c.stringWidth("ALSO IN THIS EDITION", FONT_BOLD, FS_CHROME)
        c.setStrokeColor(HexColor("#E2E8F0")); c.setLineWidth(0.8)
        c.line(M + lab_w + 10, y - 7, W - M, y - 7)
        y -= 20
        floor_y = 158 if self.sections else 120
        max_lines = 5 if reader is None else 4
        tease_en = ParagraphStyle("CoverTeaseEN", parent=STYLES["topic_headline"], textColor=COVER_INK,
                                  fontName=FONT_SEMI, fontSize=FS_BODY, leading=_lead(FS_BODY, 1.25))
        tease_hi = ParagraphStyle("CoverTeaseHI", parent=STYLES["hi_body"], textColor=COVER_MUTED)
        shown = 0
        for i, (it, _ms) in enumerate(units):
            if i == hero_idx or shown >= max_lines:
                continue
            en_t = _short_text(it.get("headline_en", ""), 92)
            hi_t = _short_text(_hi_or_blank(it.get("headline_hi", "")), 88)
            num_x = M + 13
            tw2 = inner_w - 36
            p = text_flowable(en_t, tease_en, width=tw2)
            _w, h1 = p.wrapOn(c, tw2, 100)
            fh = text_flowable(hi_t, tease_hi, width=tw2) if hi_t else None
            h2 = fh.wrapOn(c, tw2, 100)[1] if fh else 0
            block = max(h1 + h2 + 4, MIN_TAP_PT)
            if y - block < floor_y:
                break
            c.setFillColor(COVER_NAVY); c.circle(num_x, y - 10, 10, stroke=0, fill=1)
            c.setFillColor(COLORS["white"]); c.setFont(FONT_BOLD, FS_CHROME)
            c.drawCentredString(num_x, y - 13.5, str(shown + 2))  # hero = 1, teasers 2, 3, 4 (not story index 1, 3, 4)
            p.drawOn(c, M + 34, y - h1)
            if fh:
                fh.drawOn(c, M + 34, y - h1 - 2 - h2)
            goto_link(c, f"u{i + 1}", M, y - block, W - M, y + 2)
            y -= block + 9
            shown += 1

        # ---- Inside strip --------------------------------------------------------
        if self.sections:
            sy = 112
            c.setFillColor(HexColor("#F1F5F9")); c.roundRect(M, sy, inner_w, 38, 8, stroke=0, fill=1)
            c.setFillColor(COVER_RED); c.setFont(FONT_BOLD, FS_CHROME)
            c.drawString(M + 10, sy + 15, "INSIDE")
            x = M + 10 + c.stringWidth("INSIDE", FONT_BOLD, FS_CHROME) + 10
            c.setFont(FONT_SEMI, FS_CHROME)
            for label, key in self.sections:
                pw = c.stringWidth(label, FONT_SEMI, FS_CHROME) + 16
                if x + pw > W - M - 6:
                    break
                c.setFillColor(COVER_NAVY); c.roundRect(x, sy + 7, pw, 24, 12, stroke=0, fill=1)
                c.setFillColor(COLORS["white"]); c.drawCentredString(x + pw / 2, sy + 15.5, label)
                goto_link(c, key, x - 2, sy + 2, x + pw + 2, sy + 36)
                x += pw + 6

        # ---- Channels + footer band ---------------------------------------------
        pills = (("YouTube: Agri Learning Point", LINK_YOUTUBE), ("Telegram: @agrilearningpoint", LINK_TELEGRAM),
                 ("Daily Quiz: @agriquizworld", LINK_TELEGRAM_QUIZ))
        c.setFont(FONT_BOLD, FS_CHROME)
        widths = [c.stringWidth(l, FONT_BOLD, FS_CHROME) + 22 for l, _u in pills]
        gap = 8
        x = (W - (sum(widths) + gap * (len(widths) - 1))) / 2
        for (label, url), pw in zip(pills, widths):
            c.setFillColor(HexColor("#ECFDF5")); c.roundRect(x, 64, pw, 32, 16, stroke=0, fill=1)
            c.setFillColor(COVER_NAVY); c.drawCentredString(x + pw / 2, 76.5, label)
            c.linkURL(url, (x, 64, x + pw, 96), relative=1)
            x += pw + gap
        c.setFillColor(COVER_NAVY); c.rect(0, 0, W, 40, stroke=0, fill=1)
        c.setFillColor(COLORS["white"]); c.setFont(FONT_SEMI, FS_FOOTER)
        c.drawCentredString(W / 2, 22, "Agri Learning Point  •  BY SATYAM SIR & TEAM  •  "
                                        "Verified from PIB, ministries, RBI, ISRO, IMD & national dailies")
        c.setFillColor(HexColor("#FDE68A"))
        c.drawCentredString(W / 2, 9, "Tap any headline to jump to the story  •  INDEX button on every page")


# --- MAIN PDF GENERATION ENGINE ---
def generate_pdf(
    content: Dict[str, Any],
    mcqs: List[Dict[str, Any]],
    output_path: Optional[str] = None,
    date_str: Optional[str] = None,
    **kwargs: Any,
) -> str:
    """Generate the PDF; optional sections never push it past the QA page ceiling.

    When the edition exceeds PDF_QA_MAX_PAGES it is rebuilt with fewer Quick Bites
    (round-robin per category, down to none), then with the gallery only, then
    without photos.  The MCQ units themselves are never cut."""
    global PDF_INLINE_PHOTOS, PDF_PHOTO_GALLERY
    if str((content.get("job") or {}).get("type") or "").lower() in ("weekly", "monthly"):
        # Weekly/monthly editions have their own layouts built from the daily editions.
        from src.period_pdf import generate_period_pdf
        return generate_period_pdf(content, mcqs, output_path=output_path, date_str=date_str)
    path = _generate_pdf_once(content, mcqs, output_path, date_str, **kwargs)
    try:
        max_pages = int(os.getenv("PDF_QA_MAX_PAGES", "45"))
    except ValueError:
        max_pages = 45
    if _pdf_page_count(path) <= max_pages:
        return path
    # 1) Over the cap: trim Quick Bites first (best items per category are kept) ...
    bites = [b for b in (content.get("quick_bites") or []) if isinstance(b, dict)]
    work = content
    first = True
    while bites and _pdf_page_count(path) > max_pages:
        if first:
            # Jump straight to an estimate (~8 bites a page) to save rebuilds.
            over = _pdf_page_count(path) - max_pages
            keep = max(0, len(bites) - (over + 1) * 8)
            first = False
        else:
            keep = int(len(bites) * 0.7) if len(bites) > 12 else 0
        trimmed = _trim_bites(bites, min(keep, len(bites) - 1))
        if len(trimmed) >= len(bites):  # never loop without progress
            trimmed = []
        bites = trimmed
        work = dict(content, quick_bites=bites)
        path = _generate_pdf_once(work, mcqs, output_path, date_str, **kwargs)
    if _pdf_page_count(path) <= max_pages:
        return path
    # 2) ... then photos: gallery only, then none (the MCQ text content is never cut).
    has_photos = any(_photo_path(it) for it in (content.get("items") or []) if isinstance(it, dict))
    if not has_photos:
        return path
    saved = (PDF_INLINE_PHOTOS, PDF_PHOTO_GALLERY)
    try:
        for inline, gallery in ((False, saved[1]), (False, False)):
            if (inline, gallery) == saved:
                continue
            PDF_INLINE_PHOTOS, PDF_PHOTO_GALLERY = inline, gallery
            path = _generate_pdf_once(work, mcqs, output_path, date_str, **kwargs)
            if _pdf_page_count(path) <= max_pages:
                break
    finally:
        PDF_INLINE_PHOTOS, PDF_PHOTO_GALLERY = saved
    return path


def _trim_bites(bites: List[Dict[str, Any]], keep: int) -> List[Dict[str, Any]]:
    """Keep *keep* bites, taking round-robin from each category (earliest = best first)."""
    if keep <= 0:
        return []
    by_cat: Dict[str, List[int]] = {}
    for i, b in enumerate(bites):
        by_cat.setdefault(str(b.get("category_en")), []).append(i)
    kept: List[int] = []
    queues = {k: list(v) for k, v in by_cat.items()}
    while len(kept) < keep and any(queues.values()):
        for k in list(queues):
            if queues[k] and len(kept) < keep:
                kept.append(queues[k].pop(0))
    keep_idx = set(kept)
    return [b for i, b in enumerate(bites) if i in keep_idx]


def _generate_pdf_once(
    content: Dict[str, Any],
    mcqs: List[Dict[str, Any]],
    output_path: Optional[str] = None,
    date_str: Optional[str] = None,
    **kwargs: Any,
) -> str:
    """Generate professional Exam Genius-grade Current Affairs PDF."""
    items = content.get("items") or []
    if not items:
        raise ValueError("Empty edition: Refusing to generate PDF with zero items.")

    job_info = content.get("job") or {}
    if date_str:
        date_display = _format_display_date(date_str)
    else:
        date_display = job_info.get("date_display") or datetime.now().strftime("%d %B %Y")
    job_id = job_info.get("id") or f"daily_{datetime.now().strftime('%Y-%m-%d')}"

    if output_path is None:
        output_path = os.path.join(OUTPUT_DIR, f"{job_id}.pdf")
    doc = SimpleDocTemplate(
        output_path,
        pagesize=resolve_pagesize(PDF_PAGE_SIZE),
        # The platypus Frame adds 6pt padding on each side; 30pt margins give a
        # usable width of exactly PRINT_W at x=36pt, so Paragraphs, tables and
        # shaped-Hindi images all start on the same left edge.
        leftMargin=30 * pt,
        rightMargin=30 * pt,
        topMargin=62 * pt,     # clears the 50pt running-header band (index title was clipped)
        bottomMargin=44 * pt,  # clears the 34pt footer band
        title=f"Agri Learning Point — Current Affairs ({date_display})",
        author="Agri Learning Point — By Satyam Sir & Team",
        subject=f"Daily Bilingual Current Affairs (All Competitive Exams) — {date_display}",
        creator="Agri Learning Point Publishing Engine",
        keywords=["Current Affairs", "UPSC", "State PCS", "SSC", "Banking", "Railway", "NABARD", "AGTA", "AFO", "Hindi", "English"],
    )

    story: List[Flowable] = []

    # =========================================================================
    # PAGE 1: EXAM GENIUS STYLE COVER PAGE
    # =========================================================================
    units = _pair_units(items, mcqs)
    sections: List[Tuple[str, str]] = [(f"MCQs ({sum(len(ms) for _i, ms in units)})", "mcq" if PDF_SHOW_TOC else "u1")]
    if content.get("previous_revision"):
        sections.insert(0, ("Revision", "prev_rev"))
    if PDF_PHOTO_GALLERY and sum(1 for it, _m in units if _real_photo_path(it)) >= PDF_GALLERY_MIN:
        sections.append(("News in Pictures", "pics"))
    if (content.get("agri_corner") or {}).get("items"):
        sections.append(("Agriculture Corner", "agri"))
    n_qb = len([b for b in (content.get("quick_bites") or []) if isinstance(b, dict) and b.get("en")])
    if n_qb:
        sections.append((f"Quick Bites ({n_qb})", "qb"))
    if content.get("homework_questions"):
        sections.append(("Practice", "homework"))
    sections.append(("One-Liners", "ol_en"))
    COVER_LINK_KEYS.clear()
    COVER_LINK_KEYS.update(k for _l, k in sections)
    COVER_LINK_KEYS.update(f"u{i}" for i in range(1, len(units) + 1))
    story.append(MagazineCover(units, content, date_display, sections))
    story.append(PageBreak())

    # =========================================================================
    # CLICKABLE CONTENTS (replaces the old static index table; ALP_PDF_TOC=0 disables)
    # =========================================================================
    if PDF_SHOW_TOC:
        story.extend(_toc_story(units, content, date_display))
        story.extend(_previous_revision_story(content))
        story.append(Anchor("mcq", "MCQ Topics | MCQ विषय", 0))
    else:
        story.extend(_previous_revision_story(content))
    try:
        story.extend(_news_in_pictures_story(units))
    except Exception:
        pass  # photos are optional; never fail the edition on them

    # =========================================================================
    # MCQ UNITS: Ques / प्रश्न, 5 bilingual options, answer, explanation, Static GK
    # =========================================================================
    q_counter = 0
    answer_key: List[Tuple[int, str, Dict[str, Any]]] = []
    boxes = _plan_headline_boxes(units, content)
    card_bg = COLORS["card_bg"]
    seen_edition_gk: List[str] = []

    for u_idx, (it, unit_mcqs) in enumerate(units):
        if u_idx > 0:
            from reportlab.platypus import CondPageBreak
            story.append(CondPageBreak(160 * pt))

        cat = str(it.get("category", "National")).upper()
        subcat = _clean_text_for_display(it.get("subcategory") or "")
        cat_accent_map = {
            "AGRICULTURE": HexColor("#1B5E20"),
            "BANKING & FINANCE": HexColor("#1E3A8A"),
            "ECONOMY": HexColor("#0F766E"),
            "GOVERNMENT SCHEMES": HexColor("#92400E"),
            "INTERNATIONAL": HexColor("#4C1D95"),
            "SCIENCE & TECHNOLOGY": HexColor("#0369A1"),
            "ENVIRONMENT": HexColor("#15803D"),
            "AWARDS & HONOURS": HexColor("#B45309"),
            "SPORTS": HexColor("#991B1B"),
        }
        cat_accent = cat_accent_map.get(cat, COLORS["badge_text"])
        headline_en = _clean_text_for_display(it.get("headline_en", ""))
        static_pairs = _extract_static_gk_pairs(it, unit_mcqs[0], seen_edition_facts=seen_edition_gk)

        # Unit header: small category tag (with subcategory if informative), then headline.
        tag_label = f"{cat}   •   {subcat.upper()}" if (subcat and subcat.lower() != cat.lower()) else cat
        pill_w = PRINT_W - 15 * pt
        pill = Table([
            [text_flowable(
                f"{tag_label}   •   STORY {u_idx + 1} OF {len(units)}",
                STYLES["section_tag"],
                width=pill_w,
                bg=COLORS["badge_bg"],
                markup=f"<b>{_safe(tag_label)}</b>   •   STORY {u_idx + 1} OF {len(units)}",
            )],
            [text_flowable(
                headline_en,
                STYLES["topic_headline"],
                width=pill_w,
                bg=COLORS["badge_bg"],
                markup=f"<b>{_safe(headline_en)}</b>",
            )],
        ], colWidths=[PRINT_W])
        pill.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), COLORS["badge_bg"]),
            ("LINEBEFORE", (0, 0), (0, -1), 3.5, cat_accent),
            ("TOPPADDING", (0, 0), (-1, -1), 2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
            ("LEFTPADDING", (0, 0), (-1, -1), 9),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ]))
        first_in_unit = True
        unit_anchor = Anchor(f"u{u_idx + 1}", f"Q{u_idx + 1}. {clip_words(headline_en, 70)}", 1 if PDF_SHOW_TOC else 0)

        for m in unit_mcqs:
            q_en = _clean_text_for_display(m.get("question_en", ""))
            if not q_en:
                continue  # never invent a question stem for an MCQ without one
            q_counter += 1
            q_idx = q_counter

            if not first_in_unit:
                story.append(Spacer(PRINT_W, 8 * pt))
            if first_in_unit:
                src_dict = it.get("source") if isinstance(it.get("source"), dict) else {}
                src_name = _clean_text_for_display(src_dict.get("name") or it.get("source_name") or "")
                pub_date = _clean_text_for_display(it.get("published_at") or it.get("date") or "")
                if pub_date and len(pub_date) >= 10:
                    pub_date = pub_date[:10]
                src_line = f"Source: {src_name}" + (f"  •  {pub_date}" if pub_date else "") if src_name else ""
                
                header_elements: List[Flowable] = [unit_anchor, pill]
                if src_line:
                    header_elements.append(Spacer(PRINT_W, 2 * pt))
                    header_elements.append(text_flowable(src_line, STYLES["caption"], markup=f"<i>{_safe(src_line)}</i>"))
                header_elements.append(Spacer(PRINT_W, 4 * pt))
                header_elements += _unit_photo_block(it)
            else:
                header_elements = []

            # Keep headline + question stem together, and options + answer together cleanly
            ques_stem: List[Flowable] = []
            ques_stem.append(text_flowable(f"Q{q_idx}. {q_en}", STYLES["ques_en"], markup=f"<b>Q{q_idx}.</b> {_safe(q_en)}"))
            q_hi = _hi_or_blank(m.get("question_hi", ""))
            if q_hi:
                ques_stem.append(Spacer(PRINT_W, 1.5 * pt))
                ques_stem.append(text_flowable(f"प्रश्न {q_idx}: {q_hi}", STYLES["ques_hi"]))
            ques_stem.append(Spacer(PRINT_W, 2 * pt))

            ques_opts: List[Flowable] = []
            options = _bilingual_options(m)
            for ltr, (o_en, o_hi) in zip(_LETTERS, options):
                ques_opts.append(_option_line(ltr, o_en, o_hi))
                ques_opts.append(Spacer(PRINT_W, 1.5 * pt))
            ques_opts.append(Spacer(PRINT_W, 4 * pt))

            correct_ltr = str(m.get("correct") or "").strip().upper()
            if correct_ltr not in _LETTERS[:len(options)]:
                correct_ltr = "A"
            ans = Table([[Paragraph(f"<b>Answer: Option {correct_ltr}</b>", STYLES["answer_text"])]], colWidths=[PRINT_W])
            ans.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), COLORS["light_green_bg"]),
                ("BOX", (0, 0), (-1, -1), 1, COLORS["border_green"]),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]))
            ques_opts.append(ans)
            if first_in_unit and header_elements:
                # Never orphan a story headline without its question stem, and keep
                # options/answer in their own KeepTogether so half-full Static GK pages
                # accept the next story's headline + question cleanly below them.
                try:
                    comb_h = sum(f.wrap(PRINT_W, PAGE_H)[1] for f in (header_elements + ques_stem + ques_opts))
                    stem_h = sum(f.wrap(PRINT_W, PAGE_H)[1] for f in (header_elements + ques_stem))
                except Exception:
                    comb_h = stem_h = PAGE_H
                if comb_h <= PAGE_H * 0.42:
                    story.append(KeepTogether(header_elements + ques_stem + ques_opts))
                elif stem_h <= PAGE_H * 0.36:
                    story.append(KeepTogether(header_elements + ques_stem))
                    story.append(KeepTogether(ques_opts))
                else:
                    story.append(KeepTogether(header_elements + ques_stem[:1]))
                    story.extend(ques_stem[1:])
                    story.append(KeepTogether(ques_opts))
            else:
                story.append(KeepTogether(ques_stem + ques_opts))
            story.append(Spacer(PRINT_W, 6 * pt))
            answer_key.append((q_idx, correct_ltr, it))

            expl = _extract_explanation_points(it, m if (m.get("explanation_pairs") or first_in_unit) else {})
            if not first_in_unit and not m.get("explanation_pairs"):
                expl = [
                    (e, h)
                    for e, h in [(
                        _clean_text_for_display(m.get("explanation_en")),
                        _hi_or_blank(m.get("explanation_hi", "")),
                    )]
                    if e or h
                ]
            if expl:
                from reportlab.platypus import CondPageBreak
                story.append(CondPageBreak(42 * pt))
                head = text_flowable("Explanation | व्याख्या:", STYLES["block_head"])
                first_pair = bi_line(*expl[0], STYLES["bullet_en"], STYLES["hi_body"], highlight=True)
                story.append(KeepTogether([head, Spacer(PRINT_W, 3 * pt), first_pair[0]]))
                if len(first_pair) > 1:
                    story.extend(first_pair[1:])
                story.append(Spacer(PRINT_W, 2.5 * pt))
                for ep_en, ep_hi in expl[1:]:
                    story.extend(bi_line(ep_en, ep_hi, STYLES["bullet_en"], STYLES["hi_body"], highlight=True))
                    story.append(Spacer(PRINT_W, 2.5 * pt))
            first_in_unit = False

        if static_pairs:
            inner = PRINT_W - 16 * pt
            sgk_rows = [[text_flowable("Static GK (स्थैतिक सामान्य ज्ञान):", STYLES["block_head"], width=inner, bg=card_bg)]]
            for s_en, s_hi in static_pairs:
                for f in bi_line(s_en, s_hi, STYLES["static_fact_en"], STYLES["toc_hi"], width=inner, bg=card_bg):
                    sgk_rows.append([f])
            sgk_table = Table(sgk_rows, colWidths=[PRINT_W])
            sgk_style = [
                ("BACKGROUND", (0, 0), (-1, -1), card_bg),
                ("BOX", (0, 0), (-1, -1), 0.75, COLORS["card_border"]),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ("TOPPADDING", (0, 0), (-1, -1), 1),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
            ]
            if len(sgk_rows) >= 2:
                sgk_style.append(("NOSPLIT", (0, 0), (0, 1)))
            sgk_table.setStyle(TableStyle(sgk_style))
            story.append(Spacer(PRINT_W, 3 * pt))
            _, _sgk_h = sgk_table.wrap(PRINT_W, PAGE_H)
            if _sgk_h <= PAGE_H * 0.25:
                story.append(KeepTogether([sgk_table]))
            else:
                story.append(sgk_table)

        # Evidence remains in pipeline data; public PDFs intentionally have no source URLs.
        story.append(Spacer(PRINT_W, 8 * pt))
        if u_idx in boxes:
            story.append(boxes[u_idx])
            story.append(Spacer(PRINT_W, 8 * pt))
        story.append(HRFlowable(width="100%", thickness=0.5, color=COLORS["border_light"]))
        story.append(Spacer(PRINT_W, 10 * pt))

    story.extend(_agri_corner_story(content))
    story.extend(_homework_story(content))
    qb_story = _quick_bites_story(content)
    story.extend(qb_story)
    if qb_story:
        story.append(Spacer(PRINT_W, 10 * pt))
        story.append(_join_us_box())

    # =========================================================================
    # IMPORTANT ONE-LINER PAGES (English, then Hindi) — as in the reference
    # =========================================================================
    one_liners = [_one_liner_for(it, ms[0], content) for it, ms in units]
    one_liners = [(e, h) for e, h in one_liners if e]
    if one_liners:
        # Start on the same page when at least ~45% of it is free (avoids a near-empty page).
        from reportlab.platypus import CondPageBreak
        story.append(CondPageBreak(PAGE_H * 0.45))
        story.append(Spacer(PRINT_W, 4 * pt))
        story.append(Anchor("ol_en", "One-Liners (English)", 0))
        story.append(Paragraph("<b>IMPORTANT ONE - LINER Current Affairs</b>", STYLES["oneliner_title"]))
        story.append(Spacer(PRINT_W, 6 * pt))
        for n, (en, _hi) in enumerate(one_liners, 1):
            story.append(KeepTogether([
                text_flowable(f"{n}. {en}", STYLES["oneliner"], markup=f"<b>{n}.</b> {highlight_markup(en)}"),
                Spacer(PRINT_W, 2.5 * pt),
            ]))
        if any(h for _e, h in one_liners):
            story.append(CondPageBreak(PAGE_H * 0.25))
            story.append(Spacer(PRINT_W, 5 * pt))
            story.append(Anchor("ol_hi", "One-Liners (Hindi) | वन-लाइनर", 0))
            story.append(text_flowable("महत्वपूर्ण वन-लाइनर करंट अफेयर्स", STYLES["oneliner_title"]))
            story.append(Spacer(PRINT_W, 5 * pt))
            ol_hi = ParagraphStyle("OneLinerHI", parent=STYLES["oneliner"],
                                   fontSize=STYLES["oneliner"].fontSize)
            hi_entries = [(n, hi) for n, (_en, hi) in enumerate(one_liners, 1) if hi]
            hi_blocks = [
                KeepTogether([
                    text_flowable(f"{n}. {hi}", ol_hi, highlight=True),
                    Spacer(PRINT_W, 2 * pt),
                ])
                for n, hi in hi_entries
            ]
            # Keep the last 3 trailing one-liners together so 1-2 items never strand
            # onto a near-empty final page.
            if len(hi_blocks) > 3:
                story.extend(hi_blocks[:-3])
                tail_flowables: List[Flowable] = []
                for kt in hi_blocks[-3:]:
                    tail_flowables.extend(kt._content)
                story.append(KeepTogether(tail_flowables))
            else:
                story.extend(hi_blocks)

    # =========================================================================
    # OPTIONAL ANSWER KEY (enable with ALP_PDF_ANSWER_KEY=1)
    # =========================================================================
    if PDF_SHOW_ANSWER_KEY and answer_key:
        story.append(PageBreak())
        story.append(text_flowable("RAPID REVISION ANSWER KEY • त्वरित उत्तर कुंजी", STYLES["index_title"]))
        story.append(Paragraph(f"Agri Learning Point • Daily Bilingual Edition • {_safe(date_display)}", STYLES["cover_super"]))
        story.append(Spacer(PRINT_W, 12 * pt))
        key_rows = [[
            Paragraph("Q#", STYLES["index_col_head"]),
            Paragraph("ANSWER", STYLES["index_col_head"]),
            Paragraph("EXAM TOPIC / HEADLINE", STYLES["index_col_head"]),
            Paragraph("CATEGORY", STYLES["index_col_head"]),
        ]]
        for row_idx, (q_idx, ans_l, it) in enumerate(answer_key):
            row_bg = COLORS["white"] if row_idx % 2 == 0 else COLORS["card_bg"]
            key_rows.append([
                Paragraph(f"Q{q_idx}", STYLES["key_cell"]),
                Paragraph(f"<b>Option {ans_l}</b>", STYLES["key_cell_bold"]),
                text_flowable(
                    clip_words(_clean_text_for_display(it.get("headline_en", "")), 85),
                    STYLES["index_cell"],
                    width=253 * pt,
                    bg=row_bg,
                ),
                text_flowable(
                    str(it.get("category", "General")).upper(),
                    STYLES["key_cell"],
                    width=106 * pt,
                    bg=row_bg,
                ),
            ])
        key_table = Table(key_rows, colWidths=[44 * pt, 96 * pt, 265 * pt, 118 * pt], repeatRows=1)
        key_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), COLORS["primary"]),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("GRID", (0, 0), (-1, -1), 0.5, COLORS["border_light"]),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [COLORS["white"], COLORS["card_bg"]]),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ]))
        story.append(key_table)

        story.append(Spacer(PRINT_W, 14 * pt))
        tips = [
            f"1. Active Recall: First attempt all {q_counter} MCQs independently without checking the answer callout.",
            "2. Institutional Static GK: Review nodal ministries, establishment years, and headquarters mentioned in each box.",
            "3. Agricultural Core: Pay special focus to ICAR institutes, MSP declarations, and central government farmer welfare schemes.",
            "4. Daily Quizzes: Participate in daily current affairs timed quizzes on Telegram: @agriquizworld.",
            "5. Study Resources: प्रतिदिन नए अभ्यास प्रश्न और संपूर्ण अध्ययन सामग्री हमारे टेलीग्राम चैनल पर नियमित रूप से मिलते हैं।",
        ]
        inner = PRINT_W - 20 * pt
        guide_rows = [[Paragraph("<b>COMPETITIVE EXAM REVISION & PREPARATION STRATEGY:</b>", STYLES["section_tag"])]]
        for tip in tips:
            guide_rows.append([text_flowable(f"• {tip}", STYLES["cover_bullet"], width=inner, bg=card_bg)])
        guide_table = Table(guide_rows, colWidths=[PRINT_W])
        guide_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), card_bg),
            ("BOX", (0, 0), (-1, -1), 1, COLORS["badge_text"]),
            ("LEFTPADDING", (0, 0), (-1, -1), 10),
            ("RIGHTPADDING", (0, 0), (-1, -1), 10),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        story.append(guide_table)

    # Closing call-to-action with clickable channel links (placed after Quick Bites when present).
    if not qb_story:
        tail_join = [Spacer(PRINT_W, 6 * pt), _join_us_box()]
        # Never strand the Join-Us box alone on a near-empty trailing page.
        if len(story) >= 5 and isinstance(story[-1], KeepTogether):
            last_items = story[-5:]
            del story[-5:]
            story.append(KeepTogether(last_items + tail_join))
        elif len(story) >= 4 and isinstance(story[-1], KeepTogether):
            last_items = story[-4:]
            del story[-4:]
            story.append(KeepTogether(last_items + tail_join))
        elif len(story) >= 8 and isinstance(story[-1], Spacer):
            last_items = story[-8:]
            del story[-8:]
            story.append(KeepTogether(last_items + tail_join))
        else:
            story.extend(tail_join)

    # Build PDF with Two-Pass ExamGeniusCanvas
    global CURRENT_COVER_DATE
    CURRENT_COVER_DATE = date_display.upper()
    # Every contents link must resolve: add a fallback destination for any section
    # that ended up empty (e.g. no Hindi one-liners), so reportlab never fails the build.
    defined = {f.key for f in story if isinstance(f, Anchor)}
    for kt in story:
        if isinstance(kt, KeepTogether):
            defined |= {f.key for f in kt._content if isinstance(f, Anchor)}
    for key in (TOC_LINK_KEYS | COVER_LINK_KEYS | {"contents"}) - defined:
        story.append(Anchor(key))
    doc.build(story, canvasmaker=ExamGeniusCanvas)
    if os.getenv("ALP_PDF_COMPACT", "1") != "0":
        try:
            compact_pdf_images(output_path, int(os.getenv("ALP_PDF_COMPACT_COLORS", "16")))
        except Exception:
            pass  # compaction is an optimisation only; never fail the edition on it
    return output_path


if __name__ == "__main__":
    import json
    data_file = os.path.join(BASE_DIR, "data", "content", "daily_2026-10-24.json")
    mcq_file = os.path.join(BASE_DIR, "data", "mcq", "daily_2026-10-24.json")
    if not os.path.exists(mcq_file):
        mcq_file = os.path.join(BASE_DIR, "data", "content", "mcqs_daily_2026-10-24.json")
    if os.path.exists(data_file):
        with open(data_file, "r", encoding="utf-8") as f:
            c = json.load(f)
        m = []
        if os.path.exists(mcq_file):
            with open(mcq_file, "r", encoding="utf-8") as f:
                m = json.load(f)
        out = generate_pdf(c, m)
        print("Generated Exam Genius PDF:", out)
