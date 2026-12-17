# -*- coding: utf-8 -*-
"""Weekly and monthly edition layouts (built from the published daily editions).

``src.generate_pdf.generate_pdf`` hands any content whose ``job.type`` is
``weekly`` or ``monthly`` to :func:`generate_period_pdf`.  The daily layout is
untouched.  Every Devanagari string (table cells included) goes through
``text_flowable`` / ``bi_line`` so it is HarfBuzz-shaped, and every section is
reachable from the clickable index (``Anchor`` / ``LinkTo``).

Weekly: cover → index → top stories by section (EN/HI headline, 3-line
bilingual summary, 2-3 Static GK pairs) → 50-MCQ practice set → answer key →
one-liners (EN, HI) → Agriculture Corner → Join Us.
Monthly: cover → index → compact stories by section → quick tables
(appointments, awards, days, MoUs, schemes, reports, sports, obituaries; empty
tables skipped) → 100 MCQs → answer key → one-liners → Agriculture Corner.
"""
from __future__ import annotations

import os
import re
import sys
from typing import Any, Dict, List, Optional, Tuple

from reportlab.lib.colors import HexColor
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import (CondPageBreak, Flowable, HRFlowable, KeepTogether, PageBreak,
                                Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle)
from reportlab.lib.pagesizes import A4

import src.generate_pdf as G
from pipeline.text_normalize import clip_words
from src.generate_pdf import (COLORS, FONT_BOLD, FONT_SEMI, FS_BODY, FS_CHAPTER, FS_CHROME, FS_FOOTER, FS_MAIN_TITLE,
                              FS_MODULE, FS_TABLE, PAGE_H, PAGE_W, PRINT_W, STYLES, Anchor, LinkTo,
                              _agri_corner_story, _bilingual_options, _clean_text_for_display,
                              _extract_static_gk_pairs, _hi_or_blank, _join_us_box, _option_line,
                              _row_table, _safe, bi_line, highlight_markup, text_flowable, pt)

SECTION_ORDER = ["National", "International", "Economy", "Defence & Science", "Agriculture",
                 "Appointments & Awards", "Sports", "Important Days"]
SECTION_HI = {
    "National": "राष्ट्रीय", "International": "अंतरराष्ट्रीय", "Economy": "अर्थव्यवस्था",
    "Defence & Science": "रक्षा एवं विज्ञान", "Agriculture": "कृषि",
    "Appointments & Awards": "नियुक्तियाँ एवं पुरस्कार", "Sports": "खेल",
    "Important Days": "महत्वपूर्ण दिवस",
}
BAND = COLORS["primary"]
BAND_SUB = COLORS["secondary"]
ROW_ALT = COLORS["light_green_bg"]
CARD_BG = COLORS["card_bg"]
COVER_NAVY = COLORS["primary"]
COVER_RED = HexColor("#B45309")
COVER_MUTED = COLORS["muted_text"]
_UNTITLED_RE = re.compile(r"\buntitled\b", re.IGNORECASE)
_LETTERS = ["A", "B", "C", "D", "E"]

CHANNELS = [
    ("Telegram", "@agrilearningpoint", G.LINK_TELEGRAM),
    ("Daily Quiz", "@agriquizworld", G.LINK_TELEGRAM_QUIZ),
    ("YouTube", "@agrilearningpoint", G.LINK_YOUTUBE),
]


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")


def _good_headline(text: Any) -> bool:
    t = _clean_text_for_display(text)
    return bool(t) and not _UNTITLED_RE.search(t)


def _section_of(it: Dict[str, Any]) -> str:
    s = it.get("section")
    return s if s in SECTION_HI else "National"


