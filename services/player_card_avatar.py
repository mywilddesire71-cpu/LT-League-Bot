"""Prepare an unmodified Roblox character for a Pillow card layout."""

from io import BytesIO

from PIL import Image, ImageChops, ImageDraw, ImageOps, UnidentifiedImageError


def fit_avatar(png: bytes | None, size: tuple[int, int]) -> Image.Image | None:
    """Remove transparent margins and fit the whole character into the slot."""
    if not png:
        return None
    try:
        with Image.open(BytesIO(png), formats=("PNG",)) as source:
            if max(source.size) > 1024:
                return None
            rgba = source.convert("RGBA")
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        return None

    with rgba:
        with rgba.getchannel("A") as alpha:
            transparent = alpha.getextrema()[0] < 255
            box = alpha.getbbox()
        if box is None or not transparent:
            return None
        with rgba.crop(box) as trimmed:
            return ImageOps.contain(trimmed, size, Image.Resampling.LANCZOS)


def avatar_silhouette() -> Image.Image:
    image = Image.new("RGBA", (330, 662))
    draw = ImageDraw.Draw(image)
    fill = (61, 61, 61, 255)
    for box, radius in (
        ((97, 0, 233, 137), 16), ((80, 153, 250, 397), 12),
        ((0, 166, 68, 395), 11), ((262, 166, 329, 395), 11),
        ((80, 410, 159, 661), 11), ((171, 410, 250, 661), 11),
    ):
        draw.rounded_rectangle(box, radius, fill=fill)
    return image


def _low_contrast(card: Image.Image, character: Image.Image, xy: tuple[int, int]) -> bool:
    x, y = xy
    with (
        card.crop((x, y, x + character.width, y + character.height)) as background,
        background.convert("L").resize((64, 64)) as backdrop,
        character.convert("L").resize((64, 64)) as figure,
        character.getchannel("A").resize((64, 64)) as alpha,
        alpha.point(lambda value: 255 if value >= 224 else 0) as mask,
        ImageChops.difference(figure, backdrop) as contrast,
    ):
        histogram = contrast.histogram(mask=mask)
    count = sum(histogram)
    return count > 0 and sum(histogram[:34]) * 2 > count


def light_avatar_background(
    card: Image.Image, character: Image.Image, xy: tuple[int, int], bounds: tuple[int, int, int, int],
) -> bool:
    if not _low_contrast(card, character, xy):
        return False
    x, y = xy
    left, top, right, bottom = bounds
    cx, cy = x + character.width // 2, y + character.height // 2
    rx, ry = min(cx - left, right - cx), min(cy - top, bottom - cy)
    if rx <= 0 or ry <= 0:
        return False
    with (
        Image.radial_gradient("L") as radial,
        radial.point(lambda value: round(35 * (1 - value / 255) ** 2)) as fade,
        fade.resize((2 * rx, 2 * ry), Image.Resampling.BILINEAR) as opacity,
        Image.new("RGBA", opacity.size, (147, 147, 147)) as light,
    ):
        light.putalpha(opacity)
        card.alpha_composite(light, (cx - rx, cy - ry))
    return True
