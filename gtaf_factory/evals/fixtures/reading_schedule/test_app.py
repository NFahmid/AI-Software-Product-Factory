from datetime import date

import pytest

from app import ReadingSchedule


def test_add_and_list_sessions_ordered_by_date():
    schedule = ReadingSchedule()
    schedule.add_session("Book B", date(2026, 10, 10), 20)
    schedule.add_session("Book A", date(2026, 10, 5), 30)

    assert [s.title for s in schedule.list_sessions()] == ["Book A", "Book B"]


def test_add_session_rejects_invalid_input():
    schedule = ReadingSchedule()

    with pytest.raises(ValueError):
        schedule.add_session("  ", date(2026, 10, 1), 10)

    with pytest.raises(ValueError):
        schedule.add_session("Book", date(2026, 10, 1), 0)


def test_missed_sessions_excludes_completed_and_future_ones():
    schedule = ReadingSchedule()
    missed = schedule.add_session("Missed", date(2026, 10, 1), 10)
    done = schedule.add_session("Done", date(2026, 10, 2), 10)
    schedule.add_session("Later", date(2026, 10, 20), 10)
    schedule.mark_completed(done)

    assert schedule.missed_sessions(today=date(2026, 10, 10)) == [missed]
