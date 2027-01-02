"""Check the four exact player-card fonts without loading credentials or starting the bot."""

import argparse
import os
from io import BytesIO
from pathlib import Path

from PIL import ImageFont

from services.player_cards import _figma_styles


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path(os.environ.get("LTL_DATA_DIR") or "data"))
    args = parser.parse_args()
    directory = args.data_dir / "player_cards" / "fonts"
    failed = False
    for name in sorted({style.font for style in _figma_styles().values()}):
        try:
            font = ImageFont.truetype(BytesIO((directory / name).read_bytes()), 32)
            family, style = font.getname()
        except (OSError, ValueError):
            failed = True
            print(f"ERROR: {name} is missing, unreadable, or invalid")
        else:
            print(f"OK: {name} ({family}, {style})")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
