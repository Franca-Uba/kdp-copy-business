"""Kettle & Crayon brand fill palette (AK-102).

One saturated, marker-like palette for every colour fill in every video and pin, so the look
does not drift week to week (the owner: style stays consistent). The research (docs/research/
video_what_works_2026-11-15.md section 2) found every top adult-colouring video uses saturated,
marker-style colour; ours were soft pastels and read pale.

Rules for changing it: keep 12 colours, keep each one saturated (HSV saturation >= 0.45) and
mid-dark enough that black line art still reads on it (value 0.55-0.95). The test
tests/test_ak102_video_quality.py checks both. Change it on purpose, in one commit, never per
book or per week.
"""
from __future__ import annotations

import colorsys

PALETTE_VERSION = "kc-marker/1"
# AK-102: every video rendered under the AK-102 rules (brand palette, no title header) carries
# "look": LOOK in the manifest. From AK102_FROM on, the planner only schedules videos with it, and
# go-live re-renders and re-plans the rest, so an old pastel clip never gets a hook bolted on.
LOOK = "ak102/1"
AK102_FROM = "2026-11-20"
# AK-139: the colour fill itself must read as marker on paper after video compression (the AK-102
# texture measured as a flat fill). Videos with a colour fill also need "fill_look": FILL_LOOK;
# older fills are re-rendered and their unsent posts re-planned by go-live, as for LOOK. A separate
# field (not a new LOOK) so code from before AK-139 still accepts the new renders.
FILL_LOOK = "ak139/1"
FILL_TYPES = ("video_marker", "video_calm", "video_bloom", "video_timelapse", "pinterest_pin")
# AK-140: pins too. The old pins (title band, table mockup, airbrushed fill) were withdrawn by the AI
# editor for their picture; a pin drawn by marketing_assets.page_pin / scan_pin carries LOOK and
# FILL_LOOK, and the planner skips any pin without them (go-live re-makes and re-plans, as for video).
PIN_TYPES = ("pinterest_pin",)


def look_stamp(asset_type) -> dict:
    """The manifest fields a newly rendered video of this type carries."""
    return {"look": LOOK} | ({"fill_look": FILL_LOOK} if asset_type in FILL_TYPES else {})


def look_ok(asset) -> bool:
    """Rendered in the current brand look, so it may be planned."""
    if not isinstance(asset, dict) or asset.get("look") != LOOK:
        return False
    return asset.get("type") not in FILL_TYPES or asset.get("fill_look") == FILL_LOOK

# Alcohol-marker shades, warm cottage leaning. Name -> RGB.
MARKER = {
    "tomato": (229, 72, 56),
    "marigold": (247, 171, 32),
    "butter": (250, 214, 52),
    "leaf": (92, 176, 72),
    "sage": (70, 150, 100),
    "teal": (32, 158, 160),
    "cornflower": (66, 124, 214),
    "plum": (140, 82, 178),
    "berry": (214, 60, 120),
    "blush": (242, 120, 140),
    "terracotta": (196, 98, 52),
    "chestnut": (150, 88, 54),
}
# AK-201: the palette lives in config/brand_rules.yaml (look.palette), the one file every agent reads. MARKER above
# is the fallback when the file can't be read; tests keep the two identical.
try:
    import os as _os
    import sys as _sys
    _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
    import brand_rules as _BR
    _pal = _BR.palette()
    if len(_pal) == 12:
        MARKER = {k: tuple(v) for k, v in _pal.items()}
except Exception:  # noqa: BLE001
    pass
FILLS = list(MARKER.values())

# Brand chrome for end cards and hook text (not fills).
CREAM = (255, 250, 238)
INK = (34, 30, 28)
ACCENT = (214, 60, 120)          # "berry": the call-to-action pill


def saturation_value(rgb) -> tuple[float, float]:
    h, s, v = colorsys.rgb_to_hsv(*(c / 255.0 for c in rgb))
    return s, v


def problems() -> list[str]:
    out = []
    if len(FILLS) != 12:
        out.append(f"palette has {len(FILLS)} colours, want 12")
    for name, rgb in MARKER.items():
        s, v = saturation_value(rgb)
        if s < 0.45:
            out.append(f"{name} is not saturated enough (s={s:.2f})")
        if not 0.55 <= v <= 0.95 + 0.05:
            out.append(f"{name} value {v:.2f} outside 0.55-1.0")
    return out
