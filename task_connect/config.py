"""Configuration loaded from environment variables (and an optional .env file)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class ConfigError(Exception):
    pass


def load_dotenv(path: str | os.PathLike = ".env") -> None:
    """Minimal .env loader: KEY=VALUE lines; existing env vars win."""
    p = Path(path)
    if not p.is_file():
        return
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)


# Habitica's difficulties, easiest first.
DIFFICULTIES = (0.1, 1.0, 1.5, 2.0)
DIFFICULTY_NAMES = {"trivial": 0.1, "easy": 1.0, "medium": 1.5, "hard": 2.0}

DEFAULT_PRIORITY_MAP = {
    "low": 0.1,
    "normal": 1,
    "high": 1.5,
    "immediate": 2,
}


@dataclass
class Config:
    openproject_url: str
    openproject_api_key: str
    # Targets: at least one must be configured
    habitica_user_id: str | None = None
    habitica_api_token: str | None = None
    google_client_id: str | None = None
    google_client_secret: str | None = None
    google_refresh_token: str | None = None
    google_tasklist: str = "OpenProject"
    # Optional settings
    openproject_project: str | None = None
    openproject_filters: list | None = None
    openproject_done_status: str = "Closed"
    openproject_in_progress_status: str | None = None  # unset: feature off
    habitica_url: str = "https://habitica.com"
    alias_prefix: str = "op"
    priority_map: dict = field(default_factory=lambda: dict(DEFAULT_PRIORITY_MAP))
    score_on_openproject_close: bool = True
    comment_on_close: bool = True
    log_task_titles: bool = True
    two_way_due_dates: bool = False
    sync_children: bool = False  # child work packages as steps (see sync.py)
    # OVERDUE_DIFFICULTY: ("set", difficulty) or ("up", steps); None = off
    overdue_difficulty: tuple | None = None
    timezone: str = "UTC"  # TZ: decides which day is "today" for overdue tasks
    sync_comments: str = "off"  # SYNC_COMMENTS: off, latest or count
    # Safety brake (see sync.py)
    max_removals: int = 10
    max_removal_percent: float = 30

    @property
    def habitica_enabled(self) -> bool:
        return bool(self.habitica_user_id and self.habitica_api_token)

    @property
    def google_enabled(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret and self.google_refresh_token)

    @classmethod
    def from_env(cls) -> "Config":
        missing = [k for k in ("OPENPROJECT_URL", "OPENPROJECT_API_KEY") if not _env(k)]
        if missing:
            raise ConfigError("Missing required settings: " + ", ".join(missing))
        for group in (
            ("HABITICA_USER_ID", "HABITICA_API_TOKEN"),
            ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN"),
        ):
            given = [k for k in group if _env(k)]
            if given and len(given) < len(group):
                raise ConfigError(
                    "Incomplete settings: " + ", ".join(k for k in group if not _env(k)) + " not set"
                )
        if not (_env("HABITICA_USER_ID") or _env("GOOGLE_CLIENT_ID")):
            raise ConfigError(
                "Nothing to sync to: set HABITICA_USER_ID and HABITICA_API_TOKEN, and/or "
                "GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET and GOOGLE_REFRESH_TOKEN"
            )

        filters = None
        if _env("OPENPROJECT_FILTERS"):
            try:
                filters = json.loads(_env("OPENPROJECT_FILTERS"))
            except json.JSONDecodeError as e:
                raise ConfigError(f"OPENPROJECT_FILTERS is not valid JSON: {e}") from e
            if not isinstance(filters, list):
                raise ConfigError("OPENPROJECT_FILTERS must be a JSON list")

        priority_map = dict(DEFAULT_PRIORITY_MAP)
        if _env("PRIORITY_MAP"):
            try:
                custom = json.loads(_env("PRIORITY_MAP"))
            except json.JSONDecodeError as e:
                raise ConfigError(f"PRIORITY_MAP is not valid JSON: {e}") from e
            priority_map.update({str(k).lower(): float(v) for k, v in custom.items()})

        try:
            max_removals = int(_env("MAX_REMOVALS", "10"))
            max_removal_percent = float(_env("MAX_REMOVAL_PERCENT", "30"))
        except ValueError as e:
            raise ConfigError(f"MAX_REMOVALS / MAX_REMOVAL_PERCENT must be numbers: {e}") from e
        if max_removals < 0 or not 0 <= max_removal_percent <= 100:
            raise ConfigError("MAX_REMOVALS must be >= 0 and MAX_REMOVAL_PERCENT between 0 and 100")

        alias_prefix = _env("ALIAS_PREFIX", "op").strip()
        if not alias_prefix or not all(c.isalnum() or c in "-_" for c in alias_prefix):
            raise ConfigError("ALIAS_PREFIX may only contain letters, digits, '-' and '_'")

        overdue = parse_overdue_difficulty(_env("OVERDUE_DIFFICULTY"))
        timezone = _env("TZ", "UTC").strip() or "UTC"
        if overdue is not None:
            try:
                ZoneInfo(timezone)
            except (ZoneInfoNotFoundError, ValueError) as e:
                raise ConfigError(
                    f"TZ={timezone!r} is not a known time zone; use a name such as Europe/Berlin"
                ) from e

        sync_comments = _env("SYNC_COMMENTS", "off").strip().lower()
        if sync_comments not in ("off", "latest", "count"):
            raise ConfigError(f"SYNC_COMMENTS={sync_comments!r}: use off, latest or count")

        return cls(
            openproject_url=_env("OPENPROJECT_URL").rstrip("/"),
            openproject_api_key=_env("OPENPROJECT_API_KEY"),
            habitica_user_id=_env("HABITICA_USER_ID") or None,
            habitica_api_token=_env("HABITICA_API_TOKEN") or None,
            google_client_id=_env("GOOGLE_CLIENT_ID") or None,
            google_client_secret=_env("GOOGLE_CLIENT_SECRET") or None,
            google_refresh_token=_env("GOOGLE_REFRESH_TOKEN") or None,
            google_tasklist=_env("GOOGLE_TASKLIST", "OpenProject"),
            openproject_project=_env("OPENPROJECT_PROJECT") or None,
            openproject_filters=filters,
            openproject_done_status=_env("OPENPROJECT_DONE_STATUS", "Closed"),
            openproject_in_progress_status=_env("OPENPROJECT_IN_PROGRESS_STATUS") or None,
            habitica_url=_env("HABITICA_URL", "https://habitica.com").rstrip("/"),
            alias_prefix=alias_prefix,
            priority_map=priority_map,
            score_on_openproject_close=_bool(_env("SCORE_ON_OPENPROJECT_CLOSE", "true")),
            comment_on_close=_bool(_env("COMMENT_ON_CLOSE", "true")),
            log_task_titles=_bool(_env("LOG_TASK_TITLES", "true")),
            two_way_due_dates=_bool(_env("TWO_WAY_DUE_DATES", "false")),
            sync_children=_bool(_env("SYNC_CHILDREN", "false")),
            overdue_difficulty=overdue,
            timezone=timezone,
            sync_comments=sync_comments,
            max_removals=max_removals,
            max_removal_percent=max_removal_percent,
        )


def _env(name: str, default: str = "") -> str:
    """Read a setting. Empty values and placeholders starting with "LEAVE_" (used
    in 1Password, which drops empty fields) count as not set."""
    value = os.environ.get(name, "").strip()
    if not value or value.startswith("LEAVE_"):
        return default
    return value


def parse_overdue_difficulty(value: str | None) -> tuple | None:
    """OVERDUE_DIFFICULTY: a difficulty (2, hard, ...) or steps up (+1 to +3); unset = off."""
    value = (value or "").strip().lower()
    if not value:
        return None
    if value.startswith("+"):
        if value[1:] in ("1", "2", "3"):
            return ("up", int(value[1:]))
    elif value in DIFFICULTY_NAMES:
        return ("set", DIFFICULTY_NAMES[value])
    else:
        try:
            number = float(value)
        except ValueError:
            number = None
        if number in DIFFICULTIES:
            return ("set", number)
    raise ConfigError(
        f"OVERDUE_DIFFICULTY={value!r}: use a difficulty (0.1, 1, 1.5, 2, or trivial, easy, "
        "medium, hard) or a number of steps up (+1, +2, +3)"
    )


def _bool(value: str) -> bool:
    return value.strip().lower() in ("1", "true", "yes", "on")
