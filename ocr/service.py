"""Сервис OCR: ленивый движок, ограничение параллельности, тайм-аут и уборка файлов.

Тяжёлая работа (предобработка Pillow, вызов Tesseract, разбор слов) выполняется
в отдельном потоке через `asyncio.to_thread`, поэтому event loop бота не
блокируется. Движок создаётся при первом распознавании; если его нет в системе,
сервис возвращает понятную ошибку `OcrUnavailableError`, а бот предлагает ручной
ввод. Временный PNG-файл удаляется сразу после распознавания.
"""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import time
import tracemalloc
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from database.results_records import MatchFacts
from ocr.base import (
    OcrEngine,
    OcrError,
    OcrPage,
    OcrTimeoutError,
)
from ocr.parser import ParsedScreenshot, parse_screenshot
from ocr.preprocess import open_ocr_image, preprocess_image
from ocr.sides import resolve_left_side, resolve_side_by_token
from services.result_models import (
    HALF_LABELS,
    MAX_SCREENSHOT_BYTES,
    MIN_SCREENSHOT_BYTES,
    OCR_MAX_CONCURRENT,
    OCR_TIMEOUT_SECONDS,
    SIDE_AWAY,
    SIDE_HOME,
    SIDES,
)

logger = logging.getLogger(__name__)

EngineFactory = Callable[[], OcrEngine]


def _default_engine_factory() -> OcrEngine:
    # Импорт Tesseract-движка происходит только при первом распознавании.
    from ocr.tesseract_engine import TesseractCliEngine

    return TesseractCliEngine()


def apply_page_side(
    page: dict[str, Any],
    *,
    left_side: str | None,
    half: int | None = None,
) -> dict[str, Any]:
    """Преобразует разобранную страницу в формат `merge_parsed_halves`.

    Счёт раскладывается по хозяевам/гостям только при выбранной стороне
    `left_side` ('home'/'away'). Если сторона не определена, счёт остаётся None,
    а игроки сохраняют `source_side` (left/right) — администратор выбирает сторону.
    """
    warnings = [str(item) for item in (page.get("warnings") or [])]
    left_score = page.get("left_score")
    right_score = page.get("right_score")
    home_score: int | None = None
    away_score: int | None = None
    if left_side == SIDE_HOME:
        home_score, away_score = left_score, right_score
    elif left_side == SIDE_AWAY:
        home_score, away_score = right_score, left_score
    players: list[dict[str, Any]] = []
    for item in page.get("players") or []:
        if not isinstance(item, dict):
            continue
        players.append(
            {
                "nickname": str(item.get("nickname", "") or ""),
                "source_side": item.get("source_side", ""),
                "goals": item.get("goals"),
                "assists": item.get("assists"),
                "saves": item.get("saves"),
                "confidence": item.get("confidence", 1.0),
            }
        )
    raw_stats = page.get("team_stats") or {}
    team_stats = {
        "left": dict(raw_stats.get("left") or {}),
        "right": dict(raw_stats.get("right") or {}),
    }
    result: dict[str, Any] = {
        "left_side": left_side if left_side in SIDES else None,
        "left_abbreviation": str(page.get("left_abbreviation", "") or ""),
        "right_abbreviation": str(page.get("right_abbreviation", "") or ""),
        "left_score": left_score,
        "right_score": right_score,
        "home_score": home_score,
        "away_score": away_score,
        "players": players,
        "team_stats": team_stats,
        "warnings": warnings,
    }
    if page.get("touch_football"):
        result.update(touch_football=True, mvp_name=page.get("mvp_name", ""))
    if half is not None:
        result["half"] = int(half)
    return result


