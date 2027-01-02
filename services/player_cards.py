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

from services.player_card_avatar import avatar_silhouette, fit_avatar, light_avatar_background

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
_AVATAR_BOUNDS = (645, 146, 1328, 988)
_STAT_NUMBERS = ("matches", "primary", "secondary", "points", "mvp", "awards")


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
        **{key: style(bold, 120, baseline=131) for key in _STAT_NUMBERS},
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
        "points": display(row["goals_conceded"] if keeper else row["points"]),
        "points_label": "Пропущенные голы" if keeper else "Гол+пас",
        "mvp": display(row["mvp"]), "mvp_label": "MVP",
        "awards": display(row["recorded_round_awards"]), "awards_label": "Игрок тура",
    }


def _read(path: Path, limit: int = _MAX_BYTES) -> bytes:
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"Oversize player-card resource: {path.name}")
    return data


def _font(data: bytes, size: int):
    return ImageFont.truetype(BytesIO(data), size)


def _fits(value: str, rect, style: TextStyle, font, size: int) -> bool:
    _, _, width, height = rect
    left, top, right, bottom = font.getbbox(value, anchor="ls")
    tracking = max(0, style.tracking * size / style.size)
    advance = max(right, font.getlength(value)) - min(0, left) + tracking * max(0, len(value) - 1)
    return advance <= width and bottom - top <= height


def _fit_size(value, rect, style, font_bytes, *, low=2, high=None) -> int:
    high = style.size if high is None else high
    best = 0
    while low <= high:
        size = (low + high) // 2
        if _fits(value, rect, style, _font(font_bytes, size), size):
            best, low = size, size + 1
        else:
            high = size - 1
    return best


def _text(draw, value: str, rect, style: TextStyle, font_bytes: bytes, *, size=None) -> None:
    x, y, _, height = rect
    if size is None:
        size = _fit_size(value, rect, style, font_bytes)
    if not size:
        return
    font = _font(font_bytes, size)
    tracking = style.tracking * size / style.size
    left, top, _, bottom = font.getbbox(value, anchor="ls")
    ascent, descent = font.getmetrics()
    line = style.line_height * size / style.size
    baseline = style.baseline if style.baseline is not None else (line - ascent - descent) / 2 + ascent
    baseline = max(-top, min(height - bottom, baseline))
    x -= min(0, left)
    fill = ImageColor.getcolor(style.color, "RGBA")
    if tracking == 0:
        draw.text((x, y + baseline), value, fill=fill, font=font, anchor="ls")
    else:
        for index, character in enumerate(value):
            draw.text((x + font.getlength(value[:index]) + index * tracking, y + baseline),
                      character, fill=fill, font=font, anchor="ls")


def _left_of_avatar(rect, alpha, xy, *, limit):
    x, y, _, height = rect
    ax, ay = xy
    top, bottom = max(0, y - ay), min(alpha.height, y + height - ay)
    if top < bottom:
        with alpha.crop((0, top, alpha.width, bottom)) as stripe:
            box = stripe.getbbox()
        if box:
            limit = min(limit, ax + box[0] - 22)
    return x, y, limit - x, height


def _ellipsize(value, rect, style, font, size):
    low, high, best = 0, len(value), "…"
    while low <= high:
        count = (low + high) // 2
        shortened = value[:count].rstrip() + "…"
        if _fits(shortened, rect, style, font, size):
            best, low = shortened, count + 1
        else:
            high = count - 1
    return best


def _two_lines(draw, value, rect, style, font_bytes, *, size):
    x, y, width, height = rect
    font = _font(font_bytes, size)
    part_height = height // 2
    first = x, y, width, part_height
    second = x, y + part_height, width, height - part_height
    breaks = [index + 1 for index, char in enumerate(value[:-1]) if char.isspace() or char in "_-"]
    cuts = [(value[:index].rstrip(), value[index:].lstrip()) for index in breaks or range(1, len(value))]
    pairs = ((a, b) for a, b in cuts if _fits(a, first, style, font, size)
             and _fits(b, second, style, font, size))
    pair = min(pairs, key=lambda pair: max(map(font.getlength, pair)), default=None)
    if pair is None:
        fitting = [(a, b) for a, b in cuts if _fits(a, first, style, font, size)]
        if not fitting:
            _text(draw, _ellipsize(value, first, style, font, size), first, style, font_bytes, size=size)
            return
        a, b = fitting[-1]
        pair = a, _ellipsize(b, second, style, font, size)
    _text(draw, pair[0], first, style, font_bytes, size=size)
    _text(draw, pair[1], second, style, font_bytes, size=size)


