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
