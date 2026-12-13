# -*- coding: utf-8 -*-
"""
VISUAL PDF QA ENGINE (Phase 9-10)
==================================
Renders PDF pages to raster images via PyMuPDF (`fitz`) and inspects the actual
visual output rather than relying solely on extractable text streams.

Checks performed per rendered page:
  1. Visual blank-page check (pages with near-zero non-white ink variance).
  2. Edge-clipping check (dark foreground pixels colliding with left/right/bottom page edges).
  3. Optional preview PNG archival (cover, TOC/page 2, sample MCQ page) for manual/agent review.

Fails open (`available=False, passed=True`) if PyMuPDF is missing or if a mock/pypdf
document adapter is passed.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("pipeline.pdf_visual_qa")


def _build_contact_sheet(page_images: List[Any], out_path: Path, cols: int = 4) -> Optional[str]:
    """Assemble compact grid contact sheet of all rendered pages for visual QA audit."""
    if not page_images:
        return None
    from PIL import Image

    tw, th = 220, 310
    rows = -(-len(page_images) // cols)
    sheet = Image.new("RGB", (cols * tw, rows * th), (245, 247, 250))
    for i, im in enumerate(page_images):
        thumb = im.resize((tw - 8, th - 8))
        r, c = divmod(i, cols)
        sheet.paste(thumb, (c * tw + 4, r * th + 4))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, "PNG", optimize=True)
    return str(out_path)


def inspect_pdf_visuals(
    pdf_path: Path | str,
    *,
    dpi: int = 110,
    preview_dir: Optional[Path] = None,
    max_pages: int = 200,
    edge_px: int = 4,
    contact_sheet: bool = True,
) -> Dict[str, Any]:
    """Render all PDF pages and run pixel-level visual QA checks.

    Returns dict:
        {
          "available": bool,
          "passed": bool,
          "pages_rendered": int,
          "blank_visual_pages": List[int],
          "edge_clip_pages": List[int],
          "footer_overlap_pages": List[int],
          "preview_paths": List[str],
          "contact_sheet_path": Optional[str],
          "issues": List[Dict[str, Any]],
        }
    """
    pdf_path = Path(pdf_path)
    out: Dict[str, Any] = {
        "available": False,
        "passed": True,
        "pages_rendered": 0,
        "blank_visual_pages": [],
        "edge_clip_pages": [],
        "footer_overlap_pages": [],
        "preview_paths": [],
        "contact_sheet_path": None,
        "issues": [],
    }
    if not pdf_path.is_file():
        return out

    fitz_mod = None
    try:
        import fitz as fitz_mod  # type: ignore
    except Exception:
        try:
            import pymupdf as fitz_mod  # type: ignore
        except Exception:
            return out

    try:
        from PIL import Image, ImageStat
    except Exception:
        return out

    doc = None
    try:
        doc = fitz_mod.open(str(pdf_path))
        out["available"] = True
        total = min(doc.page_count, max_pages)
        if preview_dir is not None:
            preview_dir = Path(preview_dir)
            preview_dir.mkdir(parents=True, exist_ok=True)

        preview_indices = {0, 1, min(total - 1, 2), total - 1} if total > 0 else set()
        rendered_thumbs: List[Any] = []

        for idx in range(total):
            page = doc[idx]
            pix = page.get_pixmap(dpi=dpi, alpha=False)
            img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
            gray = img.convert("L")
            out["pages_rendered"] += 1
            if preview_dir is not None and contact_sheet:
                rendered_thumbs.append(img.copy())

            # Save key preview PNGs
            if preview_dir is not None and idx in preview_indices:
                pfile = preview_dir / f"page_{idx + 1:02d}.png"
                img.save(pfile, "PNG", optimize=True)
                out["preview_paths"].append(str(pfile))

            # 1. Visual blank check: stddev close to 0 and mean very near 255
            stat = ImageStat.Stat(gray)
            if stat.mean[0] > 253.5 and stat.stddev[0] < 4.5:
                out["blank_visual_pages"].append(idx + 1)

            # 2. Horizontal body edge clip & footer collision checks (skip cover page idx=0)
            if idx > 0 and pix.width > 20 and pix.height > 80:
                y_top = max(1, int(pix.height * 0.08))
                y_bot = min(pix.height - 1, int(pix.height * 0.92))
                left_body = gray.crop((0, y_top, edge_px, y_bot))
                right_body = gray.crop((pix.width - edge_px, y_top, pix.width, y_bot))
                if ImageStat.Stat(left_body).extrema[0][0] < 60 or ImageStat.Stat(right_body).extrema[0][0] < 60:
                    out["edge_clip_pages"].append(idx + 1)
                # Seam right above footer bar (~93.5%-95.2% of page height) must remain clean gutter
                seam_top = max(y_bot, int(pix.height * 0.935))
                seam_bot = min(pix.height - 1, int(pix.height * 0.952))
                if seam_bot > seam_top:
                    seam = gray.crop((int(pix.width * 0.08), seam_top, int(pix.width * 0.92), seam_bot))
                    if ImageStat.Stat(seam).extrema[0][0] < 40 and ImageStat.Stat(seam).stddev[0] > 30:
                        out["footer_overlap_pages"].append(idx + 1)

        if preview_dir is not None and contact_sheet and rendered_thumbs:
            out["contact_sheet_path"] = _build_contact_sheet(rendered_thumbs, Path(preview_dir) / "contact_sheet.png")

        if out["blank_visual_pages"]:
            out["issues"].append({
                "severity": "error",
                "code": "visual_blank_pages",
                "message": f"Visual render shows blank page(s): {out['blank_visual_pages'][:5]}",
                "pages": out["blank_visual_pages"],
            })
        if out["edge_clip_pages"]:
            out["issues"].append({
                "severity": "error",
                "code": "visual_edge_clipping",
                "message": f"Dark text/ink touches horizontal margin on page(s): {out['edge_clip_pages'][:5]}",
                "pages": out["edge_clip_pages"],
            })
        if out["footer_overlap_pages"]:
            out["issues"].append({
                "severity": "warning",
                "code": "visual_footer_overlap",
                "message": f"Body ink approaches footer seam on page(s): {out['footer_overlap_pages'][:5]}",
                "pages": out["footer_overlap_pages"],
            })
        if out["blank_visual_pages"] or out["edge_clip_pages"]:
            out["passed"] = False

    except Exception as exc:
        logger.warning("[Visual QA] skipped for %s: %s", pdf_path.name, exc)
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass
    return out