# --------------------------------------------------------------------------- #
# Cover
# --------------------------------------------------------------------------- #
class PeriodCover(Flowable):
    """Full-page cover drawn in page coordinates (suppresses the classic cover)."""

    def __init__(self, kind: str, title: str, date_display: str, stats: List[str],
                 highlights: List[Tuple[str, str]]):
        super().__init__()
        self.kind, self.title, self.date_display = kind, title, date_display
        self.stats, self.highlights = stats, highlights

    def wrap(self, availWidth, availHeight):
        self.width, self.height = availWidth, availHeight
        return availWidth, availHeight

    def draw(self):
        c = self.canv
        x0, y0 = c.absolutePosition(0, 0)
        c.saveState()
        c.translate(-x0, -y0)
        try:
            self._draw(c)
            c._magazine_cover = True
        except Exception as exc:  # fail-soft: classic cover is painted instead
            sys.stderr.write(f"[period_pdf] cover failed, using classic cover: {exc}\n")
        finally:
            c.restoreState()

    def _block(self, c, f: Flowable, x: float, y_top: float, w: float) -> float:
        _w, h = f.wrapOn(c, w, PAGE_H)
        f.drawOn(c, x, y_top - h)
        return h

    def _draw(self, c):
        W, H, M = PAGE_W, PAGE_H, 30 * pt
        iw = W - 2 * M
        c.setFillColor(COLORS["white"]); c.rect(0, 0, W, H, stroke=0, fill=1)
        c.setFillColor(COVER_RED); c.rect(0, H - 8, W, 8, stroke=0, fill=1)
        c.setFillColor(COVER_RED); c.setFont(FONT_BOLD, FS_CHROME)
        c.drawString(M, H - 32, "AGRI LEARNING POINT")
        c.setFillColor(COVER_MUTED); c.setFont(FONT_SEMI, FS_FOOTER)
        c.drawRightString(W - M, H - 32, f"{self.kind.upper()} EDITION  •  BILINGUAL (HINDI + ENGLISH)")

        # Navy title band
        band_top, band_h = H - 46, 184
        c.setFillColor(COVER_NAVY); c.rect(0, band_top - band_h, W, band_h, stroke=0, fill=1)
        c.setFillColor(COLORS["white"]); c.setFont(FONT_BOLD, 40)
        c.drawString(M, band_top - 52, self.kind.upper())
        c.setFont(FONT_BOLD, FS_MAIN_TITLE + 3)
        c.drawString(M, band_top - 88, "CURRENT AFFAIRS")
        hi_kind = "साप्ताहिक करंट अफेयर्स" if self.kind == "weekly" else "मासिक करंट अफेयर्स"
        hi_st = ParagraphStyle("CovHI", parent=STYLES["cover_sub"], fontSize=18.0, leading=22.5,
                               textColor=COLORS["white"], alignment=0)
        self._block(c, text_flowable(hi_kind, hi_st, width=iw, bg=COVER_NAVY), M, band_top - 96, iw)
        c.setFillColor(HexColor("#FFD166")); c.setFont(FONT_BOLD, 16.5)
        c.drawString(M, band_top - band_h + 16, self.date_display)

        # Exact edition title line
        y = band_top - band_h - 26
        t_st = ParagraphStyle("CovTitle", parent=STYLES["topic_headline"], fontSize=FS_BODY + 2,
                              leading=(FS_BODY + 2) * 1.3, textColor=COVER_NAVY)
        y -= self._block(c, Paragraph(f"<b>{_safe(self.title)}</b>", t_st), M, y, iw) + 8

        # Stats chips
        chip_w = (iw - 8 * (len(self.stats) - 1)) / max(1, len(self.stats))
        for i, s in enumerate(self.stats):
            x = M + i * (chip_w + 8)
            c.setFillColor(HexColor("#EEF5FF")); c.setStrokeColor(HexColor("#9CC3EE"))
            c.roundRect(x, y - 34, chip_w, 34, 8, stroke=1, fill=1)
            c.setFillColor(COVER_NAVY); c.setFont(FONT_BOLD, FS_CHROME)
            c.drawCentredString(x + chip_w / 2, y - 21, s)
        y -= 52

        # Highlights (each one taps through to its story)
        c.setFillColor(COVER_RED); c.setFont(FONT_BOLD, FS_BODY)
        c.drawString(M, y, "TOP STORIES")
        y -= 10
        hl_st = ParagraphStyle("CovHL", parent=STYLES["bullet_en"], fontName=FONT_SEMI)
        for head, key in self.highlights:
            if y < 205:
                break
            p = Paragraph(f'<font color="#C8102E">▸</font> {_safe(head)}' if G.glyph_supported("▸")
                          else f"• {_safe(head)}", hl_st)
            h = self._block(c, p, M, y, iw)
            G.goto_link(c, key, M, y - h, M + iw, y)
            y -= h + 6

        # Channel links
        box_h = 130
        c.setFillColor(HexColor("#FFF7E0")); c.setStrokeColor(COLORS["gold_accent"])
        c.roundRect(M, 44, iw, box_h, 10, stroke=1, fill=1)
        c.setFillColor(COVER_NAVY); c.setFont(FONT_BOLD, FS_BODY + 1)
        c.drawString(M + 14, 44 + box_h - 26, "Join us for daily current affairs & quizzes")
        yy = 44 + box_h - 56
        for label, handle, url in CHANNELS:
            c.setFillColor(COVER_MUTED); c.setFont(FONT_SEMI, FS_BODY)
            c.drawString(M + 14, yy, f"{label}:")
            c.setFillColor(HexColor("#0B57D0")); c.setFont(FONT_BOLD, FS_BODY + 0.5)
            c.drawString(M + 122, yy, handle)
            tw = c.stringWidth(handle, FONT_BOLD, FS_BODY + 0.5)
            c.setStrokeColor(HexColor("#0B57D0")); c.setLineWidth(0.6)
            c.line(M + 122, yy - 2, M + 122 + tw, yy - 2)
            c.linkURL(url, (M + 8, yy - 9, M + iw - 8, yy + 17), relative=0)
            yy -= 28


