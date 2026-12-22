"""Command line entry point: ``task-connect sync|watch|check|health``."""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import time

from .config import Config, ConfigError, _env, load_dotenv
from .google_auth import run_consent_flow
from .google_tasks import GoogleTasksClient
from .habitica import HabiticaClient
from .http import ApiError
from .openproject import OpenProjectClient
from .sync import SafetyBrakeError, Syncer
from .targets import GoogleTasksTarget, HabiticaTarget, Target

log = logging.getLogger("task_connect")


def build(config: Config) -> tuple[OpenProjectClient, list[Target]]:
    op = OpenProjectClient(config.openproject_url, config.openproject_api_key)
    targets: list[Target] = []
    if config.habitica_enabled:
        hab = HabiticaClient(config.habitica_user_id, config.habitica_api_token, config.habitica_url)
        targets.append(
            HabiticaTarget(
                hab,
                alias_prefix=config.alias_prefix,
                priority_map=config.priority_map,
                score_on_close=config.score_on_openproject_close,
                overdue_difficulty=config.overdue_difficulty,
                tz=config.timezone,
            )
        )
    if config.google_enabled:
        google = GoogleTasksClient(
            config.google_client_id, config.google_client_secret, config.google_refresh_token
        )
        targets.append(GoogleTasksTarget(google, list_title=config.google_tasklist))
    for t in targets:
        t.mark_due = config.two_way_due_dates
    return op, targets


def cmd_check(config: Config) -> int:
    op, targets = build(config)
    # In public logs (LOG_TASK_TITLES=false, the GitHub Action default) leave out names
    # and the OpenProject address; only say whether each sign-in works.
    show_names = config.log_task_titles
    ok = True
    try:
        me = op.me()
        if show_names:
            print(f"OpenProject: signed in as {me.get('name')} ({config.openproject_url})")
        else:
            print("OpenProject: signed in")
        status = op.status_by_name(config.openproject_done_status)
        if status:
            print(f"OpenProject: done status {status['name']!r} found")
        else:
            names = ", ".join(sorted(s["name"] for s in op.statuses().values()))
            print(f"OpenProject: done status {config.openproject_done_status!r} NOT found. Available: {names}")
            ok = False
        if config.openproject_in_progress_status:
            started = op.status_by_name(config.openproject_in_progress_status)
            if started:
                print(f"OpenProject: in-progress status {started['name']!r} found")
            else:
                print(f"OpenProject: in-progress status {config.openproject_in_progress_status!r} NOT found")
                ok = False
            if not any(s.get("isDefault") for s in op.statuses().values()):
                print("OpenProject: no default status found, so no work package will be moved to in progress")
        wps = op.list_work_packages(config.openproject_filters, config.openproject_project)
        print(f"OpenProject: {len(wps)} work packages match the filter")
    except ApiError as e:
        print(f"OpenProject: FAILED - {e}")
        ok = False
    for t in targets:
        try:
            print(t.check(show_names=show_names))
        except ApiError as e:
            print(f"{t.name}: FAILED - {e}")
            ok = False
    return 0 if ok else 1


def cmd_sync(config: Config, dry_run: bool, allow_mass_removal: bool = False) -> int:
    op, targets = build(config)
    result = Syncer(
        config, op, targets, dry_run=dry_run, allow_mass_removal=allow_mass_removal
    ).run()
    prefix = "[dry run] " if dry_run else ""
    log.info("%sSync done: %s", prefix, result.summary())
    return 1 if result.errors else 0


def write_health(path: str, interval: int) -> None:
    """Record a successful sync, for `task-connect health` (the Docker health check)."""
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"last_success": time.time(), "interval": interval}, f)
    os.replace(tmp, path)  # atomic, so `health` never reads half a file


def cmd_health(path: str | None) -> int:
    """Exit 0 if `watch` recorded a successful sync recently, else 1."""
    if not path:
        print("No health file set (TASK_CONNECT_HEALTH_FILE or --health-file)", file=sys.stderr)
        return 1
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        last, interval = float(data["last_success"]), int(data["interval"])
    except FileNotFoundError:
        print("No successful sync yet")
        return 1
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"Unreadable health file: {e}")
        return 1
    age = time.time() - last
    # Unhealthy once about three syncs in a row have failed (or stopped happening).
    limit = 3 * interval + 120
    if age > limit:
        print(f"Last successful sync {age:.0f}s ago (limit {limit}s)")
        return 1
    print(f"Last successful sync {age:.0f}s ago")
    return 0


