"""Turning API rows into Home Assistant statistics (docs/DESIGN.md §4).

Most functions here are pure: no `hass`, no I/O. They validate rows (§4.3), detect
meter changes against meter segments (§4.4) and convert rows to `StatisticData` (§4.2).
The `async_*` functions at the end are the only ones that talk to the recorder.

Two rules matter more than anything else in this file:

- statistic `start` = row `date` - 1 hour, because `date` is the END of the hour (§3.1);
- `sum` = `reading_total` / 1000 + the row's segment offset, where the first segment's
  offset makes the oldest imported hour's sum 0 (§4.2).
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
import logging
import math

from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.components.recorder.tasks import SynchronizeTask
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.recorder import get_instance
from homeassistant.util.unit_conversion import EnergyConverter

from .const import DECREASE_CONFIRM_HOURS, DOMAIN, ROW_DATE_TO_HOUR_START
from .models import STATUS_READ, ConsumptionRow

_LOGGER = logging.getLogger(__name__)

FUTURE_TOLERANCE = timedelta(minutes=5)
"""Rows dated further than this ahead of now are rejected (§4.3)."""

_SUM_TOLERANCE_KWH = 1e-6
"""Float slack when comparing sums; the meter itself counts in whole kWh (§3.2)."""

_OLDEST = datetime.min.replace(tzinfo=UTC)

WRITE_CHECKS = 3
"""How often to wait for the recorder and read back before a write counts as failed.

