"""The "film strip" title bar: a translucent deep-lavender strip with sprocket holes along the top edge and the title
in a light italic serif, fading into the picture at its lower edge (no hard line across the video).

Drawn with Pillow as a transparent PNG the size of the frame's width, then overlaid by ffmpeg (`burn_subtitles`):
drawtext/drawbox can't do the fade, the grain or per-glyph fallback fonts."""
import subprocess
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont

# Geometry on a 1080-high frame (scaled with the height): opaque strip, then the fade into the picture.
STRIP, FADE, TEXT_Y, TEXT_PX = 34, 20, 21, 18
INK, ACCENT, TEXT = (30, 30, 46), (180, 190, 254), (238, 240, 255)  # #1e1e2e, #b4befe, #eef0ff
SS = 3  # supersample: thin rules and sprockets stay crisp after the downscale


@lru_cache(maxsize=None)
def _font_file(pattern: str) -> str:
    """fontconfig's pick for `pattern` ("" without fontconfig, e.g. on Windows)."""
    try:
        return subprocess.run(["fc-match", "-f", "%{file}", pattern], capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def _font(pattern: str, size: int):
    path = _font_file(pattern)
    return ImageFont.truetype(path, size) if path else ImageFont.load_default(size)


def bar_height(frame_h: int) -> int:
    """Height in px of the whole overlay (strip + fade) on a frame `frame_h` high."""
    return round((STRIP + FADE) * frame_h / 1080)


def render_title_bar(text: str, frame_w: int, frame_h: int, out_png: Path) -> Path:
    k = frame_h / 1080 * SS
    w, h = frame_w * SS, round((STRIP + FADE) * k)
    img = Image.new("RGBA", (w, h), INK + (0,))
    d = ImageDraw.Draw(img)
    strip = STRIP * k * 0.6
    for y in range(h):  # opaque at the top, gone by the bottom edge
        t = y / h
        d.line((0, y, w, y), fill=INK + (235 if y <= strip else int(235 * (1 - t ** 2.2)),))

    marks = Image.new("RGBA", img.size, (0, 0, 0, 0))
    m = ImageDraw.Draw(marks)  # own layer: drawing alpha straight onto img would replace its pixels, not blend
    for x in range(round(6 * k), w, round(16 * k)):
        m.rounded_rectangle((x, 2.5 * k, x + 7 * k, 6 * k), radius=1.2 * k, fill=ACCENT + (70,))
    m.line((0, 8 * k, w, 8 * k), fill=ACCENT + (90,), width=max(1, round(0.6 * k)))
    img.alpha_composite(marks)

    # Film grain on the colour channels only.
    noise = Image.effect_noise((w, h), 8)
    r, g, b, a = img.split()
    img = Image.merge("RGBA", (*(ImageChops.add(c, noise, 1, -128) for c in (r, g, b)), a))

    d = ImageDraw.Draw(img)
    size = TEXT_PX * k
    orn = _font(":charset=2727", round(19 * k))  # any font that has ✧
    gap, margin = 14 * k, 24 * k
    while True:  # drawn on one line: shrink a title too long for the frame instead of cutting it off
        font = _font("Noto Serif:medium:italic", round(size))
        ow, tw = d.textlength("✧", font=orn), d.textlength(text, font=font)
        total = ow + gap + tw + gap + ow
        if total <= w - 2 * margin or size <= 8 * k:
            break
        size *= 0.92
    x, y = (w - total) / 2, TEXT_Y * k
    d.text((x, y), "✧", font=orn, fill=ACCENT + (255,), anchor="lm")
    d.text((x + ow + gap, y), text, font=font, fill=TEXT + (255,), anchor="lm")
    d.text((x + ow + gap + tw + gap, y), "✧", font=orn, fill=ACCENT + (255,), anchor="lm")

    img.resize((frame_w, round(h / SS)), Image.LANCZOS).save(out_png)
    return out_png
