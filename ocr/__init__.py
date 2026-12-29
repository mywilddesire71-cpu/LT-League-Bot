"""OCR-пакет Phase 04: заменяемый движок, предобработка и парсер скриншотов.

Тяжёлые зависимости (Pillow, Tesseract CLI) не импортируются на уровне пакета:
движок выбирается лениво при первом распознавании, а при отсутствии движка
интерфейс предлагает ручной ввод. Платные API и GPU-зависимости не используются.
"""

from __future__ import annotations

from ocr.base import (
    OcrEngine,
    OcrError,
    OcrPage,
    OcrTimeoutError,
    OcrUnavailableError,
    OcrWord,
)

__all__ = [
    "OcrEngine",
    "OcrError",
    "OcrPage",
    "OcrTimeoutError",
    "OcrUnavailableError",
    "OcrWord",
]
