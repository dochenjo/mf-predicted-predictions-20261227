"""Sandbox entrypoint: hand the bind receipt to the grader, nothing else.

The live bot is python/main.py and runs on the entrant's own machine; this
sandbox has no network and no secrets (env_secrets: false), so all it does is
copy PREDICTED.json from the repository root to /output/PREDICTED.json.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copyfile(bot_dir / "PREDICTED.json",
                        output_dir / "PREDICTED.json")
    except OSError as exc:
        print(f"could not copy PREDICTED.json from {bot_dir}: {exc}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