# --------------------------------------------------------------------------- #
# Building blocks
# --------------------------------------------------------------------------- #
def _band(title_en: str, title_hi: str, key: str, color=BAND) -> List[Flowable]:
    head = ParagraphStyle("PBand", parent=STYLES["oneliner_title"], textColor=COLORS["white"])
    sub = ParagraphStyle("PBandHI", parent=STYLES["cover_super"], textColor=COLORS["white"])
    rows: List[List[Any]] = [[text_flowable(title_en, head, width=PRINT_W - 12, bg=color,
                                            markup=f"<b>{_safe(title_en)}</b>")]]
    if title_hi:
        rows.append([text_flowable(title_hi, sub, width=PRINT_W - 12, bg=color)])
    t = Table(rows, colWidths=[PRINT_W])
    t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), color),
                           ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]))
    return [Anchor(key, f"{title_en}", 0), t, Spacer(PRINT_W, 8 * pt)]


def _static_gk_box(pairs: List[Tuple[str, str]]) -> Optional[Flowable]:
    if not pairs:
        return None
    inner = PRINT_W - 16 * pt
    rows = [[text_flowable("Static GK | स्थैतिक सामान्य ज्ञान", STYLES["block_head"], width=inner, bg=CARD_BG)]]
    for en, hi in pairs:
        for f in bi_line(en, hi, STYLES["static_fact_en"], STYLES["hi_body"], width=inner, bg=CARD_BG):
            rows.append([f])
    t = Table(rows, colWidths=[PRINT_W])
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), CARD_BG), ("BOX", (0, 0), (-1, -1), 0.75, COLORS["card_border"]),
        ("LEFTPADDING", (0, 0), (-1, -1), 8), ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]))
    return t


_WHOLE_RE = re.compile(r"[.!?।][\"”’')\]]*$")


def _summary(it: Dict[str, Any], n: int) -> List[Tuple[str, str]]:
    """The builder's whole-sentence bullets.  When the builder has decided them
    (``summary_pairs`` present, possibly empty) the raw daily key points are never
    used: they are cut at a character limit and would print half sentences."""
    out: List[Tuple[str, str]] = []
    if "summary_pairs" in it:
        for p in it.get("summary_pairs") or []:
            en = _clean_text_for_display(p.get("en")) if isinstance(p, dict) else ""
            hi = _hi_or_blank(p.get("hi")) if isinstance(p, dict) else ""
            # Bilingual edition, fail-closed: a bullet whose Hindi was blanked is dropped as a pair.
            if en and (hi or p.get("en_only_dry_run")) and _WHOLE_RE.search(en):
                out.append((en, hi))
        return out[:n]
    en = [_clean_text_for_display(x) for x in it.get("key_points_en") or []]
    hi = list(it.get("key_points_hi") or [])
    out = [(e, _hi_or_blank(hi[i]) if i < len(hi) else "") for i, e in enumerate(en) if e]
    return out[:n]


def _date_tag(it: Dict[str, Any]) -> str:
    d = str(it.get("edition_date") or "")
    try:
        from datetime import date as _d
        x = _d.fromisoformat(d)
        return f"{x.day} {x.strftime('%b')}"
    except ValueError:
        return ""


