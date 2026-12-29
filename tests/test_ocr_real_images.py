"""Интеграционные тесты OCR на реальных скриншотах (Tesseract CLI + Pillow).

Эти тесты намеренно отделены от `test_ocr_parser.py`: там проверяется только
детерминированная логика разбора и сервиса на синтетических данных. Здесь же
реальный скриншот проходит полный путь «файл → предобработка → Tesseract →
разбор → OcrRecognition».

ВАЖНО: тесты НЕ утверждают точность распознавания. Без Tesseract в системе
или без реальных скриншотов они пропускаются (skip) с явным сообщением, а не
подменяются искусственными изображениями. Точность на реальных скриншотах
считается неподтверждённой, пока администратор не проверит распознанные
данные в редакторе бота вручную.

Положить скриншоты можно в `tests/screenshots_real/` или указать каталог
через переменную окружения `LT_OCR_SCREENSHOTS_DIR`.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

import pytest

from ocr.service import OcrRecognition, OcrService
from ocr.tesseract_engine import TesseractCliEngine
from services.result_models import MAX_SCREENSHOT_BYTES, MIN_SCREENSHOT_BYTES

_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}


def _screenshot_directory() -> Path:
    override = os.environ.get("LT_OCR_SCREENSHOTS_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return Path(__file__).resolve().parent / "screenshots_real"


def _candidate_screenshots() -> list[Path]:
    directory = _screenshot_directory()
    if not directory.is_dir():
        return []
    return sorted(
        path
        for path in directory.iterdir()
        if path.is_file() and path.suffix.lower() in _IMAGE_SUFFIXES
    )


SCREENSHOTS = _candidate_screenshots()
SCREENSHOT_IDS = [path.name for path in SCREENSHOTS] or ["no-real-screenshots"]


@pytest.fixture(scope="module")
def tesseract_binary() -> str:
    binary = TesseractCliEngine().find_binary()
    if not binary:
        pytest.skip(
            "Tesseract CLI не найден в системе — тесты на реальных скриншотах пропущены; "
            "точность OCR на реальных изображениях не проверялась."
        )
    return binary


@pytest.mark.parametrize(
    "image_path",
    SCREENSHOTS or [None],
    ids=SCREENSHOT_IDS,
)
async def test_real_screenshot_recognition_structure(
    image_path: Path | None,
    tesseract_binary: str,
) -> None:
    """Полный проход реального скриншота через OCR: проверяется только структура.

    Точность (правильность счёта, никнеймов и статистики) здесь не проверяется
    и не заявляется: результат Tesseract зависит от шрифта, сжатия Telegram и
    разрешения конкретного скриншота. Администратор обязан сверить данные в
    редакторе до подтверждения результата.
    """
    if image_path is None:
        pytest.skip(
            "Реальные скриншоты не найдены (ожидаются в tests/screenshots_real/ "
            "или в LT_OCR_SCREENSHOTS_DIR) — тесты OCR на реальных изображениях "
            "пропущены; точность OCR не проверялась."
        )
    data = image_path.read_bytes()
    if not (MIN_SCREENSHOT_BYTES <= len(data) <= MAX_SCREENSHOT_BYTES):
        pytest.skip(
            f"{image_path.name}: размер {len(data)} байт вне допустимого диапазона "
            f"({MIN_SCREENSHOT_BYTES}..{MAX_SCREENSHOT_BYTES}) — файл не похож на скриншот."
        )

    service = OcrService()
    assert await service.is_available() is True
    temp_directory = Path(tempfile.gettempdir()) / "lt-league-ocr"
    before = {path.name for path in temp_directory.glob("*")} if temp_directory.is_dir() else set()

    recognition = await service.recognize(data, half=1)

    assert isinstance(recognition, OcrRecognition)
    assert recognition.half == 1
    assert recognition.engine
    assert recognition.width >= 16 and recognition.height >= 16
    assert recognition.image_bytes == len(data)
    assert recognition.duration_ms >= 0
    assert recognition.preprocess_ms >= 0
    assert recognition.peak_python_bytes >= 0
    assert isinstance(recognition.raw_text, str)
    assert isinstance(recognition.raw_words, tuple)
    for word in recognition.raw_words:
        assert isinstance(word, dict)
        assert set(word) >= {"text", "x", "y", "width", "height", "confidence"}
        assert isinstance(word["text"], str)
        assert isinstance(word["confidence"], (int, float))
    assert isinstance(recognition.warnings, tuple)
    assert all(isinstance(item, str) for item in recognition.warnings)
    assert service.recognitions_count == 1

    # Без фактов матча сторона не выбирается автоматически и не угадывается.
    assert recognition.left_side is None
    page = recognition.page
    assert set(page) >= {
        "half_hint",
        "left_abbreviation",
        "right_abbreviation",
        "left_score",
        "right_score",
        "players",
        "team_stats",
        "mvp_name",
        "warnings",
    }
    parsed = recognition.parsed
    assert parsed["half"] == 1
    assert parsed["left_side"] is None
    assert parsed["home_score"] is None and parsed["away_score"] is None
    assert isinstance(parsed["players"], list)
    assert isinstance(parsed["warnings"], list)
    assert set(parsed["team_stats"]) == {"left", "right"}

    # Ручной выбор стороны применяется к тому же сырому разбору.
    as_home = recognition.with_left_side("home")
    assert as_home.parsed["left_side"] == "home"
    assert as_home.parsed["home_score"] == parsed["left_score"]
    assert as_home.parsed["away_score"] == parsed["right_score"]
    assert as_home.page == page

    # Метаданные для result_draft_ocr / match_result_ocr должны быть JSON-сериализуемы.
    meta = recognition.to_ocr_meta(
        source_kind="photo",
        file_meta={
            "file_id": "real-file-id",
            "file_unique_id": "real-unique-id",
            "file_name": image_path.name,
            "mime_type": "image/png",
            "file_size": len(data),
        },
    )
    assert meta["half"] == 1
    assert meta["source_kind"] == "photo"
    assert meta["file_name"] == image_path.name
    assert meta["parsed"] == parsed
    encoded = json.loads(json.dumps(meta, ensure_ascii=False))
    assert encoded["parsed"]["half"] == 1

    # Временный PNG в каталоге OCR удаляется после распознавания.
    after = {path.name for path in temp_directory.glob("*")} if temp_directory.is_dir() else set()
    assert after == before
