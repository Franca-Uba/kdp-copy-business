"""
Image-generation routes shared by G3 (cover) and G4 (interior art).

Every route here costs $0. The research and the licence comparison are in
docs/research/g4_art_generator.md (G3's file points to it).

  hf_space     FLUX.1 [schnell] through Black Forest Labs' own Hugging Face Space,
               via gradio_client (the Space's official API). Works without an
               account on a small daily GPU quota; a free HF account (HF_TOKEN in
               .env) raises it. Model licence: Apache-2.0, commercial use allowed.
  cloudflare   The same model on Cloudflare Workers AI. Free plan: 10,000 neurons
               a day, no card. Needs CF_ACCOUNT_ID + CF_API_TOKEN in .env. Output
               is square (1024x1024); the caller letterboxes, never crops.
               cf_model="klein" picks FLUX.2 [klein] 4B instead (Apache-2.0):
               any size up to ~1920 px, so covers come out portrait at
               1472x1904 for about 310 neurons. Multipart form, no seed.
  placeholder  Deterministic local drawing. Offline tests and dry runs only;
               every result carries "placeholder": true so it can never be
               mistaken for book art.

A route returns (PIL image, provenance dict). It raises BackendError when it
cannot deliver; callers record the failure and never invent an image.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import random
import urllib.error
import urllib.request

from PIL import Image, ImageDraw

FLUX_SCHNELL = {
    "model": "black-forest-labs/FLUX.1-schnell",
    "licence": "Apache-2.0 (commercial use allowed; outputs carry no licence restriction)",
    "licence_url": "https://huggingface.co/black-forest-labs/FLUX.1-schnell",
}
HF_SPACE = "black-forest-labs/FLUX.1-schnell"
CF_MODEL = "@cf/black-forest-labs/flux-1-schnell"
CF_MODELS = {
    "schnell": CF_MODEL,
    "klein": "@cf/black-forest-labs/flux-2-klein-4b",
}
FLUX2_KLEIN = {
    "model": "black-forest-labs/FLUX.2-klein-4B",
    "licence": "Apache-2.0 (commercial use allowed)",
    "licence_url": "https://huggingface.co/black-forest-labs/FLUX.2-klein-4B",
}

# Prompts must not ask for someone else's IP or a living artist's look.
BLOCKED_PROMPT_TERMS = [
    "in the style of", "disney", "pixar", "ghibli", "marvel", "pokemon", "hello kitty",
    "johanna basford", "coco wyo", "basford", "mickey", "barbie", "lego", "snoopy",
    "peppa", "bluey", "harry potter", "star wars", "nintendo", "mario",
]


class BackendError(RuntimeError):
    pass


def load_env(path: str | None = None) -> dict:
    """Read KEY=VALUE lines from .env without printing anything."""
    env = {}
    path = path or os.path.join(os.path.dirname(__file__), "..", "..", ".env")
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return env


def write_json_atomic(path: str, obj) -> None:
    """Write to a temp file, then rename over the real one (AGENT-CONTRACT)."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)


def prompt_problems(prompt: str) -> list[str]:
    low = prompt.lower()
    return [t for t in BLOCKED_PROMPT_TERMS if t in low]


def seed_for(*parts) -> int:
    """Stable seed: the same book, page and attempt always give the same seed."""
    h = hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()
    return int(h[:8], 16) % 2147483647


