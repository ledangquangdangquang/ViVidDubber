"""The title card: a translucent dark rounded card floating near the top centre (glassmorphism without the blur,
so it stays one static PNG) with the title in bold white capitals, padded tight to take as little picture as possible.

Drawn with Pillow as a transparent PNG the frame's width, then overlaid by ffmpeg (`burn_subtitles`): a static
overlay costs nothing per frame, unlike blurring the picture behind the card."""
import subprocess
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

# Geometry on a 1080-high frame (scaled with the height).
TOP, CARD_H, RADIUS, TITLE_PX, PAD_X, SHADOW = 22, 66, 16, 30, 16, 22
TITLE_TOP = TOP / 1080  # the card's default top, as a fraction of the frame height
CARD_BOTTOM = (TOP + CARD_H) / 1080  # fraction of the frame height: things drawn under the card start below it
FILL = (14, 16, 24, 150)  # ~60% opaque dark: white text stays readable on light pictures too
SS = 2  # supersample: rims and rounded corners stay smooth after the downscale


@lru_cache(maxsize=None)
def _font_file(pattern: str) -> str:
    """fontconfig's pick for `pattern` ("" without fontconfig, e.g. on Windows)."""
    try:
        return subprocess.run(["fc-match", "-f", "%{file}", pattern], capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def _font(pattern: str, size: float):
    path = _font_file(pattern)
    return ImageFont.truetype(path, round(size)) if path else ImageFont.load_default(round(size))


def bar_height(frame_h: int) -> int:
    """Height in px of the whole overlay (card + its shadow) on a frame `frame_h` high."""
    return round((TOP + CARD_H + SHADOW) * frame_h / 1080)


def _layer(size):
    return Image.new("RGBA", size, (0, 0, 0, 0))


def render_title_bar(text: str, frame_w: int, frame_h: int, out_png: Path) -> Path:
    k = frame_h / 1080 * SS
    w, h = frame_w * SS, round((TOP + CARD_H + SHADOW) * k)
    text = text.upper()
    img = _layer((w, h))
    d = ImageDraw.Draw(img)
    size = TITLE_PX * k
    while True:  # one line: shrink a title too long for the frame instead of cutting it off
        title_f = _font("Noto Sans:bold", size)
        tw = d.textlength(text, font=title_f)
        card_w = tw + 2 * PAD_X * k
        if card_w <= w - 48 * k or size <= 12 * k:
            break
        size *= 0.93
    x0, y0, y1 = (w - card_w) / 2, TOP * k, (TOP + CARD_H) * k
    box = (x0, y0, x0 + card_w, y1)

    shadow = _layer(img.size)
    ImageDraw.Draw(shadow).rounded_rectangle((x0, y0 + 6 * k, x0 + card_w, y1 + 6 * k), radius=RADIUS * k, fill=(0, 0, 0, 90))
    img.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(12 * k)))
    card = _layer(img.size)  # each part on its own layer: drawing alpha straight onto img replaces pixels, not blends
    cd = ImageDraw.Draw(card)
    cd.rounded_rectangle(box, radius=RADIUS * k, fill=FILL, outline=(255, 255, 255, 80), width=max(1, round(1.5 * k)))
    cd.line((x0 + 20 * k, y0 + 1.5 * k, x0 + card_w - 20 * k, y0 + 1.5 * k), fill=(255, 255, 255, 110), width=max(1, round(k)))
    img.alpha_composite(card)

    cy = (y0 + y1) / 2
    glow = _layer(img.size)  # soft shadow under the letters
    ImageDraw.Draw(glow).text((w / 2, cy + 2 * k), text, font=title_f, fill=(0, 0, 0, 160), anchor="mm")
    img.alpha_composite(glow.filter(ImageFilter.GaussianBlur(4 * k)))
    ImageDraw.Draw(img).text((w / 2, cy), text, font=title_f, fill=(255, 255, 255, 255), anchor="mm")

    img.resize((frame_w, round(h / SS)), Image.LANCZOS).save(out_png)
    return out_png
