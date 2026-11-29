"""Tests for the pure part of statistics.py (docs/DESIGN.md §4, §6.2). No `hass`."""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import itertools
import logging
import random
from typing import Any

import pytest

from custom_components.lampovahti.models import ConsumptionRow
from custom_components.lampovahti.statistics import (
    FUTURE_TOLERANCE,
    AnomalyKind,
    ImportPlan,
    MeterAnomaly,
    MeterSegment,
    PricePeriod,
    RejectReason,
    check_rows,
    cost_statistics,
    filter_rows,
    hour_energy,
    hour_start,
    initial_segment,
    price_for,
    row_to_statistic,
    rows_to_statistics,
    segment_after_anomaly,
    with_price,
)

LOCATION_ID = 1001
NOW = datetime(2026, 11, 23, 11, tzinfo=UTC)
HOUR = timedelta(hours=1)
SERIAL = "TEST00000001"


@pytest.fixture
def rows(week_rows: list[dict[str, Any]]) -> list[ConsumptionRow]:
    """The real week as parsed rows, oldest first."""
    return [ConsumptionRow.from_api(r) for r in week_rows]


@pytest.fixture
def segment(rows: list[ConsumptionRow]) -> MeterSegment:
    """The baseline segment for the real week."""
    return initial_segment(rows[0])


def _at(rows: list[ConsumptionRow], iso: str) -> ConsumptionRow:
    date = datetime.fromisoformat(iso)
    return next(r for r in rows if r.date == date)


def _plan(
    rows: list[ConsumptionRow],
    segments: list[MeterSegment],
    known: dict[datetime, float] | None = None,
) -> ImportPlan:
    filtered = filter_rows(rows, location_id=LOCATION_ID, now=NOW)
    return check_rows(filtered.rows, segments=segments, known_sums=known)


def _sums(
    rows: list[ConsumptionRow], segments: list[MeterSegment]
) -> dict[datetime, float]:
    """Statistic start -> sum, as the recorder would hold it after writing `rows`."""
    return {s["start"]: s["sum"] for s in rows_to_statistics(rows, segments)}


def _changes(sums: dict[datetime, float]) -> dict[datetime, float]:
    """Hourly change as the Energy dashboard shows it, for each hour after the first."""
    ordered = sorted(sums.items())
    return {b[0]: b[1] - a[1] for a, b in itertools.pairwise(ordered)}


def _synthetic(
    first_date: datetime, count: int, *, reading: float = 0.0
) -> list[ConsumptionRow]:
    rows = []
    for i in range(count):
        reading += 1000.0
        rows.append(
            ConsumptionRow(
                location_id=LOCATION_ID,
                date=first_date + i * HOUR,
                consumption=1000,
                reading_total=reading,
                flow_temperature=None,
                return_temperature=None,
                flow=None,
                serial_number=SERIAL,
                status="read",
                modified_at=first_date + i * HOUR + timedelta(minutes=75),
            )
        )
    return rows


# --- Hour alignment and values -----------------------------------------------


def test_hour_start_is_one_hour_before_row_date() -> None:
    assert hour_start(datetime(2026, 11, 17, 21, tzinfo=UTC)) == datetime(
        2026, 11, 17, 20, tzinfo=UTC
    )


def test_portal_hour_becomes_statistic_starting_2000z_with_8_kwh(
    rows: list[ConsumptionRow], segment: MeterSegment
) -> None:
    """§3.1: the row dated 21:00Z is the portal's 22-23 Helsinki hour."""
    changes = _changes(_sums(rows, [segment]))
    assert changes[datetime(2026, 11, 17, 20, tzinfo=UTC)] == 8.0


def test_state_is_reading_and_sum_adds_segment_offset(
    rows: list[ConsumptionRow],
) -> None:
    row = _at(rows, "2026-11-17T21:00:00Z")
    stat = row_to_statistic(row, MeterSegment(rows[0].date, SERIAL, -100.5))
    assert stat == {
        "start": datetime(2026, 11, 17, 20, tzinfo=UTC),
        "state": row.reading_total / 1000,
        "sum": row.reading_total / 1000 - 100.5,
    }


