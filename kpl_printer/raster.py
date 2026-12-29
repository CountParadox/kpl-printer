"""Turn ordinary images into 1-bit ink bitmaps (mode "1", set pixel = ink)."""
from __future__ import annotations

from PIL import Image, ImageChops, ImageFilter, ImageOps

BAYER = (0, 8, 2, 10, 12, 4, 14, 6, 3, 11, 1, 9, 15, 7, 13, 5)


def flatten(img: Image.Image) -> Image.Image:
    """Grayscale on a white background, honouring EXIF rotation and alpha."""
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info:
        img = img.convert("RGBA")
        img = Image.alpha_composite(Image.new("RGBA", img.size, "white"), img)
    return img.convert("L")


def to_ink(gray: Image.Image, dither: str = "auto", threshold: int = 128) -> Image.Image:
    if dither == "auto":
        # Smoothed text edges are only a pixel or two wide, so any mid-tones that
        # survive a 3x3 erosion are real grey areas and need dithering.
        mid = gray.point(lambda v: 255 if 48 <= v < 208 else 0)
        solid = mid.filter(ImageFilter.MinFilter(3)).histogram()[255]
        dither = "floyd" if solid > 0.001 * gray.width * gray.height else "threshold"
    if dither == "threshold":
        return gray.point(lambda v: 255 if v < threshold else 0).convert("1", dither=Image.Dither.NONE)
    inv = ImageOps.invert(gray)
    if dither == "floyd":
        return inv.convert("1")
    if dither == "ordered":
        tile = Image.new("L", (4, 4))
        tile.putdata([int((v + 0.5) * 16) for v in BAYER])
        screen = Image.new("L", gray.size)
        row = Image.new("L", (gray.width, 4))
        for x in range(0, gray.width, 4):
            row.paste(tile, (x, 0))
        for y in range(0, gray.height, 4):
            screen.paste(row, (0, y))
        return ImageChops.subtract(inv, screen).point(lambda v: 255 if v else 0).convert(
            "1", dither=Image.Dither.NONE)
    raise ValueError(f"unknown dither mode {dither!r}")


def prepare(img: Image.Image, width: int, *, dither="auto", threshold=128, rotate="0",
            scale="fit", gamma=1.0) -> Image.Image:
    """Fit an image to the print width. scale is "fit" (fill the width) or "none"."""
    gray = flatten(img)
    if rotate == "auto":
        rotate = "90" if gray.width > gray.height * 1.4 else "0"
    if int(rotate) % 360:
        gray = gray.rotate(-int(rotate), expand=True, fillcolor=255)
    if gray.width > width or (scale == "fit" and gray.width != width):
        gray = gray.resize((width, max(1, round(gray.height * width / gray.width))),
                           Image.Resampling.LANCZOS)
    if gamma != 1.0:
        gray = gray.point(lambda v: round(255 * (v / 255) ** (1 / gamma)))
    ink = to_ink(gray, dither, threshold)
    return ink if ink.width == width else centre(ink, width)


def centre(ink: Image.Image, width: int) -> Image.Image:
    out = Image.new("1", (width, ink.height))
    out.paste(ink, ((width - ink.width) // 2, 0))
    return out


def fit_page(gray: Image.Image, width: int, dpi: int, dither="auto") -> Image.Image:
    """Place a full page (paper width, including margins) on the printable width."""
    if dpi != 203:
        gray = gray.resize((max(1, round(gray.width * 203 / dpi)),
                            max(1, round(gray.height * 203 / dpi))), Image.Resampling.LANCZOS)
    if gray.width > width:
        x = (gray.width - width) // 2
        box = ImageOps.invert(gray).getbbox()
        if box is None or (box[0] >= x and box[2] <= x + width):
            gray = gray.crop((x, 0, x + width, gray.height))
        else:
            gray = gray.resize((width, max(1, round(gray.height * width / gray.width))),
                               Image.Resampling.LANCZOS)
    return centre(to_ink(gray, dither), width)


def trim_bottom(ink: Image.Image, keep: int = 0) -> Image.Image:
    box = ink.getbbox()
    return ink.crop((0, 0, ink.width, min(ink.height, box[3] + keep) if box else 0))
