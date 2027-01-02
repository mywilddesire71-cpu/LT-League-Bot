"""Pillow composition using the Figma geometry and separately supplied artwork and fonts."""

import asyncio
import json
from collections import OrderedDict
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from secrets import randbits
from time import monotonic

from PIL import Image, ImageColor, ImageDraw, ImageFont, ImageOps

from services.player_card_avatar import fit_avatar

SIZE = (1328, 1660)
ASSETS = Path(__file__).resolve().parents[1] / "assets" / "player_cards"
BASE = ASSETS / "base.png"
STATIC = ASSETS / "static.png"
BADGE = (77, 465, 284, 672)
# Local Figma coordinates. Width reserves the existing column for adaptive text.
SLOTS = {
    "nickname": (59, 258, 586, 170),
    "club": (440, 478, 205, 95),
    "position": (440, 548, 205, 111),
    "rating": (59, 778, 586, 281),
    "matches": (127, 1059, 350, 177), "matches_label": (138, 1198, 339, 62),
    "primary": (548, 1059, 362, 177), "primary_label": (553, 1198, 357, 62),
    "secondary": (972, 1059, 272, 177), "secondary_label": (977, 1198, 267, 62),
    "points": (127, 1275, 350, 177), "points_label": (138, 1414, 339, 62),
    "mvp": (544, 1275, 366, 177), "mvp_label": (555, 1414, 355, 62),
    "awards": (972, 1275, 272, 177), "awards_label": (983, 1414, 261, 62),
}
_MAX_BYTES = 8 * 1024 * 1024


class CardUnavailable(ValueError):
    """Card artwork, fonts or rendering capacity are unavailable."""


@dataclass(frozen=True, slots=True)
class TextStyle:
    font: str
    size: int
    color: str
    line_height: float
    tracking: float
    baseline: float | None = None


def _figma_styles() -> dict[str, TextStyle]:
    def style(file: str, size: int, color: str = "#FFFFFF", baseline: int | None = None) -> TextStyle:
        return TextStyle(file, size, color, size * 1.478, 0, baseline)
    bold = "SF-Pro-Display-Bold.otf"
    return {
        "nickname": style(bold, 115),
        "club": style("SF-Pro-Display-Regular.otf", 64, "#A3A3A3"),
        "position": style(bold, 75),
        "rating": style("Benzin Semibold.ttf", 190),
        **{key: style(bold, 120, baseline=131) for key in ("matches", "primary", "secondary", "points", "mvp", "awards")},
        **{key: style("Inter-Regular.ttf", 42, "#A3A3A3") for key in SLOTS if key.endswith("_label")},
    }


def card_text(row) -> dict[str, str]:
    def display(value):
        return "—" if value is None else str(value)

    rating = row["rating"]
    keeper = row["position_group"] == "GK"
    return {
        "nickname": row["nickname"], "club": row["season_club"] or "—", "position": row["position"] or "—",
        "rating": f"{Decimal(str(rating)) / 10:.2f}" if rating is not None else "—",
        "matches": display(row["matches"]), "matches_label": "Матчи",
        "primary": display(row["saves"] if keeper else row["goals"]), "primary_label": "Сейвы" if keeper else "Голы",
        "secondary": display(row["clean_sheets"] if keeper else row["assists"]),
        "secondary_label": "Сухие матчи" if keeper else "Ассисты",
        "points": display(row["points"]), "points_label": "Гол+пас", "mvp": display(row["mvp"]), "mvp_label": "MVP",
        "awards": display(row["recorded_round_awards"]), "awards_label": "Игрок тура",
    }


def _read(path: Path, limit: int = _MAX_BYTES) -> bytes:
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"Oversize player-card resource: {path.name}")
    return data


def _text(draw, value: str, rect, style: TextStyle, font_bytes: bytes) -> None:
    x, y, width, height = rect
    size = style.size
    while size > 1:
        font = ImageFont.truetype(BytesIO(font_bytes), size)
        tracking = style.tracking * size / style.size
        left, top, right, bottom = draw.textbbox((0, 0), value, font, anchor="ls")
        advance = max(right, font.getlength(value)) - min(0, left) + max(0, tracking) * max(0, len(value) - 1)
        if advance <= width and bottom - top <= height:
            break
        size -= 1
    else:
        return
    ascent, descent = font.getmetrics()
    line = style.line_height * size / style.size
    baseline = (style.baseline * size / style.size if style.baseline is not None
                else (line - ascent - descent) / 2 + ascent)
    baseline = max(-top, min(height - bottom, baseline))
    x -= min(0, left)
    fill = ImageColor.getcolor(style.color, "RGBA")
    if tracking == 0:
        draw.text((x, y + baseline), value, fill=fill, font=font, anchor="ls")
    else:
        for index, character in enumerate(value):
            draw.text((x + font.getlength(value[:index]) + index * tracking, y + baseline),
                      character, fill=fill, font=font, anchor="ls")


