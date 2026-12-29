"""
Kettle & Crayon brand kit (AK-45): profile-picture options, YouTube and Pinterest
banners, and a contact sheet, drawn locally with Pillow for $0.

Why code, not AI: on 2026-11-08 the Cloudflare Workers AI free allowance was
already used up by Book #1's art run (HTTP 429), and bold vector shapes read
better at 40 px than generated art. Option B reuses the real Book #1 cover-C
teapot. All lettering is drawn here, never by an image model.

    python tools/brand_kit.py            # writes examples/brand/*.png
"""
from __future__ import annotations

import datetime as dt
import os
from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = os.path.join(os.path.dirname(__file__), "..")
OUT = os.path.join(ROOT, "examples", "brand")
COVER = os.path.join(ROOT, "examples", "covers", "real-2026-11-08", "cover-option-C.png")

# Palette sampled from Book #1 cover option C.
CREAM = (255, 252, 235)
SAGE_DARK = (40, 88, 60)      # title green
SAGE = (122, 158, 112)
ORANGE = (253, 169, 71)       # teapot
ORANGE_DARK = (226, 128, 40)
LAVENDER = (180, 150, 224)
LAV_DARK = (132, 98, 190)
JAM = (123, 1, 22)
TERRACOTTA = (181, 96, 62)    # subtitle
INK = (24, 24, 24)

FONTS = {
    "serif": ["C:/Windows/Fonts/georgiab.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf"],
    "sans": ["C:/Windows/Fonts/segoeuib.ttf", "C:/Windows/Fonts/arialbd.ttf",
             "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"],
}


def font(kind: str, size: int) -> ImageFont.FreeTypeFont:
    for p in FONTS[kind]:
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default(size)


def centred_text(d: ImageDraw.ImageDraw, xy, text, f, fill, **kw):
    d.text(xy, text, font=f, fill=fill, anchor="mm", **kw)


# ------------------------------------------------------------------ emblem ----
def draw_kettle(d: ImageDraw.ImageDraw, cx: int, cy: int, s: float, lw: int):
    """A chubby kettle/teapot, centred near (cx, cy); s = scale (1.0 ~ 1080 canvas)."""
    def P(x, y):
        return (cx + x * s, cy + y * s)
    # spout (left) and handle (right) behind the body
    d.polygon([P(-250, 40), P(-410, -150), P(-360, -175), P(-200, -40)], fill=ORANGE, outline=INK, width=lw)
    d.arc([*P(150, -170), *P(400, 130)], start=-80, end=80, fill=INK, width=int(lw * 2.6))
    d.arc([*P(150, -170), *P(400, 130)], start=-75, end=75, fill=ORANGE_DARK, width=int(lw * 1.2))
    # body
    d.ellipse([*P(-290, -200), *P(290, 250)], fill=ORANGE, outline=INK, width=lw)
    # base
    d.rounded_rectangle([*P(-200, 200), *P(200, 265)], radius=int(25 * s), fill=ORANGE_DARK, outline=INK, width=lw)
    # lid + knob
    d.chord([*P(-190, -265), *P(190, -125)], start=180, end=360, fill=ORANGE, outline=INK, width=lw)
    d.line([P(-195, -195), P(195, -195)], fill=INK, width=lw)
    d.ellipse([*P(-55, -335), *P(55, -235)], fill=ORANGE, outline=INK, width=lw)
    # heart on the body (as on the cover)
    hx, hy, hs = 0, 30, 95
    d.ellipse([*P(hx - hs, hy - hs * .75), *P(hx, hy + hs * .25)], fill=CREAM, outline=INK, width=int(lw * .7))
    d.ellipse([*P(hx, hy - hs * .75), *P(hx + hs, hy + hs * .25)], fill=CREAM, outline=INK, width=int(lw * .7))
    d.polygon([P(hx - hs * .97, hy - hs * .1), P(hx + hs * .97, hy - hs * .1), P(hx, hy + hs * 1.05)],
              fill=CREAM, outline=None)
    d.line([P(hx - hs * .97, hy - hs * .08), P(hx, hy + hs * 1.05), P(hx + hs * .97, hy - hs * .08)],
           fill=INK, width=int(lw * .7), joint="curve")
    # highlight
    d.arc([*P(-240, -150), *P(-60, 60)], start=190, end=250, fill=CREAM, width=int(lw * .9))


