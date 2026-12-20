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