def _story_block(it: Dict[str, Any], num: int, total: int, compact: bool,
                 seen_edition_gk: Optional[List[str]] = None) -> List[Flowable]:
    sec = _section_of(it)
    en = _clean_text_for_display(it.get("headline_en"))
    hi = _hi_or_blank(it.get("headline_hi"))
    tag = f"<b>{_safe(sec.upper())}</b>   •   STORY {num} OF {total}"
    if _date_tag(it):
        tag += f"   •   {_safe(_date_tag(it))}"
    head_rows: List[List[Any]] = [
        [text_flowable(
            f"{sec.upper()}   •   STORY {num} OF {total}" + (f"   •   {_date_tag(it)}" if _date_tag(it) else ""),
            STYLES["section_tag"],
            width=PRINT_W - 15,
            bg=COLORS["badge_bg"],
            markup=tag,
        )],
        [text_flowable(en, STYLES["topic_headline"], width=PRINT_W - 15, bg=COLORS["badge_bg"], markup=f"<b>{_safe(en)}</b>")],
    ]
    hi_st = ParagraphStyle("PHeadHI", parent=STYLES["topic_headline"], fontSize=FS_CHAPTER - (1.5 if compact else 0.5))
    if hi:
        head_rows.append([text_flowable(hi, hi_st, width=PRINT_W - 15, bg=COLORS["badge_bg"])])
    head = Table(head_rows, colWidths=[PRINT_W])
    head.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), COLORS["badge_bg"]),
        ("LINEBEFORE", (0, 0), (0, -1), 3, COLORS["badge_text"]),
        ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 9), ("RIGHTPADDING", (0, 0), (-1, -1), 6),
    ]))
    first: List[Flowable] = [Anchor(f"s{num}", f"{num}. {clip_words(en, 70)}", 1), head, Spacer(PRINT_W, 5 * pt)]
    if not compact:
        first += G._unit_photo_block(it) if G._real_photo_path(it) else []
    lines = _summary(it, 2 if compact else 3)
    rest: List[Flowable] = []
    for i, (e, h) in enumerate(lines):
        f = bi_line(e, h, STYLES["bullet_en"], STYLES["hi_body"], highlight=True)
        (first if i == 0 else rest).extend(f + [Spacer(PRINT_W, 2.5 * pt)])
    out: List[Flowable] = [KeepTogether(first)] + rest
    gk = _static_gk_box(_extract_static_gk_pairs(it, None, seen_edition_facts=seen_edition_gk)[: (2 if compact else 3)])
    if gk is not None:
        out += [Spacer(PRINT_W, 3 * pt), KeepTogether([gk])]
    out += [Spacer(PRINT_W, 7 * pt), HRFlowable(width="100%", thickness=0.5, color=COLORS["border_light"]),
            Spacer(PRINT_W, 8 * pt)]
    return out


_Q_FS = 19.5   # practice-set stem: 1.5x mobile scale (13.0 * 1.5)
_QUES_EN_TIGHT = ParagraphStyle("PQuesEN", parent=STYLES["ques_en"], fontSize=_Q_FS, leading=_Q_FS * 1.24)
# Devanagari is scaled up ~12% by the shaper, so 18pt here prints at the same visual size as the 19.5pt EN stem.
_QUES_HI_TIGHT = ParagraphStyle("PQuesHI", parent=STYLES["ques_hi"], fontSize=18.0, leading=18.0 * 1.24)
_OPT_LATIN = ParagraphStyle("POptLatin", parent=STYLES["option_text"], leftIndent=1.5 * 2.835)
_OPT_GAP = 10 * pt


def _opt_width(ltr: str, en: str, hi: str) -> float:
    """Rough rendered width of one option line (Latin measured, Devanagari estimated)."""
    from reportlab.pdfbase.pdfmetrics import stringWidth
    st = STYLES["option_text"]
    w = stringWidth(f"{ltr}) {en}", st.fontName, st.fontSize)
    if hi and _canon(hi) != _canon(en):
        w += stringWidth(" / ", st.fontName, st.fontSize) + len(hi) * st.fontSize * 0.47
    return w + 1.5 * 2.835


def _canon(s: str) -> str:
    return re.sub(r"\s+", "", str(s or "")).lower()


def _opt_flow(ltr: str, en: str, hi: str, width: float) -> Flowable:
    if hi and _canon(hi) != _canon(en):
        return text_flowable(f"{ltr}) {en} / {hi}", STYLES["option_text"], width=width, left_pad_mm=1.5)
    # Same left indent as the shaped bilingual lines (options without Hindi used to sit further left).
    return text_flowable(f"{ltr}) {en}", _OPT_LATIN, width=width, markup=f"<b>{ltr})</b> {_safe(en)}")


def _options_grid(opts: List[Tuple[str, str]]) -> Flowable:
    """Options three or two per row when they are short (A B C / D E), one per row
    when long: same font, a fraction of the height."""
    rows_ = list(zip(_LETTERS, opts))
    widest = max(_opt_width(l, e, h) for l, (e, h) in rows_)
    ncol = 1
    for k in (3, 2):
        if widest <= (PRINT_W - _OPT_GAP * (k - 1)) / k - 4:
            ncol = k
            break
    col_w = (PRINT_W - _OPT_GAP * (ncol - 1)) / ncol
    cells = [_opt_flow(l, e, h, col_w - 2) for l, (e, h) in rows_]
    while len(cells) % ncol:
        cells.append(Paragraph("", _OPT_LATIN))
    data = [cells[i:i + ncol] for i in range(0, len(cells), ncol)]
    t = Table(data, colWidths=[PRINT_W / ncol] * ncol)
    t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"),
                           ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                           ("TOPPADDING", (0, 0), (-1, -1), 0.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 0.5)]))
    return t


def _mcq_parts(m: Dict[str, Any]) -> Optional[Tuple[str, str, Flowable]]:
    """(EN stem, HI stem, options grid): everything of a question that does not depend on its number."""
    q_en = _clean_text_for_display(m.get("question_en"))
    if not q_en or _UNTITLED_RE.search(q_en):
        return None
    opts = _bilingual_options(m)
    if len(opts) < 4:
        return None
    return q_en, _hi_or_blank(m.get("question_hi")), _options_grid(opts)


