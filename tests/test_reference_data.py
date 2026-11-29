"""Checks that the reference fixture still shows the facts in docs/DESIGN.md §3.

If one of these fails, the fixture was edited or the design's assumptions changed.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
import itertools
from typing import Any

from custom_components.lampovahti.const import ROW_DATE_TO_HOUR_START

from .conftest import FIXTURES_DIR


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value)


def test_week_is_178_consecutive_real_hours(week_rows: list[dict[str, Any]]) -> None:
    dates = [_ts(r["date"]) for r in week_rows]
    assert len(dates) == 178
    assert dates[0] == datetime(2026, 11, 16, 0, tzinfo=UTC)
    assert dates[-1] == datetime(2026, 11, 23, 9, tzinfo=UTC)
    assert all(b - a == timedelta(hours=1) for a, b in itertools.pairwise(dates))
    assert {r["status"] for r in week_rows} == {"read"}
    assert all(r["reading_total"] is not None for r in week_rows)


def test_consumption_is_delta_of_reading_ending_at_date(
    week_rows: list[dict[str, Any]],
) -> None:
    """§3.1: reading_total is the meter value at `date`, the end of the hour."""
    for prev, cur in itertools.pairwise(week_rows):
        assert cur["reading_total"] - prev["reading_total"] == cur["consumption"]


def test_whole_kwh_resolution(week_rows: list[dict[str, Any]]) -> None:
    """§3.2."""
    assert all(r["consumption"] % 1000 == 0 for r in week_rows)
    assert all(r["reading_total"] % 1000 == 0 for r in week_rows)


def test_portal_confirmed_hour_maps_to_statistic_start(
    week_rows: list[dict[str, Any]],
) -> None:
    """§3.1: the 8 kWh row dated 21:00Z is the 20:00-21:00 UTC hour in the portal."""
    row = next(r for r in week_rows if r["date"] == "2026-11-17T21:00:00Z")
    assert row["consumption"] == 8000
    start = _ts(row["date"]) + ROW_DATE_TO_HOUR_START
    assert start == datetime(2026, 11, 17, 20, tzinfo=UTC)


def test_late_batches_arrive_out_of_order(week_rows: list[dict[str, Any]]) -> None:
    """§3.4: the newer half of the 33-hour outage was published first."""
    by_modified = Counter(r["modified_at"] for r in week_rows)
    older = "2026-11-17T16:15:30.455556Z"
    newer = "2026-11-17T15:15:35.882990Z"
    assert by_modified[newer] == 20
    older_dates = [r["date"] for r in week_rows if r["modified_at"] == older]
    newer_dates = [r["date"] for r in week_rows if r["modified_at"] == newer]
    # Excluding the one on-time row that shares the later batch timestamp.
    assert min(older_dates) < min(newer_dates)
    assert _ts(newer) < _ts(older)


def test_reference_data_is_redacted(week_rows: list[dict[str, Any]]) -> None:
    assert {r["serial_number"] for r in week_rows} == {"TEST00000001"}
    assert {r["location_id"] for r in week_rows} == {1001}
    assert (FIXTURES_DIR / "consumptions_week.json").exists()