More than one, because the recorder re-queues an import after a temporary database
error, behind the synchronize task already waiting (§5.2)."""


class RejectReason(StrEnum):
    """Why a row was not imported. Counted in diagnostics."""

    WRONG_LOCATION = "wrong_location"
    NOT_READ = "not_read"
    NO_READING = "no_reading"
    OFF_HOUR = "off_hour"
    FUTURE = "future"
    DUPLICATE = "duplicate"
    BEFORE_FIRST_SEGMENT = "before_first_segment"
    READING_GLITCH = "reading_glitch"
    """The reading dipped below an earlier hour and came back: a bad row (§4.4)."""
    ABOVE_LATER_HOUR = "above_later_hour"
    """A late row would be higher than an already-imported later hour (§4.4)."""


class AnomalyKind(StrEnum):
    """What looked like a meter replacement or reset (§4.4)."""

    READING_DECREASED = "reading_decreased"
    SERIAL_CHANGED = "serial_changed"


@dataclass(frozen=True, slots=True)
class MeterSegment:
    """A stretch of hours that share one sum offset (§4.4).

    `start` is the row `date` (end of hour) of the segment's first row. A row belongs to
    the last segment whose `start` is not after the row's `date`.
    """

    start: datetime
    serial_number: str
    offset_kwh: float


@dataclass(frozen=True, slots=True)
class MeterAnomaly:
    """The first new hour, in `date` order, that cannot be imported as is (§4.4).

    `date` is the row `date` of that hour; nothing at or after it is imported under the
    current segments. `confirmed` is True for a serial change, and for a reading drop
    once it has lasted `DECREASE_CONFIRM_HOURS`; the coordinator then adds
    `segment_after_anomaly(anomaly)` and checks again. While False, the rows wait.

    `previous_sum_kwh` is the highest sum before it (None if there is none).
    `sum_kwh` and `reading_kwh` are the hour's sum under its current segment and its raw
    meter reading.
    """

    kind: AnomalyKind
    date: datetime
    confirmed: bool
    previous_sum_kwh: float | None
    sum_kwh: float
    reading_kwh: float
    serial_number: str


@dataclass(slots=True)
class FilterResult:
    """Rows that passed the per-row checks of §4.3, deduplicated, sorted by `date`."""

    rows: list[ConsumptionRow]
    rejected: Counter[RejectReason] = field(default_factory=Counter)


@dataclass(slots=True)
class ImportPlan:
    """What to write after checking rows against segments and imported hours."""

    rows: list[ConsumptionRow]
    """Rows to convert and write, sorted by `date`."""
    held_back: list[ConsumptionRow] = field(default_factory=list)
    """Rows at or after `anomaly`, not importable under the current segments."""
    rejected: Counter[RejectReason] = field(default_factory=Counter)
    mismatches: list[datetime] = field(default_factory=list)
    """Row dates whose sum change differs from `consumption` (imported anyway)."""
    anomaly: MeterAnomaly | None = None


def hour_start(row_date: datetime) -> datetime:
    """The statistic `start` for a row `date`: one hour earlier (§3.1)."""
    return row_date + ROW_DATE_TO_HOUR_START


def filter_rows(
    rows: Iterable[ConsumptionRow], *, location_id: int, now: datetime
) -> FilterResult:
    """Apply the per-row checks of §4.3 and deduplicate by `date`.

    `now` must be timezone-aware. For several rows with the same `date`, the one with
    the latest `modified_at` wins; a null `modified_at` counts as oldest, and on a tie
    the row that came later in `rows` wins.
    """
    rejected: Counter[RejectReason] = Counter()
    latest: dict[datetime, ConsumptionRow] = {}
    for row in rows:
        reason = _reject_reason(row, location_id=location_id, now=now)
        if reason is not None:
            rejected[reason] += 1
            _LOGGER.debug("Skipping row dated %s: %s", row.date.isoformat(), reason)
            continue
        current = latest.get(row.date)
        if current is None:
            latest[row.date] = row
            continue
        rejected[RejectReason.DUPLICATE] += 1
        if _modified_key(row) >= _modified_key(current):
            latest[row.date] = row
    return FilterResult(rows=sorted(latest.values(), key=_by_date), rejected=rejected)


def check_rows(
    rows: Sequence[ConsumptionRow],
    *,
    segments: Sequence[MeterSegment],
    known_sums: Mapping[datetime, float] | None = None,
    confirm_hours: int = DECREASE_CONFIRM_HOURS,
) -> ImportPlan:
    """Check filtered rows for continuity and meter changes (§4.3, §4.4).

    `known_sums` maps statistic `start` (as the recorder returns it: row `date` - 1 h)
    to the `sum` already imported for that hour. Pass the hours around the batch so
    late rows are compared with their neighbours in `date` order. A row in `rows`
    replaces a known hour with the same start. Known hours never trigger a check.

    Walking all hours in `date` order:

    - a late row above an already-imported later hour is rejected;
    - a row whose serial differs from its segment's is a confirmed anomaly;
    - a row below the highest earlier sum starts a drop. If a later hour comes back up,
      the low rows are rejected as a glitch. If the drop lasts `confirm_hours` hours it
      is a confirmed anomaly; otherwise it is an unconfirmed one.

    Rows before the anomaly are importable; rows at or after it are held back.
    """
    if not segments:
        raise ValueError("at least one meter segment is required")
    ordered_segments = sorted(segments, key=lambda s: s.start)
    plan = ImportPlan(rows=[])
    timeline = _build_timeline(rows, ordered_segments, known_sums or {}, plan)
    _reject_rows_above_later_hours(timeline, plan)

    starts = sorted(timeline)
    highest: float | None = None
    previous: tuple[datetime, _Hour] | None = None
    index = 0
    while index < len(starts):
        start = starts[index]
        hour = timeline[start]
        row = hour.row
        if row is not None:
            anomaly, glitch_end = _check_new_hour(
                starts, timeline, index, highest, confirm_hours
            )
            if glitch_end is not None:
                _reject_glitch(starts[index:glitch_end], timeline, plan)
                index = glitch_end
                continue
            if anomaly is not None:
                plan.anomaly = anomaly
                plan.held_back = [
                    h.row for s in starts[index:] if (h := timeline[s]).row is not None
                ]
                break
            plan.rows.append(row)
            if _is_mismatch(start, hour, previous, newest=start == starts[-1]):
                plan.mismatches.append(row.date)
        highest = hour.sum_kwh if highest is None else max(highest, hour.sum_kwh)
        previous = (start, hour)
        index += 1
    return plan


def row_to_statistic(row: ConsumptionRow, segment: MeterSegment) -> StatisticData:
    """Convert one validated row to an hourly statistic (§4.2)."""
    reading = _reading_kwh(row)
    return StatisticData(
        start=hour_start(row.date),
        state=reading,
        sum=reading + segment.offset_kwh,
    )


def rows_to_statistics(
    rows: Iterable[ConsumptionRow], segments: Sequence[MeterSegment]
) -> list[StatisticData]:
    """Convert importable rows, each with its own segment's offset, sorted by start."""
    ordered_segments = sorted(segments, key=lambda s: s.start)
    statistics = []
    for row in sorted(rows, key=_by_date):
        segment = _segment_for(ordered_segments, row.date)
        if segment is None:
            raise ValueError(f"row dated {row.date.isoformat()} has no meter segment")
        statistics.append(row_to_statistic(row, segment))
    return statistics