def test_initial_segment_makes_oldest_sum_zero(rows: list[ConsumptionRow]) -> None:
    segment = initial_segment(rows[0])
    assert segment == MeterSegment(
        start=rows[0].date, serial_number=SERIAL, offset_kwh=-19352.0
    )
    first = row_to_statistic(rows[0], segment)
    assert first["sum"] == 0.0
    assert first["state"] == 19352.0


def test_full_week_gives_178_hours_matching_consumption(
    rows: list[ConsumptionRow], segment: MeterSegment
) -> None:
    filtered = filter_rows(rows, location_id=LOCATION_ID, now=NOW)
    assert filtered.rejected == Counter()
    plan = check_rows(filtered.rows, segments=[segment])
    assert plan.anomaly is None
    assert plan.held_back == []
    assert plan.mismatches == []
    assert plan.rejected == Counter()

    stats = rows_to_statistics(plan.rows, [segment])
    assert len(stats) == 178
    starts = [s["start"] for s in stats]
    assert starts[0] == datetime(2026, 11, 15, 23, tzinfo=UTC)
    assert all(b - a == HOUR for a, b in itertools.pairwise(starts))
    changes = _changes({s["start"]: s["sum"] for s in stats})
    for row in rows[1:]:
        assert changes[hour_start(row.date)] == row.consumption / 1000
    assert stats[-1]["sum"] == sum(r.consumption for r in rows[1:]) / 1000


# --- Robustness ----------------------------------------------------------------


def test_rows_imported_twice_give_identical_statistics(
    rows: list[ConsumptionRow], segment: MeterSegment
) -> None:
    once = _plan(rows, [segment])
    filtered = filter_rows(rows + rows, location_id=LOCATION_ID, now=NOW)
    assert filtered.rejected == Counter({RejectReason.DUPLICATE: 178})
    twice = check_rows(filtered.rows, segments=[segment])
    assert rows_to_statistics(twice.rows, [segment]) == rows_to_statistics(
        once.rows, [segment]
    )


def test_shuffled_rows_give_identical_statistics(
    rows: list[ConsumptionRow], segment: MeterSegment
) -> None:
    shuffled = rows.copy()
    random.Random(20261123).shuffle(shuffled)
    assert shuffled != rows
    expected = rows_to_statistics(_plan(rows, [segment]).rows, [segment])
    plan = _plan(shuffled, [segment])
    assert plan.anomaly is None
    assert rows_to_statistics(plan.rows, [segment]) == expected


def test_gap_filled_later_gives_correct_hours(
    rows: list[ConsumptionRow], segment: MeterSegment
) -> None:
    gap = rows[50:60]
    without_gap = rows[:50] + rows[60:]
    first = _plan(without_gap, [segment])
    known = _sums(first.rows, [segment])

    # While the gap is open, its energy shows up in the first hour after it.
    after_gap = hour_start(rows[60].date)
    assert _changes(known)[after_gap] == sum(r.consumption for r in rows[50:61]) / 1000

    fill = _plan(gap, [segment], known)
    assert fill.anomaly is None
    assert fill.mismatches == []
    assert fill.rows == gap
    merged = known | _sums(fill.rows, [segment])
    assert merged == _sums(rows, [segment])


def test_late_older_rows_are_checked_against_neighbours_not_newest(
    rows: list[ConsumptionRow], segment: MeterSegment
) -> None:
    """§3.4: the newer half of an outage can arrive first."""
    newer, older = rows[100:], rows[:100]
    known = _sums(_plan(newer, [segment]).rows, [segment])
    plan = _plan(older, [segment], known)
    assert plan.anomaly is None
    assert plan.mismatches == []
    assert plan.rows == older


