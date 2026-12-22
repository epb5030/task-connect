"""The safety brake as seen from the command line."""

from task_connect import cli
from task_connect.sync import SafetyBrakeError


class FakeSyncer:
    def __init__(self, config, op, targets, dry_run=False, allow_mass_removal=False):
        self.allow = allow_mass_removal

    def run(self):
        if not self.allow:
            raise SafetyBrakeError("Safety brake: test")
        from task_connect.sync import SyncResult
        return SyncResult()


def setup(monkeypatch):
    for k, v in {"OPENPROJECT_URL": "https://op.example", "OPENPROJECT_API_KEY": "k",
                 "HABITICA_USER_ID": "u", "HABITICA_API_TOKEN": "t"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(cli, "build", lambda config: (None, []))
    monkeypatch.setattr(cli, "Syncer", FakeSyncer)


def test_sync_exits_3_when_brake_trips(monkeypatch, caplog):
    setup(monkeypatch)
    assert cli.main(["--env-file", "/nonexistent", "sync"]) == 3
    assert "Safety brake" in caplog.text


def test_allow_mass_removal_flag_is_passed_through(monkeypatch):
    setup(monkeypatch)
    assert cli.main(["--env-file", "/nonexistent", "sync", "--allow-mass-removal"]) == 0


# ------------------------------------------------------------------- check
class FakeOP:
    def me(self):
        return {"name": "Jane Doe"}

    def status_by_name(self, name):
        return {"name": "Closed"}

    def statuses(self):
        return {}

    def list_work_packages(self, filters, project):
        return [1, 2]


class FakeTarget:
    name = "Habitica"

    def check(self, show_names=True):
        return "Habitica: signed in as Jane" if show_names else "Habitica: signed in"


class BrokenTarget:
    name = "Google Tasks"

    def check(self, show_names=True):
        from task_connect.http import SignInError
        raise SignInError("Google", 400, "the Google sign-in has expired")


def run_check(monkeypatch, capsys, targets, log_titles):
    setup(monkeypatch)
    monkeypatch.setenv("LOG_TASK_TITLES", "true" if log_titles else "false")
    monkeypatch.setattr(cli, "build", lambda config: (FakeOP(), targets))
    code = cli.main(["--env-file", "/nonexistent", "check"])
    return code, capsys.readouterr().out


def test_check_hides_names_when_logs_are_public(monkeypatch, capsys):
    code, out = run_check(monkeypatch, capsys, [FakeTarget()], log_titles=False)
    assert code == 0
    assert "Jane" not in out and "op.example" not in out
    assert "OpenProject: signed in" in out and "Habitica: signed in" in out


def test_check_shows_names_locally(monkeypatch, capsys):
    code, out = run_check(monkeypatch, capsys, [FakeTarget()], log_titles=True)
    assert "Jane Doe" in out and "https://op.example" in out


def test_check_fails_on_expired_sign_in(monkeypatch, capsys):
    code, out = run_check(monkeypatch, capsys, [FakeTarget(), BrokenTarget()], log_titles=False)
    assert code == 1
    assert "Google Tasks: FAILED - Google sign-in failed: the Google sign-in has expired" in out


class StatusOP(FakeOP):
    def status_by_name(self, name):
        return {"closed": {"name": "Closed"}, "in progress": {"name": "In progress"}}.get(name.lower())

    def statuses(self):
        return {"/s/1": {"name": "New", "isDefault": True}}


def test_check_verifies_the_in_progress_status(monkeypatch, capsys):
    setup(monkeypatch)
    monkeypatch.setattr(cli, "build", lambda config: (StatusOP(), [FakeTarget()]))
    monkeypatch.setenv("OPENPROJECT_IN_PROGRESS_STATUS", "In progress")
    assert cli.main(["--env-file", "/nonexistent", "check"]) == 0
    assert "in-progress status 'In progress' found" in capsys.readouterr().out
    monkeypatch.setenv("OPENPROJECT_IN_PROGRESS_STATUS", "Doing")
    assert cli.main(["--env-file", "/nonexistent", "check"]) == 1
    assert "in-progress status 'Doing' NOT found" in capsys.readouterr().out


# ------------------------------------------------- watch, stopping and health
import json
import os
import signal
import time

from task_connect.config import Config


class CountingSyncer:
    """Sends SIGTERM to this process in the middle of the given run."""

    runs = 0
    stop_on_run = 1
    fail = False

    def __init__(self, config, op, targets, dry_run=False, allow_mass_removal=False):
        pass

    def run(self):
        from task_connect.sync import SyncResult
        CountingSyncer.runs += 1
        if CountingSyncer.runs == CountingSyncer.stop_on_run:
            os.kill(os.getpid(), signal.SIGTERM)
        result = SyncResult()
        if CountingSyncer.fail:
            result.errors.append("boom")
        return result


def watch_setup(monkeypatch, stop_on_run=1, fail=False):
    monkeypatch.setattr(cli, "build", lambda config: (None, []))
    monkeypatch.setattr(cli, "Syncer", CountingSyncer)
    CountingSyncer.runs, CountingSyncer.stop_on_run, CountingSyncer.fail = 0, stop_on_run, fail
    return Config(openproject_url="https://op.example", openproject_api_key="k",
                  habitica_user_id="u", habitica_api_token="t")


def test_sigterm_finishes_the_current_sync_then_exits(monkeypatch, tmp_path, caplog):
    caplog.set_level("INFO")
    config = watch_setup(monkeypatch)
    health = tmp_path / "health.json"
    before = signal.getsignal(signal.SIGTERM)
    started = time.monotonic()
    assert cli.cmd_watch(config, interval=60, dry_run=False, health_file=str(health)) == 0
    assert time.monotonic() - started < 5          # did not sleep out the interval
    assert CountingSyncer.runs == 1                # the run in progress was finished
    assert "SIGTERM received" in caplog.text
    assert json.loads(health.read_text())["interval"] == 60
    assert signal.getsignal(signal.SIGTERM) == before  # handler restored


def test_sigterm_while_waiting_stops_within_a_second(monkeypatch, tmp_path):
    config = watch_setup(monkeypatch, stop_on_run=0)  # never signals from inside a run
    def term_soon(*_):
        os.kill(os.getpid(), signal.SIGTERM)
    signal.signal(signal.SIGALRM, term_soon)
    signal.setitimer(signal.ITIMER_REAL, 0.3)
    started = time.monotonic()
    try:
        assert cli.cmd_watch(config, interval=60, dry_run=False) == 0
    finally:
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
    assert time.monotonic() - started < 2
    assert CountingSyncer.runs == 1


def test_failed_sync_does_not_update_health(monkeypatch, tmp_path):
    config = watch_setup(monkeypatch, fail=True)
    health = tmp_path / "health.json"
    cli.cmd_watch(config, interval=60, dry_run=False, health_file=str(health))
    assert not health.exists()


def test_health_command(tmp_path, monkeypatch, capsys):
    health = tmp_path / "health.json"
    monkeypatch.setenv("TASK_CONNECT_HEALTH_FILE", str(health))
    assert cli.main(["health"]) == 1                       # no sync yet
    assert "No successful sync yet" in capsys.readouterr().out
    health.write_text(json.dumps({"last_success": time.time() - 100, "interval": 300}))
    assert cli.main(["health"]) == 0
    health.write_text(json.dumps({"last_success": time.time() - 1100, "interval": 300}))
    assert cli.main(["health"]) == 1                       # three intervals missed
    health.write_text("garbage")
    assert cli.main(["health"]) == 1
    assert cli.main(["health", "--health-file", str(tmp_path / "other")]) == 1


def test_health_needs_no_settings(tmp_path, monkeypatch):
    for k in ("OPENPROJECT_URL", "OPENPROJECT_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    health = tmp_path / "h.json"
    cli.write_health(str(health), 300)
    assert cli.main(["--env-file", "/nonexistent", "health", "--health-file", str(health)]) == 0


def test_watch_clears_a_health_file_left_by_an_earlier_run(monkeypatch, tmp_path):
    config = watch_setup(monkeypatch, fail=True)
    health = tmp_path / "health.json"
    cli.write_health(str(health), 60)  # an earlier run's success
    cli.cmd_watch(config, interval=60, dry_run=False, health_file=str(health))
    assert not health.exists()  # this run failed, so nothing vouches for it
    assert cli.main(["health", "--health-file", str(health)]) == 1


def test_build_passes_two_way_due_dates_to_every_target():
    from dataclasses import replace
    base = Config(openproject_url="https://op.example", openproject_api_key="k",
                  habitica_user_id="u", habitica_api_token="t",
                  google_client_id="c", google_client_secret="s", google_refresh_token="r")
    _, targets = cli.build(base)
    assert [t.mark_due for t in targets] == [False, False]
    _, targets = cli.build(replace(base, two_way_due_dates=True))
    assert [t.mark_due for t in targets] == [True, True]