def cmd_watch(config: Config, interval: int, dry_run: bool, health_file: str | None = None) -> int:
    # SIGTERM (`docker stop`) or Ctrl+C: finish the sync in progress, then exit,
    # so nothing is left half-written. A second signal stops at once.
    stopping = False

    def on_signal(signum, frame):
        nonlocal stopping
        if stopping:
            raise KeyboardInterrupt
        stopping = True
        log.info("%s received: stopping after the current sync", signal.Signals(signum).name)

    if health_file:
        # Start unhealthy: a file left by an earlier run (e.g. before a container restart)
        # must not vouch for this one.
        try:
            os.remove(health_file)
        except FileNotFoundError:
            pass
        except OSError as e:
            log.warning("Could not remove the old health file %s: %s", health_file, e)
    previous = {s: signal.signal(s, on_signal) for s in (signal.SIGTERM, signal.SIGINT)}
    log.info("Syncing every %ds (Ctrl+C or SIGTERM to stop)", interval)
    try:
        while not stopping:
            ok = False
            try:
                ok = cmd_sync(config, dry_run) == 0
            except SafetyBrakeError as e:
                # No override in watch mode: fix the settings, or run `sync --allow-mass-removal` once.
                log.error("%s", e)
            except ApiError as e:
                log.error("Sync failed: %s", e)
            except Exception:  # keep the watcher alive on unexpected errors
                log.exception("Sync failed")
            if ok and health_file:
                try:
                    write_health(health_file, interval)
                except OSError as e:
                    log.warning("Could not write the health file %s: %s", health_file, e)
            deadline = time.monotonic() + interval
            while not stopping and (left := deadline - time.monotonic()) > 0:
                time.sleep(min(left, 1.0))
    finally:
        for s, handler in previous.items():
            signal.signal(s, handler)
    log.info("Stopped")
    return 0


def cmd_google_auth() -> int:
    client_id, client_secret = _env("GOOGLE_CLIENT_ID"), _env("GOOGLE_CLIENT_SECRET")
    if not (client_id and client_secret):
        print(
            "Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET first (from a Google Cloud OAuth "
            "client of type 'Desktop app'). See README > Google Tasks setup.",
            file=sys.stderr,
        )
        return 2
    try:
        token = run_consent_flow(client_id, client_secret)
    except (ApiError, RuntimeError) as e:
        print(f"Google sign-in failed: {e}", file=sys.stderr)
        return 1
    print(
        "\nSigned in. Store this refresh token as GOOGLE_REFRESH_TOKEN (in 1Password or .env).\n"
        "Treat it like a password: it gives access to your Google Tasks.\n"
    )
    print(token)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="task-connect", description="Link OpenProject work packages with Habitica To-Dos and Google Tasks."
    )
    parser.add_argument("--env-file", default=".env", help="path to a .env file (default: .env)")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("check", help="verify credentials and settings")
    sub.add_parser(
        "google-auth",
        help="one-time: sign in to Google and print a refresh token for GOOGLE_REFRESH_TOKEN",
    )
    p_sync = sub.add_parser("sync", help="run one sync")
    p_sync.add_argument("--dry-run", action="store_true", help="show what would change, change nothing")
    p_sync.add_argument(
        "--allow-mass-removal",
        action="store_true",
        help="let this run remove more tasks than the safety brake allows (MAX_REMOVALS / MAX_REMOVAL_PERCENT)",
    )
    p_watch = sub.add_parser("watch", help="sync repeatedly")
    p_watch.add_argument("--interval", type=int, default=300, help="seconds between syncs (default 300)")
    p_watch.add_argument("--dry-run", action="store_true")
    health_help = "file recording the last successful sync (default: $TASK_CONNECT_HEALTH_FILE)"
    p_watch.add_argument("--health-file", default=os.environ.get("TASK_CONNECT_HEALTH_FILE"), help=health_help)
    p_health = sub.add_parser(
        "health", help="exit 0 if `watch` synced successfully in the last three intervals (Docker health check)"
    )
    p_health.add_argument("--health-file", default=os.environ.get("TASK_CONNECT_HEALTH_FILE"), help=health_help)

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    if args.command == "health":
        return cmd_health(args.health_file)
    load_dotenv(args.env_file)
    if args.command == "google-auth":
        return cmd_google_auth()
    try:
        config = Config.from_env()
    except ConfigError as e:
        print(f"Configuration error: {e}", file=sys.stderr)
        return 2

    try:
        if args.command == "check":
            return cmd_check(config)
        if args.command == "sync":
            return cmd_sync(config, args.dry_run, args.allow_mass_removal)
        if args.command == "watch":
            return cmd_watch(config, max(args.interval, 60), args.dry_run, args.health_file)
    except SafetyBrakeError as e:
        log.error("%s", e)
        return 3
    except ApiError as e:
        log.error("%s", e)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
