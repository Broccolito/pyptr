"""Write pyptr's logo files into docs/assets. Run: python dev/logo/make.py (needs rsvg-convert for the PNGs)."""

import json
import shutil
import subprocess
from pathlib import Path

HERE = Path(__file__).parent
OUT = HERE.parent.parent / "docs" / "assets"
GLYPHS = json.loads((HERE / "plex-mono-600.json").read_text())  # outlines of "pyptr", IBM Plex Mono SemiBold (OFL 1.1)

LIGHT = {"ink": "#1c1e22", "s1": "#d9a53a", "s2": "#4f81b6"}
DARK = {"ink": "#efede7", "s1": "#e0b04a", "s2": "#6a9bd0"}
MARK_W, MARK_H, WORD_W = 189, 140, 526


def mark(c):
    return (
        f'<polyline points="20,20 72,70 20,120" fill="none" stroke="{c["ink"]}" stroke-width="26" '
        f'stroke-linecap="square" stroke-linejoin="miter"/>'
        f'<rect x="99" y="70" width="16" height="50" fill="{c["s1"]}"/>'
        f'<rect x="127" y="20" width="60" height="100" fill="{c["s2"]}"/>'
    )


def word(c, x=231, baseline=120, x_height=50):
    scale = x_height / GLYPHS["xh"]
    out = []
    for ch in "pyptr":
        g = GLYPHS["glyphs"][ch]
        out.append(
            f'<path transform="translate({x:.2f},{baseline}) scale({scale:.5f},{-scale:.5f})" d="{g["d"]}" fill="{c["ink"]}"/>'
        )
        x += g["adv"] * scale
    return "".join(out)


def svg(w, h, body, title):
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" role="img" '
        f'aria-label="{title}"><title>{title}</title>{body}</svg>\n'
    )


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    files = {
        "logo.svg": svg(MARK_W, MARK_H, mark(LIGHT), "pyptr logo"),
        "logo-dark.svg": svg(MARK_W, MARK_H, mark(DARK), "pyptr logo"),
        "logo-wordmark.svg": svg(WORD_W, 144, mark(LIGHT) + word(LIGHT), "pyptr"),
        "logo-wordmark-dark.svg": svg(WORD_W, 144, mark(DARK) + word(DARK), "pyptr"),
        "favicon.svg": svg(  # the mark on a grid of 16 pixels, so that the bars stay sharp in a browser tab
            16,
            16,
            "<style>@media (prefers-color-scheme: dark){.ink{stroke:#efede7}}</style>"
            f'<polyline class="ink" points="1.6,3.8 5.5,8 1.6,12.2" fill="none" stroke="{LIGHT["ink"]}" '
            'stroke-width="2.2" stroke-linecap="square"/>'
            f'<rect x="8" y="8" width="2" height="4" fill="{LIGHT["s1"]}"/>'
            f'<rect x="11" y="4" width="5" height="8" fill="{LIGHT["s2"]}"/>',
            "pyptr",
        ),
    }
    for name, text in files.items():
        (OUT / name).write_text(text)
    if shutil.which("rsvg-convert"):
        for name, width in (("logo", 378), ("logo-dark", 378), ("logo-wordmark", 1052), ("logo-wordmark-dark", 1052)):
            subprocess.run(
                ["rsvg-convert", "-w", str(width), OUT / f"{name}.svg", "-o", OUT / f"{name}.png"], check=True
            )


if __name__ == "__main__":
    main()
