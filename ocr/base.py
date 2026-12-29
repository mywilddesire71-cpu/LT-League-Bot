"""Контракты OCR-движка: страница распознавания и ошибки."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, runtime_checkable


class OcrError(RuntimeError):
    """Базовая ошибка распознавания (понятное администратору сообщение)."""


class OcrUnavailableError(OcrError):
    """OCR-движок или зависимость недоступны в этой среде."""


class OcrTimeoutError(OcrError):
    """Распознавание не уложилось в отведённый тайм-аут."""


@dataclass(frozen=True, slots=True)
class OcrWord:
    """Распознанное слово с координатами в пикселях обработанного изображения."""

    text: str
    x: float
    y: float
    width: float
    height: float
    confidence: float = 1.0

    @property
    def right(self) -> float:
        return self.x + self.width

    @property
    def bottom(self) -> float:
        return self.y + self.height

    @property
    def center_x(self) -> float:
        return self.x + self.width / 2

    @property
    def center_y(self) -> float:
        return self.y + self.height / 2


@dataclass(frozen=True, slots=True)
class OcrPage:
    """Результат распознавания одного изображения."""

    width: int
    height: int
    words: tuple[OcrWord, ...] = ()
    text: str = ""
    engine: str = ""
    duration_ms: int = 0
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def full_text(self) -> str:
        if self.text:
            return self.text
        return "\n".join(word.text for word in self.words)


@runtime_checkable
class OcrEngine(Protocol):
    """Заменяемый движок OCR. Реализация синхронная, вызывается в отдельном потоке."""

    name: str

    def is_available(self) -> bool:
        """Быстрая проверка доступности без запуска распознавания."""
        ...

    def recognize(self, image_path: Path, *, width: int, height: int) -> OcrPage:
        """Распознаёт изображение и возвращает слова с координатами."""
        ...