def _identity_text(draw, values, styles, fonts, alpha, xy):
    nickname, club = (values[key] for key in ("nickname", "club"))
    nick_style, club_style = (styles[key] for key in ("nickname", "club"))
    nick_font, club_font = (fonts[style.font] for style in (nick_style, club_style))
    nick_rect = _left_of_avatar(SLOTS["nickname"], alpha, xy, limit=975)
    minimum = min(74, nick_style.size)
    size = _fit_size(nickname, nick_rect, nick_style, nick_font, low=minimum)
    if size:
        _text(draw, nickname, nick_rect, nick_style, nick_font, size=size)
    else:
        _two_lines(draw, nickname, nick_rect, nick_style, nick_font, size=minimum)

    club_rect = _left_of_avatar(SLOTS["club"], alpha, xy, limit=855)
    if _fits(club, club_rect, club_style, _font(club_font, club_style.size), club_style.size):
        _text(draw, club, club_rect, club_style, club_font, size=club_style.size)
    else:
        x, y, width, _ = club_rect
        _two_lines(draw, club, (x, y, width, SLOTS["position"][1] - y), club_style, club_font,
                   size=min(36, club_style.size))


def _avatar_layer(avatar):
    left, top, right, bottom = _AVATAR_BOUNDS
    character = fit_avatar(avatar, (right - left, bottom - top))
    if character is None:
        silhouette = avatar_silhouette()
        return silhouette, (1066 - silhouette.width // 2, 235), False
    x = max(left, min(1066 - character.width // 2, right - character.width))
    return character, (x, top + (bottom - top - character.height) // 2), True


class PlayerCards:
    def __init__(self, resources: Path, *, base: Path = BASE, light_dark_avatars: bool = True) -> None:
        self.resources = resources
        self.base = base
        self.light_dark_avatars = light_dark_avatars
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
            for data in (base, static, repr((SLOTS, styles, self.light_dark_avatars)).encode(), *fonts.values(),
                         emblem, avatar or b"", json.dumps(values, sort_keys=True).encode()):
                digest.update(len(data).to_bytes(8, "big"))
                digest.update(data)
            key = digest.digest()
            if key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key]
            result = self._compose(base, static, values, styles, fonts, avatar, emblem,
                                   light_dark_avatars=self.light_dark_avatars)
        except (OSError, ValueError, TypeError, KeyError, Image.DecompressionBombError) as exc:
            raise CardUnavailable("Шаблон карточки или его ресурсы недоступны.") from exc
        if len(result) <= 2 * 1024 * 1024:
            self._cache[key] = result
            while len(self._cache) > 8:
                self._cache.popitem(last=False)
        return result

    @staticmethod
    def _compose(base, artwork, values, styles, fonts, avatar, emblem, *, light_dark_avatars=True) -> bytes:
        with Image.open(BytesIO(base), formats=("PNG",)) as original, Image.open(
            BytesIO(artwork), formats=("PNG",),
        ) as static:
            if original.size != SIZE or static.size != SIZE:
                raise ValueError("Player-card layers must match the source frame")
            with static.convert("RGBA") as card:
                if emblem or values["club"].strip().casefold() not in {"napoli", "наполи"}:
                    with original.crop(BADGE) as patch:
                        card.paste(patch, BADGE[:2])
                character, xy, has_avatar = _avatar_layer(avatar)
                with character, character.getchannel("A") as alpha:
                    if has_avatar and light_dark_avatars:
                        light_avatar_background(card, character, xy, _AVATAR_BOUNDS)
                    card.alpha_composite(character, xy)
                    _identity_text(ImageDraw.Draw(card), values, styles, fonts, alpha, xy)
                if emblem:
                    with Image.open(BytesIO(emblem), formats=("PNG", "WEBP", "JPEG")) as image:
                        if max(image.size) > 1024:
                            raise ValueError("Oversize club emblem")
                        with image.convert("RGBA") as rgba, ImageOps.contain(rgba, (207, 207)) as badge:
                            card.alpha_composite(badge, (77 + (207 - badge.width) // 2, 465 + (207 - badge.height) // 2))
                draw = ImageDraw.Draw(card)
                number_size = min(
                    _fit_size(values[name], SLOTS[name], styles[name], fonts[styles[name].font])
                    for name in _STAT_NUMBERS
                )
                for name, rect in SLOTS.items():
                    if name in {"nickname", "club"}:
                        continue
                    style = styles[name]
                    _text(draw, values[name], rect, style, fonts[style.font],
                          size=number_size if name in _STAT_NUMBERS else None)
                with BytesIO() as output:
                    card.save(output, "PNG")
                    return output.getvalue()


def _consume_error(task: asyncio.Task) -> None:
    if not task.cancelled():
        task.exception()
