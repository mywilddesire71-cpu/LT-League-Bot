"""Запуск LT League Bot: python run.py"""

from __future__ import annotations

import asyncio
import contextlib

from bot.main import main

if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())