def test_single_late_row_between_known_neighbours(
    rows: list[ConsumptionRow], segment: MeterSegment
) -> None:
    late = rows[80]
    known = _sums(rows[:80] + rows[81:], [segment])
    plan = _plan([late], [segment], known)
    assert plan.anomaly is None
    assert plan.mismatches == []
    assert plan.rows == [late]


def test_corrected_row_with_newer_modified_at_wins(rows: list[ConsumptionRow]) -> None:
    original = rows[10]
    later = original.modified_at + HOUR
    corrected = replace(
        original, reading_total=original.reading_total + 1000, modified_at=later
    )
    for batch in ([original, corrected], [corrected, original]):
        result = filter_rows(batch, location_id=LOCATION_ID, now=NOW)
        assert result.rows == [corrected]
        assert result.rejected == Counter({RejectReason.DUPLICATE: 1})


def test_corrected_row_updates_statistic(
    rows: list[ConsumptionRow], segment: MeterSegment
) -> None:
    known = _sums(rows, [segment])
    original = rows[10]
    corrected = replace(
        original,
        reading_total=original.reading_total + 500,
        modified_at=original.modified_at + HOUR,
    )
    plan = _plan([corrected], [segment], known)
    assert plan.anomaly is None
    stat = rows_to_statistics(plan.rows, [segment])[0]
    assert stat["start"] == hour_start(original.date)
    assert stat["sum"] == known[hour_start(original.date)] + 0.5


def test_null_modified_at_loses_and_tie_keeps_last(rows: list[ConsumptionRow]) -> None:
    row = rows[10]
    undated = replace(row, modified_at=None, reading_total=1.0)
    result = filter_rows([row, undated], location_id=LOCATION_ID, now=NOW)
    assert result.rows == [row]

    twin = replace(row, reading_total=row.reading_total + 1000)
    result = filter_rows([row, twin], location_id=LOCATION_ID, now=NOW)
    assert result.rows == [twin]

    both_undated = [replace(row, modified_at=None), replace(twin, modified_at=None)]
    result = filter_rows(both_undated, location_id=LOCATION_ID, now=NOW)
    assert result.rows == [both_undated[1]]


def test_estimated_and_null_reading_rows_are_ignored(
    rows: list[ConsumptionRow],
) -> None:
    estimated = replace(rows[0], status="estimated")
    no_reading = replace(rows[1], reading_total=None)
    result = filter_rows(
        [estimated, no_reading, rows[2]], location_id=LOCATION_ID, now=NOW
    )
    assert result.rows == [rows[2]]
    assert result.rejected == Counter(
        {RejectReason.NOT_READ: 1, RejectReason.NO_READING: 1}
    )


def test_off_hour_future_and_wrong_location_are_ignored_and_counted(
    rows: list[ConsumptionRow],
) -> None:
    on_hour = rows[-1]
    batch = [
        replace(rows[0], date=rows[0].date + timedelta(minutes=30)),
        replace(rows[1], date=rows[1].date + timedelta(seconds=1)),
        replace(rows[2], date=rows[2].date + timedelta(microseconds=1)),
        replace(rows[3], location_id=1002),
        replace(on_hour, date=NOW + 2 * HOUR),
        replace(on_hour, date=datetime(2026, 11, 23, 12, tzinfo=UTC)),
        on_hour,
    ]
    now = datetime(2026, 11, 23, 12, tzinfo=UTC) - FUTURE_TOLERANCE
    result = filter_rows(batch, location_id=LOCATION_ID, now=now)
    assert result.rows == [on_hour, batch[5]]  # exactly at the tolerance is kept
    assert result.rejected == Counter(
        {
            RejectReason.OFF_HOUR: 3,
            RejectReason.WRONG_LOCATION: 1,
            RejectReason.FUTURE: 1,
        }
    )


