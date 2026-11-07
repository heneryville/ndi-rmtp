#!/usr/bin/env python3
"""Render each ward's sacrament and hold cards to 1920x1080 PNGs in sacrament/.

Mac dev tool: rasterises with headless Chrome so the vendored fonts are baked
into the PNG and the Pi never needs them. Wards come from the example configs.

    python3 scripts/render-overlays.py
"""

import base64
import math
import re
import subprocess
import sys
import tempfile
import tomllib
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "sacrament"
FONTS = OUT / "fonts"
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

COPY = {
    "sacrament": ("The Sacrament", 136,
                  ("Please join us in a moment of reverence.", "The stream will resume shortly.")),
    "hold": ("Sacrament Meeting", 112,
             ("The meeting will begin shortly.", "Thank you for joining us.")),
}


def rng(seed):
    """Park-Miller LCG, so the sheaf is identical on every render."""
    def nxt():
        nonlocal seed
        seed = (seed * 16807) % 2147483647
        return seed / 2147483647
    return nxt


def wheat(x, y, h, lean, seed):
    r = rng(seed)
    tx, ty = x + lean, y - h
    s = (f'<path d="M{x} {y} Q{x + lean * 0.2:.1f} {y - h * 0.6:.1f} {tx:.1f} {ty:.1f}" '
         f'stroke="#a88a4c" stroke-width="3" fill="none"/>')
    for i in range(11):
        t = 0.58 + i * 0.038
        px, py = x + lean * t * t, y - h * t
        ang = math.degrees(lean / h) + (24 if i % 2 else -24)
        off = 9 if i % 2 else -9
        s += (f'<g transform="translate({px + off:.1f} {py:.1f}) rotate({ang:.1f})">'
              f'<ellipse rx="8" ry="20" fill="#c2a466" opacity="{0.75 + r() * 0.25:.2f}"/>'
              f'<line x1="0" y1="-20" x2="0" y2="-62" stroke="#c2a466" stroke-width="1.6" opacity=".8"/></g>')
    return s


def sheaf():
    stalks = [(-70, 1), (-35, 2), (0, 3), (30, 4), (65, 5), (-15, 6), (48, 7)]
    return "".join(wheat(470 + (i - 3) * 14, 900, 520 + (i % 3) * 40, lean * 1.8, s * 977)
                   for i, (lean, s) in enumerate(stalks))


def card_svg(ward, kind):
    head, size, (sub1, sub2) = COPY[kind]
    return f"""<svg viewBox="0 0 1920 1080" width="1920" height="1080" xmlns="http://www.w3.org/2000/svg">
  <rect width="1920" height="1080" fill="#e3e7df"/>
  <rect x="48" y="48" width="1824" height="984" fill="none" stroke="#b9a172" stroke-width="2"/>
  <rect x="62" y="62" width="1796" height="956" fill="none" stroke="#b9a172" stroke-width="1" opacity=".6"/>
  {sheaf()}
  <path d="M410 760 Q470 790 530 760" stroke="#7d6a43" stroke-width="5" fill="none"/>
  <g text-anchor="middle" font-family="EB Garamond">
    <text x="1220" y="380" font-size="34" letter-spacing="10" fill="#7d6a43">{escape(ward.upper())}</text>
    <text x="1220" y="540" font-weight="500" font-size="{size}" fill="#2f4337">{head}</text>
    <g stroke="#b9a172" stroke-width="2"><line x1="1050" y1="610" x2="1180" y2="610"/><line x1="1260" y1="610" x2="1390" y2="610"/></g>
    <circle cx="1220" cy="610" r="7" fill="#b9a172"/>
    <text font-style="italic" font-size="46" fill="#4b5c51"><tspan x="1220" y="700">{sub1}</tspan><tspan x="1220" y="764">{sub2}</tspan></text>
  </g>
</svg>"""


def font_face(file, style):
    data = base64.b64encode((FONTS / file).read_bytes()).decode()
    return (f'@font-face {{ font-family: "EB Garamond"; font-style: {style}; font-weight: 400 800; '
            f'src: url(data:font/ttf;base64,{data}) format("truetype"); }}')


def slug(name):
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def wards():
    names = []
    for cfg in sorted(ROOT.glob("config.*.example.toml")):
        for w in tomllib.loads(cfg.read_text())["stream"]["wards"]:
            if w["name"] not in names:
                names.append(w["name"])
    return names


def main():
    faces = font_face("EBGaramond.ttf", "normal") + font_face("EBGaramond-Italic.ttf", "italic")
    with tempfile.TemporaryDirectory() as tmp:
        for ward in wards():
            for kind in COPY:
                page = Path(tmp) / "card.html"
                page.write_text(f"<!doctype html><style>{faces} html,body{{margin:0}} svg{{display:block}}</style>"
                                + card_svg(ward, kind))
                out = OUT / f"{slug(ward)}_{kind}.png"
                # Virtual time lets the embedded fonts finish loading before capture.
                subprocess.run([CHROME, "--headless=new", "--disable-gpu", "--hide-scrollbars",
                                "--force-device-scale-factor=1", "--window-size=1920,1080",
                                "--virtual-time-budget=3000", f"--screenshot={out}", page.as_uri()],
                               check=True, capture_output=True)
                print(out.relative_to(ROOT))


if __name__ == "__main__":
    sys.exit(main())