@dataclass(frozen=True, slots=True)
class OcrRecognition:
    """Результат распознавания одного скриншота (тайма)."""

    half: int | None
    engine: str
    duration_ms: int
    preprocess_ms: int
    width: int
    height: int
    image_bytes: int
    peak_python_bytes: int
    raw_text: str
    raw_words: tuple[dict[str, Any], ...]
    page: dict[str, Any]
    parsed: dict[str, Any]
    left_side: str | None
    side_message: str
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def with_left_side(self, left_side: str) -> OcrRecognition:
        """Применяет ручной выбор стороны администратором."""
        if left_side not in SIDES:
            raise ValueError("Сторона должна быть 'home' или 'away'.")
        page = dict(self.page)
        page["warnings"] = list(self.warnings)
        parsed = apply_page_side(page, left_side=left_side, half=self.half)
        return OcrRecognition(
            half=self.half,
            engine=self.engine,
            duration_ms=self.duration_ms,
            preprocess_ms=self.preprocess_ms,
            width=self.width,
            height=self.height,
            image_bytes=self.image_bytes,
            peak_python_bytes=self.peak_python_bytes,
            raw_text=self.raw_text,
            raw_words=self.raw_words,
            page=page,
            parsed=parsed,
            left_side=left_side,
            side_message="",
            warnings=self.warnings,
        )

    def to_ocr_meta(self, *, source_kind: str, file_meta: dict[str, Any]) -> dict[str, Any]:
        """Метаданные для сохранения в `result_draft_ocr` / `match_result_ocr`."""
        return {
            "half": self.half or 0,
            "source_kind": source_kind,
            "file_id": str(file_meta.get("file_id", "") or ""),
            "file_unique_id": str(file_meta.get("file_unique_id", "") or ""),
            "file_name": str(file_meta.get("file_name", "") or ""),
            "mime_type": str(file_meta.get("mime_type", "") or ""),
            "file_size": int(file_meta.get("file_size", self.image_bytes) or 0),
            "engine": self.engine,
            "duration_ms": self.duration_ms,
            "raw": {
                "text": self.raw_text,
                "words": [dict(item) for item in self.raw_words],
                "width": self.width,
                "height": self.height,
                "preprocess_ms": self.preprocess_ms,
                "peak_python_bytes": self.peak_python_bytes,
                "warnings": list(self.warnings),
            },
            "parsed": self.parsed,
        }


@dataclass(slots=True)
class _WorkerResult:
    page: OcrPage
    width: int
    height: int
    parsed: ParsedScreenshot
    duration_ms: int
    preprocess_ms: int
    peak_python_bytes: int
    image_size_bytes: int