def hour_energy(
    row_date: datetime,
    sums: Mapping[datetime, float],
    segments: Sequence[MeterSegment],
) -> float | None:
    """Energy of the hour ending `row_date`, as the Energy dashboard shows it (§5.4).

    `sums` maps statistic start to imported sum. None if that hour or the one before
    it is not imported, or if a meter change lies between them.
    """
    start = hour_start(row_date)
    before = start - timedelta(hours=1)
    if start not in sums or before not in sums:
        return None
    ordered_segments = sorted(segments, key=lambda s: s.start)
    if _segment_for(ordered_segments, row_date) != _segment_for(
        ordered_segments, row_date - timedelta(hours=1)
    ):
        return None
    return round(sums[start] - sums[before], 3)


@dataclass(frozen=True, slots=True)
class PricePeriod:
    """A heat price and the first hour (statistic start) it applies to (§5.8)."""

    valid_from: datetime
    price_per_mwh: float


def price_for(start: datetime, prices: Sequence[PricePeriod]) -> float:
    """The price of the hour starting at `start`.

    The period that began last at or before `start`; hours before the first period use
    the first price, so history imported before any price was set is priced too.
    """
    if not prices:
        raise ValueError("at least one price is required")
    ordered = sorted(prices, key=lambda p: p.valid_from)
    price = ordered[0].price_per_mwh
    for period in ordered:
        if period.valid_from > start:
            break
        price = period.price_per_mwh
    return price


def with_price(
    prices: Sequence[PricePeriod], valid_from: datetime, price_per_mwh: float
) -> list[PricePeriod]:
    """Prices after setting a new one from `valid_from` on.

    Replaces a period starting at the same hour and drops any that would start later.
    """
    kept = [p for p in prices if p.valid_from < valid_from]
    return [*kept, PricePeriod(valid_from, price_per_mwh)]


def cost_statistics(
    energy_sums: Mapping[datetime, float],
    prices: Sequence[PricePeriod],
    *,
    previous: tuple[datetime, float] | None,
) -> list[StatisticData]:
    """Cost statistics for the energy hours after `previous` (§5.8).

    `energy_sums` maps statistic start to the energy statistic's sum (kWh).
    `previous` is (start, cost sum) of the last hour that is kept as it is; its start
    must be in `energy_sums`. With None, every hour is computed and the oldest one is
    the baseline with cost 0, like the energy statistic (§4.2). Each hour costs its sum
    change times its own price, so a gap's energy is priced at the hour after it.
    """
    if previous is None:
        previous_energy: float | None = None
        cost = 0.0
        starts = sorted(energy_sums)
    else:
        previous_energy = energy_sums[previous[0]]
        cost = previous[1]
        starts = sorted(s for s in energy_sums if s > previous[0])
    statistics = []
    for start in starts:
        energy = energy_sums[start]
        if previous_energy is not None:
            cost += (energy - previous_energy) * price_for(start, prices) / 1000
        statistics.append(StatisticData(start=start, sum=round(cost, 6)))
        previous_energy = energy
    return statistics


def initial_segment(row: ConsumptionRow) -> MeterSegment:
    """The first segment: the oldest imported row becomes the baseline with sum 0."""
    return MeterSegment(
        start=row.date,
        serial_number=row.serial_number,
        offset_kwh=-_reading_kwh(row),
    )


def segment_from_existing_hour(
    start: datetime, state_kwh: float, sum_kwh: float
) -> MeterSegment:
    """The first segment when the statistic already has hours (§5.2).

    `start`, `state_kwh` and `sum_kwh` describe the newest existing hour. New rows get
    the same offset it has, so they line up with what is already there. The serial is
    unknown until the first row arrives (see `with_serial`).
    """
    return MeterSegment(
        start=start - ROW_DATE_TO_HOUR_START,
        serial_number="",
        offset_kwh=sum_kwh - state_kwh,
    )


