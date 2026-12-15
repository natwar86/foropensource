"""Generate the "Free for open source" badge SVGs in assets/badges/.

Run by hand when the badge design or wording changes; CI does not run it.
The text is drawn as outlines from IBM Plex, so a badge looks the same
wherever it is embedded (an <img> SVG cannot load web fonts). Each SVG
switches between its light and dark form with prefers-color-scheme.

    python -m venv /tmp/bv && /tmp/bv/bin/pip install fonttools brotli
    /tmp/bv/bin/python scripts/make_badges.py

build_site.py copies one of these files to /badge/<slug>.svg (44 px) and
/badge/<slug>-small.svg (20 px) for every company, picking the wording
from the offer data (see badge_variant() in build_site.py).
"""

from __future__ import annotations

import io
import urllib.request
from pathlib import Path

from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
from fontTools.ttLib import TTFont

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "assets" / "badges"

FONTS = {
    "sans": "https://fonts.gstatic.com/s/ibmplexsans/v23/zYXGKVElMYYaJe8bpLHnCwDKr932-G7dytD-Dmu1swZSAXcomDVmadSDNF5DB6g4.woff2",  # Plex Sans 600, latin
    "mono": "https://fonts.gstatic.com/s/ibmplexmono/v23/-F63fjptAgt5VM-kVkqdyU8n1i8q1w.woff2",  # Plex Mono 400, latin
}

VARIANTS = {
    "free": "Free for open source",
    "maintainers": "Free for OSS maintainers",
    "credits": "Credits for open source",
    "discount": "Open source discount",
    "listed": "Listed on foropensource",
}
SUB_LARGE = "verified by foropensource.com"
SUB_LARGE_LISTED = "the open source offer registry"
SUB_SMALL = "· foropensource"

# Ink colorway: light page / dark page.
STYLE = """<style>
.bg{fill:#1a1a15}.t{fill:#f2f1ea}.s{fill:#b8b6aa}.cb{fill:#4ade80}.ck{stroke:#1a1a15}
@media (prefers-color-scheme:dark){
.bg{fill:#e6edf3}.t{fill:#0d1117}.s{fill:#57606a}.cb{fill:#1a7f37}.ck{stroke:#e6edf3}}
</style>"""


def load(url: str) -> TTFont:
    data = urllib.request.urlopen(url, timeout=30).read()
    return TTFont(io.BytesIO(data))


def r(v: float) -> str:
    s = f"{v:.1f}".rstrip("0").rstrip(".")
    return "0" if s == "-0" else s


class Face:
    def __init__(self, font: TTFont):
        self.font = font
        self.gs = font.getGlyphSet()
        self.cmap = font.getBestCmap()
        self.upm = font["head"].unitsPerEm
        self.hmtx = font["hmtx"]

    def width(self, text: str, size: float) -> float:
        return sum(self.hmtx[self.cmap[ord(c)]][0] for c in text) * size / self.upm

    def path(self, text: str, size: float, x: float, baseline: float) -> str:
        k = size / self.upm
        parts = []
        for c in text:
            g = self.cmap[ord(c)]
            pen = SVGPathPen(self.gs, ntos=lambda v: r(v))
            self.gs[g].draw(TransformPen(pen, (k, 0, 0, -k, x, baseline)))
            d = pen.getCommands()
            if d:
                parts.append(d)
            x += self.hmtx[g][0] * k
        return " ".join(parts)


def badge(sans: Face, mono: Face, key: str, large: bool) -> str:
    title = VARIANTS[key]
    check = key != "listed"
    if large:
        h, ts, ss, cx, cy, cr, tx = 44, 14, 8.5, 22, 22, 9, 40
        sub = SUB_LARGE_LISTED if key == "listed" else SUB_LARGE
        tw = sans.width(title, ts)
        sw = mono.width(sub, ss)
        w = max(tw, sw) + tx + 18
        text = (f'<path class="t" d="{sans.path(title, ts, tx, 21)}"/>'
                f'<path class="s" d="{mono.path(sub, ss, tx, 34)}"/>')
    else:
        h, ts, ss, cx, cy, cr, tx = 20, 11, 9, 11, 10, 6, 22
        sub = "" if key == "listed" else SUB_SMALL
        tw = sans.width(title, ts)
        sx = tx + tw + 5
        w = (sx + mono.width(sub, ss) if sub else tx + tw) + 10
        text = f'<path class="t" d="{sans.path(title, ts, tx, 14)}"/>'
        if sub:
            text += f'<path class="s" d="{mono.path(sub, ss, sx, 13.6)}"/>'
    w = round(w)
    k = cr / 9
    mark = (f'<path class="ck" d="M{r(cx - 4.5 * k)} {r(cy)} l{r(3 * k)} {r(3 * k)} '
            f'l{r(6 * k)} {r(-6.5 * k)}" fill="none" stroke-width="{r(max(1.6, 2.2 * k))}" '
            f'stroke-linecap="round" stroke-linejoin="round"/>') if check else ""
    label = f"{title}, verified by foropensource.com" if check else title
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" '
            f'viewBox="0 0 {w} {h}" role="img" aria-label="{label}">'
            f"<title>{label}</title>{STYLE}"
            f'<rect class="bg" width="{w}" height="{h}" rx="{h / 2:g}"/>'
            f'<circle class="cb" cx="{cx}" cy="{cy}" r="{cr}"/>{mark}{text}</svg>\n')


def main() -> None:
    sans, mono = Face(load(FONTS["sans"])), Face(load(FONTS["mono"]))
    OUT.mkdir(parents=True, exist_ok=True)
    for key in VARIANTS:
        (OUT / f"{key}.svg").write_text(badge(sans, mono, key, True))
        (OUT / f"{key}-small.svg").write_text(badge(sans, mono, key, False))
    print(f"Wrote {len(VARIANTS) * 2} badges to {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