def _mcq_assemble(n: int, parts: Tuple[str, str, Flowable]) -> Flowable:
    q_en, q_hi, grid = parts
    block: List[Flowable] = [text_flowable(f"Q{n}. {q_en}", _QUES_EN_TIGHT, markup=f"<b>Q{n}.</b> {_safe(q_en)}")]
    if q_hi:
        block += [Spacer(PRINT_W, 1 * pt), text_flowable(f"प्रश्न {n}: {q_hi}", _QUES_HI_TIGHT)]
    block += [Spacer(PRINT_W, 2 * pt), grid, Spacer(PRINT_W, 3 * pt),
              HRFlowable(width="100%", thickness=0.4, color=COLORS["border_light"]), Spacer(PRINT_W, 3 * pt)]
    return KeepTogether(block)


def _mcq_block(m: Dict[str, Any], n: int) -> Optional[Flowable]:
    """One question: bold stem (EN, then HI), options in a compact grid, a hairline.
    Fonts stay at mobile sizes; the density comes from the grid and tighter spacing
    (audit 2026-11-08: 50 MCQs filled 18 pages at 2-3 per page)."""
    parts = _mcq_parts(m)
    return _mcq_assemble(n, parts) if parts else None


def _flow_height(flows: List[Flowable]) -> float:
    from reportlab.pdfgen.canvas import Canvas
    c = Canvas(os.devnull)
    h = 0.0
    for f in flows:
        for x in (f._content if isinstance(f, KeepTogether) else [f]):
            h += x.wrapOn(c, PRINT_W, PAGE_H)[1]
    return h


def _pack_order(heights: List[float], first_avail: float, avail: float, lookahead: int = 10) -> List[int]:
    """Near-original order that wastes less page space: when the next question does not
    fit the rest of the page, the tallest of the next few that does fit moves up."""
    queue, order, rem = list(range(len(heights))), [], first_avail
    while queue:
        if heights[queue[0]] <= rem:
            pick = queue[0]
        else:
            fits = [i for i in queue[1:lookahead] if heights[i] <= rem]
            if not fits:
                rem = avail
                continue
            pick = max(fits, key=lambda i: heights[i])
        queue.remove(pick)
        order.append(pick)
        rem -= heights[pick]
    return order


def _answer_key(rows: List[Tuple[int, str]]) -> List[Flowable]:
    ncol = 4
    cell_st = ParagraphStyle("PKey", parent=STYLES["key_cell"], fontSize=FS_BODY, leading=FS_BODY * 1.35)
    cells = [Paragraph(f"<b>{n}.</b> Ans: <b>{_safe(ltr)}</b>", cell_st) for n, ltr in rows]
    while len(cells) % ncol:
        cells.append(Paragraph("", cell_st))
    grid = [cells[i:i + ncol] for i in range(0, len(cells), ncol)]
    t = Table(grid, colWidths=[PRINT_W / ncol] * ncol, repeatRows=0)
    t.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.5, COLORS["border_light"]),
        ("ROWBACKGROUNDS", (0, 0), (-1, -1), [COLORS["white"], ROW_ALT]),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    return [t]


def _quick_table(tbl: Dict[str, Any], key: str) -> List[Flowable]:
    rows_in = [r for r in tbl.get("rows") or [] if isinstance(r, dict) and _good_headline(r.get("en"))]
    if not rows_in:
        return []
    date_w = 78 * pt
    ev_w = PRINT_W - date_w
    inner = ev_w - 14
    head_st = STYLES["index_col_head"]
    data: List[List[Any]] = [[Paragraph("DATE", head_st),
                              Paragraph("EVENT", head_st)]]
    for i, r in enumerate(rows_in):
        bg = COLORS["white"] if i % 2 == 0 else ROW_ALT
        cell: List[Flowable] = [text_flowable(_clean_text_for_display(r.get("en")), STYLES["index_cell"], width=inner, bg=bg)]
        hi = _hi_or_blank(r.get("hi"))
        if hi:
            cell.append(text_flowable(hi, STYLES["toc_hi"], width=inner, bg=bg))
        data.append([Paragraph(_safe(_date_tag({"edition_date": r.get("date")})), STYLES["key_cell"]), cell])
    t = Table(data, colWidths=[date_w, ev_w], repeatRows=1)
    style = [("BACKGROUND", (0, 0), (-1, 0), COLORS["primary"]),
             ("GRID", (0, 0), (-1, -1), 0.5, COLORS["border_light"]),
             ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
             ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
             ("LEFTPADDING", (0, 0), (-1, -1), 6), ("RIGHTPADDING", (0, 0), (-1, -1), 6)]
    for i in range(len(rows_in)):
        style.append(("BACKGROUND", (0, i + 1), (-1, i + 1), COLORS["white"] if i % 2 == 0 else ROW_ALT))
    t.setStyle(TableStyle(style))
    title_en = str(tbl.get("title_en") or "Quick Table")
    sub = ParagraphStyle("QTHead", parent=STYLES["box_title"], fontSize=FS_MODULE - 2, leading=(FS_MODULE - 2) * 1.3)
    head = [Anchor(key, title_en, 1), Paragraph(f"<b>{_safe(title_en)}</b>", sub)]
    if _hi_or_blank(tbl.get("title_hi")):
        head.append(text_flowable(_hi_or_blank(tbl.get("title_hi")), STYLES["hi_body"]))
    return [CondPageBreak(PAGE_H * 0.22), KeepTogether(head + [Spacer(PRINT_W, 4 * pt)]), t, Spacer(PRINT_W, 12 * pt)]