def with_serial(
    segments: Sequence[MeterSegment], rows: Iterable[ConsumptionRow]
) -> list[MeterSegment]:
    """Fill in an unknown segment serial from the first of its rows that has one."""
    ordered = sorted(segments, key=lambda s: s.start)
    filled = list(ordered)
    for row in sorted(rows, key=_by_date):
        segment = _segment_for(filled, row.date)
        if segment is None or segment.serial_number or not row.serial_number:
            continue
        index = filled.index(segment)
        filled[index] = MeterSegment(
            segment.start, row.serial_number, segment.offset_kwh
        )
    return filled


# --- Recorder ------------------------------------------------------------------------


def statistic_id(location_id: int) -> str:
    """The external statistic id for a location (§4.1)."""
    return f"{DOMAIN}:heat_energy_{location_id}"


def statistic_metadata(location_id: int, location_name: str) -> StatisticMetaData:
    """Metadata of the heat energy statistic (§4.1)."""
    return StatisticMetaData(
        statistic_id=statistic_id(location_id),
        source=DOMAIN,
        name=f"{location_name} heat energy",
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        unit_class=EnergyConverter.UNIT_CLASS,
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
    )


def cost_statistic_id(location_id: int) -> str:
    """The external statistic id of a location's heat cost (§5.8)."""
    return f"{DOMAIN}:heat_cost_{location_id}"


def cost_statistic_metadata(
    location_id: int, location_name: str, currency: str
) -> StatisticMetaData:
    """Metadata of the heat cost statistic (§5.8). Money has no unit class."""
    return StatisticMetaData(
        statistic_id=cost_statistic_id(location_id),
        source=DOMAIN,
        name=f"{location_name} heat cost",
        unit_of_measurement=currency,
        unit_class=None,
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
    )


async def async_get_sums(
    hass: HomeAssistant, stat_id: str, start: datetime
) -> dict[datetime, float]:
    """Statistic start -> sum for every imported hour from `start` on."""
    result = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        None,
        {stat_id},
        "hour",
        None,
        {"sum"},
    )
    return {
        datetime.fromtimestamp(row["start"], UTC): row["sum"]
        for row in result.get(stat_id, [])
        if row.get("sum") is not None
    }


async def async_get_newest_hour(
    hass: HomeAssistant, stat_id: str
) -> tuple[datetime, float, float] | None:
    """(start, state, sum) of the newest imported hour, or None if there is none."""
    result = await get_instance(hass).async_add_executor_job(
        get_last_statistics, hass, 1, stat_id, False, {"state", "sum"}
    )
    rows = result.get(stat_id) or []
    if not rows or rows[0].get("state") is None or rows[0].get("sum") is None:
        return None
    row = rows[0]
    return datetime.fromtimestamp(row["start"], UTC), row["state"], row["sum"]


async def async_write_statistics(
    hass: HomeAssistant,
    metadata: StatisticMetaData,
    statistics: Sequence[StatisticData],
) -> None:
    """Hand statistics to the recorder and return once they can be read back (§5.2).

    Raises HomeAssistantError if they still cannot be read back after
    `WRITE_CHECKS` waits, so the caller does not advance its cursor.
    """
    if not statistics:
        return
    async_add_external_statistics(hass, metadata, statistics)
    expected = {s["start"]: s["sum"] for s in statistics}
    stat_id = metadata["statistic_id"]
    for _ in range(WRITE_CHECKS):
        await async_recorder_synchronized(hass)
        written = await async_get_sums(hass, stat_id, min(expected))
        if all(
            start in written
            and math.isclose(written[start], sum_kwh, abs_tol=_SUM_TOLERANCE_KWH)
            for start, sum_kwh in expected.items()
        ):
            return
    raise HomeAssistantError(
        f"The recorder has not written {len(expected)} hours of {stat_id}"
    )


