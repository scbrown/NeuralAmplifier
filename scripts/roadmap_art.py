#!/usr/bin/env python3
"""Draw the two pictures ROADMAP.md needs: the animated timeline and the reserves chart.

    python3 scripts/roadmap_art.py

Standard library only, and the same input always gives the same bytes. The timeline's text
lives in BLOCKS below; keep it in step with the tables in ROADMAP.md. The chart is computed
from the committed run in evals/runs/na-6db, so nobody types its numbers by hand.

GitHub shows these through an <img> tag, where scripts and outside files do not load. So the
pixel art is drawn here, embedded as PNG data URIs, and moved with CSS alone. All motion sits
inside `prefers-reduced-motion: no-preference`: the picture at rest is the finished one.
"""

from __future__ import annotations

import base64
import json
import math
import random
import struct
import zlib
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "assets" / "roadmap"

BLOCKS = [
    (
        "NOW",
        "December 2026",
        "#ffb642",
        "suit",
        [
            ("A first game with a person", "Ten turns, and how long you wait"),
            ("A free copilot", "Suggestions from a model you run"),
            ("Keep up with Thinker", "Merge the newest upstream work"),
        ],
    ),
    (
        "NEXT",
        "January, February 2027",
        "#ee7a4a",
        "rover",
        [
            ("Units that move", "The engine's unit AI, on our side"),
            ("Rivals with a stance", "Set in a review, not base by base"),
            ("Skills from practice", "Tried on saves, used next game"),
            ("Plans that last", "Made one turn, checked ten later"),
        ],
    ),
    (
        "LATER",
        "March, April, May 2027",
        "#8fce5f",
        "dome",
        [
            ("A stance for your faction", "You set it, Thinker carries it out"),
            ("Fronts, not single fights", "War aims the brain can plan for"),
            ("One whole game", "An LLM faction plays to the end"),
            ("First contact with GLSMAC", "One move, there and back"),
        ],
    ),
]

ALT = (
    "Six months at a glance, December 2026 to May 2027. An amber signal leaves a satellite, "
    "grows stronger as it falls and lights each plan on its way to a base on a red planet. "
    + " ".join(
        f"{name.capitalize()}, {when}: " + "; ".join(title for title, _ in items) + "."
        for name, when, _, _, items in BLOCKS
    )
)

INK, SOFT, PANEL, EDGE = "#f8e7cb", "#cdb596", "#17101a", "#4a2a2c"
FONT = "ui-monospace,SFMono-Regular,Menlo,Consolas,'DejaVu Sans Mono',monospace"

# ── Pixel art ────────────────────────────────────────────────────────────────

COLOURS = {
    "k": "#120c14",
    "d": "#3b2a35",
    "m": "#7c6470",
    "w": "#e8d9c4",
    "a": "#ffb642",
    "o": "#c9702a",
    "r": "#8c3322",
    "R": "#b94a2c",
    "g": "#2f6b3a",
    "G": "#5fae4c",
    "l": "#b6e67a",
    "c": "#6fc7c0",
}

SPRITES = {
    "satellite": """
bbbbb......bbbbb
cdcdc.mmmm.cdcdc
dcdcdmwwwwmdcdcd
cdcdc.mwwm.cdcdc
bbbbb..mm..bbbbb
.......mm.......
......maam......
.......aa.......""".replace("b", "m"),
    "suit": """
...mmmm...
..mwwwwm..
..waaaow..
..waaoow..
..mwwwwm..
.dwwwwwwd.
.dwmccmwd.
.dwmccmwd.
.w.wwww.w.
...wddw...
...w..w...
..dd..dd..""",
    "rover": """
......l.........
......m.........
...mmmmmmmm.....
..mwaawwwwwm....
..waaawwwwwwmm..
.mwwwwwwwwwwwwm.
.dddddddddddddd.
.dkkd.dkkd.dkkd.
.kmmk.kmmk.kmmk.
..kk...kk...kk..""",
    "dome": """
.......a........
.......m........
.....mmmmmm.....
...mmwwwwwwmm...
..mwwcwwwwcwwm..
.mwwwwwwwwwwwwm.
.mwaawwaawwaawm.
mwwaawwaawwaawwm
mwwwwwwkkwwwwwwm
dddddddkkddddddd""",
}


def rgba(colour: str) -> tuple[int, int, int, int]:
    return int(colour[1:3], 16), int(colour[3:5], 16), int(colour[5:7], 16), 255


