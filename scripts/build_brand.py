"""Build the integration's brand images from the source art in brand/.

Home Assistant 2026.3+ reads a custom integration's icons and logos from
custom_components/<domain>/brand/. This writes all eight files there:
icon, logo and their dark_ variants, each at 1x and @2x, following the
Home Assistant brand rules (PNG, trimmed, transparent, icon 1:1 at
256/512 px, logo shortest side within 128-256 / 256-512 px).

The dark variants turn the near-black lettering light and fill the
cut-out water drop white, so both stay visible on a dark background.

Usage: python scripts/build_brand.py
"""

from __future__ import annotations

from collections import deque
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "brand"
OUTPUT = ROOT / "custom_components" / "delco_water" / "brand"

ICON_SIZE = 256
DARK_TEXT = (240, 240, 240)
WHITE = (255, 255, 255)


def _trim(image: Image.Image) -> Image.Image:
    """Crop away fully transparent edges."""
    bbox = image.getchannel("A").getbbox()
    assert bbox, "image is fully transparent"
    return image.crop(bbox)


def _square(image: Image.Image) -> Image.Image:
    """Center the image on a transparent square canvas."""
    side = max(image.size)
    canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    canvas.paste(image, ((side - image.width) // 2, (side - image.height) // 2))
    return canvas


def _saturation(pixel: tuple[int, ...]) -> int:
    return max(pixel[:3]) - min(pixel[:3])


def _fill_colored_holes(image: Image.Image) -> Image.Image:
    """Fill transparent holes enclosed by colored (not black) shapes with white.

    That is the water drop cut out of Ohio; the counters of black letters
    (the inside of D, O, P, ...) stay transparent.
    """
    width, height = image.size
    px = image.load()
    transparent = [
        [px[x, y][3] < 128 for x in range(width)] for y in range(height)
    ]
    seen = [[False] * width for _ in range(height)]

    # Everything transparent that is reachable from the edge is outside
    queue = deque(
        (x, y)
        for y in range(height)
        for x in range(width)
        if (x in (0, width - 1) or y in (0, height - 1)) and transparent[y][x]
    )
    for x, y in queue:
        seen[y][x] = True
    while queue:
        x, y = queue.popleft()
        for nx, ny in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
            if 0 <= nx < width and 0 <= ny < height and transparent[ny][nx] and not seen[ny][nx]:
                seen[ny][nx] = True
                queue.append((nx, ny))

    result = image.copy()
    out = result.load()
    for y0 in range(height):
        for x0 in range(width):
            if not transparent[y0][x0] or seen[y0][x0]:
                continue
            # Collect one enclosed hole and the opaque pixels around it
            hole, border = [], []
            seen[y0][x0] = True
            queue = deque([(x0, y0)])
            while queue:
                x, y = queue.popleft()
                hole.append((x, y))
                for nx, ny in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
                    if not (0 <= nx < width and 0 <= ny < height):
                        continue
                    if not transparent[ny][nx]:
                        border.append(px[nx, ny])
                    elif not seen[ny][nx]:
                        seen[ny][nx] = True
                        queue.append((nx, ny))
            if sum(map(_saturation, border)) / len(border) < 40:
                continue  # inside a black letter
            # Composite the hole and its anti-aliased rim over white
            for x, y in hole:
                for dx in range(-2, 3):
                    for dy in range(-2, 3):
                        nx, ny = x + dx, y + dy
                        if 0 <= nx < width and 0 <= ny < height:
                            r, g, b, a = px[nx, ny]
                            if a < 255:
                                k = a / 255
                                out[nx, ny] = tuple(
                                    round(c * k + w * (1 - k))
                                    for c, w in zip((r, g, b), WHITE)
                                ) + (255,)
    return result


def _dark_variant(image: Image.Image) -> Image.Image:
    """Return the variant for dark backgrounds."""
    result = _fill_colored_holes(image)
    px = result.load()
    for y in range(result.height):
        for x in range(result.width):
            r, g, b, a = px[x, y]
            # Near-black, unsaturated pixels are the lettering and rules
            if a and _saturation((r, g, b)) < 48 and max(r, g, b) < 128:
                px[x, y] = (*DARK_TEXT, a)
    return result


def _save(image: Image.Image, name: str) -> None:
    path = OUTPUT / name
    image.save(path, optimize=True)
    print(f"{path.relative_to(ROOT)}: {image.width}x{image.height}")


def main() -> None:
    OUTPUT.mkdir(parents=True, exist_ok=True)

    icon = _square(_trim(Image.open(SOURCE / "icon@2x.png").convert("RGBA")))
    logo = _trim(Image.open(SOURCE / "logo@2x.png").convert("RGBA"))

    for prefix, transform in (("", lambda im: im), ("dark_", _dark_variant)):
        icon_2x = icon.resize((ICON_SIZE * 2,) * 2, Image.LANCZOS)
        icon_2x = transform(icon_2x)
        _save(icon_2x, f"{prefix}icon@2x.png")
        _save(icon_2x.resize((ICON_SIZE,) * 2, Image.LANCZOS), f"{prefix}icon.png")

        logo_2x = transform(logo)
        _save(logo_2x, f"{prefix}logo@2x.png")
        half = (round(logo.width / 2), round(logo.height / 2))
        _save(logo_2x.resize(half, Image.LANCZOS), f"{prefix}logo.png")


if __name__ == "__main__":
    main()
