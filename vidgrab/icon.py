"""vidgrab's icon: a white download arrow on a blue tile. Drawn here, at any
size, for the tray, the shortcut's .ico, the web app's icons and the
extension, so they all match. The same shape as `SVG` (the page's favicon)."""

from __future__ import annotations

import io
from pathlib import Path

# Top-left to bottom-right gradient of the tile.
TOP = (91, 116, 255)
BOTTOM = (48, 72, 214)

# The arrow on a 16-unit grid: shaft, head, and the line it lands on.
_SHAFT = [(8, 3.4), (8, 9.9)]
_HEAD = [(5.0, 7.0), (8, 10.0), (11.0, 7.0)]
_BASE = [(4.4, 12.6), (11.6, 12.6)]

SVG = (
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'>"
    "<defs><linearGradient id='g' x1='0' y1='0' x2='1' y2='1'>"
    f"<stop offset='0' stop-color='rgb{TOP}'/><stop offset='1' stop-color='rgb{BOTTOM}'/></linearGradient></defs>"
    "<rect width='16' height='16' rx='3.6' fill='url(#g)'/>"
    "<path d='M8 3.4v6.5M5 7l3 3 3-3M4.4 12.6h7.2' stroke='white' stroke-width='1.75' fill='none' "
    "stroke-linecap='round' stroke-linejoin='round'/></svg>"
)

ICO_SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)


def draw(size: int = 64):
    """The icon as a `size`×`size` RGBA image, drawn large and scaled down so
    the edges are smooth."""
    from PIL import Image, ImageChops, ImageDraw

    big = min(1024, max(256, size * 8))
    u = big / 16

    # Tile: diagonal gradient (mean of a vertical and a horizontal ramp),
    # clipped to a rounded square.
    down = Image.linear_gradient("L")
    ramp = ImageChops.add(down, down.transpose(Image.Transpose.ROTATE_90),
                          scale=2).resize((big, big))
    tile = Image.composite(Image.new("RGB", (big, big), BOTTOM), Image.new("RGB", (big, big), TOP), ramp)
    mask = Image.new("L", (big, big), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, big - 1, big - 1], radius=round(3.6 * u), fill=255)
    img = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    img.paste(tile, (0, 0), mask)

    # Arrow: thicker strokes at tiny sizes, so it still reads at 16 px.
    width = (2.1 if size <= 24 else 1.75) * u
    d = ImageDraw.Draw(img)
    for stroke in (_SHAFT, _HEAD, _BASE):
        pts = [(x * u, y * u) for x, y in stroke]
        d.line(pts, fill="white", width=round(width), joint="curve")
        for x, y in pts:  # round caps
            r = width / 2
            d.ellipse([x - r, y - r, x + r, y + r], fill="white")
    return img.resize((size, size), Image.LANCZOS)


def png(size: int) -> bytes:
    buf = io.BytesIO()
    draw(size).save(buf, format="PNG")
    return buf.getvalue()


def save_ico(path: Path) -> Path:
    """A Windows .ico holding every size Explorer and the taskbar ask for."""
    path.parent.mkdir(parents=True, exist_ok=True)
    images = [draw(s) for s in ICO_SIZES]
    images[-1].save(path, format="ICO", sizes=[(s, s) for s in ICO_SIZES], append_images=images[:-1])
    return path
