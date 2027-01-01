"""Make a checked SQLite snapshot in a new file, after stopping the local bot."""

import argparse
from pathlib import Path

from database.sqlite_snapshot import snapshot

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    snapshot(args.source, args.destination)
    print("Снимок сохранён. PRAGMA integrity_check: ok.")

