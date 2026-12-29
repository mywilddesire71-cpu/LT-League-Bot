"""Предобработка скриншотов перед OCR (ленивый импорт Pillow).

Pillow — лёгкая библиотека без GPU; если она недоступна, сервис сообщает
понятную ошибку и предлагает ручной ввод. Изображения не сохраняются в SQLite:
обработка идёт через временный файл, который удаляется после распознавания.
"""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO

from ocr.base import OcrError, OcrUnavailableError
from services.result_models import (
    MAX_SCREENSHOT_BYTES,
    MIN_SCREENSHOT_BYTES,
    OCR_MAX_IMAGE_SIDE,
    OCR_MIN_UPSCALE_SIDE,
)

MAX_IMAGE_PIXELS = 40_000_000


@dataclass(frozen=True, slots=True)
class PreparedImage:
    png_bytes: bytes
    width: int
    height: int
    original_width: int
    original_height: int
    scale: float


def pillow_available() -> bool:
    try:
        import PIL  # noqa: F401
    except ImportError:
        return False
    return True


def open_ocr_image(
    data: bytes,
    *,
    max_side: int = OCR_MAX_IMAGE_SIDE,
    min_upscale_side: int = OCR_MIN_UPSCALE_SIDE,
):
    """Проверяет и масштабирует изображение, сохраняя цвет."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < MIN_SCREENSHOT_BYTES:
        raise OcrError("Файл слишком маленький или пустой — загрузите скриншот заново.")
    if len(data) > MAX_SCREENSHOT_BYTES:
        limit_mb = MAX_SCREENSHOT_BYTES // (1024 * 1024)
        raise OcrError(f"Файл больше {limit_mb} МБ — уменьшите изображение или введите вручную.")
    try:
        from PIL import Image
    except ImportError as exc:
        raise OcrUnavailableError(
            "Библиотека обработки изображений Pillow не установлена. "
            "Доступен ручной ввод результата."
        ) from exc

    try:
        with Image.open(BytesIO(bytes(data))) as source:
            original_width, original_height = source.size
            if original_width < 16 or original_height < 16:
                raise OcrError("Изображение слишком маленькое для распознавания.")
            if original_width * original_height > MAX_IMAGE_PIXELS:
                raise OcrError(
                    "Разрешение изображения слишком велико. Уменьшите скриншот и повторите."
                )
            image = source.convert("RGB")
    except OcrError:
        raise
    except Exception as exc:  # noqa: BLE001 - повреждённый файл от пользователя
        raise OcrError("Не удалось открыть изображение. Загрузите PNG/JPG-скриншот.") from exc

    width, height = image.size
    longest = max(width, height)
    scale = 1.0
    if longest > max_side:
        scale = max_side / longest
        width, height = max(1, int(width * scale)), max(1, int(height * scale))
        image = image.resize((width, height), Image.Resampling.LANCZOS)
    elif longest < min_upscale_side:
        factor = min(3.0, 1500 / max(1, longest))
        if factor > 1.05:
            width, height = int(width * factor), int(height * factor)
            scale = factor
            image = image.resize((width, height), Image.Resampling.LANCZOS)

    return image, original_width, original_height, scale


def preprocess_image(
    data: bytes,
    *,
    max_side: int = OCR_MAX_IMAGE_SIDE,
    min_upscale_side: int = OCR_MIN_UPSCALE_SIDE,
) -> PreparedImage:
    image, original_width, original_height, scale = open_ocr_image(
        data, max_side=max_side, min_upscale_side=min_upscale_side,
    )
    from PIL import ImageFilter, ImageOps

    width, height = image.size
    gray = ImageOps.grayscale(image)
    gray = ImageOps.autocontrast(gray, cutoff=1)
    gray = gray.filter(ImageFilter.SHARPEN)
    output = BytesIO()
    gray.save(output, format="PNG", optimize=True)
    return PreparedImage(
        png_bytes=output.getvalue(),
        width=width,
        height=height,
        original_width=original_width,
        original_height=original_height,
        scale=scale,
    )