class Canvas:
    """A small RGBA pixel grid that can write itself as a PNG data URI."""

    def __init__(self, width: int, height: int):
        self.w, self.h = width, height
        self.px = [[(0, 0, 0, 0)] * width for _ in range(height)]

    def dot(self, x: int, y: int, colour: str) -> None:
        if 0 <= x < self.w and 0 <= y < self.h:
            self.px[y][x] = rgba(colour)

    def sprite(self, x: int, y: int, name: str) -> None:
        for dy, row in enumerate(SPRITES[name].strip().splitlines()):
            for dx, key in enumerate(row):
                if key != ".":
                    self.dot(x + dx, y + dy, COLOURS[key])

    def stalk(self, x: int, y: int, height: int) -> None:
        """One fungus stalk, rooted at (x, y) and grown upwards with a glowing cap."""
        for i in range(height):
            self.dot(x, y - i, COLOURS["g" if i < height * 0.6 else "G"])
        top = y - height
        for dx, dy, key in (
            (-1, 0, "g"),
            (0, 0, "G"),
            (1, 0, "g"),
            (-1, -1, "G"),
            (0, -1, "l"),
            (1, -1, "G"),
            (0, -2, "l"),
        ):
            self.dot(x + dx, top + dy, COLOURS[key])
        if height > 5:
            self.dot(x + 1, y - height // 2, COLOURS["G"])
            self.dot(x + 2, y - height // 2 - 1, COLOURS["l"])

    def uri(self) -> str:
        raw = b"".join(b"\0" + b"".join(bytes(p) for p in row) for row in self.px)

        def chunk(kind: bytes, data: bytes) -> bytes:
            crc = zlib.crc32(kind + data)
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)

        head = struct.pack(">IIBBBBB", self.w, self.h, 8, 6, 0, 0, 0)
        png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head)
        png += chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b"")
        return "data:image/png;base64," + base64.b64encode(png).decode()


def image(canvas: Canvas, x: float, y: float, scale: float, css: str = "") -> str:
    return (
        f'<image class="px {css}" x="{x:g}" y="{y:g}" width="{canvas.w * scale:g}" '
        f'height="{canvas.h * scale:g}" href="{canvas.uri()}"/>'
    )


def sprite(name: str) -> Canvas:
    rows = SPRITES[name].strip().splitlines()
    canvas = Canvas(max(map(len, rows)), len(rows))
    canvas.sprite(0, 0, name)
    return canvas


def clump(heights: list[int]) -> Canvas:
    canvas = Canvas(len(heights) * 3 + 3, max(heights) + 4)
    for i, height in enumerate(heights):
        canvas.stalk(2 + i * 3, canvas.h - 1, height)
    return canvas


def landscape(width: int, height: int) -> Canvas:
    """The surface: two dithered ridges of red rock with the base standing on the near one."""
    canvas = Canvas(width, height)
    noise = random.Random(2101)
    for top, sway, light, dark in ((8, 5, "#5a2224", "#3a171f"), (24, 4, "#b94a2c", "#7a2c20")):
        for x in range(width):
            ridge = top + sway * math.sin(x / 17 + top) + sway * 0.5 * math.sin(x / 5.3 + top)
            for y in range(int(ridge), height):
                depth = (y - ridge) / 22
                lit = depth < 0.12 or noise.random() > depth + 0.25 * ((x + y) % 2)
                canvas.dot(x, y, light if lit else dark)
    return canvas


# ── The timeline ─────────────────────────────────────────────────────────────

W, SPINE, TEXT = 400, 34, 82
CYCLE, FALL = 24, 0.5  # seconds per loop, and the share of it the signal spends falling


