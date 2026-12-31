"""Isolated runtime entrypoint for ms-relay."""

from pathlib import Path
import sys

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from ms_relay.cli import app

if __name__ == "__main__":
    app()
