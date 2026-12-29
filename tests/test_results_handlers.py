"""Интеграционные UI-тесты Phase 04: результаты, OCR, редактор, таблица, плей-офф, посты."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from aiogram.methods import AnswerCallbackQuery
from aiogram.types import Chat, Message, PhotoSize, Update

from bot.callbacks import (
    MenuCB,
    ResultCB,
    ResultEditCB,
    ResultMatchCB,
    ResultPlayoffCB,
    ResultPublishCB,
    StandingsCB,
)
from database.db import Database
from database.results_repositories import ResultsRepository
from ocr.base import OcrError, OcrTimeoutError, OcrUnavailableError
from ocr.service import OcrRecognition
from publishers.telethon_mtproto import canonical_from_telethon
from services.extraction import entities_from_aiogram
from services.rating_emojis import RatingEmoji
from services.result_models import (
    SIDE_HOME,
    PlayerDraft,
    new_draft_payload,
)
from tests.fakes import ADMIN_ID, STRANGER_ID, make_user
from tests.test_handlers import Harness, build_harness
from tests.test_playoffs import setup_playoff
from tests.test_results_repositories import make_four_club_season


class FakeOcrEngine:
    def __init__(self, *, side: str = SIDE_HOME, score: tuple[int, int] = (2, 1), unavailable: bool = False, timeout: bool = False, error: bool = False):
        self.side = side
        self.score = score
        self.unavailable = unavailable
        self.timeout = timeout
        self.error = error

    async def recognize(self, data: bytes, *, half: int = 1, facts: object = None, left_side: str | None = None) -> OcrRecognition:
        if self.unavailable:
            raise OcrUnavailableError("Tesseract не найден")
        if self.timeout:
            raise OcrTimeoutError("Время распознавания истекло")
        if self.error:
            raise OcrError("Ошибка декодирования изображения")

        home_s, away_s = self.score
        l_side = self.side if left_side is None else left_side
        return OcrRecognition(
            half=half,
            engine="fake_ocr",
            duration_ms=25,
            preprocess_ms=10,
            width=1200,
            height=800,
            image_bytes=len(data),
            peak_python_bytes=1024,
            raw_text="MIL 2:1 PAR",
            raw_words=(),
            page={"left_score": home_s, "right_score": away_s, "warnings": []},
            parsed={
                "left_side": l_side,
                "left_abbreviation": "HOME",
                "right_abbreviation": "AWAY",
                "left_score": home_s,
                "right_score": away_s,
                "home_score": home_s,
                "away_score": away_s,
                "players": [
                    {"nickname": "PlayerOne", "source_side": "left", "goals": home_s, "assists": 0, "saves": 2, "confidence": 0.95},
                    {"nickname": "PlayerTwo", "source_side": "right", "goals": away_s, "assists": 0, "saves": 3, "confidence": 0.9},
                ],
                "team_stats": {
                    "left": {"possession": 55.0, "shots": 10, "shots_on_target": 5, "mvp_name": "PlayerOne"},
                    "right": {"possession": 45.0, "shots": 8, "shots_on_target": 3, "mvp_name": "PlayerTwo"},
                },
                "warnings": [],
            },
            left_side=l_side,
            side_message="",
            warnings=(),
        )


async def setup_season_with_match(
    database: Database, settings_factory, *, with_telethon: bool = False,
) -> tuple[Harness, int, int]:
    season, _participants, _clubs, schedule, _version = await make_four_club_season(database)
    repo = ResultsRepository(database, schedule)
    facts = await repo.season_facts(season.id)
    match_id = facts[0].match_id
    h = await build_harness(settings_factory, database, with_telethon=with_telethon)
    await database.execute("UPDATE schedule_matches SET status = 'awaiting_result' WHERE id = ?", (match_id,))
    return h, season.id, match_id


@pytest.mark.asyncio
async def test_results_access_control(settings_factory, database) -> None:
    h, season_id, match_id = await setup_season_with_match(database, settings_factory)

    # Stranger attempts results menu
    await h.click(STRANGER_ID, MenuCB(action="results").pack())
    answer = h.last_answer()
    assert answer.show_alert is True
    assert "⛔" in answer.text

    # Stranger attempts callback query
    await h.click(STRANGER_ID, ResultCB(action="season", season_id=season_id).pack())
    answer = h.last_answer()
    assert answer.show_alert is True

    # Stranger message ignored
    msg = Message(
        message_id=50,
        date=datetime.now(UTC),
        chat=Chat(id=STRANGER_ID, type="private"),
        from_user=make_user(STRANGER_ID),
        text="Привет",
    )
    await h.feed(Update(update_id=h.update_id(), message=msg))
    assert all(isinstance(c, AnswerCallbackQuery) for c in h.session.calls)


@pytest.mark.asyncio
async def test_results_navigation_and_match_card(settings_factory, database) -> None:
    h, season_id, match_id = await setup_season_with_match(database, settings_factory)

    # Open Results Menu
    await h.click(ADMIN_ID, MenuCB(action="results").pack())
    assert "⚽" in h.last_edit().text

    # Open Season Overview
    await h.click(ADMIN_ID, ResultCB(action="season", season_id=season_id).pack())
    assert "Результаты" in h.last_edit().text

    # Open Rounds list
    await h.click(ADMIN_ID, ResultCB(action="rounds", season_id=season_id).pack())
    assert "Результаты по турам" in h.last_edit().text

    # Open Match List (awaiting)
    await h.click(ADMIN_ID, ResultCB(action="list", season_id=season_id, value="awaiting").pack())
    assert "Ожидают результата" in h.last_edit().text

    # Open Match View Card
    await h.click(ADMIN_ID, ResultMatchCB(action="view", match_id=match_id).pack())
    assert "Результат ещё не подтверждён." in h.last_edit().text

    # Result card before confirmation raises alert
    await h.click(ADMIN_ID, ResultMatchCB(action="result", match_id=match_id).pack())
    assert h.last_answer().show_alert is True
    assert "ещё не подтверждён" in h.last_answer().text


@pytest.mark.asyncio
async def test_editor_new_and_manual_text_input(settings_factory, database) -> None:
    h, season_id, match_id = await setup_season_with_match(database, settings_factory)

    # Create empty draft via editor_new
    await h.click(ADMIN_ID, ResultMatchCB(action="editor_new", match_id=match_id).pack())
    assert "Черновик результата" in h.last_edit().text
    assert h.last_answer().text == "Создан пустой черновик."

    # Open manual text input prompt
    await h.click(ADMIN_ID, ResultMatchCB(action="manual_text", match_id=match_id).pack())
    assert await h.fsm_state(ADMIN_ID) is not None

    # Send valid manual text
    manual_text = "1т: 2:0\n2т: 1:1\nХозяева:\nPlayerOne | НАП | 3 | 1 | 0\nГости:\nPlayerTwo | ГК | 1 | 0 | 4"
    msg = Message(
        message_id=60,
        date=datetime.now(UTC),
        chat=Chat(id=ADMIN_ID, type="private"),
        from_user=make_user(ADMIN_ID),
        text=manual_text,
    )
    await h.feed(Update(update_id=h.update_id(), message=msg))
    assert "Итог: <b>3:1</b>" in h.last_text(ADMIN_ID)


@pytest.mark.asyncio
async def test_screenshot_upload_and_ocr_flow(settings_factory, database) -> None:
    h, season_id, match_id = await setup_season_with_match(database, settings_factory)
    h.app.ocr = FakeOcrEngine(side=SIDE_HOME, score=(2, 1))

    # Mock download
    async def fake_download(file_id, destination=None, timeout=None, **kwargs):
        if destination is not None:
            destination.write(b"fake-image-bytes")
        return destination

    h.bot.download = fake_download

    # Click upload half 1
    await h.click(ADMIN_ID, ResultMatchCB(action="upload", match_id=match_id, value="1").pack())
    assert await h.fsm_state(ADMIN_ID) is not None

    # Send photo
    photo = PhotoSize(file_id="photo123", file_unique_id="uniq123", width=1200, height=800, file_size=5000)
    msg = Message(
        message_id=70,
        date=datetime.now(UTC),
        chat=Chat(id=ADMIN_ID, type="private"),
        from_user=make_user(ADMIN_ID),
        photo=[photo],
    )
    await h.feed(Update(update_id=h.update_id(), message=msg))
    assert "Черновик результата" in h.last_text(ADMIN_ID)
    assert await h.fsm_state(ADMIN_ID) is None


@pytest.mark.asyncio
async def test_ocr_ambiguous_side_flow(settings_factory, database) -> None:
    h, season_id, match_id = await setup_season_with_match(database, settings_factory)
    h.app.ocr = FakeOcrEngine(side=None, score=(2, 1))  # None side forces side choice

    async def fake_download(file_id, destination=None, timeout=None, **kwargs):
        if destination is not None:
            destination.write(b"fake-image-bytes")
        return destination

    h.bot.download = fake_download

    await h.click(ADMIN_ID, ResultMatchCB(action="upload", match_id=match_id, value="1").pack())
    photo = PhotoSize(file_id="photo123", file_unique_id="uniq123", width=1200, height=800, file_size=5000)
    msg = Message(
        message_id=75,
        date=datetime.now(UTC),
        chat=Chat(id=ADMIN_ID, type="private"),
        from_user=make_user(ADMIN_ID),
        photo=[photo],
    )
    await h.feed(Update(update_id=h.update_id(), message=msg))
    assert "кто слева на скриншоте" in h.last_text(ADMIN_ID)

    # Choose side home
    await h.click(ADMIN_ID, ResultMatchCB(action="choose_side", match_id=match_id, value="1~home").pack())
    assert "Черновик результата" in h.last_edit().text
    assert "Слева" in h.last_answer().text


@pytest.mark.asyncio
async def test_editor_actions_players_and_confirmation(settings_factory, database) -> None:
    h, season_id, match_id = await setup_season_with_match(database, settings_factory)
    await h.click(ADMIN_ID, ResultMatchCB(action="editor_new", match_id=match_id).pack())

    # Enter the score and players through the manual input prompt.
    await h.click(ADMIN_ID, ResultMatchCB(action="manual_text", match_id=match_id).pack())
    manual_text = "1т: 2:0\n2т: 0:0\nХозяева:\nPlayerOne | НАП | 2 | 0 | 0\nPlayerTwo | ГК | 0 | 0 | 2\nPlayerThree | ЦП | 0 | 0 | 0\nPlayerFour | НАП | 0 | 0 | 0\nГости:\nAwayOne | НАП | 0 | 0 | 0\nAwayTwo | ГК | 0 | 0 | 2\nAwayThree | ЦП | 0 | 0 | 0\nAwayFour | НАП | 0 | 0 | 0"
    msg = Message(
        message_id=80,
        date=datetime.now(UTC),
        chat=Chat(id=ADMIN_ID, type="private"),
        from_user=make_user(ADMIN_ID),
        text=manual_text,
    )
    await h.feed(Update(update_id=h.update_id(), message=msg))

    # Swap sides
    await h.click(ADMIN_ID, ResultEditCB(action="swap_sides", match_id=match_id).pack())
    assert "поменяны местами" in h.last_answer().text

    # Open players list
    await h.click(ADMIN_ID, ResultEditCB(action="players", match_id=match_id).pack())
    assert "Игроки черновика" in h.last_edit().text

    # Open confirm screen
    await h.click(ADMIN_ID, ResultMatchCB(action="confirm", match_id=match_id).pack())
    assert "Подтверждение результата" in h.last_edit().text

    # Confirm result (with accept_warnings if warnings present)
    await h.click(ADMIN_ID, ResultMatchCB(action="confirm_do", match_id=match_id, value="accept_warnings").pack())
    assert "Результат подтверждён" in h.last_edit().text
    assert h.last_answer().text == "Результат подтверждён."
    record = await h.app.results.get_result_by_match(match_id)
    assert record is not None
    assert (record.home_score, record.away_score) == (0, 2)


@pytest.mark.asyncio
async def test_quick_import_preview_confirmation_and_repeat(settings_factory, database, monkeypatch) -> None:
    h, _, match_id = await setup_season_with_match(database, settings_factory)
    facts = await h.app.results.match_facts(match_id)
    assert facts is not None

    def unexpected_ocr():
        pytest.fail("Text import must not initialize the OCR engine")

    monkeypatch.setattr(h.app.ocr, "_engine_factory", unexpected_ocr)
    await h.click(ADMIN_ID, ResultMatchCB(action="view", match_id=match_id).pack())
    assert any(button.text == "📋 Импорт результата" for row in h.last_edit().reply_markup.inline_keyboard
               for button in row)
    callback = ResultMatchCB(action="quick_import", match_id=match_id).pack()
    await h.click(ADMIN_ID, callback)
    text = (
        f"{facts.home_label} — {facts.away_label}\nСчёт: 8:0\nТаймы: 6:0, 2:0\n"
        f"Удары: 292:112\nВ створ: 29:3\nВладение: 71,5:27.5\n"
        f"{facts.home_label}:\nHomeOne | НАП | 8+0+0\n"
        f"Замена: HomeOne → HomeTwo (2-й тайм)\nHomeTwo | ГК | 0+0+0\n"
        f"{facts.away_label}:\nAwayOne | ГК | 0+0+0"
    )
    msg = Message(
        message_id=81, date=datetime.now(UTC), chat=Chat(id=ADMIN_ID, type="private"),
        from_user=make_user(ADMIN_ID), text=text,
    )
    await h.feed(Update(update_id=h.update_id(), message=msg))
    preview = h.last_text(ADMIN_ID)
    assert "8:0" in preview and "292:112" in preview and "HomeTwo" in preview
    assert await h.app.results.get_result_by_match(match_id) is None

    confirm = ResultMatchCB(action="confirm_do", match_id=match_id, value="accept_warnings").pack()
    await h.click(ADMIN_ID, ResultMatchCB(action="confirm", match_id=match_id).pack())
    await h.click(ADMIN_ID, confirm)
    bundle = await h.app.results.get_bundle_by_match(match_id)
    assert bundle is not None
    assert (bundle.result.home_score, bundle.result.away_score) == (8, 0)
    assert bundle.team_stat(0, SIDE_HOME).possession == 71.5
    assert bundle.team_stat(1, SIDE_HOME) is None
    assert bundle.player_halves == () and bundle.lineups == ()
    assert len(bundle.substitutions) == 1 and bundle.substitutions[0].half == 2
    await h.click(ADMIN_ID, confirm)
    assert (await h.app.results.get_result_by_match(match_id)).id == bundle.result.id


@pytest.mark.asyncio
async def test_result_post_preview_matches_telethon_publication(settings_factory, database) -> None:
    h, _, match_id = await setup_season_with_match(database, settings_factory, with_telethon=True)
    facts = await h.app.results.match_facts(match_id)
    assert facts is not None
    for emoji_id, name, role, fallback in (
        ("1234", "Кубок лиги", "league", "🏆"),
        ("5678", "Пиктограмма арены", "stadium", "🏟️"),
        ("4567", "Флаг стадиона", "flag", "🇯🇵"),
        ("9012", "Эмблема хозяев", "", "🦅"),
        ("5679", "Корона MVP", "mvp", "👑"),
    ):
        emoji = await h.app.emojis.create(
            custom_emoji_id=emoji_id, name=name, role=role, fallback_char=fallback, actor_id=ADMIN_ID,
        )
        if role:
            await h.app.emojis.set_publication_emoji(
                role, "JP" if role == "flag" else "", emoji_id=emoji.id, actor_id=ADMIN_ID,
            )
    await h.app.emojis.save_rating_emojis([RatingEmoji(60, "5671", "🟨")], expected={60: None}, actor_id=ADMIN_ID)
    venue = await h.app.stadiums.create(name="Нейтральный стадион", city="Токио", country_code="JP", actor_id=ADMIN_ID)
    await database.execute(
        "UPDATE schedule_matches SET home_premium_emoji_id = ?, stadium_id = ? WHERE id = ?",
        ("9012", venue.id, match_id),
    )
    payload = new_draft_payload(match_id, home_label=facts.home_label, away_label=facts.away_label)
    payload.players.append(PlayerDraft("p1", "zero🧤", SIDE_HOME, "ГК"))
    result, _ = await h.app.results.confirm_result(match_id=match_id, payload=payload, actor_id=ADMIN_ID)

    action = ResultPublishCB(action="method", result_id=result.id, method="telethon")
    await h.click(ADMIN_ID, action.pack())
    preview = h.session.send_message_calls(ADMIN_ID)[-1]
    assert "\n🏆 1-й тур\n🏟️ 🇯🇵 Нейтральный стадион, Токио" in preview.text
    assert preview.text.endswith("\n\n🦅 zero🧤 | 0+0+0 | 🟨 (👑 MVP)")
    assert h.telethon_client is not None and h.telethon_client.send_calls == []

    action = ResultPublishCB(action="confirm", result_id=result.id, method="telethon")
    await h.click(ADMIN_ID, action.pack())
    sent, = h.telethon_client.send_calls
    assert sent["text"] == preview.text
    assert canonical_from_telethon(sent["formatting_entities"]) == entities_from_aiogram(
        preview.entities, strict=True,
    )
    nested = [entity for entity in canonical_from_telethon(sent["formatting_entities"]) if entity.type == "blockquote"]
    assert len(nested) == 1
    inside = [entity for entity in canonical_from_telethon(sent["formatting_entities"])
              if entity.offset >= nested[0].offset]
    assert {"5671", "5679"} <= {entity.custom_emoji_id for entity in inside}
    assert any(entity.type == "bold" and entity.offset == nested[0].offset for entity in inside)
    assert len(h.telethon_client.get_messages_calls) == 1
    await h.click(ADMIN_ID, action.pack())
    assert len(h.telethon_client.send_calls) == 1
    await h.app.emojis.set_publication_emoji("flag", "JP", emoji_id=None, actor_id=ADMIN_ID)
    await h.click(ADMIN_ID, ResultPublishCB(action="method", result_id=result.id, method="telethon").pack())
    fallback = h.session.send_message_calls(ADMIN_ID)[-1]
    assert fallback.text == preview.text
    assert "4567" not in {entity.custom_emoji_id for entity in fallback.entities}


@pytest.mark.asyncio
async def test_technical_result_flow(settings_factory, database) -> None:
    h, season_id, match_id = await setup_season_with_match(database, settings_factory)

    # Open tech screen
    await h.click(ADMIN_ID, ResultMatchCB(action="tech", match_id=match_id).pack())
    assert "Технический результат" in h.last_edit().text

    # Prompt tech confirm (home loss -> 0:3)
    await h.click(ADMIN_ID, ResultMatchCB(action="tech_do", match_id=match_id, value="technical_home_loss").pack())
    assert "Техническое поражение хозяев" in h.last_edit().text

    # Confirm tech result
    await h.click(ADMIN_ID, ResultMatchCB(action="tech_confirm", match_id=match_id, value="technical_home_loss").pack())
    assert "Технический результат сохранён" in h.last_edit().text
    assert h.last_answer().text == "Технический результат сохранён."


@pytest.mark.asyncio
async def test_standings_and_playoff_flow(settings_factory, database) -> None:
    # Set up 6-club season for playoffs via setup_playoff with confirm_regular=True
    season, _participants, _clubs, _schedule, _repo = await setup_playoff(database, confirm_regular=True)
    h = await build_harness(settings_factory, database)

    # Open Standings menu
    await h.click(ADMIN_ID, MenuCB(action="standings").pack())
    assert "Турнирная таблица" in h.last_edit().text

    # Open Standings for season
    await h.click(ADMIN_ID, StandingsCB(action="open", season_id=season.id).pack())
    assert "Турнирная таблица" in h.last_edit().text

    # Sort criteria toggle
    await h.click(ADMIN_ID, StandingsCB(action="sort", season_id=season.id).pack())
    assert "Сортировка" in h.last_answer().text

    # Open Playoff overview
    await h.click(ADMIN_ID, ResultPlayoffCB(action="open", season_id=season.id).pack())
    assert "Плей-офф" in h.last_edit().text

    # Seed preview and confirm
    await h.click(ADMIN_ID, ResultPlayoffCB(action="seed_preview", season_id=season.id).pack())
    assert "Заполнить сетку плей-офф" in h.last_edit().text

    await h.click(ADMIN_ID, ResultPlayoffCB(action="seed_confirm", season_id=season.id).pack())
    assert "Сетка плей-офф заполнена" in h.last_edit().text