def timeline() -> str:
    body: list[str] = []
    keyframes: list[str] = []
    lit: list[tuple[str, float]] = []
    top = 92

    def light(y: float) -> str:
        name = f"on{len(lit)}"
        lit.append((name, y))
        return name

    y = top + 18
    for number, (name, when, colour, art, items) in enumerate(BLOCKS):
        tall = 62 + 48 * len(items)
        body.append(
            f'<rect x="60" y="{y}" width="328" height="{tall}" rx="6" fill="{PANEL}" '
            f'stroke="{EDGE}"/><rect x="60" y="{y}" width="4" height="{tall}" fill="{colour}"/>'
        )
        body.append(
            f'<text x="{TEXT - 4}" y="{y + 25}" font-size="17" font-weight="700" '
            f'letter-spacing="2" fill="{colour}">{name}</text>'
            f'<text x="{TEXT - 4}" y="{y + 43}" font-size="13.5" fill="{SOFT}">{when}</text>'
        )
        picture = sprite(art)
        body.append(image(picture, 378 - picture.w * 3, y + 9, 3))
        for i, (title, line) in enumerate(items):
            at = y + 74 + 48 * i
            body.append(
                f'<rect x="{TEXT - 6}" y="{at - 11}" width="10" height="10" fill="{EDGE}"/>'
                f'<rect class="{light(at - 6)}" x="{TEXT - 6}" y="{at - 11}" width="10" '
                f'height="10" fill="{colour}"/>'
                f'<text x="{TEXT + 14}" y="{at}" font-size="16" font-weight="700" '
                f'fill="{INK}">{escape(title)}</text>'
                f'<text x="{TEXT + 14}" y="{at + 18}" font-size="13.5" '
                f'fill="{SOFT}">{escape(line)}</text>'
            )
        # Fungus takes the panel's lower corner once the signal has passed: more each time.
        growth = clump([[5, 8], [6, 10, 7], [7, 11, 13, 8]][number])
        grown = light(y + tall)
        body.append(image(growth, 384 - growth.w * 2, y + tall - growth.h * 2, 2, grown))
        y += tall + 16

    ground, scale = y - 6, 2.5
    height = ground + 150
    base = sprite("dome")
    base_x, base_y = 168, ground + 32
    glow = light(base_y)

    # The signal: a wave whose swing grows as it falls, which is what an amplifier does.
    start, end = 62, base_y + 10
    points = []
    for step in range(0, int(end - start) + 1, 3):
        share = step / (end - start)
        swing = 2 + 17 * share**1.2
        points.append(f"{SPINE + swing * math.sin(step / 9):.1f} {start + step}")
    wave = "M" + "L".join(points)
    landed = points[-1].split()[0]

    for name, at in lit:
        p = 100 * FALL * min(1, max(0, (at - start) / (end - start)))
        keyframes.append(
            f"@keyframes {name}{{0%,{p:.1f}%{{opacity:0}}{p + 1.2:.1f}%,97%{{opacity:1}}"
            f"100%{{opacity:0}}}}.{name}{{animation:{name} {CYCLE}s linear infinite}}"
        )

    noise = random.Random(7)
    stars = "".join(
        f'<rect x="{noise.randrange(4, W - 4)}" y="{noise.randrange(6, height - 170)}" '
        f'width="2" height="2" fill="{noise.choice(["#6b5566", "#8d7a80", "#4d3d50"])}"/>'
        for _ in range(110)
    )
    field = Canvas(160, 26)
    for x in range(1, 160, 3):
        if not 60 < x < 100:
            field.stalk(x, 25, noise.randrange(3, 15 if x < 46 or x > 118 else 8))

    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {height:g}" \
width="{W}" height="{height:g}" role="img" aria-label="{escape(ALT)}" font-family="{FONT}">
<title>Neural Amplifier roadmap, December 2026 to May 2027</title>
<style>
.px{{image-rendering:pixelated}}
@media (prefers-reduced-motion:no-preference){{
@keyframes fall{{0%{{transform:scaleY(0)}}{100 * FALL:g}%,100%{{transform:scaleY(1)}}}}
@keyframes ride{{0%{{transform:translateY(0);opacity:1}}{100 * FALL:g}%{{transform:\
translateY({end - start:g}px);opacity:1}}{100 * FALL + 1:g}%,100%{{transform:\
translateY({end - start:g}px);opacity:0}}}}
@keyframes fade{{0%,97%{{opacity:1}}100%{{opacity:0}}}}
@keyframes blink{{0%,60%{{opacity:1}}61%,100%{{opacity:.25}}}}
.fall{{transform-origin:0 {start}px;animation:fall {CYCLE}s linear infinite}}
.ride{{animation:ride {CYCLE}s linear infinite}}
.fade{{animation:fade {CYCLE}s linear infinite}}
.blink{{animation:blink 2s step-end infinite}}
{chr(10).join(keyframes)}
}}
@media (prefers-reduced-motion:reduce){{.ride{{display:none}}}}
</style>
<defs>
<linearGradient id="sky" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#0c0912"/>\
<stop offset=".6" stop-color="#1f0f1c"/><stop offset="1" stop-color="#5a2420"/></linearGradient>
<clipPath id="heard"><rect class="fall" x="0" y="{start}" width="60" height="{end - start:g}"/>\
</clipPath>
<clipPath id="frame"><rect width="{W}" height="{height:g}" rx="12"/></clipPath>
</defs>
<g clip-path="url(#frame)">
<rect width="{W}" height="{height:g}" fill="url(#sky)"/>
{stars}
{image(landscape(160, 64), 0, ground - 8, scale)}
{image(sprite("satellite"), SPINE - 24, 20, 3)}
<rect class="blink" x="{SPINE - 3}" y="38" width="6" height="6" fill="#ffb642"/>
<text x="{TEXT - 4}" y="38" font-size="19" font-weight="700" \
fill="{INK}">Six months of signal</text>
<text x="{TEXT - 4}" y="60" font-size="13.5" fill="{SOFT}">Targets, not promises.</text>
<text x="{TEXT - 4}" y="78" font-size="13.5" fill="{SOFT}">Dates will move.</text>
<path d="{wave}" fill="none" stroke="#6b4a35" stroke-width="2"/>
<g class="fade" clip-path="url(#heard)"><path d="{wave}" fill="none" stroke="#ffb642" \
stroke-width="3"/></g>
<rect class="ride" x="{SPINE - 26}" y="{start - 2}" width="52" height="4" fill="#fff1cf"/>
{chr(10).join(body)}
{image(base, base_x, base_y, 4)}
<path d="M{landed} {end - 1:g}H{base_x}" stroke="#ffb642" stroke-width="3" class="{glow}"/>
<g class="{glow}" fill="#ffe2a0"><rect x="{base_x + 28}" y="{base_y - 6}" width="4" height="8"/>
<rect x="{base_x + 12}" y="{base_y + 24}" width="8" height="8"/>
<rect x="{base_x + 28}" y="{base_y + 24}" width="8" height="8"/>
<rect x="{base_x + 44}" y="{base_y + 24}" width="8" height="8"/></g>
{image(field, 0, height - 26 * scale, scale)}
</g>
</svg>
"""


# ── The chart ────────────────────────────────────────────────────────────────

RUN = ROOT / "evals" / "runs" / "na-6db"
ARMS = [
    # arm, name, colour, and where its label ends: x, and y as an energy value
    ("baseline", "Engine alone", "#2f9ac4", 290, 2300),
    ("brain-directive", "Brain + 1 order", "#c98a1e", 322, 790),
    ("brain", "Brain alone", "#d1477a", 384, 350),
]


def reserves(arm: str) -> dict[int, int]:
    """Energy in the bank at the last record of each turn, as scripts/ab_outcomes.py reads it."""
    series: dict[int, int] = {}
    for line in (RUN / f"{arm}.faction7.jsonl").read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        value = record.get("metrics", {}).get("energy_reserves")
        if value is not None:
            series[record["turn"]] = value
    return series


def chart() -> str:
    left, right, top, bottom = 50, 384, 76, 376
    lines, ends = [], []
    first, last, peak = 101, 140, 2750

    def at(turn: int, value: float) -> tuple[float, float]:
        return (
            left + (right - left) * (turn - first) / (last - first),
            bottom - (bottom - top) * value / peak,
        )

    for value in (0, 1000, 2000):
        y = at(first, value)[1]
        lines.append(
            f'<path d="M{left} {y:.1f}H{right}" stroke="#3a2a35"/><text x="{left - 6}" '
            f'y="{y + 4:.1f}" text-anchor="end" font-size="12" fill="{SOFT}">{value:,}</text>'
        )
    for turn in (101, 120, 140):
        x = at(turn, 0)[0]
        anchor = {101: "start", 140: "end"}.get(turn, "middle")
        lines.append(
            f'<text x="{x:.1f}" y="{bottom + 18}" text-anchor="{anchor}" font-size="12" '
            f'fill="{SOFT}">turn {turn}</text>'
        )
    for arm, name, colour, end_x, end_value in ARMS:
        series = reserves(arm)
        path = "L".join("{:.1f} {:.1f}".format(*at(t, v)) for t, v in sorted(series.items()))
        x, y = at(last, series[last])
        lines.append(
            f'<path d="M{path}" fill="none" stroke="{colour}" stroke-width="2.5" '
            f'stroke-linejoin="round"/><circle cx="{x:.1f}" cy="{y:.1f}" r="4.5" '
            f'fill="{colour}" stroke="{PANEL}" stroke-width="2"/>'
        )
        label = f"{name}: {series[last]:,}"
        # The label keeps clear of every line; the swatch in front carries the colour.
        text_y = at(last, end_value)[1]
        ends.append(
            f'<rect x="{end_x - len(label) * 7.9 - 16:.1f}" y="{text_y - 9:.1f}" width="10" '
            f'height="10" fill="{colour}"/><text x="{end_x}" y="{text_y:.1f}" '
            f'text-anchor="end" font-size="13" font-weight="700" textLength='
            f'"{len(label) * 7.9:.1f}" fill="{INK}">{label}</text>'
        )
    title = "Energy in the bank, turns 101 to 140"
    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 410" width="400" \
height="410" role="img" aria-label="{title}" font-family="{FONT}">
<rect width="400" height="410" rx="12" fill="{PANEL}"/>
<text x="16" y="30" font-size="15" font-weight="700" fill="{INK}">Energy in the bank</text>
<text x="16" y="50" font-size="13" fill="{SOFT}">One saved game, played on three ways</text>
{chr(10).join(lines + ends)}
</svg>
"""


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    for file, text in (("timeline.svg", timeline()), ("reserves.svg", chart())):
        (OUT / file).write_text(text, encoding="utf-8")
        print(f"{OUT.relative_to(ROOT) / file}: {len(text.encode()):,} bytes")