def _remove_file(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:  # pragma: no cover - защита от блокировки файла ОС
        logger.warning("Не удалось удалить временный файл OCR: %s", path)


def _measure_peak(started_tracing: bool) -> int:
    if not started_tracing:
        return 0
    try:
        _current, peak = tracemalloc.get_traced_memory()
        return int(peak)
    except Exception:  # noqa: BLE001 - метрика не должна ломать распознавание
        return 0
    finally:
        tracemalloc.stop()


def _recognize_worker(
    engine: OcrEngine,
    data: bytes,
    *,
    max_side: int | None = None,
    min_upscale_side: int | None = None,
    regional: bool = False,
    timeout: float = OCR_TIMEOUT_SECONDS,
) -> _WorkerResult:
    """Синхронная часть OCR (выполняется в отдельном потоке)."""
    from services.result_models import OCR_MAX_IMAGE_SIDE, OCR_MIN_UPSCALE_SIDE

    started_tracing = False
    if not tracemalloc.is_tracing():
        try:
            tracemalloc.start()
            started_tracing = True
        except Exception:  # noqa: BLE001
            started_tracing = False
    try:
        started = time.perf_counter()
        if regional:
            from ocr.touch_football import recognize_touch_football

            image, _, _, _ = open_ocr_image(data)
            preprocess_ms = int((time.perf_counter() - started) * 1000)
            page, parsed = recognize_touch_football(
                image, engine, timeout=timeout - (time.perf_counter() - started),
            )
            return _WorkerResult(
                page, image.width, image.height, parsed,
                int((time.perf_counter() - started) * 1000), preprocess_ms,
                _measure_peak(started_tracing), len(data),
            )
        prepared = preprocess_image(
            data,
            max_side=max_side if max_side is not None else OCR_MAX_IMAGE_SIDE,
            min_upscale_side=(
                min_upscale_side if min_upscale_side is not None else OCR_MIN_UPSCALE_SIDE
            ),
        )
        preprocess_ms = int((time.perf_counter() - started) * 1000)
        temp_dir = Path(tempfile.gettempdir()) / "lt-league-ocr"
        temp_dir.mkdir(parents=True, exist_ok=True)
        fd, raw_path = tempfile.mkstemp(prefix="half_", suffix=".png", dir=str(temp_dir))
        path = Path(raw_path)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(prepared.png_bytes)
            page = engine.recognize(path, width=prepared.width, height=prepared.height)
        finally:
            _remove_file(path)
        parsed = parse_screenshot(
            page.words, page_width=prepared.width, page_height=prepared.height
        )
        duration_ms = int((time.perf_counter() - started) * 1000)
        peak = _measure_peak(started_tracing)
        return _WorkerResult(
            page=page,
            width=prepared.width,
            height=prepared.height,
            parsed=parsed,
            duration_ms=duration_ms,
            preprocess_ms=preprocess_ms,
            peak_python_bytes=peak,
            image_size_bytes=len(data),
        )
    finally:
        if started_tracing:
            try:
                if tracemalloc.is_tracing():
                    tracemalloc.stop()
            except Exception:  # noqa: BLE001
                pass


class OcrService:
    """Асинхронная обёртка над заменяемым OCR-движком."""

    def __init__(
        self,
        engine_factory: EngineFactory | None = None,
        *,
        max_concurrent: int = OCR_MAX_CONCURRENT,
        timeout_seconds: float = OCR_TIMEOUT_SECONDS,
        max_bytes: int = MAX_SCREENSHOT_BYTES,
        min_bytes: int = MIN_SCREENSHOT_BYTES,
    ) -> None:
        self._engine_factory = engine_factory or _default_engine_factory
        self._regional = engine_factory is None
        self._engine: OcrEngine | None = None
        self._max_concurrent = max(1, int(max_concurrent))
        self._semaphore: asyncio.Semaphore | None = None
        self._semaphore_loop: asyncio.AbstractEventLoop | None = None
        self._timeout = float(timeout_seconds)
        self._max_bytes = int(max_bytes)
        self._min_bytes = int(min_bytes)
        self.last_duration_ms = 0
        self.last_peak_python_bytes = 0
        self.recognitions_count = 0

    @property
    def engine_name(self) -> str:
        return getattr(self._engine, "name", "") or "—"

    def _get_engine(self) -> OcrEngine:
        if self._engine is None:
            self._engine = self._engine_factory()
        return self._engine

    def _get_semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._semaphore is None or self._semaphore_loop is not loop:
            self._semaphore = asyncio.Semaphore(self._max_concurrent)
            self._semaphore_loop = loop
        return self._semaphore

    async def is_available(self) -> bool:
        """Проверяет доступность движка (лениво создаёт его)."""
        try:
            engine = self._get_engine()
            return bool(await asyncio.to_thread(engine.is_available))
        except Exception as exc:  # noqa: BLE001 - недоступность движка не должна ронять бота
            logger.warning("OCR-движок недоступен: %s", type(exc).__name__)
            return False

    def _validate_size(self, data: bytes) -> None:
        if not isinstance(data, (bytes, bytearray)) or len(data) < self._min_bytes:
            raise OcrError("Файл слишком маленький или пустой — загрузите скриншот заново.")
        if len(data) > self._max_bytes:
            limit_mb = self._max_bytes // (1024 * 1024)
            raise OcrError(
                f"Файл больше {limit_mb} МБ — уменьшите изображение или введите результат вручную."
            )

    async def recognize(
        self,
        data: bytes,
        *,
        half: int | None = None,
        facts: MatchFacts | None = None,
        left_side: str | None = None,
    ) -> OcrRecognition:
        """Распознаёт скриншот тайма, не блокируя event loop."""
        self._validate_size(data)
        if left_side is not None and left_side not in SIDES:
            raise ValueError("left_side должен быть 'home' или 'away'.")
        engine = self._get_engine()
        semaphore = self._get_semaphore()
        await semaphore.acquire()
        task = asyncio.create_task(asyncio.to_thread(
            _recognize_worker, engine, bytes(data), regional=self._regional, timeout=self._timeout,
        ))

        def finish(completed: asyncio.Task[_WorkerResult]) -> None:
            semaphore.release()
            if not completed.cancelled():
                completed.exception()

        task.add_done_callback(finish)
        try:
            # A timed-out thread still owns its slot until it has stopped.
            worker = await asyncio.wait_for(asyncio.shield(task), timeout=self._timeout)
        except TimeoutError as exc:
            raise OcrTimeoutError(
                "Распознавание не уложилось в отведённое время. "
                "Попробуйте ещё раз или введите результат вручную."
            ) from exc
        except OcrError:
            raise
        except Exception as exc:  # noqa: BLE001 - ошибки Pillow/движка
            logger.exception("Сбой OCR-распознавания")
            raise OcrError(
                "Не удалось распознать скриншот. Проверьте изображение "
                "или введите результат вручную."
            ) from exc
        page_data = worker.parsed.to_dict()
        if self._regional:
            page_data["touch_football"] = True
        page_data["text"] = worker.page.text or page_data.get("text", "")
        resolved_half = half if half in (1, 2) else worker.parsed.half_hint
        warnings: list[str] = list(worker.parsed.warnings)
        if half in (1, 2) and worker.parsed.half_hint in (1, 2) and worker.parsed.half_hint != half:
            warnings.append(
                f"На скриншоте указан {HALF_LABELS[worker.parsed.half_hint].lower()}, "
                f"но файл загружен для {HALF_LABELS[half].lower()} — проверьте, тот ли это скриншот."
            )
        page_data["warnings"] = warnings

        side_message = ""
        chosen_side: str | None = left_side
        if self._regional and facts is not None:
            labels = (worker.parsed.left_abbreviation, worker.parsed.right_abbreviation)
            matches = [
                resolve_side_by_token(label, home_tokens=facts.home_tokens, away_tokens=facts.away_tokens)
                for label in labels
            ]
            mismatch = any(label and side is None for label, side in zip(labels, matches, strict=True))
            if mismatch or (matches[0] is not None and matches[0] == matches[1]):
                side_message = (
                    f"Команды на табло («{labels[0] or '?'}» / «{labels[1] or '?'}») "
                    f"не совпадают с выбранным матчем «{facts.home_label}» — «{facts.away_label}». "
                    "Проверьте скриншот перед ручным выбором стороны."
                )
                warnings.append(side_message)
        if chosen_side is None and facts is not None:
            if not side_message:
                chosen_side = resolve_left_side(
                    worker.parsed.left_abbreviation,
                    worker.parsed.right_abbreviation,
                    home_tokens=facts.home_tokens,
                    away_tokens=facts.away_tokens,
                )
            if chosen_side is None and not side_message:
                side_message = self._side_ambiguity_message(worker.parsed, facts)
                warnings.append(side_message)
        parsed = apply_page_side(page_data, left_side=chosen_side, half=resolved_half)

        raw_words = tuple(
            {
                "text": item.text,
                "x": item.x,
                "y": item.y,
                "width": item.width,
                "height": item.height,
                "confidence": item.confidence,
            }
            for item in worker.page.words
        )
        self.last_duration_ms = worker.duration_ms
        self.last_peak_python_bytes = worker.peak_python_bytes
        self.recognitions_count += 1
        return OcrRecognition(
            half=resolved_half,
            engine=worker.page.engine or getattr(engine, "name", "") or "ocr",
            duration_ms=worker.duration_ms,
            preprocess_ms=worker.preprocess_ms,
            width=worker.width,
            height=worker.height,
            image_bytes=worker.image_size_bytes,
            peak_python_bytes=worker.peak_python_bytes,
            raw_text=worker.page.text or worker.parsed.text,
            raw_words=raw_words,
            page=page_data,
            parsed=parsed,
            left_side=chosen_side,
            side_message=side_message,
            warnings=tuple(warnings),
        )

    @staticmethod
    def _side_ambiguity_message(parsed: ParsedScreenshot, facts: MatchFacts) -> str:
        left = parsed.left_abbreviation or "слева"
        right = parsed.right_abbreviation or "справа"
        return (
            f"Не удалось однозначно определить, какая команда слева на скриншоте "
            f"(«{left}» / «{right}»; матч: «{facts.home_label}» — «{facts.away_label}»). "
            "Выберите сторону вручную: кто слева?"
        )


__all__ = ["OcrRecognition", "OcrService", "apply_page_side"]
