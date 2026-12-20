"""Command line entry point: ``task-connect sync|watch|check``."""

from __future__ import annotations

import argparse
import logging
import sys
import time

from .config import Config, ConfigError, load_dotenv
from .habitica import HabiticaClient
from .http import ApiError
from .openproject import OpenProjectClient
from .sync import Syncer

log = logging.getLogger("task_connect")


def build(config: Config) -> tuple[OpenProjectClient, HabiticaClient]:
    op = OpenProjectClient(config.openproject_url, config.openproject_api_key)
    hab = HabiticaClient(config.habitica_user_id, config.habitica_api_token, config.habitica_url)
    return op, hab


def cmd_check(config: Config) -> int:
    op, hab = build(config)
    ok = True
    try:
        me = op.me()
        print(f"OpenProject: signed in as {me.get('name')} ({config.openproject_url})")
        status = op.status_by_name(config.openproject_done_status)
        if status:
            print(f"OpenProject: done status {status['name']!r} found")
        else:
            names = ", ".join(sorted(s["name"] for s in op.statuses().values()))
            print(f"OpenProject: done status {config.openproject_done_status!r} NOT found. Available: {names}")
            ok = False
        wps = op.list_work_packages(config.openproject_filters, config.openproject_project)
        print(f"OpenProject: {len(wps)} work packages match the filter")
    except ApiError as e:
        print(f"OpenProject: FAILED - {e}")
        ok = False
    try:
        user = hab.me()
        name = (user.get("profile") or {}).get("name") or "?"
        print(f"Habitica: signed in as {name}")
    except ApiError as e:
        print(f"Habitica: FAILED - {e}")
        ok = False
    return 0 if ok else 1


def cmd_sync(config: Config, dry_run: bool) -> int:
    op, hab = build(config)
    result = Syncer(config, op, hab, dry_run=dry_run).run()
    prefix = "[dry run] " if dry_run else ""
    log.info("%sSync done: %s", prefix, result.summary())
    return 1 if result.errors else 0


def cmd_watch(config: Config, interval: int, dry_run: bool) -> int:
    log.info("Syncing every %ds (Ctrl+C to stop)", interval)
    while True:
        try:
            cmd_sync(config, dry_run)
        except ApiError as e:
            log.error("Sync failed: %s", e)
        except Exception:  # keep the watcher alive on unexpected errors
            log.exception("Sync failed")
        time.sleep(interval)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="task-connect", description="Link OpenProject work packages with Habitica To-Dos."
    )
    parser.add_argument("--env-file", default=".env", help="path to a .env file (default: .env)")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("check", help="verify credentials and settings")
    p_sync = sub.add_parser("sync", help="run one sync")
    p_sync.add_argument("--dry-run", action="store_true", help="show what would change, change nothing")
    p_watch = sub.add_parser("watch", help="sync repeatedly")
    p_watch.add_argument("--interval", type=int, default=300, help="seconds between syncs (default 300)")
    p_watch.add_argument("--dry-run", action="store_true")

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    load_dotenv(args.env_file)
    try:
        config = Config.from_env()
    except ConfigError as e:
        print(f"Configuration error: {e}", file=sys.stderr)
        return 2

    try:
        if args.command == "check":
            return cmd_check(config)
        if args.command == "sync":
            return cmd_sync(config, args.dry_run)
        if args.command == "watch":
            return cmd_watch(config, max(args.interval, 60), args.dry_run)
    except ApiError as e:
        log.error("%s", e)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