class PlayerCards:
    def __init__(self, resources: Path, *, base: Path = BASE) -> None:
        self.resources = resources
        self.base = base
        self._active = 0
        self._worker = asyncio.Semaphore(1)
        self._cache: OrderedDict[bytes, bytes] = OrderedDict()
        self._originals: OrderedDict[int, tuple[int, int, bytes]] = OrderedDict()
        self._original_bytes = 0
        self._emblems: OrderedDict[str, tuple[float, bytes | None]] = OrderedDict()

    def remember_original(self, player: int, season: int, png: bytes) -> int:
        token = randbits(63)
        while not token or token in self._originals:
            token = randbits(63)
        self._originals[token] = (player, season, png)
        self._original_bytes += len(png)
        while len(self._originals) > 16 or self._original_bytes > 16 * 1024 * 1024:
            _, (_, _, removed) = self._originals.popitem(last=False)
            self._original_bytes -= len(removed)
        return token

    def original(self, token: int) -> tuple[int, int, bytes] | None:
        card = self._originals.get(token)
        if card is not None:
            self._originals.move_to_end(token)
        return card

    async def create(self, values: dict[str, str], avatar_source, club_id: int | None, *,
                     emoji_id: str | None = None, emblem_source=None) -> bytes:
        if self._active >= 3:
            raise CardUnavailable("Очередь карточек заполнена. Попробуйте чуть позже.")
        self._active += 1
        async def run():
            try:
                async with self._worker:
                    if not (self.resources / "styles.json").is_file() and not all(
                        (self.resources / "fonts" / style.font).is_file() for style in _figma_styles().values()
                    ):
                        raise CardUnavailable("Шрифты шаблона карточки ещё не установлены.")
                    avatar = await avatar_source() if avatar_source else None
                    emblem = None
                    if (emoji_id and emblem_source and values["club"].strip().casefold() not in {"napoli", "наполи"}
                            and not (self.resources / "clubs" / f"{club_id}.png").is_file()):
                        cached = self._emblems.get(emoji_id)
                        if cached and cached[0] > monotonic():
                            emblem = cached[1]
                        else:
                            emblem = await emblem_source(emoji_id)
                            self._emblems[emoji_id] = (monotonic() + (600 if emblem else 30), emblem)
                        self._emblems.move_to_end(emoji_id)
                        while len(self._emblems) > 24:
                            self._emblems.popitem(last=False)
                    return await asyncio.to_thread(self._render, values, avatar, club_id, emblem)
            finally:
                self._active -= 1

        task = asyncio.create_task(run())
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            task.add_done_callback(_consume_error)
            raise

    def _render(self, values: dict[str, str], avatar: bytes | None, club_id: int | None, fetched_emblem) -> bytes:
        try:
            base = _read(self.base)
            static = _read(STATIC)
            specs_path = self.resources / "styles.json"
            if specs_path.is_file():
                config = json.loads(_read(specs_path, 32 * 1024))
                styles = {key: TextStyle(**config["styles"][config["slots"][key]]) for key in SLOTS}
            else:
                styles = _figma_styles()
            fonts = {}
            for style in styles.values():
                if Path(style.font).name != style.font or not 1 <= style.size <= 300:
                    raise ValueError("Invalid player-card style")
                if style.font not in fonts:
                    fonts[style.font] = _read(self.resources / "fonts" / style.font)
            club_path = self.resources / "clubs" / f"{club_id}.png"
            emblem = _read(club_path) if club_id and club_path.is_file() else fetched_emblem or b""
            digest = sha256()
            for data in (base, static, repr((SLOTS, styles)).encode(), *fonts.values(),
                         emblem, avatar or b"", json.dumps(values, sort_keys=True).encode()):
                digest.update(len(data).to_bytes(8, "big"))
                digest.update(data)
            key = digest.digest()
            if key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key]
            result = self._compose(base, static, values, styles, fonts, avatar, emblem)
        except (OSError, ValueError, TypeError, KeyError, Image.DecompressionBombError) as exc:
            raise CardUnavailable("Шаблон карточки или его ресурсы недоступны.") from exc
        if len(result) <= 2 * 1024 * 1024:
            self._cache[key] = result
            while len(self._cache) > 8:
                self._cache.popitem(last=False)
        return result

    @staticmethod
    def _compose(base, artwork, values, styles, fonts, avatar, emblem) -> bytes:
        with Image.open(BytesIO(base), formats=("PNG",)) as original, Image.open(
            BytesIO(artwork), formats=("PNG",),
        ) as static:
            if original.size != SIZE or static.size != SIZE:
                raise ValueError("Player-card layers must match the source frame")
            with static.convert("RGBA") as card:
                if emblem or values["club"].strip().casefold() not in {"napoli", "наполи"}:
                    with original.crop(BADGE) as patch:
                        card.paste(patch, BADGE[:2])
                character = fit_avatar(avatar, (683, 842))
                if character is not None:
                    with character:
                        left = max(645, min(1066 - character.width // 2, SIZE[0] - character.width))
                        card.alpha_composite(character, (left, 146 + (842 - character.height) // 2))
                if emblem:
                    with Image.open(BytesIO(emblem), formats=("PNG", "WEBP", "JPEG")) as image:
                        if max(image.size) > 1024:
                            raise ValueError("Oversize club emblem")
                        with image.convert("RGBA") as rgba, ImageOps.contain(rgba, (207, 207)) as badge:
                            card.alpha_composite(badge, (77 + (207 - badge.width) // 2, 465 + (207 - badge.height) // 2))
                draw = ImageDraw.Draw(card)
                for name, rect in SLOTS.items():
                    style = styles[name]
                    _text(draw, values[name], rect, style, fonts[style.font])
                with BytesIO() as output:
                    card.save(output, "PNG")
                    return output.getvalue()


def _consume_error(task: asyncio.Task) -> None:
    if not task.cancelled():
        task.exception()
