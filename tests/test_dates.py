"""Reading Habitica due dates."""

from task_connect.targets import habitica_day


def test_offset_timestamps_are_rounded_in_utc():
    # 13:00+02:00 is 11:00 UTC: before noon UTC, so the same day.
    assert habitica_day("2026-12-30T13:00:00.000+02:00") == "2026-12-30"
    # 08:00-05:00 is 13:00 UTC: after noon UTC, so the next day (midnight in UTC+11).
    assert habitica_day("2026-12-30T08:00:00-05:00") == "2026-12-31"


def test_timestamp_without_offset_counts_as_utc():
    assert habitica_day("2026-12-29T23:00:00") == "2026-12-30"