async def async_recorder_synchronized(hass: HomeAssistant) -> None:
    """Wait until the recorder has finished every task queued before this call.

    `Recorder.async_block_till_done()` returns at once when the recorder's queue is
    empty, even while the recorder thread is still running a task it has already
    taken off the queue (such as our import). The recorder runs its queue in order,
    so a synchronize task queued now completes only after everything before it.
    """
    future: asyncio.Future[None] = hass.loop.create_future()
    get_instance(hass).queue_task(SynchronizeTask(future))
    await future


def segment_after_anomaly(anomaly: MeterAnomaly) -> MeterSegment:
    """The segment added automatically for a confirmed meter change (§4.4).

    If the reading went down, new readings continue from the highest earlier sum and
    the change hour shows 0. If it did not (only the serial changed), the current
    offset already continues correctly and is kept, so no energy is lost.
    """
    if not anomaly.confirmed:
        raise ValueError("a meter change must be confirmed before adding a segment")
    current_offset = anomaly.sum_kwh - anomaly.reading_kwh
    previous = anomaly.previous_sum_kwh
    if previous is None or not _is_below(anomaly.sum_kwh, previous):
        offset = current_offset
    else:
        offset = previous - anomaly.reading_kwh
    return MeterSegment(
        start=anomaly.date,
        serial_number=anomaly.serial_number,
        offset_kwh=offset,
    )


@dataclass(frozen=True, slots=True)
class _Hour:
    sum_kwh: float
    segment: MeterSegment
    row: ConsumptionRow | None  # None for an already-imported hour


def _reject_reason(
    row: ConsumptionRow, *, location_id: int, now: datetime
) -> RejectReason | None:
    if row.location_id != location_id:
        return RejectReason.WRONG_LOCATION
    if row.status != STATUS_READ:
        return RejectReason.NOT_READ
    if row.reading_total is None:
        return RejectReason.NO_READING
    if row.date.minute or row.date.second or row.date.microsecond:
        return RejectReason.OFF_HOUR
    if row.date > now + FUTURE_TOLERANCE:
        return RejectReason.FUTURE
    return None


def _build_timeline(
    rows: Sequence[ConsumptionRow],
    ordered_segments: Sequence[MeterSegment],
    known_sums: Mapping[datetime, float],
    plan: ImportPlan,
) -> dict[datetime, _Hour]:
    """Statistic start -> hour, for known hours and new rows (new rows win)."""
    timeline: dict[datetime, _Hour] = {}
    for start, sum_kwh in known_sums.items():
        segment = _segment_for(ordered_segments, start - ROW_DATE_TO_HOUR_START)
        if segment is not None:
            timeline[start] = _Hour(sum_kwh=sum_kwh, segment=segment, row=None)
    for row in sorted(rows, key=_by_date):
        segment = _segment_for(ordered_segments, row.date)
        if segment is None:
            plan.rejected[RejectReason.BEFORE_FIRST_SEGMENT] += 1
            _LOGGER.debug(
                "Skipping row dated %s: %s",
                row.date.isoformat(),
                RejectReason.BEFORE_FIRST_SEGMENT,
            )
            continue
        timeline[hour_start(row.date)] = _Hour(
            sum_kwh=_reading_kwh(row) + segment.offset_kwh, segment=segment, row=row
        )
    return timeline


def _reject_rows_above_later_hours(
    timeline: dict[datetime, _Hour], plan: ImportPlan
) -> None:
    """Drop new rows that would sit above an already-imported later hour (§4.4)."""
    lowest_later = math.inf
    for start in sorted(timeline, reverse=True):
        hour = timeline[start]
        if hour.row is None:
            lowest_later = min(lowest_later, hour.sum_kwh)
            continue
        if hour.sum_kwh > lowest_later + _SUM_TOLERANCE_KWH:
            del timeline[start]
            plan.rejected[RejectReason.ABOVE_LATER_HOUR] += 1
            _LOGGER.warning(
                "Skipping the row for the hour ending %s: its meter reading is higher "
                "than an hour already imported after it",
                hour.row.date.isoformat(),
            )


