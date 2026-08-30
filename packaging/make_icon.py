#!/usr/bin/env python3
"""
Draw the application icon and write it out for both platforms.

The icon is generated rather than committed as an opaque binary so it can be
adjusted and rebuilt: the mark, the palette and the geometry are all readable
here. Colours are the ones the interface already uses, so the icon and the
window it launches belong to each other.

The mark is a level meter whose bars rise to a peak - the "top" in the name,
and the one shape an audio tool can wear that is still legible at 16 pixels.

    python packaging/make_icon.py

Writes packaging/icon.ico, packaging/icon.icns and packaging/icon.png.

ساخته شده توسط تیم اوراتوس
"""
from __future__ import annotations

import struct
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

HERE = Path(__file__).resolve().parent

S = 1024                      # master size; everything below is a fraction of it
SS = 2                        # supersampling factor for the shapes

BG_TOP = (28, 37, 56)         # a shade above the window, so the icon still
BG_BOTTOM = (9, 12, 20)       # has a shape against a dark desktop
BORDER = (30, 39, 61)         # #1E273D
TEAL = (0, 245, 212)          # #00F5D4  - the accent
BLUE = (59, 130, 246)         # #3B82F6
PURPLE = (139, 92, 246)       # #8B5CF6

# A peak, not a random waveform: symmetric, rising to the centre. Seven bars
# rather than nine - at 16 pixels a bar and its gap are barely a pixel each,
# and anything finer than this merges into a triangular smudge.
BAR_HEIGHTS = (0.26, 0.50, 0.78, 1.00, 0.78, 0.50, 0.26)

# Below this many pixels even seven bars are too many, so a five-bar mark is
# substituted. Icon sets do this rather than let the artwork turn to porridge
# in a file list.
SIMPLIFY_BELOW = 40
SMALL_BARS = (0.46, 0.80, 1.00, 0.80, 0.46)


def lerp(a, b, t):
    return tuple(round(x + (y - x) * t) for x, y in zip(a, b))


def squircle_mask(size: int, radius_frac: float = 0.225) -> Image.Image:
    """Rounded-square silhouette, drawn oversized then reduced for clean edges."""
    big = size * SS
    mask = Image.new("L", (big, big), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, big - 1, big - 1), radius=int(big * radius_frac), fill=255)
    return mask.resize((size, size), Image.LANCZOS)


def vertical_gradient(size: int, top, bottom) -> Image.Image:
    grad = Image.new("RGB", (1, size))
    for y in range(size):
        grad.putpixel((0, y), lerp(top, bottom, y / max(1, size - 1)))
    return grad.resize((size, size), Image.BICUBIC)


def radial_glow(size: int, colour, centre, radius_frac: float, strength: float):
    """A soft pool of light, used to lift the bars off the background."""
    glow = Image.new("L", (size, size), 0)
    r = int(size * radius_frac)
    cx, cy = int(size * centre[0]), int(size * centre[1])
    ImageDraw.Draw(glow).ellipse((cx - r, cy - r, cx + r, cy + r),
                                 fill=int(255 * strength))
    glow = glow.filter(ImageFilter.GaussianBlur(size * 0.13))
    layer = Image.new("RGB", (size, size), colour)
    return layer, glow


def draw_bars(size: int, simplified: bool = False) -> tuple[Image.Image, Image.Image]:
    """The meter itself: colour layer plus its own alpha, at `size`."""
    heights = SMALL_BARS if simplified else BAR_HEIGHTS
    big = size * SS
    alpha = Image.new("L", (big, big), 0)
    pen = ImageDraw.Draw(alpha)

    n = len(heights)
    span = big * 0.635                     # total width the meter occupies
    gap_ratio = 0.52                       # bar width : gap
    bar_w = span / (n + (n - 1) * gap_ratio)
    gap = bar_w * gap_ratio
    x0 = (big - span) / 2.0
    baseline = big * 0.755                 # bars sit slightly above centre-bottom
    tallest = big * 0.545

    for i, h in enumerate(heights):
        left = x0 + i * (bar_w + gap)
        height = tallest * h
        pen.rounded_rectangle(
            (left, baseline - height, left + bar_w, baseline),
            radius=bar_w / 2.0, fill=255)

    alpha = alpha.resize((size, size), Image.LANCZOS)

    # Colour runs purple at the outer bars through blue to teal at the peak, so
    # the eye is pulled to the centre even when the icon is tiny. The ramp is
    # measured across the meter, not across the canvas: spanning the full width
    # would leave the outermost bar only two thirds of the way along it, and
    # the purple end would never actually appear.
    half = (span / SS) / 2.0
    centre = size / 2.0
    colour = Image.new("RGB", (size, 1))
    for x in range(size):
        t = min(1.0, abs(x - centre) / half)       # 0 at the peak, 1 at the ends
        colour.putpixel((x, 0), lerp(TEAL, BLUE, t / 0.55) if t < 0.55
                        else lerp(BLUE, PURPLE, (t - 0.55) / 0.45))
    return colour.resize((size, size), Image.BICUBIC), alpha


