"""Layout and colour masks for the Touch Football post-half screen."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from io import BytesIO
from itertools import groupby

from PIL import Image, ImageChops, ImageDraw, ImageOps

from ocr.base import OcrPage, OcrWord
from ocr.parser import ParsedScreenshot
from ocr.tesseract_engine import TesseractCliEngine
from services.result_models import MAX_PLAYER_STAT, MAX_SCORE

_HEADINGS = {"TOPSCORERS": "goals", "TOPASSISTS": "assists", "TOPSAVES": "saves"}
_NICKNAME = re.compile(r"[A-Za-z0-9_]{3,20}", re.ASCII)
_MIN_NAME_CONFIDENCE = .68
_MIN_VALUE_CONFIDENCE = .70


@dataclass(frozen=True)
class Region:
    key: str
    box: tuple[int, int, int, int]
    ink: Image.Image
    numeric: bool = False


def _mask(image: Image.Image, colour: str) -> Image.Image:
    red, green, blue = image.split()
    if colour == "cyan":
        excess = ImageChops.subtract(green, red).point(lambda value: max(0, min(255, (value - 20) * 3)))
        brightness = ImageChops.darker(green, blue).point(lambda value: max(0, min(255, (value - 62) * 3)))
        return ImageChops.darker(excess, brightness)
    if colour == "dark":
        return ImageOps.invert(ImageOps.grayscale(image)).point(lambda value: max(0, (value - 95) * 2))
    return ImageChops.darker(red, ImageChops.darker(green, blue)).point(
        lambda value: max(0, min(255, (value - 80) * 2))
    )


def _remove_edge_glare(ink: Image.Image) -> Image.Image:
    connected = ink.point(lambda value: 255 if value >= 45 else 0)
    for x in range(connected.width):
        for y in (0, connected.height - 1):
            if connected.getpixel((x, y)):
                ImageDraw.floodfill(connected, (x, y), 0)
    return ImageChops.multiply(ink, connected)


def _runs(values: list[bool], *, gap: int = 0) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for present, positions in groupby(range(len(values)), key=values.__getitem__):
        indexes = list(positions)
        if not present:
            continue
        start, end = indexes[0], indexes[-1] + 1
        if spans and start - spans[-1][1] <= gap:
            spans[-1] = (spans[-1][0], end)
        else:
            spans.append((start, end))
    return spans


def _row_spans(ink: Image.Image, gap: int) -> list[tuple[int, int]]:
    binary = ink.point(lambda value: 255 if value >= 57 else 0)
    return _runs(
        [binary.crop((0, y, binary.width, y + 1)).getbbox() is not None for y in range(binary.height)],
        gap=gap,
    )


def _panel_regions(image: Image.Image) -> list[Region]:
    width, height = image.size
    # The turquoise bottom edges move with the scenery; the HUD above is fixed.
    bottom = _mask(image.crop((0, round(.46 * height), width, round(.505 * height))), "cyan")
    bottom = bottom.point(lambda value: 255 if value >= 60 else 0)
    projection = bytearray(width)
    edge = re.compile(rb"\xff{%d,}" % max(1, round(.035 * width)))
    for y in range(bottom.height):
        for match in edge.finditer(bottom.crop((0, y, width, y + 1)).tobytes()):
            start, end = match.span()
            projection[start:end] = b"\x01" * (end - start)
    panels = _runs(list(map(bool, projection)), gap=round(.005 * width))
    regions: list[Region] = []
    for index, (left, right) in enumerate(panels):
        span = right - left
        if not .09 * width <= span <= .25 * width:
            continue
        x1, x2 = round(left + .27 * span), round(left + .73 * span)
        y1, y2 = round(.285 * height), round(.36 * height)
        heading = _mask(image.crop((x1, y1, x2, y2)), "cyan")
        lines = [row for row in _row_spans(heading, 1) if row[1] - row[0] >= .004 * height]
        if len(lines) != 1:
            continue
        start, end = lines[0]
        regions.append(Region(f"title:{index}", (x1, y1 + start, x2, y1 + end),
                              heading.crop((0, start, heading.width, end))))
        # Independently find rows in the name and value columns. Exclude the
        # white rank column and require vertical agreement across perspective.
        top = y1 + end - round(.004 * height)
        bottom_y = round(.46 * height)
        columns = (
            ("name", .065, .60, "white"),
            ("value", .85, .985, "cyan"),
        )
        for kind, offset1, offset2, colour in columns:
            x1, x2 = round(left + offset1 * span), round(left + offset2 * span)
            ink = _mask(image.crop((x1, top, x2, bottom_y)), colour)
            rows = _row_spans(ink, max(1, round(.002 * height)))
            for start, end in rows:
                if not .004 * height <= end - start <= .019 * height:
                    continue
                regions.append(Region(
                    f"{kind}:{index}", (x1, top + start, x2, top + end),
                    ink.crop((0, max(0, start - 1), ink.width, min(ink.height, end + 1))),
                    numeric=kind == "value",
                ))
    return regions


def _regions(image: Image.Image) -> list[Region]:
    # Reference HUD grid expressed as fractions of the viewport.
    boxes = [
        ("left_team", (811, 13, 899, 48), "white", False),
        ("right_team", (1021, 13, 1109, 48), "white", False),
        ("left_score", (904, 15, 954, 47), "dark", True),
        ("right_score", (965, 15, 1017, 47), "dark", True),
        ("mvp", (763, 212, 1158, 253), "white", False),
        ("mvp_original", (763, 215, 1158, 248), "white", False),
        ("stats_title", (903, 93, 1015, 128), "white", False),
    ]
    for side, center in (("left", 630), ("right", 1290)):
        for name, center_y in (("shots", 111), ("shots_on_target", 151), ("possession", 191)):
            boxes.append((f"{side}:{name}", (center - 31, center_y - 15, center + 31, center_y + 15),
                          "white", True))
    regions = []
    for key, (x1, y1, x2, y2), colour, numeric in boxes:
        box = (round(x1 * image.width / 1920), round(y1 * image.height / 1080),
               round(x2 * image.width / 1920), round(y2 * image.height / 1080))
        if box[0] < box[2] and box[1] < box[3]:
            ink = _mask(image.crop(box), colour)
            regions.append(Region(key, box, _remove_edge_glare(ink) if key == "mvp" else ink, numeric))
    return regions + _panel_regions(image)


def _line_image(region: Region) -> Image.Image:
    ink = region.ink
    bound = ink.point(lambda value: 255 if value >= 60 else 0).getbbox()
    if bound is None:
        return Image.new("L", (48, 48), 255)
    ink = ink.crop(bound)
    small_value = region.key.startswith("value:")
    height = 28 if small_value else 38
    enlarged = ink.resize((max(1, round(ink.width * height / ink.height)), height), Image.Resampling.LANCZOS)
    return ImageOps.expand(ImageOps.invert(enlarged), border=15 if small_value else 12, fill=255)


def _recognize(
    engine: TesseractCliEngine, regions: list[Region], deadline: float,
) -> dict[int, tuple[str, float]]:
    results: dict[int, tuple[str, float]] = {}
    for numeric in (False, True):
        indexes = [index for index, region in enumerate(regions) if region.numeric == numeric]
        if not indexes:
            continue
        pages = [_line_image(regions[index]) for index in indexes]
        buffer = BytesIO()
        pages[0].save(buffer, format="TIFF", save_all=True, append_images=pages[1:])
        batch = engine.recognize_lines(buffer.getvalue(), numeric=numeric, timeout=deadline - time.monotonic())
        results.update({indexes[page - 1]: value for page, value in batch.items() if 1 <= page <= len(indexes)})
    return results


def _number(text: str, maximum: int, *, percent: bool = False) -> int | None:
    pattern = r"([0-9]{1,3})%" if percent else r"([0-9]{1,3})"
    match = re.fullmatch(pattern, text)
    if match and (value := int(match[1])) <= maximum:
        return value
    return None


def recognize_touch_football(
    image: Image.Image, engine: TesseractCliEngine, *, timeout: float,
) -> tuple[OcrPage, ParsedScreenshot]:
    deadline = time.monotonic() + timeout
    regions = _regions(image)
    results = _recognize(engine, regions, deadline)
    fields = {region.key: results.get(index, ("", 0))[0] for index, region in enumerate(regions)
              if not region.key.startswith(("name:", "value:"))}
    confidences = {region.key: results.get(index, ("", 0))[1] for index, region in enumerate(regions)
                   if not region.key.startswith(("name:", "value:"))}
    words = []
    for index, (value, confidence) in results.items():
        x1, y1, x2, y2 = regions[index].box
        words.append(OcrWord(value, x1, y1, x2 - x1, y2 - y1, confidence))
    warnings = []
    scoreboard = [fields.get(f"{side}_team", "") for side in ("left", "right")]
    scoreboard = [value if re.fullmatch(r"[A-Z]{2,5}", value) else "" for value in scoreboard]
    scores = [
        _number(fields.get(key, ""), MAX_SCORE) if confidences.get(key, 0) >= _MIN_VALUE_CONFIDENCE else None
        for key in ("left_score", "right_score")
    ]
    if not any(scoreboard):
        scores = [None, None]
    if None in scores:
        warnings.append("Счёт табло распознан не полностью. Проверьте и введите счёт вручную.")
    if not all(scoreboard):
        warnings.append("Сокращения команд на табло распознаны не полностью.")
    stats: dict[str, dict] = {"left": {}, "right": {}}
    mvp = ""
    if fields.get("stats_title") == "SHOTS":
        for side in stats:
            for key, maximum in (("shots", 999), ("shots_on_target", 999), ("possession", 100)):
                stats[side][key] = _number(fields.get(f"{side}:{key}", ""), maximum, percent=key == "possession")
        candidates = set()
        for field in ("mvp", "mvp_original"):
            match = re.fullmatch(r"MVP\s*[:;]?\s*([A-Za-z0-9_]{3,20})", fields.get(field, ""), re.I)
            if match and confidences.get(field, 0) >= _MIN_NAME_CONFIDENCE:
                candidates.add(match[1])
        if len(candidates) == 1:
            mvp = candidates.pop()
        if not mvp or any(None in values.values() for values in stats.values()):
            warnings.append("Командная статистика или MVP распознаны не полностью. Проверьте скриншот.")
    else:
        warnings.append("Панель командной статистики и MVP не распознана.")

    players: dict[str, dict] = {}
    reliable_names = {
        value.casefold()
        for index, (value, confidence) in results.items()
        if regions[index].key.startswith("name:") and confidence >= _MIN_NAME_CONFIDENCE
    }
    if mvp:
        reliable_names.add(mvp.casefold())
    for heading, stat in _HEADINGS.items():
        found = [key.split(":")[1] for key, value in fields.items()
                 if key.startswith("title:")
                 and re.sub(r"^TOF", "TOP", value.replace(" ", "").upper()) == heading]
        if len(found) != 1:
            warnings.append(f"Панель {heading} не определена однозначно.")
            continue
        names, numbers = (
            [(region, results.get(index, ("", 0))) for index, region in enumerate(regions)
             if region.key == f"{kind}:{found[0]}"]
            for kind in ("name", "value")
        )
        if len(names) != len(numbers):
            warnings.append(f"Строки панели {heading} не удалось сопоставить. Проверьте статистику вручную.")
            continue
        seen: set[str] = set()
        for (name_region, (name, confidence)), (number_region, (number, number_confidence)) in zip(
            names, numbers, strict=True,
        ):
            offset = abs(sum(name_region.box[1::2]) - sum(number_region.box[1::2])) / 2
            value = _number(number, MAX_PLAYER_STAT)
            key = name.casefold()
            if (not _NICKNAME.fullmatch(name) or key not in reliable_names or not any(char.isalpha() for char in name)
                    or value is None or number_confidence < _MIN_VALUE_CONFIDENCE
                    or offset > .008 * image.height or key in seen):
                warnings.append(f"Строка панели {heading} требует ручной проверки.")
                if key in seen:
                    players[key].pop(stat, None)
                continue
            seen.add(key)
            row = players.setdefault(key, {"nickname": name, "confidence": confidence})
            row[stat] = value
    page = OcrPage(*image.size, tuple(words), engine="tesseract_touch_football")
    parsed = ParsedScreenshot(None, *scoreboard, *scores, tuple(players.values()), stats, mvp,
                              tuple(warnings), page.full_text())
    return page, parsed
