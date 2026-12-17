"""Central paths and data directory for upwork-cron.

Installed copies keep writable state outside the package: %LOCALAPPDATA% on
Windows, $XDG_DATA_HOME (~/.local/share) elsewhere. A source checkout keeps the
historical ./data directory next to the project root. UPWORK_CRON_DATA always
wins when set (the installers' shims set it).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _default_data_dir() -> Path:
    override = os.environ.get("UPWORK_CRON_DATA")
    if override:
        return Path(override).expanduser()
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "upwork-cron" / "data"
    # A source checkout (git clone with its own .venv) keeps ./data. Anything
    # else - pipx, `uv tool install`, pip --user - has ROOT inside site-packages,
    # where writing would scatter state into the installed package.
    if (ROOT / ".git").is_dir() or (ROOT / ".venv").is_dir():
        return ROOT / "data"
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "upwork-cron" / "data"


DATA = _default_data_dir()
DB = DATA / "state.db"
LOCK = DATA / "watch.lock"
PID = DATA / "watcher.pid"
LOG = DATA / "watch.log"
WATCH_LOG = LOG
LOOP_LOG = DATA / "loop.log"
STDERR_LOG = DATA / "stderr.log"
TOKEN_PATH = DATA / "token.json"
MODE_FILE = DATA / "mode"


def ensure_data_dir() -> Path:
    DATA.mkdir(parents=True, exist_ok=True)
    return DATA
