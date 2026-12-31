"""Application metadata shared by the GUI, updater and service manager."""

from __future__ import annotations

APP_NAME = "Zapret"
APP_AUTHOR = "mreliseyyt"
# Keep the old data folder so existing settings and accounts are preserved.
APP_DATA_NAME = "Zapret Guard"
APP_VERSION = "1.0.0"
ZAPRET_VERSION = "2.0.0"

APP_REPOSITORY = "https://github.com/mreliseyyt/zapret-ui"
UPSTREAM_REPOSITORY = "https://github.com/Flowseal/zapret-discord-youtube"
UPSTREAM_RELEASES = UPSTREAM_REPOSITORY + "/releases"


def format_elapsed(seconds: float) -> str:
    """Format a non-negative elapsed time as HH:MM:SS."""
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"