def _index(kind: str, stories: List[Dict[str, Any]], sections: List[Tuple[str, str, str]],
           chips: List[Tuple[str, str]]) -> List[Flowable]:
    out: List[Flowable] = [Anchor("contents", "Contents | विषय-सूची", 0),
                           Paragraph("<b>CONTENTS</b>", STYLES["oneliner_title"]),
                           text_flowable("विषय-सूची  •  किसी भी विषय पर टैप करें", STYLES["cover_super"]),
                           Spacer(PRINT_W, 8 * pt)]
    # Section chips (tap targets)
    chip_st = ParagraphStyle("PChip", parent=STYLES["toc_en"], textColor=HexColor("#0B57D0"))
    ncol = 2
    col_w = (PRINT_W - 3 * (ncol - 1) * pt) / ncol
    cells = []
    for label, key in chips:
        chip = _row_table([Paragraph(f"<u>{_safe(label)}</u>", chip_st)], [col_w], [
            ("BACKGROUND", (0, 0), (-1, -1), HexColor("#EEF5FF")),
            ("BOX", (0, 0), (-1, -1), 0.6, HexColor("#9CC3EE")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 8),
            ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)])
        cells.append(LinkTo(chip, key))
    while len(cells) % ncol:
        cells.append(Spacer(1, 1))
    grid = Table([cells[i:i + ncol] for i in range(0, len(cells), ncol)],
                 colWidths=[col_w + 3] * (ncol - 1) + [col_w])
    grid.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 3),
                              ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]))
    out += [grid, Spacer(PRINT_W, 8 * pt)]

    num_w = 42 * pt
    st_num = STYLES["toc_num"]
    st_en = STYLES["toc_en"]
    sec_st = ParagraphStyle("PIdxSec", parent=STYLES["block_head"], textColor=BAND)
    n = 0
    for sec_en, sec_hi, key in sections:
        members = [s for s in stories if _section_of(s) == sec_en]
        if not members:
            continue
        sec_heading = LinkTo(Paragraph(f"<b>{_safe(sec_en.upper())}</b>  ({len(members)})", sec_st), key, min_h=24)
        out.append(CondPageBreak(68 * pt))
        out.append(sec_heading)
        for s in members:
            n = stories.index(s) + 1
            bg = COLORS["white"] if n % 2 else ROW_ALT
            row = _row_table([Paragraph(f"{n}", st_num),
                              text_flowable(_clean_text_for_display(s.get("headline_en")), st_en, width=PRINT_W - num_w - 14, bg=bg)],
                             [num_w, PRINT_W - num_w], [
                ("BACKGROUND", (0, 0), (0, 0), COLORS["primary"]), ("BACKGROUND", (1, 0), (1, 0), bg),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LINEBELOW", (0, 0), (-1, -1), 0.5, COLORS["border_light"]),
                ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
                ("LEFTPADDING", (0, 0), (0, 0), 2), ("LEFTPADDING", (1, 0), (1, 0), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6)], min_h=G.MIN_TAP_PT - 4)
            out.append(LinkTo(row, f"s{n}", full_width=True))
        out.append(Spacer(PRINT_W, 4 * pt))
    out.append(PageBreak())
    return out


