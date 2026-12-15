"""Render docs/demo.gif from the real output of `ostrict demo`.

The GIF is drawn from whatever `ostrict demo` prints, so it cannot show numbers
the demo did not produce. Pillow is the only requirement and it is not a
dependency of ostrict:

    pip install pillow
    ostrict demo | python scripts/demo_gif.py docs/demo.gif
"""

from __future__ import annotations

import re
import sys
import textwrap
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

COLS = 96
FONT_SIZE = 15
PAD = 18
BG = (24, 26, 33)
FG = (214, 218, 226)
DIM = (128, 136, 150)
PROMPT = (120, 190, 255)
GOOD = (110, 200, 120)
BAD = (235, 110, 100)
BOLD_FG = (245, 247, 250)

FONT_DIR = Path("C:/Windows/Fonts")
FONT_CANDIDATES = [
    FONT_DIR / "consola.ttf",
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"),
    Path("/System/Library/Fonts/Menlo.ttc"),
]
BOLD_CANDIDATES = [
    FONT_DIR / "consolab.ttf",
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf"),
    Path("/System/Library/Fonts/Menlo.ttc"),
]

STATUS = re.compile(r"\b(\d+)/(\d+) ok\b")


def _font(paths: list[Path]) -> ImageFont.FreeTypeFont:
    for path in paths:
        if path.exists():
            return ImageFont.truetype(str(path), FONT_SIZE)
    raise SystemExit("no monospace font found; edit FONT_CANDIDATES")


def _wrap(lines: list[str]) -> list[str]:
    out: list[str] = []
    for line in lines:
        line = line.rstrip()
        if len(line) <= COLS:
            out.append(line)
        else:
            out.extend(textwrap.wrap(line, COLS, subsequent_indent="  "))
    return out


def _spans(line: str) -> list[tuple[str, tuple[int, int, int], bool]]:
    """Split a line into (text, colour, bold) runs."""
    if line.startswith("$ "):
        return [("$ ", PROMPT, True), (line[2:], BOLD_FG, True)]
    if line.startswith("#"):
        return [(line, DIM, False)]
    if line.startswith(("column ", "Why the first drafts miss")):
        return [(line, BOLD_FG, True)]
    if set(line) <= {"-"} and line:
        return [(line, DIM, False)]
    runs: list[tuple[str, tuple[int, int, int], bool]] = []
    pos = 0
    for m in STATUS.finditer(line):
        runs.append((line[pos : m.start()], FG, False))
        good = m.group(1) == m.group(2)
        runs.append((m.group(0), GOOD if good else BAD, True))
        pos = m.end()
    runs.append((line[pos:], FG, False))
    return runs


class Screen:
    def __init__(self, rows: int):
        self.regular = _font(FONT_CANDIDATES)
        self.bold = _font(BOLD_CANDIDATES)
        box = self.regular.getbbox("M" * COLS)
        self.char_w = (box[2] - box[0]) / COLS
        self.line_h = int(FONT_SIZE * 1.45)
        self.size = (int(self.char_w * COLS) + 2 * PAD, self.line_h * rows + 2 * PAD)

    def frame(self, lines: list[str], cursor: bool = False) -> Image.Image:
        img = Image.new("RGB", self.size, BG)
        draw = ImageDraw.Draw(img)
        y = PAD
        for line in lines:
            x = PAD
            for text, colour, bold in _spans(line):
                draw.text((x, y), text, font=self.bold if bold else self.regular, fill=colour)
                x += self.char_w * len(text)
            y += self.line_h
        if cursor and lines:
            x = PAD + self.char_w * len(lines[-1])
            draw.rectangle([x, y - self.line_h + 2, x + self.char_w - 1, y - 3], fill=FG)
        return img


def build(demo_output: str, target: Path) -> None:
    header = ['# pip install "ostrict[duckdb]"', ""]
    command = "ostrict demo"
    body = _wrap(demo_output.strip("\n").splitlines())
    screen = Screen(rows=len(header) + 1 + len(body) + 1)

    frames: list[Image.Image] = []
    durations: list[int] = []

    def add(lines: list[str], ms: int, cursor: bool = False) -> None:
        frames.append(screen.frame(lines, cursor))
        durations.append(ms)

    add(header + ["$ "], 700, cursor=True)
    for i in range(1, len(command) + 1):
        add(header + ["$ " + command[:i]], 70, cursor=True)
    add(header + ["$ " + command], 500)

    shown = header + ["$ " + command]
    for line in body:
        shown = shown + [line]
        add(shown, 90 if line else 40)
    add(shown, 9000)

    # One fixed palette, each text colour blended into the background in eight
    # steps, keeps the colours exact through anti-aliasing and the file small.
    colours = [BG]
    for c in (FG, DIM, PROMPT, GOOD, BAD, BOLD_FG):
        for step in range(1, 9):
            t = step / 8
            colours.append(tuple(round(b + (v - b) * t) for b, v in zip(BG, c, strict=True)))
    palette = Image.new("P", (1, 1))
    flat = [v for c in colours for v in c]
    palette.putpalette(flat + flat[:3] * (256 - len(colours)))
    frames = [f.quantize(palette=palette, dither=Image.Dither.NONE) for f in frames]
    frames[0].save(
        target,
        save_all=True,
        append_images=frames[1:],
        duration=durations,
        loop=0,
        optimize=True,
    )


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: ostrict demo | python scripts/demo_gif.py OUT.gif")
    text = sys.stdin.read()
    if "ostrict view" not in text:
        raise SystemExit("stdin does not look like `ostrict demo` output")
    build(text, Path(sys.argv[1]))
    print(f"wrote {sys.argv[1]}")


if __name__ == "__main__":
    main()