def _snap(v: int) -> int:
    return max(256, min(2048, int(v) // 16 * 16))


def generate(route: str, prompt: str, seed: int, width: int, height: int,
             colour: bool = False, env: dict | None = None,
             cf_model: str = "schnell") -> tuple[Image.Image, dict]:
    bad = prompt_problems(prompt)
    if bad:
        raise BackendError(f"prompt names protected IP or an artist: {bad}")
    width, height = _snap(width), _snap(height)
    if route == "hf_space":
        return _hf_space(prompt, seed, width, height, env or load_env())
    if route == "cloudflare":
        if cf_model not in CF_MODELS:
            raise BackendError(f"unknown Cloudflare model {cf_model!r}; use {sorted(CF_MODELS)}")
        if cf_model == "klein":
            return _cloudflare(prompt, seed, env or load_env(), "klein", min(width, 1920), min(height, 1920))
        return _cloudflare(prompt, seed, env or load_env())
    if route == "placeholder":
        return _placeholder(prompt, seed, width, height, colour)
    raise BackendError(f"unknown route {route!r}; use hf_space, cloudflare or placeholder")


def _prov(route, prompt, seed, w, h, extra=None):
    p = {"route": route, "prompt": prompt, "seed": seed, "size": f"{w}x{h}",
         **FLUX_SCHNELL, "placeholder": False}
    p.update(extra or {})
    return p


def _hf_space(prompt, seed, w, h, env):
    try:
        from gradio_client import Client
    except ImportError as e:
        raise BackendError("gradio_client not installed: pip install gradio_client") from e
    token = env.get("HF_TOKEN") or None
    try:
        client = Client(HF_SPACE, token=token, verbose=False) if token else Client(HF_SPACE, verbose=False)
        path, used_seed = client.predict(prompt=prompt, seed=seed, randomize_seed=False,
                                         width=w, height=h, num_inference_steps=4,
                                         api_name="/infer")
        im = Image.open(path)
        im.load()
    except Exception as e:  # quota, Space asleep, network: all are "no image"
        msg = str(e).splitlines()[0][:200] if str(e) else type(e).__name__
        raise BackendError(f"Hugging Face Space failed: {msg}") from e
    return im.convert("RGB"), _prov("hf_space", prompt, int(used_seed), *im.size,
                                    {"account": "HF_TOKEN" if token else "anonymous"})


def _cloudflare(prompt, seed, env, model="schnell", w=1024, h=1024):
    acct, tok = env.get("CF_ACCOUNT_ID"), env.get("CF_API_TOKEN")
    if not acct or not tok:
        raise BackendError("Cloudflare route needs CF_ACCOUNT_ID and CF_API_TOKEN in .env")
    url = f"https://api.cloudflare.com/client/v4/accounts/{acct}/ai/run/{CF_MODELS[model]}"
    if model == "klein":
        # FLUX.2 models take multipart form data only, even for a bare prompt
        # (Cloudflare changelog 2025-11-25; checked live 2026-11-08).
        boundary = hashlib.sha256(prompt.encode()).hexdigest()[:32]
        fields = {"prompt": prompt, "width": str(w), "height": str(h)}
        crlf = chr(13) + chr(10)
        body = b"".join((f'--{boundary}{crlf}Content-Disposition: form-data; name="{k}"{crlf}{crlf}{v}{crlf}').encode()
                        for k, v in fields.items()) + f'--{boundary}--{crlf}'.encode()
        ctype = f"multipart/form-data; boundary={boundary}"
    else:
        # Cloudflare's flux-1-schnell schema rejects "seed" (HTTP 400, code 5006,
        # "Additional or unevaluated properties '/seed'"), found live 2026-11-08.
        # So this route can't reproduce a page from its seed; provenance says so.
        body = json.dumps({"prompt": prompt, "steps": 4}).encode()
        ctype = "application/json"
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Authorization": f"Bearer {tok}", "Content-Type": ctype})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            data = json.loads(r.read())
        im = Image.open(io.BytesIO(base64.b64decode(data["result"]["image"])))
        im.load()
    except urllib.error.HTTPError as e:
        # Say why, never echo the token: Cloudflare's error body holds only the reason.
        try:
            why = "; ".join(x.get("message", "") for x in json.loads(e.read()).get("errors", []))[:200]
        except Exception:
            why = ""
        raise BackendError(f"Cloudflare Workers AI failed: HTTP {e.code} {why}".strip()) from e
    except Exception as e:
        raise BackendError(f"Cloudflare Workers AI failed: {type(e).__name__}") from e
    extra = {"model": CF_MODELS[model], "seed_note": f"route ignores seeds; requested {seed}"}
    if model == "klein":
        extra.update({**FLUX2_KLEIN, "model": CF_MODELS[model]})
    return im.convert("RGB"), _prov("cloudflare", prompt, None, *im.size, extra)


def _placeholder(prompt, seed, w, h, colour):
    """Simple shapes, bold outlines. Looks nothing like book art, on purpose."""
    rnd = random.Random(seed)
    bg = (rnd.randint(200, 250), rnd.randint(190, 240), rnd.randint(170, 230)) if colour else (255, 255, 255)
    im = Image.new("RGB", (w, h), bg)
    d = ImageDraw.Draw(im)
    lw = max(4, w // 110)
    for _ in range(rnd.randint(5, 9)):
        x0, y0 = rnd.randint(w // 10, w // 2), rnd.randint(h // 10, h // 2)
        x1, y1 = x0 + rnd.randint(w // 8, w // 3), y0 + rnd.randint(h // 8, h // 3)
        fill = ((rnd.randint(60, 230), rnd.randint(60, 230), rnd.randint(60, 230))
                if colour else None)
        if rnd.random() < 0.5:
            d.ellipse([x0, y0, x1, y1], outline=(0, 0, 0), width=lw, fill=fill)
        else:
            d.rounded_rectangle([x0, y0, x1, y1], radius=lw * 3, outline=(0, 0, 0),
                                width=lw, fill=fill)
    p = _prov("placeholder", prompt, seed, w, h,
              {"model": "local placeholder", "licence": "ours", "placeholder": True})
    return im, p
