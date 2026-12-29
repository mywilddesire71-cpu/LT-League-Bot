"""Лёгкий OCR-движок на Tesseract CLI (бесплатный, локальный, без GPU).

Движок ищет исполняемый файл `tesseract` (или переменную окружения TESSERACT_CMD)
и вызывает его как подпроцесс. Если Tesseract не установлен, возвращается
понятная ошибка OcrUnavailableError — бот продолжает работать с ручным вводом.
Другие движки можно подключить, реализовав протокол OcrEngine и передав его в
OcrService (см. ocr/service.py).
"""

from __future__ import annotations

import csv
import io
import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from ocr.base import OcrError, OcrPage, OcrTimeoutError, OcrUnavailableError, OcrWord

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 40.0
_WINDOWS_CANDIDATES = (
    r"C:\Program Files\Tesseract-OCR\tesseract.exe",
    r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
)
_POSIX_CANDIDATES = ("/usr/bin/tesseract", "/usr/local/bin/tesseract", "/snap/bin/tesseract")


class TesseractCliEngine:
    """Вызов `tesseract <image> stdout -l rus+eng --psm 6 tsv`."""

    name = "tesseract_cli"

    def __init__(
        self,
        command: str | None = None,
        *,
        languages: str = "rus+eng",
        psm: int = 6,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self._command = command
        self._languages = languages
        self._psm = int(psm)
        self._timeout = float(timeout_seconds)
        self._resolved: str | None = None
        self._language_args: list[str] | None = None

    def find_binary(self) -> str | None:
        if self._resolved:
            return self._resolved
        candidates: list[str] = []
        for value in (self._command, os.environ.get("TESSERACT_CMD"), "tesseract"):
            if value:
                candidates.append(value)
        found = shutil.which(candidates[0]) if candidates else None
        if found:
            self._resolved = found
            return found
        for candidate in candidates:
            path = Path(candidate)
            if path.is_file():
                self._resolved = str(path)
                return self._resolved
        for candidate in _WINDOWS_CANDIDATES + _POSIX_CANDIDATES:
            if Path(candidate).is_file():
                self._resolved = candidate
                return self._resolved
        return None

    def is_available(self) -> bool:
        return self.find_binary() is not None

    def _no_window(self) -> int:
        if sys.platform == "win32":
            return int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return 0

    def _run(self, args: list[str]) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(  # noqa: S603 - фиксированный список аргументов
            args,
            capture_output=True,
            timeout=self._timeout,
            check=False,
            creationflags=self._no_window(),
        )

    def _resolve_language_args(self, binary: str) -> list[str]:
        if self._language_args is not None:
            return self._language_args
        self._language_args = ["-l", self._languages]
        try:
            result = self._run([binary, "--list-langs"])
        except (OSError, subprocess.SubprocessError):
            return self._language_args
        output = (result.stdout or b"").decode("utf-8", errors="replace")
        available = {
            line.strip().casefold()
            for line in output.splitlines()
            if line.strip() and " " not in line.strip()
        }
        requested = [item for item in self._languages.split("+") if item]
        usable = [item for item in requested if item.casefold() in available]
        if not usable:
            # Языковые пакеты не установлены — используем язык по умолчанию.
            self._language_args = []
        elif len(usable) != len(requested):
            self._language_args = ["-l", "+".join(usable)]
        return self._language_args

    def recognize_lines(
        self, pages: bytes, *, numeric: bool, timeout: float, psm: int = 7,
    ) -> dict[int, tuple[str, float]]:
        """Распознаёт пакет независимых строк из многостраничного TIFF."""
        binary = self.find_binary()
        if binary is None:
            raise OcrUnavailableError("Tesseract не найден. Установите его или введите результат вручную.")
        if timeout <= 0:
            raise OcrTimeoutError("Tesseract не успел распознать области скриншота.")
        command = [
            binary, "stdin", "stdout", "-l", "eng", "--psm", str(psm),
            "-c", "load_system_dawg=0", "-c", "load_freq_dawg=0",
        ]
        if numeric:
            command.extend(["-c", "tessedit_char_whitelist=0123456789%"])
        try:
            result = subprocess.run(
                [*command, "tsv"], input=pages, capture_output=True, check=False,
                timeout=min(timeout, self._timeout), creationflags=self._no_window(),
                env={**os.environ, "OMP_THREAD_LIMIT": "1"},
            )
        except subprocess.TimeoutExpired as exc:
            raise OcrTimeoutError("Tesseract не успел распознать области скриншота.") from exc
        except OSError as exc:
            raise OcrUnavailableError("Не удалось запустить Tesseract.") from exc
        if result.returncode:
            raise OcrError("Tesseract не смог обработать области скриншота.")
        lines: dict[int, list[tuple[str, float]]] = {}
        output = result.stdout.decode("utf-8", errors="replace")
        for row in csv.DictReader(io.StringIO(output), delimiter="\t", quoting=csv.QUOTE_NONE):
            if row.get("level") == "5" and (value := (row.get("text") or "").strip()):
                lines.setdefault(int(row["page_num"]), []).append(
                    (value, max(0.0, _to_float(row.get("conf") or "") / 100))
                )
        return {
            index: (" ".join(value for value, _ in words), min(conf for _, conf in words))
            for index, words in lines.items()
        }

    def recognize(self, image_path: Path, *, width: int, height: int) -> OcrPage:
        binary = self.find_binary()
        if binary is None:
            raise OcrUnavailableError(
                "OCR-движок Tesseract не найден. Установите Tesseract (бесплатно) "
                "или введите результат вручную."
            )
        started = time.perf_counter()
        command = [
            binary,
            str(image_path),
            "stdout",
            *self._resolve_language_args(binary),
            "--psm",
            str(self._psm),
            "tsv",
        ]
        try:
            result = self._run(command)
        except subprocess.TimeoutExpired as exc:
            raise OcrError("OCR-движок не ответил вовремя. Попробуйте ещё раз или введите вручную.") from exc
        except OSError as exc:
            raise OcrUnavailableError(f"Не удалось запустить OCR-движок: {exc}") from exc
        output = (result.stdout or b"").decode("utf-8", errors="replace")
        if result.returncode != 0 and not output.strip():
            stderr = (result.stderr or b"").decode("utf-8", errors="replace").strip()
            logger.warning("Tesseract завершился с кодом %s: %s", result.returncode, stderr[:300])
            raise OcrError("OCR-движок не смог обработать изображение. Проверьте скриншот.")
        words = _parse_tsv_output(output)
        duration_ms = int((time.perf_counter() - started) * 1000)
        return OcrPage(
            width=width,
            height=height,
            words=tuple(words),
            engine=self.name,
            duration_ms=duration_ms,
        )


def _to_float(raw: str, default: float = 0.0) -> float:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def _parse_tsv_output(output: str) -> list[OcrWord]:
    """Разбирает TSV Tesseract (уровень 5 — слова)."""
    words: list[OcrWord] = []
    if not output.strip():
        return words
    reader = csv.DictReader(io.StringIO(output), delimiter="\t", quoting=csv.QUOTE_NONE)
    for row in reader:
        if not row:
            continue
        level = (row.get("level") or "").strip()
        text = (row.get("text") or "").strip()
        if level != "5" or not text:
            continue
        confidence = _to_float(row.get("conf") or "", -1.0)
        if confidence < 0:
            continue
        words.append(
            OcrWord(
                text=text,
                x=_to_float(row.get("left") or ""),
                y=_to_float(row.get("top") or ""),
                width=_to_float(row.get("width") or ""),
                height=_to_float(row.get("height") or ""),
                confidence=max(0.0, confidence / 100.0),
            )
        )
    return words


__all__ = ["TesseractCliEngine"]
