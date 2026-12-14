#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Agri Learning Point - Branding, Social Channels & Template Configuration
========================================================================
Centralized configuration for the Exam-Genius-style Bilingual PDF layout,
cover page badges, curved top header banner, watermark, and 3 social handles:
  1. YouTube Channel: Agri Learning Point
  2. Telegram Channel 1: Agri Learning Point
  3. Telegram Channel 2: Agri Quiz World
"""

from __future__ import annotations
from pathlib import Path
from typing import Any, Dict, List

ROOT_DIR = Path(__file__).resolve().parent.parent

BRANDING_CONFIG: Dict[str, Any] = {
    # Brand Identity & Team
    "brand_title_upper": "AGRI LEARNING POINT",
    "team_branding": "BY SATYAM SIR & TEAM",
    "tagline": "DAILY CURRENT AFFAIRS | UNIVERSAL EXAM EDITION",
    "presents_text": "Presents",
    "cover_hero_lines": ["DAILY", "CURRENT", "AFFAIRS"],
    "bilingual_tag": "In Bilingual (Hindi + English)",
    "bottom_tagline": "Achieve Success with Agri Learning Point • BY SATYAM SIR & TEAM — Universal Competitive Exam Current Affairs & Agriculture Edition!",

    # Cover Page 5 Exam Pill Badges (All Competitive Exams + Specialist Agri)
    "cover_exam_badges": [
        {"label": "UPSC / STATE PCS", "icon": "pillar"},
        {"label": "SSC / RAILWAY", "icon": "state"},
        {"label": "BANKING / RBI", "icon": "bank"},
        {"label": "AGRI / NABARD", "icon": "leaf"},
        {"label": "DEFENCE / FCI", "icon": "user"},
    ],

    # Content Page Curved Top Header Banner
    "header_line_1": "DAILY CURRENT AFFAIRS | UNIVERSAL EXAM EDITION",
    "header_line_2": "UPSC | STATE PCS | SSC | RAILWAY | BANKING | NABARD | FCI | AGRI",
    "header_link_text": "t.me/agrilearningpoint",
    "header_link_url": "https://t.me/agrilearningpoint",

    # Content Page Bottom Social Bar (Strictly the 3 channels owned by user)
    "social_handles": [
        {
            "platform": "youtube",
            "label": "Agri Learning Point",
            "url": "https://www.youtube.com/@agrilearningpoint",
        },
        {
            "platform": "telegram",
            "label": "Agri Learning Point",
            "url": "https://t.me/agrilearningpoint",
        },
        {
            "platform": "telegram",
            "label": "Agri Quiz World",
            "url": "https://t.me/agriquizworld",
        },
    ],

    # Asset Paths
    "logo_path": str(ROOT_DIR / "assets" / "logo.png"),
    "watermark_path": str(ROOT_DIR / "assets" / "watermark_logo.png"),
}

# Unified editorial PDF color palette (Deep Green primary + Golden Yellow accent)
BRAND_PALETTE: Dict[str, str] = {
    "primary": "#0B4F35",        # Deep Forest Green (primary brand identity)
    "primary_dark": "#063322",   # Deep Pine Slate
    "secondary": "#14532D",      # Rich Emerald Green
    "accent_green": "#15803D",   # Editorial Forest Highlight
    "light_green_bg": "#ECFDF5", # Soft Mint-Green Box
    "border_green": "#6EE7B7",   # Crisp Sage-Green Border
    "badge_bg": "#FEF3C7",       # Warm Golden Cream Pill
    "badge_text": "#92400E",     # Deep Amber Pill Text
    "dark_text": "#0F172A",      # Charcoal Primary Text
    "body_text": "#1E293B",      # Slate Dark
    "body_hindi": "#1E293B",     # Hindi Text Slate
    "muted_text": "#475569",     # Subtitle & Meta Gray
    "border_light": "#CBD5E1",   # Clean Border
    "card_bg": "#F8FAF9",        # Light Neutral Reading Surface
    "card_border": "#BBF7D0",    # Soft Green-Tinted Card Border
    "gold_accent": "#D97706",    # Golden Yellow Accent
    "white": "#FFFFFF",
}