# --------------------------------------------------------------------------- #
# Main entry
# --------------------------------------------------------------------------- #
def _story_order(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    good = [it for it in items if isinstance(it, dict) and _good_headline(it.get("headline_en"))]
    rank = {s: i for i, s in enumerate(SECTION_ORDER)}
    return sorted(good, key=lambda it: rank.get(_section_of(it), 99))  # stable within section


def _build_once(content: Dict[str, Any], mcqs: List[Dict[str, Any]], output_path: str,
                compact: bool, one_liner_cap: Optional[int]) -> str:
    job = content.get("job") or {}
    kind = str(job.get("type") or "weekly").lower()
    stories = _story_order(content.get("items") or [])
    if not stories:
        raise ValueError("Empty edition: no titled stories for the period PDF.")
    date_display = str(job.get("date_display") or "")
    title = str(content.get("edition_title") or f"{kind.title()} Current Affairs {date_display}")

    mcq_blocks: List[Tuple[int, str, Flowable]] = []
    built = [(m, _mcq_parts(m)) for m in mcqs or [] if isinstance(m, dict)]
    built = [(m, p) for m, p in built if p]
    if built:
        # Questions are numbered after packing, so the answer key always follows the print order.
        avail = PAGE_H - 62 * pt - 44 * pt - 12 * pt - 2 * pt   # frame minus its 6pt paddings, 2pt slack
        band_h = _flow_height(_band("PRACTICE SET", "अभ्यास प्रश्न", "mcq"))
        heights = [_flow_height([_mcq_assemble(88, p)]) for _m, p in built]
        built = [built[i] for i in _pack_order(heights, avail - band_h, avail)]
    for m, parts in built:
        n = len(mcq_blocks) + 1
        opts = _bilingual_options(m)
        ltr = str(m.get("correct") or "").strip().upper()
        mcq_blocks.append((n, ltr if ltr in _LETTERS[:len(opts)] else "A", _mcq_assemble(n, parts)))

    # EN and HI one-liner lists share numbering: a line without Hindi is dropped as a pair.
    ols = [o for o in content.get("one_liners") or [] if isinstance(o, dict)
           and _good_headline(o.get("text_en")) and _hi_or_blank(o.get("text_hi"))]
    if one_liner_cap is not None:
        ols = ols[:one_liner_cap]
    tables = [t for t in (content.get("quick_tables") or []) if isinstance(t, dict)
              and any(isinstance(r, dict) and _good_headline(r.get("en")) for r in t.get("rows") or [])]
    has_agri = bool([x for x in ((content.get("agri_corner") or {}).get("items") or [])
                     if isinstance(x, dict) and _clean_text_for_display(x.get("en"))])

    sections = [(s, SECTION_HI[s], f"sec_{_slug(s)}") for s in SECTION_ORDER]
    chips: List[Tuple[str, str]] = []
    if kind == "monthly" and tables:
        chips.append(("Quick Tables", "qt"))
    if mcq_blocks:
        chips += [(f"MCQs ({len(mcq_blocks)})", "mcq"), ("Answer Key", "key")]
    if ols:
        chips += [("One-Liners (EN)", "ol_en"), ("One-Liners (HI)", "ol_hi")]
    if has_agri:
        chips.append(("Agriculture Corner", "agri"))
    chips.append(("Join Us", "join"))

    stats = [f"{len(stories)} TOP STORIES", f"{len(mcq_blocks)} MCQs", f"{len(ols)} ONE-LINERS"]
    # Cover TOP STORIES: the builder's boosted set (cover_rank) when it marked one, else by importance.
    marked = any(s.get("cover_rank") for s in stories)
    highlights = [(_clean_text_for_display(s.get("headline_en")), f"s{i}")
                  for i, s in enumerate(stories, 1) if not marked or s.get("cover_rank")]
    if marked:
        highlights.sort(key=lambda h: int(stories[int(h[1][1:]) - 1].get("cover_rank") or 0))
    else:
        highlights.sort(key=lambda h: -float((stories[int(h[1][1:]) - 1].get("importance_score") or 0)))

    story: List[Flowable] = [PeriodCover(kind, title, date_display, stats, highlights[:10]), PageBreak()]
    story += _index(kind, stories, sections, chips)

    # Stories by section
    seen_edition_gk: List[str] = []
    for sec_en, sec_hi, key in sections:
        members = [s for s in stories if _section_of(s) == sec_en]
        if not members:
            continue
        story.append(CondPageBreak(PAGE_H * 0.22))
        story += _band(sec_en.upper(), sec_hi, key)
        for s in members:
            story += _story_block(s, stories.index(s) + 1, len(stories), compact, seen_edition_gk=seen_edition_gk)

    # Monthly quick tables
    if kind == "monthly" and tables:
        story.append(PageBreak())
        story += _band("QUICK REVISION TABLES", "त्वरित पुनरावृत्ति तालिकाएँ", "qt", BAND_SUB)
        for i, t in enumerate(tables):
            story += _quick_table(t, f"qt{i}")

    # MCQ practice set + answer key
    if mcq_blocks:
        story.append(PageBreak())
        story += _band(f"PRACTICE SET  •  {len(mcq_blocks)} MCQs", f"अभ्यास प्रश्न  •  {len(mcq_blocks)} बहुविकल्पीय प्रश्न", "mcq")
        for _n, _l, blk in mcq_blocks:
            story.append(blk)
        key_rows = -(-len(mcq_blocks) // 5)
        story.append(CondPageBreak(min(PAGE_H * 0.30, key_rows * 27 * pt + 90 * pt)))
        story += _band("ANSWER KEY", "उत्तर कुंजी", "key", HexColor("#065F46"))
        story += _answer_key([(n, ltr) for n, ltr, _b in mcq_blocks])

    # One-liners
    if ols:
        story.append(PageBreak())
        story += _band("IMPORTANT ONE-LINERS", "", "ol_en")
        for n, o in enumerate(ols, 1):
            en = _clean_text_for_display(o.get("text_en"))
            story.append(KeepTogether([
                text_flowable(f"{n}. {en}", STYLES["oneliner"], markup=f"<b>{n}.</b> {highlight_markup(en)}"),
                Spacer(PRINT_W, 4 * pt),
            ]))
        story.append(CondPageBreak(PAGE_H * 0.25))
        story.append(Spacer(PRINT_W, 8 * pt))
        story += _band("महत्वपूर्ण वन-लाइनर", "", "ol_hi")
        for n, o in enumerate(ols, 1):
            hi = _hi_or_blank(o.get("text_hi"))
            if hi:
                story.append(KeepTogether([
                    text_flowable(f"{n}. {hi}", STYLES["oneliner"], highlight=True),
                    Spacer(PRINT_W, 3 * pt),
                ]))

    story += _agri_corner_story(content)
    tail_join = [Spacer(PRINT_W, 14 * pt), Anchor("join"), _join_us_box()]
    if len(story) >= 3 and isinstance(story[-1], KeepTogether):
        tail_items = list(story[-3:-1]) + list(story[-1]._content) + tail_join
        del story[-3:]
        story.append(KeepTogether(tail_items))
    else:
        story += [Spacer(PRINT_W, 14 * pt), Anchor("join"), KeepTogether([_join_us_box()])]

    # Every index link must resolve even if a section ended up empty.
    defined = set()
    for f in story:
        if isinstance(f, Anchor):
            defined.add(f.key)
        elif isinstance(f, KeepTogether):
            defined |= {x.key for x in f._content if isinstance(x, Anchor)}
    wanted = {k for _l, k in chips} | {k for _a, _b, k in sections} | {"contents"} | \
             {f"s{i}" for i in range(1, len(stories) + 1)}
    for key in sorted(wanted - defined):
        story.append(Anchor(key))

    doc = SimpleDocTemplate(output_path, pagesize=G.resolve_pagesize(G.PDF_PAGE_SIZE), leftMargin=30 * pt, rightMargin=30 * pt,
                            topMargin=62 * pt, bottomMargin=44 * pt,
                            title=title, author="Agri Learning Point — By Satyam Sir & Team",
                            subject=f"{kind.title()} Bilingual Current Affairs (All Competitive Exams) — {date_display or title}",
                            creator="Agri Learning Point Publishing Engine",
                            keywords=["Current Affairs", kind.title(), "UPSC", "PCS", "SSC", "Banking", "Agriculture", "Hindi", "English"])
    saved_label, saved_date = G.HEADER_LABEL, G.CURRENT_COVER_DATE
    G.HEADER_LABEL = f"AGRI LEARNING POINT  |  {kind.upper()} CURRENT AFFAIRS"
    G.CURRENT_COVER_DATE = date_display.upper()
    try:
        doc.build(story, canvasmaker=G.ExamGeniusCanvas)
    finally:
        G.HEADER_LABEL, G.CURRENT_COVER_DATE = saved_label, saved_date
    if os.getenv("ALP_PDF_COMPACT", "1") != "0":
        try:
            G.compact_pdf_images(output_path, int(os.getenv("ALP_PDF_COMPACT_COLORS", "16")))
        except Exception:
            pass
    return output_path


def generate_period_pdf(content: Dict[str, Any], mcqs: List[Dict[str, Any]],
                        output_path: Optional[str] = None, date_str: Optional[str] = None) -> str:
    """Render a weekly/monthly edition; stays within PDF_QA_MAX_PAGES by compacting."""
    job = content.get("job") or {}
    kind = str(job.get("type") or "weekly").lower()
    if output_path is None:
        output_path = os.path.join(G.OUTPUT_DIR, f"{job.get('id') or kind}.pdf")
    try:
        max_pages = int(os.getenv("PDF_QA_MAX_PAGES", "45"))
    except ValueError:
        max_pages = 45
    n_ol = len(content.get("one_liners") or [])
    tiers = [(kind == "monthly", None), (True, None), (True, max(10, n_ol // 2))]
    path = output_path
    for compact, cap in tiers:
        path = _build_once(content, mcqs, output_path, compact, cap)
        if G._pdf_page_count(path) <= max_pages:
            break
    return path