def _check_new_hour(
    starts: Sequence[datetime],
    timeline: Mapping[datetime, _Hour],
    index: int,
    highest: float | None,
    confirm_hours: int,
) -> tuple[MeterAnomaly | None, int | None]:
    """Check one new hour.

    Returns (anomaly, None), (None, index where a glitch ends) or (None, None) if the
    hour is fine.
    """
    hour = timeline[starts[index]]
    row = hour.row
    assert row is not None
    if (
        row.serial_number
        and hour.segment.serial_number
        and row.serial_number != hour.segment.serial_number
    ):
        return _anomaly(
            AnomalyKind.SERIAL_CHANGED, starts[index], hour, highest, confirmed=True
        ), None
    if highest is None or not _is_below(hour.sum_kwh, highest):
        return None, None

    lower_hours = 0
    for later in range(index, len(starts)):
        if not _is_below(timeline[starts[later]].sum_kwh, highest):
            return None, later
        lower_hours += 1
        if lower_hours >= confirm_hours:
            break
    return _anomaly(
        AnomalyKind.READING_DECREASED,
        starts[index],
        hour,
        highest,
        confirmed=lower_hours >= confirm_hours,
    ), None


def _reject_glitch(
    glitch_starts: Sequence[datetime],
    timeline: Mapping[datetime, _Hour],
    plan: ImportPlan,
) -> None:
    for start in glitch_starts:
        row = timeline[start].row
        if row is None:
            continue
        plan.rejected[RejectReason.READING_GLITCH] += 1
        _LOGGER.warning(
            "Skipping the row for the hour ending %s: its meter reading is lower than "
            "an earlier hour and later hours are back to normal",
            row.date.isoformat(),
        )


def _anomaly(
    kind: AnomalyKind,
    start: datetime,
    hour: _Hour,
    highest: float | None,
    *,
    confirmed: bool,
) -> MeterAnomaly:
    assert hour.row is not None
    return MeterAnomaly(
        kind=kind,
        date=start - ROW_DATE_TO_HOUR_START,
        confirmed=confirmed,
        previous_sum_kwh=highest,
        sum_kwh=hour.sum_kwh,
        reading_kwh=hour.sum_kwh - hour.segment.offset_kwh,
        serial_number=hour.row.serial_number or hour.segment.serial_number,
    )


def _is_below(sum_kwh: float, highest: float) -> bool:
    return sum_kwh < highest - _SUM_TOLERANCE_KWH


def _is_mismatch(
    start: datetime,
    hour: _Hour,
    previous: tuple[datetime, _Hour] | None,
    *,
    newest: bool,
) -> bool:
    """§4.3 consistency check against the hour directly before, same segment only.

    The provider publishes the newest row with `consumption` 0 and fills it in later
    without changing `modified_at`, so that case is expected and logged at debug.
    """
    row = hour.row
    if row is None or previous is None:
        return False
    previous_start, previous_hour = previous
    if start - previous_start != timedelta(hours=1):
        return False
    if previous_hour.segment != hour.segment:
        return False
    change = hour.sum_kwh - previous_hour.sum_kwh
    expected = row.consumption / 1000
    if math.isclose(change, expected, abs_tol=_SUM_TOLERANCE_KWH):
        return False
    if newest and row.consumption == 0 and change > 0:
        _LOGGER.debug(
            "Consumption of the newest row (hour ending %s) is not filled in yet; "
            "using the meter reading change of %s kWh",
            row.date.isoformat(),
            round(change, 3),
        )
        return True
    _LOGGER.warning(
        "Meter reading changed by %s kWh in the hour ending %s, but consumption is %s "
        "kWh; using the meter reading",
        round(change, 3),
        row.date.isoformat(),
        expected,
    )
    return True


def _segment_for(
    ordered_segments: Sequence[MeterSegment], row_date: datetime
) -> MeterSegment | None:
    found = None
    for segment in ordered_segments:
        if segment.start > row_date:
            break
        found = segment
    return found


def _reading_kwh(row: ConsumptionRow) -> float:
    if row.reading_total is None:
        raise ValueError(f"row dated {row.date.isoformat()} has no reading_total")
    return row.reading_total / 1000


def _modified_key(row: ConsumptionRow) -> datetime:
    return _OLDEST if row.modified_at is None else row.modified_at


def _by_date(row: ConsumptionRow) -> datetime:
    return row.date
