"""Configuration loaded from environment variables (and an optional .env file)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path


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
    habitica_user_id: str
    habitica_api_token: str
    # Optional settings
    openproject_project: str | None = None
    openproject_filters: list | None = None
    openproject_done_status: str = "Closed"
    habitica_url: str = "https://habitica.com"
    alias_prefix: str = "op"
    priority_map: dict = field(default_factory=lambda: dict(DEFAULT_PRIORITY_MAP))
    score_on_openproject_close: bool = True
    comment_on_close: bool = True
    log_task_titles: bool = True

    @classmethod
    def from_env(cls) -> "Config":
        missing = [
            k
            for k in (
                "OPENPROJECT_URL",
                "OPENPROJECT_API_KEY",
                "HABITICA_USER_ID",
                "HABITICA_API_TOKEN",
            )
            if not os.environ.get(k)
        ]
        if missing:
            raise ConfigError("Missing required settings: " + ", ".join(missing))

        filters = None
        if os.environ.get("OPENPROJECT_FILTERS"):
            try:
                filters = json.loads(os.environ["OPENPROJECT_FILTERS"])
            except json.JSONDecodeError as e:
                raise ConfigError(f"OPENPROJECT_FILTERS is not valid JSON: {e}") from e
            if not isinstance(filters, list):
                raise ConfigError("OPENPROJECT_FILTERS must be a JSON list")

        priority_map = dict(DEFAULT_PRIORITY_MAP)
        if os.environ.get("PRIORITY_MAP"):
            try:
                custom = json.loads(os.environ["PRIORITY_MAP"])
            except json.JSONDecodeError as e:
                raise ConfigError(f"PRIORITY_MAP is not valid JSON: {e}") from e
            priority_map.update({str(k).lower(): float(v) for k, v in custom.items()})

        alias_prefix = os.environ.get("ALIAS_PREFIX", "op").strip()
        if not alias_prefix or not all(c.isalnum() or c in "-_" for c in alias_prefix):
            raise ConfigError("ALIAS_PREFIX may only contain letters, digits, '-' and '_'")

        return cls(
            openproject_url=os.environ["OPENPROJECT_URL"].rstrip("/"),
            openproject_api_key=os.environ["OPENPROJECT_API_KEY"],
            habitica_user_id=os.environ["HABITICA_USER_ID"],
            habitica_api_token=os.environ["HABITICA_API_TOKEN"],
            openproject_project=os.environ.get("OPENPROJECT_PROJECT") or None,
            openproject_filters=filters,
            openproject_done_status=os.environ.get("OPENPROJECT_DONE_STATUS", "Closed"),
            habitica_url=os.environ.get("HABITICA_URL", "https://habitica.com").rstrip("/"),
            alias_prefix=alias_prefix,
            priority_map=priority_map,
            score_on_openproject_close=_bool(os.environ.get("SCORE_ON_OPENPROJECT_CLOSE", "true")),
            comment_on_close=_bool(os.environ.get("COMMENT_ON_CLOSE", "true")),
            log_task_titles=_bool(os.environ.get("LOG_TASK_TITLES", "true")),
        )


def _bool(value: str) -> bool:
    return value.strip().lower() in ("1", "true", "yes", "on")
