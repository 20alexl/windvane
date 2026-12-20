"""Manual Codex hook entry when there is no plugin root in the environment."""

from contextlib import suppress
from pathlib import Path
import sys


if __name__ == "__main__":
    with suppress(Exception, SystemExit):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from windvane.codex.hooks import main

        main()