def test_rejections_are_logged_at_debug(
    rows: list[ConsumptionRow], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    filter_rows(
        [replace(rows[0], status="estimated")], location_id=LOCATION_ID, now=NOW
    )
    assert [r.levelno for r in caplog.records] == [logging.DEBUG]
    assert RejectReason.NOT_READ in caplog.text


def test_rows_before_first_segment_are_rejected(rows: list[ConsumptionRow]) -> None:
    segment = initial_segment(rows[10])
    plan = _plan(rows, [segment], {hour_start(rows[0].date): -5.0})
    assert plan.rejected == Counter({RejectReason.BEFORE_FIRST_SEGMENT: 10})
    assert plan.rows == rows[10:]
    assert plan.anomaly is None


def test_mismatch_is_logged_and_reading_still_used(
    rows: list[ConsumptionRow],
    segment: MeterSegment,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bad = replace(rows[20], consumption=rows[20].consumption + 3000)
    batch = [*rows[:20], bad, *rows[21:]]
    plan = _plan(batch, [segment])
    assert plan.mismatches == [bad.date]
    assert bad in plan.rows
    assert plan.anomaly is None
    assert rows_to_statistics(plan.rows, [segment]) == rows_to_statistics(
        rows, [segment]
    )
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert bad.date.isoformat() in warnings[0].getMessage()


def test_mismatch_checked_against_already_imported_hour(
    rows: list[ConsumptionRow], segment: MeterSegment
) -> None:
    known = _sums(rows[:-1], [segment])
    newest = rows[-1]
    assert _plan([newest], [segment], known).mismatches == []
    bad = replace(newest, consumption=newest.consumption + 1000)
    assert _plan([bad], [segment], known).mismatches == [bad.date]


def test_newest_row_without_consumption_yet_is_logged_at_debug(
    rows: list[ConsumptionRow],
    segment: MeterSegment,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The provider publishes the newest row with consumption 0, fills it in later."""
    caplog.set_level(logging.DEBUG)
    known = _sums(rows[:-1], [segment])
    unfilled = replace(rows[-1], consumption=0)
    plan = _plan([unfilled], [segment], known)
    assert plan.mismatches == [unfilled.date]
    assert plan.rows == [unfilled]
    assert rows_to_statistics(plan.rows, [segment]) == rows_to_statistics(
        [rows[-1]], [segment]
    )
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert "not filled in yet" in caplog.text


@pytest.mark.parametrize("newest", [True, False])
def test_other_mismatches_still_warn(
    rows: list[ConsumptionRow],
    segment: MeterSegment,
    caplog: pytest.LogCaptureFixture,
    newest: bool,
) -> None:
    """Consumption 0 on an older row, or a wrong non-zero value on the newest, warns."""
    known = _sums(rows, [segment])
    if newest:
        bad = replace(rows[-1], consumption=rows[-1].consumption + 1000)
    else:
        bad = replace(rows[20], consumption=0)
    assert _plan([bad], [segment], known).mismatches == [bad.date]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert bad.date.isoformat() in warnings[0].getMessage()


def test_hour_energy_is_the_sum_change_of_the_hour(
    rows: list[ConsumptionRow], segment: MeterSegment
) -> None:
    sums = _sums(rows, [segment])
    for row in rows[1:]:
        assert hour_energy(row.date, sums, [segment]) == row.consumption / 1000


def test_hour_energy_unknown_without_both_hours_or_across_a_meter_change(
    rows: list[ConsumptionRow], segment: MeterSegment
) -> None:
    sums = _sums(rows, [segment])
    newest = rows[-1].date
    assert hour_energy(rows[0].date, sums, [segment]) is None  # no hour before
    assert hour_energy(newest + HOUR, sums, [segment]) is None  # hour not imported
    without_previous = {k: v for k, v in sums.items() if k != hour_start(newest) - HOUR}
    assert hour_energy(newest, without_previous, [segment]) is None
    second = MeterSegment(newest, "TEST00000002", segment.offset_kwh)
    assert hour_energy(newest, sums, [segment, second]) is None


# --- Heat cost (§5.8) ---------------------------------------------------------------


def _price(iso: str, value: float) -> PricePeriod:
    return PricePeriod(datetime.fromisoformat(iso), value)


def test_price_for_uses_the_period_in_force_and_the_first_before_it() -> None:
    prices = [_price("2026-11-20T12:00:00Z", 100.0), _price("2026-11-22T00:00Z", 120.0)]
    at = datetime.fromisoformat
    assert price_for(at("2026-11-01T00:00:00Z"), prices) == 100.0  # before any
    assert price_for(at("2026-11-20T12:00:00Z"), prices) == 100.0
    assert price_for(at("2026-11-21T23:00:00Z"), prices) == 100.0
    assert price_for(at("2026-11-22T00:00:00Z"), prices) == 120.0
    assert price_for(at("2026-11-22T00:00:00Z"), list(reversed(prices))) == 120.0
    with pytest.raises(ValueError, match="price"):
        price_for(at("2026-11-22T00:00:00Z"), [])


def test_with_price_replaces_the_same_hour_and_drops_later_ones() -> None:
    first = _price("2026-11-20T12:00:00Z", 100.0)
    later = _price("2026-11-22T00:00:00Z", 120.0)
    assert with_price([first], later.valid_from, 120.0) == [first, later]
    assert with_price([first, later], later.valid_from, 130.0) == [
        first,
        _price("2026-11-22T00:00:00Z", 130.0),
    ]
    assert with_price([first, later], first.valid_from, 90.0) == [
        _price("2026-11-20T12:00:00Z", 90.0)
    ]


def test_cost_is_each_hours_energy_times_its_price(
    rows: list[ConsumptionRow], segment: MeterSegment
) -> None:
    energy = _sums(rows, [segment])
    change_at = hour_start(rows[100].date)
    prices = [PricePeriod(change_at, 200.0), _price("2026-11-01T00:00:00Z", 100.0)]
    costs = cost_statistics(energy, prices, previous=None)

    assert [c["start"] for c in costs] == sorted(energy)
    assert costs[0]["sum"] == 0.0  # baseline, like the energy statistic
    by_start = {c["start"]: c["sum"] for c in costs}
    for before, row in itertools.pairwise(rows):
        start = hour_start(row.date)
        price = 200.0 if start >= change_at else 100.0
        change = by_start[start] - by_start[hour_start(before.date)]
        assert change == pytest.approx(row.consumption / 1000 * price / 1000)


def test_cost_continues_from_a_previous_hour(
    rows: list[ConsumptionRow], segment: MeterSegment
) -> None:
    energy = _sums(rows, [segment])
    prices = [_price("2026-11-01T00:00:00Z", 95.5)]
    full = cost_statistics(energy, prices, previous=None)
    previous = full[99]
    tail = cost_statistics(
        energy, prices, previous=(previous["start"], previous["sum"])
    )
    assert tail == full[100:]


def test_cost_of_a_gap_is_priced_at_the_hour_after_it(
    rows: list[ConsumptionRow], segment: MeterSegment
) -> None:
    energy = _sums(rows[:50] + rows[60:], [segment])
    after_gap = hour_start(rows[60].date)
    prices = [_price("2026-11-01T00:00:00Z", 100.0), PricePeriod(after_gap, 300.0)]
    by_start = {
        c["start"]: c["sum"] for c in cost_statistics(energy, prices, previous=None)
    }
    gap_energy = sum(r.consumption for r in rows[50:61]) / 1000
    change = by_start[after_gap] - by_start[hour_start(rows[49].date)]
    assert change == pytest.approx(gap_energy * 300.0 / 1000)


def test_no_mismatch_check_across_a_gap_or_segment_boundary(
    rows: list[ConsumptionRow], segment: MeterSegment
) -> None:
    across_gap = [rows[0], replace(rows[2], consumption=99000)]
    assert _plan(across_gap, [segment]).mismatches == []

    second = MeterSegment(rows[1].date, SERIAL, segment.offset_kwh)
    across_boundary = [rows[0], replace(rows[1], consumption=99000)]
    assert _plan(across_boundary, [segment, second]).mismatches == []


# --- Meter change (§4.4) ------------------------------------------------------------


def _reset_from(rows: list[ConsumptionRow], index: int) -> list[ConsumptionRow]:
    """The meter is replaced: from `index` on, readings restart near zero."""
    drop = rows[index].reading_total - 5000
    return rows[:index] + [
        replace(r, reading_total=r.reading_total - drop) for r in rows[index:]
    ]


def _auto_import(
    batch: list[ConsumptionRow],
    segments: list[MeterSegment],
    known: dict[datetime, float],
) -> ImportPlan:
    """What the coordinator does (§4.4): add a segment per confirmed change, recheck."""
    while True:
        plan = _plan(batch, segments, known)
        known |= _sums(plan.rows, segments)
        if plan.anomaly is None or not plan.anomaly.confirmed:
            return plan
        segments.append(segment_after_anomaly(plan.anomaly))
        batch = plan.held_back


def test_reading_drop_lasting_three_hours_is_a_confirmed_change(
    rows: list[ConsumptionRow], segment: MeterSegment
) -> None:
    batch = _reset_from(rows, 120)
    plan = _plan(batch, [segment])
    assert plan.rows == batch[:120]
    assert plan.held_back == batch[120:]
    assert plan.anomaly == MeterAnomaly(
        kind=AnomalyKind.READING_DECREASED,
        date=rows[120].date,
        confirmed=True,
        previous_sum_kwh=(rows[119].reading_total - rows[0].reading_total) / 1000,
        sum_kwh=5.0 + segment.offset_kwh,
        reading_kwh=5.0,
        serial_number=SERIAL,
    )
    # Nothing lower than an earlier hour is written.
    sums = [s["sum"] for s in rows_to_statistics(plan.rows, [segment])]
    assert sums == sorted(sums)


@pytest.mark.parametrize(
    ("low_hours", "confirmed"), [(1, False), (2, False), (3, True)]
)
def test_reading_drop_is_confirmed_after_three_hours(
    rows: list[ConsumptionRow],
    segment: MeterSegment,
    low_hours: int,
    confirmed: bool,
) -> None:
    batch = _reset_from(rows, 120)[: 120 + low_hours]
    plan = _plan(batch, [segment])
    assert plan.anomaly is not None
    assert plan.anomaly.confirmed is confirmed
    assert plan.rows == batch[:120]
    assert plan.held_back == batch[120:]


def test_unconfirmed_drop_is_confirmed_by_a_later_fetch(
    rows: list[ConsumptionRow], segment: MeterSegment
) -> None:
    """While unconfirmed, the coordinator re-fetches from the first low hour (§4.4)."""
    reset = _reset_from(rows, 120)
    first = _plan(reset[:121], [segment])
    assert first.anomaly is not None
    assert not first.anomaly.confirmed
    with pytest.raises(ValueError, match="confirmed"):
        segment_after_anomaly(first.anomaly)
    known = _sums(first.rows, [segment])

    refetch = reset[120:124]
    second = _plan(refetch, [segment], known)
    assert second.anomaly is not None
    assert second.anomaly.confirmed
    assert second.anomaly.date == rows[120].date


def test_newest_row_below_imported_hours_waits(
    rows: list[ConsumptionRow], segment: MeterSegment
) -> None:
    known = _sums(rows[:-1], [segment])
    newest = replace(rows[-1], reading_total=rows[0].reading_total)
    plan = _plan([newest], [segment], known)
    assert plan.rows == []
    assert plan.held_back == [newest]
    assert plan.anomaly is not None
    assert plan.anomaly.kind is AnomalyKind.READING_DECREASED
    assert not plan.anomaly.confirmed
    assert plan.anomaly.previous_sum_kwh == known[hour_start(rows[-2].date)]


def test_short_reading_dip_is_skipped_as_a_glitch(
    rows: list[ConsumptionRow],
    segment: MeterSegment,
    caplog: pytest.LogCaptureFixture,
) -> None:
    low = rows[0].reading_total
    dip = [replace(r, reading_total=low) for r in rows[80:82]]
    batch = [*rows[:80], *dip, *rows[82:]]
    plan = _plan(batch, [segment])
    assert plan.anomaly is None
    assert plan.held_back == []
    assert plan.rows == rows[:80] + rows[82:]
    assert plan.rejected == Counter({RejectReason.READING_GLITCH: 2})
    assert sum(r.levelno == logging.WARNING for r in caplog.records) == 2
    sums = [s["sum"] for s in rows_to_statistics(plan.rows, [segment])]
    assert sums == sorted(sums)


def test_late_low_row_between_imported_hours_is_a_glitch(
    rows: list[ConsumptionRow], segment: MeterSegment
) -> None:
    known = _sums(rows[:80] + rows[81:], [segment])
    late = replace(rows[80], reading_total=rows[0].reading_total)
    plan = _plan([late], [segment], known)
    assert plan.anomaly is None
    assert plan.rows == []
    assert plan.rejected == Counter({RejectReason.READING_GLITCH: 1})

    # An imported hour inside the dip stays as it is; only the new row is skipped.
    known[hour_start(rows[81].date)] = 0.0
    plan = _plan([late], [segment], known)
    assert plan.anomaly is None
    assert plan.rejected == Counter({RejectReason.READING_GLITCH: 1})


def test_change_after_a_drop_continues_from_the_highest_sum(
    rows: list[ConsumptionRow], segment: MeterSegment
) -> None:
    plan = _plan(_reset_from(rows, 120), [segment])
    assert plan.anomaly is not None
    new_segment = segment_after_anomaly(plan.anomaly)
    assert new_segment.offset_kwh == plan.anomaly.previous_sum_kwh - 5.0


def test_late_row_above_imported_later_hour_is_skipped(
    rows: list[ConsumptionRow],
    segment: MeterSegment,
    caplog: pytest.LogCaptureFixture,
) -> None:
    known = _sums(rows[:50] + rows[51:], [segment])
    too_high = replace(rows[50], reading_total=rows[60].reading_total)
    later = rows[52]
    plan = _plan([too_high, later], [segment], known)
    assert plan.anomaly is None
    assert plan.rows == [later]
    assert plan.rejected == Counter({RejectReason.ABOVE_LATER_HOUR: 1})
    assert too_high.date.isoformat() in caplog.text


def test_dip_in_imported_hours_does_not_trigger_a_change(
    rows: list[ConsumptionRow], segment: MeterSegment
) -> None:
    """Only new rows trigger the checks; imported hours are never rewritten."""
    known = _sums(rows[:-1], [segment])
    known[hour_start(rows[-3].date)] = 0.0
    plan = _plan([rows[-1]], [segment], known)
    assert plan.anomaly is None
    assert plan.rows == [rows[-1]]


def test_serial_change_is_a_confirmed_change_at_once(
    rows: list[ConsumptionRow], segment: MeterSegment
) -> None:
    batch = rows[:30] + [replace(r, serial_number="NEW0001") for r in rows[30:]]
    plan = _plan(batch, [segment])
    assert plan.rows == batch[:30]
    assert plan.held_back == batch[30:]
    assert plan.anomaly is not None
    assert plan.anomaly.kind is AnomalyKind.SERIAL_CHANGED
    assert plan.anomaly.confirmed
    assert plan.anomaly.date == rows[30].date
    assert plan.anomaly.serial_number == "NEW0001"

    segments = [segment]
    resumed = _auto_import(batch, segments, {})
    assert resumed.anomaly is None
    assert segments[1] == MeterSegment(rows[30].date, "NEW0001", segment.offset_kwh)


def test_empty_serial_never_counts_as_a_change(
    rows: list[ConsumptionRow], segment: MeterSegment
) -> None:
    unknown_row = [*rows[:30], replace(rows[30], serial_number=""), *rows[31:]]
    assert _plan(unknown_row, [segment]).anomaly is None

    unknown_segment = replace(segment, serial_number="")
    assert _plan(rows, [unknown_segment]).anomaly is None


def test_meter_change_continues_and_late_old_rows_keep_old_offset(
    rows: list[ConsumptionRow], segment: MeterSegment
) -> None:
    batch = _reset_from(rows, 120)
    late_old = batch.pop(100)  # arrives after the change was handled
    segments = [segment]
    known: dict[datetime, float] = {}

    plan = _auto_import(batch, segments, known)
    assert plan.anomaly is None
    assert len(segments) == 2
    assert segments[1].start == rows[120].date
    assert len(known) == len(rows) - 1

    late = _plan([late_old], segments, known)
    assert late.anomaly is None
    assert late.mismatches == []
    known |= _sums(late.rows, segments)

    changes = _changes(known)
    assert changes[hour_start(rows[120].date)] == 0.0  # the change hour
    for row in rows[1:]:
        if row.date != rows[120].date:
            assert changes[hour_start(row.date)] == row.consumption / 1000
    sums = [known[k] for k in sorted(known)]
    assert sums == sorted(sums)


def test_serial_change_on_first_row_continues_from_own_sum(
    rows: list[ConsumptionRow], segment: MeterSegment
) -> None:
    changed = replace(rows[0], serial_number="NEW0001")
    plan = _plan([changed], [segment])
    assert plan.anomaly is not None
    assert plan.anomaly.previous_sum_kwh is None
    assert plan.anomaly.kind is AnomalyKind.SERIAL_CHANGED
    new_segment = segment_after_anomaly(plan.anomaly)
    assert new_segment.offset_kwh == segment.offset_kwh
    assert new_segment.serial_number == "NEW0001"


# --- Time ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "first_date",
    [
        datetime(2026, 3, 28, 22, tzinfo=UTC),  # EET -> EEST on 29 March 01:00 UTC
        datetime(2026, 10, 24, 22, tzinfo=UTC),  # EEST -> EET on 25 October 01:00 UTC
    ],
)
def test_dst_change_gives_continuous_utc_hours(first_date: datetime) -> None:
    rows = _synthetic(first_date, 8)
    segment = initial_segment(rows[0])
    now = first_date + timedelta(days=1)
    filtered = filter_rows(rows, location_id=LOCATION_ID, now=now)
    plan = check_rows(filtered.rows, segments=[segment])
    stats = rows_to_statistics(plan.rows, [segment])
    starts = [s["start"] for s in stats]
    assert len(starts) == len(set(starts)) == 8
    assert all(b - a == HOUR for a, b in itertools.pairwise(starts))
    assert [s["sum"] for s in stats] == [float(i) for i in range(8)]


# --- Programming errors ------------------------------------------------------------


def test_check_rows_requires_a_segment(rows: list[ConsumptionRow]) -> None:
    with pytest.raises(ValueError, match="segment"):
        check_rows(rows, segments=[])


def test_conversion_refuses_rows_without_segment_or_reading(
    rows: list[ConsumptionRow],
) -> None:
    later_segment = initial_segment(rows[5])
    with pytest.raises(ValueError, match="no meter segment"):
        rows_to_statistics(rows[:6], [later_segment])
    with pytest.raises(ValueError, match="no reading_total"):
        row_to_statistic(replace(rows[0], reading_total=None), later_segment)
