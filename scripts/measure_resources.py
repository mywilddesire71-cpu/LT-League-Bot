"""Measure process RSS on a synthetic fixture without contacting Telegram."""

from __future__ import annotations

import asyncio
import ctypes
import os
import platform
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread

MIB = 1024 * 1024


def rss() -> int:
    if os.name == "nt":
        class Counters(ctypes.Structure):
            _fields_ = [("size", ctypes.c_ulong), ("faults", ctypes.c_ulong),
                        *((name, ctypes.c_size_t) for name in (
                            "peak", "working", "quota_peak_paged", "quota_paged",
                            "quota_peak_nonpaged", "quota_nonpaged", "pagefile", "peak_pagefile",
                        ))]
        counters = Counters()
        counters.size = ctypes.sizeof(counters)
        kernel = ctypes.WinDLL("kernel32")
        kernel.GetCurrentProcess.restype = ctypes.c_void_p
        if not ctypes.WinDLL("psapi").GetProcessMemoryInfo(
            ctypes.c_void_p(kernel.GetCurrentProcess()), ctypes.byref(counters), counters.size,
        ):
            raise OSError("GetProcessMemoryInfo failed")
        return counters.working
    return int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")


@contextmanager
def stage(label: str) -> Iterator[None]:
    done = Event()
    peak = [rss()]

    def sample() -> None:
        while not done.wait(0.005):
            peak[0] = max(peak[0], rss())

    thread = Thread(target=sample, daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join()
        end = rss()
        print(f"{label:38s} end={end / MIB:6.1f} MiB   peak={max(end, peak[0]) / MIB:6.1f} MiB")


async def run(folder: Path) -> None:
    with stage("Startup"):
        from datetime import date
        from types import SimpleNamespace

        from aiogram import Bot, Dispatcher
        from aiogram.fsm.storage.memory import MemoryStorage

        from bot.automation_runtime import AutomationRuntime
        from bot.context import AppContext
        from bot.handlers import build_admin_router, build_league_router
        from bot.handlers.automation_ui import build_discussion_router
        from bot.handlers.public import build_public_router
        from bot.schedule_publication import styled_schedule
        from config.settings import Settings
        from database.db import Database
        from database.public_statistics import RankingFilters
        from publishers.telethon_mtproto import TelethonPublisher
        from services.league_models import default_season_settings
        from services.results_logic import parse_manual_result_text
        from services.standings import compute_standings

        channel, admin = -1001234567890, 1000001
        config = Settings("1000001:" + "a" * 30, 12345, "a" * 32, frozenset({admin}), channel,
                          "Europe/Moscow", folder / "league.db", folder / "premium.session", folder)
        config.session_path.write_bytes(b"synthetic-session")
        db = Database(config.database_path)
        await db.connect()
        bot = Bot(config.bot_token)

        class MediaClient:
            async def connect(self): pass

            async def disconnect(self): pass

            async def get_me(self): return SimpleNamespace(premium=True)

            async def is_user_authorized(self): return True

            async def get_input_entity(self, target): return target

            async def upload_file(self, content, *, file_name):
                from telethon.tl.types import InputFile
                await asyncio.sleep(0.03)
                return InputFile(1, 1, file_name, "fixture")

            async def send_file(self, target, media, *, caption, formatting_entities, parse_mode):
                self.message = SimpleNamespace(message=caption, entities=formatting_entities, id=1)
                return self.message

            async def get_messages(self, target, *, ids): return self.message

        publisher = TelethonPublisher(config, client_factory=MediaClient)
        app = AppContext.create(config, db, telethon_publisher=publisher)
        dispatcher = Dispatcher(storage=MemoryStorage(), app=app)
        dispatcher.include_router(build_discussion_router())
        dispatcher.include_router(build_public_router())
        dispatcher.include_router(build_admin_router(config.admin_ids))
        dispatcher.include_router(build_league_router(config.admin_ids))
        runtime = AutomationRuntime(app, bot)
        automation = asyncio.create_task(runtime.run())
    try:
        with stage("Idle (Aiogram + scheduler)"):
            await asyncio.sleep(2)
        season = await app.seasons.create(name="Resource test", number=1, start_date=date.today(),
                                          settings=default_season_settings(), created_by=admin)
        clubs = await app.clubs.list_all()
        await app.seasons.add_participants(season.id, [item.id for item in clubs[:10]], actor_id=admin)
        await app.seasons.activate(season.id, actor_id=admin)
        await app.schedule.generate_regular(season.id, actor_id=admin)
        facts = (await app.results.season_facts(season.id))[0]
        with stage("Quick result import and MVP preview"):
            payload, _ = parse_manual_result_text(
                f"{facts.home_label} — {facts.away_label}\nСчёт: 4:1\nТаймы: 2:1, 2:0\n"
                f"{facts.home_label}:\nForward | НАП | 4+0+0\nKeeper | ГК | 0+0+6\n"
                f"{facts.away_label}:\nRival | НАП | 1+0+0",
                match_id=facts.match_id, home_label=facts.home_label, away_label=facts.away_label, quick_import=True,
            )
            await app.results.save_draft(match_id=facts.match_id, source="manual", created_by=admin, payload=payload)
        with stage("Confirm and persist ratings"):
            await app.results.confirm_result(match_id=facts.match_id, payload=payload, actor_id=admin)
            assert (await app.results.get_bundle_by_match(facts.match_id)).ratings
        with stage("Compute standings"):
            data = await app.results.standings_data(season.id)
            assert compute_standings(data.participants, data.matches, settings=season.settings,
                                     replacements=data.replacements)
        with stage("Public search, profile and ranking"):
            for _ in range(20):
                player, = await app.public.search("Forward")
                assert await app.public.profile(player["player_id"])
                assert await app.public.ranking(RankingFilters())
        # Generate the fixture in a different process to avoid retaining Pillow encoder memory.
        import subprocess
        import sys

        source = folder / "banner.png"
        await asyncio.to_thread(
            subprocess.run, [sys.executable, "-c",
                             "from PIL import Image; import os, sys; "
                             "Image.frombytes('RGB',(1600,680),os.urandom(1600*680*3)).save(sys.argv[1])",
                             str(source)], check=True,
        )
        media = app.media.directory
        media.mkdir()
        source.rename(media / "fixture.png")
        await db.execute("INSERT INTO publication_banners VALUES ('MATCHES','fixture.png',1600,680,?)",
                         ((media / "fixture.png").stat().st_size,))
        round_record = await app.schedule.get_round(season.id, 1)
        matches = await app.schedule.matches_for_round(season.id, 1)
        with stage("Schedule + 3.1 MiB photo"):
            parts, banner = await styled_schedule(app, bot, season, round_record, matches)
            for part in parts:
                report = await app.publishing.publish_formatted(part, "telethon", bot, banner=banner, season_id=season.id)
                assert report.outcome.verified
        with stage("Aiogram + MTProto adapter + scheduler"):
            async with app.telethon_publisher._connected_client():
                app.automation.wake.set()
                await asyncio.sleep(1)
    finally:
        automation.cancel()
        with suppress(asyncio.CancelledError):
            await automation
        await bot.session.close()
        await db.close()


if __name__ == "__main__":
    print(f"{platform.system()} | Python {platform.python_version()} | simulated MTProto, no network")
    with TemporaryDirectory(prefix="lt-resource-") as directory:
        asyncio.run(run(Path(directory)))