def render(size: int = S, simplified: bool = False) -> Image.Image:
    card = vertical_gradient(size, BG_TOP, BG_BOTTOM)

    # Light pooling behind the meter, in the accent colour.
    glow_rgb, glow_a = radial_glow(size, TEAL, (0.5, 0.66), 0.32, 0.42)
    card = Image.composite(Image.blend(card, glow_rgb, 0.55), card, glow_a)
    glow_rgb, glow_a = radial_glow(size, PURPLE, (0.5, 0.30), 0.34, 0.20)
    card = Image.composite(Image.blend(card, glow_rgb, 0.45), card, glow_a)

    # A soft halo under the bars, then the bars.
    bars_rgb, bars_a = draw_bars(size, simplified)
    halo = bars_a.filter(ImageFilter.GaussianBlur(size * 0.035)).point(
        lambda v: int(v * 0.55))
    card = Image.composite(Image.blend(card, bars_rgb, 0.75), card, halo)
    card = Image.composite(bars_rgb, card, bars_a)

    icon = card.convert("RGBA")

    # A hairline edge so the icon has a shape against a dark desktop, and a
    # highlight along the top so it reads as a lit surface rather than a hole.
    edge = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    pen = ImageDraw.Draw(edge)
    r = int(size * 0.225)
    w = max(1, int(size * 0.006))
    pen.rounded_rectangle((w // 2, w // 2, size - 1 - w // 2, size - 1 - w // 2),
                          radius=r, outline=BORDER + (255,), width=w)
    # Only the top of the stroke should show. Drawing a short rectangle would
    # close its own bottom edge and rule a line across the middle of the icon,
    # so draw the whole outline and fade it out downwards instead.
    sheen = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    ImageDraw.Draw(sheen).rounded_rectangle(
        (w // 2, w // 2, size - 1 - w // 2, size - 1 - w // 2),
        radius=r, outline=(255, 255, 255, 30), width=w)
    fade = Image.linear_gradient("L").resize((size, size)).point(
        lambda v: 255 if v < 40 else max(0, 255 - (v - 40) * 6))
    sheen.putalpha(Image.composite(sheen.getchannel("A"),
                                   Image.new("L", (size, size), 0), fade))
    edge = Image.alpha_composite(edge, sheen)
    icon = Image.alpha_composite(icon, edge)

    icon.putalpha(squircle_mask(size))
    return icon


ICNS_TYPES = (            # modern PNG-carrying entries; enough for every mac
    (b"ic07", 128), (b"ic08", 256), (b"ic09", 512), (b"ic10", 1024),
    (b"ic11", 32), (b"ic12", 64), (b"ic13", 256), (b"ic14", 512),
)


def write_icns(master: Image.Image, small: Image.Image, path: Path) -> None:
    """Assemble an .icns by hand.

    Pillow only writes this format on macOS, and the build has to be able to
    produce a mac icon from any machine. The container is simple: a magic, a
    total length, then length-prefixed typed chunks - PNG data is accepted
    directly for every type used here.
    """
    chunks = []
    import io
    for kind, px in ICNS_TYPES:
        buf = io.BytesIO()
        source = small if px < SIMPLIFY_BELOW else master
        source.resize((px, px), Image.LANCZOS).save(buf, format="PNG")
        data = buf.getvalue()
        chunks.append(kind + struct.pack(">I", len(data) + 8) + data)
    body = b"".join(chunks)
    path.write_bytes(b"icns" + struct.pack(">I", len(body) + 8) + body)


def at(size: int, master: Image.Image, small: Image.Image) -> Image.Image:
    source = small if size < SIMPLIFY_BELOW else master
    return source.resize((size, size), Image.LANCZOS)


def main() -> int:
    master = render(S)
    small = render(S, simplified=True)

    png = HERE / "icon.png"
    master.save(png)

    # Pillow resamples one image for every entry, which is exactly what we do
    # not want here, so each size is built separately and appended by hand.
    ico = HERE / "icon.ico"
    sizes = [16, 24, 32, 48, 64, 128, 256]
    frames = [at(s, master, small) for s in sizes]
    frames[-1].save(ico, format="ICO", sizes=[(s, s) for s in sizes],
                    append_images=frames[:-1])

    icns = HERE / "icon.icns"
    write_icns(master, small, icns)

    for f in (png, ico, icns):
        print(f"  {f.name:11s} {f.stat().st_size / 1024:7.1f} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