def draw_crayon(d: ImageDraw.ImageDraw, x0, y0, length, width, angle_deg, body, band, lw):
    """A crayon drawn on its own layer then rotated, so the caller can lean it."""
    w, h = int(length * 1.25), int(width * 3)
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ld = ImageDraw.Draw(layer)
    top, bot = h // 2 - width // 2, h // 2 + width // 2
    tip = int(width * 1.1)
    ld.polygon([(tip, top), (length, top), (length, bot), (tip, bot), (0, h // 2)],
               fill=body, outline=INK, width=lw)
    ld.polygon([(int(tip * .35), h // 2 - width * .2), (int(tip * .35), h // 2 + width * .2), (0, h // 2)],
               fill=band)
    ld.line([(tip, top), (tip, bot)], fill=INK, width=lw)
    for bx in (int(length * .38), int(length * .70)):
        ld.rectangle([bx, top, bx + int(width * .35), bot], fill=band, outline=INK, width=max(2, lw // 2))
    ld.line([(int(tip * .35), h // 2 - width * .25), (int(tip * .35), h // 2 + width * .25)], fill=INK,
            width=max(2, lw // 2))
    rot = layer.rotate(angle_deg, resample=Image.BICUBIC, expand=True)
    return rot, (int(x0 - rot.width / 2), int(y0 - rot.height / 2))


def leaf(d, cx, cy, rx, ry, lw, fill=SAGE):
    d.ellipse([cx - rx, cy - ry, cx + rx, cy + ry], fill=fill, outline=INK, width=lw)


def option_a(size=1080) -> Image.Image:
    """Kettle + leaning lavender crayon on a sage disc with a cream ring."""
    im = Image.new("RGB", (size, size), SAGE_DARK)
    d = ImageDraw.Draw(im)
    d.ellipse([60, 60, size - 60, size - 60], fill=CREAM)
    s = size / 1080
    draw_kettle(d, int(size * .47), int(size * .55), .95 * s, int(16 * s))
    cr, pos = draw_crayon(d, int(size * .74), int(size * .56), int(470 * s), int(80 * s), 62, LAVENDER, LAV_DARK,
                          int(12 * s))
    im.paste(cr, pos, cr)
    return im


def option_b(size=1080) -> Image.Image:
    """The real Book #1 cover-C teapot, cropped, on cream with a sage ring."""
    cover = Image.open(COVER).convert("RGB")
    # teapot region on the 2550x3300 cover (lid knob to base, spout to handle)
    crop = cover.crop((440, 1640, 1860, 3060))
    im = Image.new("RGB", (size, size), SAGE_DARK)
    inner = int(size * .86)
    disc = Image.new("RGB", (inner, inner), CREAM)
    art = crop.resize((int(inner * 1.02), int(inner * 1.02)), Image.LANCZOS)
    disc.paste(art, ((inner - art.width) // 2, (inner - art.height) // 2 + int(inner * .03)))
    m = Image.new("L", (inner, inner), 0)
    ImageDraw.Draw(m).ellipse([0, 0, inner - 1, inner - 1], fill=255)
    im.paste(disc, ((size - inner) // 2, (size - inner) // 2), m)
    return im


def option_c(size=1080) -> Image.Image:
    """'K&C' monogram in cream on sage, the '&' as a crayon-orange accent."""
    im = Image.new("RGB", (size, size), SAGE_DARK)
    d = ImageDraw.Draw(im)
    d.ellipse([70, 70, size - 70, size - 70], outline=CREAM, width=int(size * .022))
    f = font("serif", int(size * .34))
    fa = font("serif", int(size * .25))
    d.text((size * .30, size * .50), "K", font=f, fill=CREAM, anchor="mm")
    d.text((size * .70, size * .50), "C", font=f, fill=CREAM, anchor="mm")
    d.text((size * .50, size * .55), "&", font=fa, fill=ORANGE, anchor="mm")
    cr, pos = draw_crayon(d, int(size * .5), int(size * .78), int(size * .42), int(size * .065), 0, ORANGE,
                          TERRACOTTA, int(size * .009))
    im.paste(cr, pos, cr)
    return im


# ----------------------------------------------------------------- previews ---
def circle(im: Image.Image, px: int, bg=(255, 255, 255)) -> Image.Image:
    """Downscale and circle-crop the way the apps display it."""
    big = im.resize((px * 4, px * 4), Image.LANCZOS)
    m = Image.new("L", big.size, 0)
    ImageDraw.Draw(m).ellipse([0, 0, big.width - 1, big.height - 1], fill=255)
    out = Image.new("RGB", big.size, bg)
    out.paste(big, (0, 0), m)
    return out.resize((px, px), Image.LANCZOS)


# ------------------------------------------------------------------ banners ---
def cover_scene() -> Image.Image:
    """The whole cover-C still life (lavender, teapot, jam jar, daisies) as one piece."""
    cover = Image.open(COVER).convert("RGB")
    return cover.crop((140, 1320, 2480, 3120))


def paste_fit(dst, src, box):
    x0, y0, x1, y1 = box
    r = min((x1 - x0) / src.width, (y1 - y0) / src.height)
    s = src.resize((int(src.width * r), int(src.height * r)), Image.LANCZOS)
    # drop the cover's own cream so the banner cream shows through
    gray = s.convert("L")
    mask = gray.point(lambda v: 0 if v > 246 else 255).filter(ImageFilter.GaussianBlur(1.2))
    dst.paste(s, (x0 + (x1 - x0 - s.width) // 2, y0 + (y1 - y0 - s.height) // 2), mask)


def scallops(d, W, y, r, fill, up=False):
    """A row of half-circles along an edge (bunting/tablecloth feel)."""
    for x in range(-r, W + r, 2 * r):
        box = [x, y - r, x + 2 * r, y + r]
        d.pieslice(box, 0 if up else 180, 180 if up else 360, fill=fill)


TAGLINE = "Cozy, bold & easy coloring books"
URL = "www.kettleandcrayon.com"


def youtube_banner() -> Image.Image:
    W, H = 2560, 1440
    im = Image.new("RGB", (W, H), CREAM)
    d = ImageDraw.Draw(im)
    # TV-only edges: sage bands with scallops, well outside the safe area
    d.rectangle([0, 0, W, 150], fill=SAGE_DARK)
    scallops(d, W, 150, 40, SAGE_DARK, up=True)
    d.rectangle([0, H - 150, W, H], fill=SAGE_DARK)
    scallops(d, W, H - 150, 40, SAGE_DARK)
    # safe area 1546x423, centred: x 507..2053, y 508..931 -- everything that matters is here
    paste_fit(im, cover_scene(), (520, 515, 1110, 925))
    cx = 1580
    d.text((cx, 640), "Kettle & Crayon", font=font("serif", 104), fill=SAGE_DARK, anchor="mm")
    d.text((cx, 750), TAGLINE, font=font("serif", 48), fill=TERRACOTTA, anchor="mm")
    d.text((cx, 845), URL, font=font("sans", 44), fill=SAGE_DARK, anchor="mm")
    return im


def pinterest_cover() -> Image.Image:
    """16:9. Pinterest prints the name under the cover and overlaps the avatar at
    bottom centre, so this carries only the tagline and the art, centred high."""
    W, H = 1600, 900
    im = Image.new("RGB", (W, H), CREAM)
    d = ImageDraw.Draw(im)
    d.text((W // 2, 95), TAGLINE, font=font("serif", 64), fill=SAGE_DARK, anchor="mm")
    paste_fit(im, cover_scene(), (200, 170, 1400, 860))
    return im


def safe_overlay(im: Image.Image) -> Image.Image:
    """YouTube check view: dim everything outside the 1546x423 safe area."""
    o = im.copy().convert("RGBA")
    shade = Image.new("RGBA", o.size, (0, 0, 0, 110))
    ImageDraw.Draw(shade).rectangle([507, 508, 2053, 931], fill=(0, 0, 0, 0))
    o = Image.alpha_composite(o, shade)
    ImageDraw.Draw(o).rectangle([507, 508, 2053, 931], outline=(220, 0, 0, 255), width=6)
    return o.convert("RGB")


# ------------------------------------------------------------ contact sheet ---
def contact_sheet(opts: dict, yt: Image.Image, pin: Image.Image) -> Image.Image:
    W = 1900
    sheet = Image.new("RGB", (W, 1800), (245, 245, 245))
    d = ImageDraw.Draw(sheet)
    h1, h2 = font("sans", 34), font("sans", 22)
    d.text((40, 30), "Kettle & Crayon brand kit (AK-45), shown at real display sizes", font=h1, fill=INK)
    y = 100
    for key, im in opts.items():
        d.text((40, y), f"Option {key}", font=h1, fill=INK)
        x = 230
        for px, label in ((320, "upload preview 320"), (110, "Instagram 110"), (98, "YouTube 98"),
                          (40, "feed 40"), (32, "comment 32")):
            for bg, dx in (((255, 255, 255), 0), ((18, 18, 18), px + 14)):
                sheet.paste(circle(im, px, bg), (x + dx, y + 40))
            d.text((x, y + 50 + px), label, font=h2, fill=(90, 90, 90))
            x += 2 * px + 50
        y += 430
    d.text((40, y), "YouTube channel art: as a desktop shows it (1546x423 crop, scaled to 1060 wide)", font=h2,
           fill=INK)
    crop = yt.crop((507, 508, 2053, 931)).resize((1060, 290), Image.LANCZOS)
    sheet.paste(crop, (40, y + 35))
    d.text((1140, y), "Pinterest cover (shown 512x288)", font=h2, fill=INK)
    sheet.paste(pin.resize((512, 288), Image.LANCZOS), (1140, y + 35))
    return sheet


def main():
    os.makedirs(OUT, exist_ok=True)
    opts = {"A": option_a(), "B": option_b(), "C": option_c()}
    for k, im in opts.items():
        im.save(os.path.join(OUT, f"profile-option-{k}.png"), optimize=True)
    yt, pin = youtube_banner(), pinterest_cover()
    yt.save(os.path.join(OUT, "youtube-banner-2560x1440.png"), optimize=True)
    safe_overlay(yt).resize((1280, 720), Image.LANCZOS).save(os.path.join(OUT, "check-youtube-safe-area.png"))
    pin.save(os.path.join(OUT, "pinterest-cover-1600x900.png"), optimize=True)
    contact_sheet(opts, yt, pin).save(os.path.join(OUT, "contact-sheet.png"), optimize=True)
    for f in sorted(os.listdir(OUT)):
        p = os.path.join(OUT, f)
        if f.endswith(".png"):
            print(f, Image.open(p).size, f"{os.path.getsize(p) // 1024} KB")


# ------------------------------------------------------------------ status (AK-48)
# The state file used to be written by hand when the kit was built, so it still said
# "the owner uploads the picture, banners and bios by hand" after she had. Now it is derived
# from two facts: the kit files exist, and the owner's reply on the upload card is marked done.
UPLOAD_NEED = "g6_brand_kit-upload-profile"
KIT_FILES = [("Contact sheet (all options at real sizes)", "contact-sheet.png", "image"),
             ("Profile picture, Option A (recommended)", "profile-option-A.png", "image"),
             ("Profile picture, Option B", "profile-option-B.png", "image"),
             ("Profile picture, Option C", "profile-option-C.png", "image"),
             ("YouTube banner 2560x1440", "youtube-banner-2560x1440.png", "image"),
             ("Pinterest cover 1600x900", "pinterest-cover-1600x900.png", "image"),
             ("Bios", "bios.md", "markdown")]


def upload_reply(replies_path: str) -> tuple[dict | None, str | None]:
    """Latest reply on the upload card, or (None, problem). Bad lines are skipped, not fatal."""
    import json
    if not os.path.exists(replies_path):
        return None, None
    last, bad = None, 0
    try:
        with open(replies_path, encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    bad += 1
                    continue
                if isinstance(r, dict) and r.get("need_id") == UPLOAD_NEED:
                    last = r
    except (OSError, UnicodeDecodeError) as e:
        return None, f"replies file unreadable ({type(e).__name__})"
    return last, (f"{bad} unreadable reply line(s) skipped" if bad else None)


def derive_state(root: str) -> dict:
    out_dir = os.path.join(root, "examples", "brand")
    missing = [f for _, f, _ in KIT_FILES if not os.path.exists(os.path.join(out_dir, f))]
    reply, problem = upload_reply(os.path.join(root, "data", "inbox", "replies.jsonl"))
    if missing:
        status, result = "PARTLY BUILT", "FAILED"
        reason = "brand kit incomplete, missing " + ", ".join(missing) + "; run python tools/brand_kit.py"
    elif reply and reply.get("done"):
        status, result = "LIVE", "OK"
        reason = (f"brand kit made and uploaded to Instagram, TikTok, Pinterest and YouTube "
                  f"(the owner, {str(reply.get('at', ''))[:10] or 'date not recorded'})")
    else:
        status, result = "WAITING", "OK"
        reason = "brand kit made; waiting for you to upload the picture, banners and bios"
        if problem and problem.startswith("replies file unreadable"):
            reason += f" ({problem})"
    return {
        "agent_id": "g6_brand_kit", "name": "Brand Kit", "group": "G6", "kind": "code",
        "status": status, "reason": reason, "ticket": "AK-45",
        "last_run": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "last_result": result,
        "inputs": ["examples/covers/real-2026-11-08/cover-option-C.png", "data/inbox/replies.jsonl"],
        "outputs": [{"label": lab, "path": f"examples/brand/{f}", "kind": k} for lab, f, k in KIT_FILES],
        "metrics": {"profile_options": 3, "banners": 2, "bios": 4, "ai_images_used": 0,
                    "files_missing": len(missing), "uploaded": int(bool(reply and reply.get("done")))},
        "quality": {"checked_by": "g0_verifier", "score": None, "note": "not yet checked"},
        "honesty": "live",
    }


def write_status(root: str, state_dir: str) -> dict:
    import json
    s = derive_state(root)
    os.makedirs(state_dir, exist_ok=True)
    path = os.path.join(state_dir, "g6_brand_kit.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(s, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, path)
    return s


if __name__ == "__main__":
    import argparse
    import sys
    if sys.argv[1:2] == ["status"]:
        ap = argparse.ArgumentParser(description="Rewrite g6_brand_kit's state from facts (no images made)")
        ap.add_argument("cmd")
        ap.add_argument("--root", default=ROOT, help="checkout holding examples/brand and data/inbox")
        ap.add_argument("--state-dir", default=os.path.join(ROOT, "data", "state"))
        a = ap.parse_args()
        st = write_status(a.root, a.state_dir)
        print(f"{st['status']}: {st['reason']}")
    else:
        main()
