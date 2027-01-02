"""Prepare an unmodified Roblox character for a Pillow card layout."""

from io import BytesIO

from PIL import Image, ImageOps, UnidentifiedImageError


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
