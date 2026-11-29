"""Coordinator: poll schedule, backfill, incremental sync (docs/DESIGN.md §5.2, §5.3).

One coordinator per config entry (location). Every refresh fetches rows, checks them
with the pure functions in statistics.py, writes the importable hours to the recorder
and only then saves the sync state. If anything fails, the next refresh repeats the
same requests: every hour's statistic depends only on its own row (§4.2), so repeating
is harmless.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    LampoVahtiAuthError,
    LampoVahtiClient,
    LampoVahtiError,
    LampoVahtiRateLimitError,
)
from .const import (
    BACKFILL_CHUNK,
    BACKFILL_EXTRA,
    BACKFILL_REQUEST_PAUSE,
    CONF_BACKFILL_DAYS,
    CONF_LOCATION_ID,
    DEFAULT_BACKFILL_DAYS,
    DEVICE_MANUFACTURER,
    DEVICE_MODEL,
    DOMAIN,
    KNOWN_HOURS_WINDOW,
    POLL_MARGIN,
    POLL_MINUTE,
    POLL_RETRIES,
    POLL_RETRY_INTERVAL,
    STORAGE_VERSION,
)
from .models import ConsumptionRow, parse_timestamp
from .statistics import (
    MeterAnomaly,
    MeterSegment,
    PricePeriod,
    RejectReason,
    async_get_newest_hour,
    async_get_sums,
    async_write_statistics,
    check_rows,
    cost_statistic_id,
    cost_statistic_metadata,
    cost_statistics,
    filter_rows,
    hour_energy,
    hour_start,
    initial_segment,
    rows_to_statistics,
    segment_after_anomaly,
    segment_from_existing_hour,
    statistic_id,
    statistic_metadata,
    with_price,
    with_serial,
)

_LOGGER = logging.getLogger(__name__)

HOUR = timedelta(hours=1)
_ALL_HISTORY = datetime(1970, 1, 1, tzinfo=UTC)

type LampoVahtiConfigEntry = ConfigEntry[LampoVahtiCoordinator]


def storage_key(entry_id: str) -> str:
    """The Store key of a config entry's sync state (§5.3)."""
    return f"{DOMAIN}.{entry_id}"


def floor_hour(value: datetime) -> datetime:
    """The start of the clock hour `value` is in."""
    return value.replace(minute=0, second=0, microsecond=0)


def next_poll_time(
    now: datetime,
    newest_date: datetime | None,
    *,
    rate_limited: bool = False,
    retry_after: float | None = None,
) -> datetime:
    """When to poll next (§5.2). Pure: depends only on its arguments.

    Polls happen at :17 past every hour. If the newest expected hour (the one ending at
    the start of the previous clock hour) is missing, retry at :22, :27 and :32, then
    wait for the next :17. After a rate limit, wait for the next :17 or `retry_after`
    seconds, whichever is later.
    """
    cycle = now.replace(minute=POLL_MINUTE, second=0, microsecond=0)
    if cycle > now:
        cycle -= HOUR
    next_cycle = cycle + HOUR
    if rate_limited:
        return max(next_cycle, now + timedelta(seconds=retry_after or 0))
    expected = floor_hour(cycle) - HOUR
    if newest_date is None or newest_date < expected:
        for attempt in range(1, POLL_RETRIES + 1):
            slot = cycle + attempt * POLL_RETRY_INTERVAL
            if slot > now:
                return slot
    return next_cycle


@dataclass(slots=True)
class SyncState:
    """What survives a restart (§5.3)."""

    cursor: datetime | None = None
    backfill_done: bool = False
    backfill_oldest: datetime | None = None
    backfill_next: datetime | None = None
    held_back_from: datetime | None = None
    segments: list[MeterSegment] = field(default_factory=list)
    prices: list[PricePeriod] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        """Serialize for the Store."""
        return {
            "cursor": _iso(self.cursor),
            "backfill_done": self.backfill_done,
            "backfill_oldest": _iso(self.backfill_oldest),
            "backfill_next": _iso(self.backfill_next),
            "held_back_from": _iso(self.held_back_from),
            "segments": [
                {
                    "start": _iso(s.start),
                    "serial_number": s.serial_number,
                    "offset_kwh": s.offset_kwh,
                }
                for s in self.segments
            ],
            "prices": [
                {"valid_from": _iso(p.valid_from), "price_per_mwh": p.price_per_mwh}
                for p in self.prices
            ],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SyncState:
        """Read from the Store. Raises KeyError, TypeError or ValueError if broken."""
        return cls(
            cursor=_from_iso(data["cursor"]),
            backfill_done=bool(data["backfill_done"]),
            backfill_oldest=_from_iso(data["backfill_oldest"]),
            backfill_next=_from_iso(data["backfill_next"]),
            held_back_from=_from_iso(data["held_back_from"]),
            segments=[
                MeterSegment(
                    start=parse_timestamp(s["start"]),
                    serial_number=str(s["serial_number"]),
                    offset_kwh=float(s["offset_kwh"]),
                )
                for s in data["segments"]
            ],
            # Added in phase 6; states saved before it have no prices.
            prices=[
                PricePeriod(
                    valid_from=parse_timestamp(p["valid_from"]),
                    price_per_mwh=float(p["price_per_mwh"]),
                )
                for p in data.get("prices", [])
            ],
        )


@dataclass(frozen=True, slots=True)
class CoordinatorData:
    """What sensors and diagnostics see after a refresh (§5.2)."""

    newest_row: ConsumptionRow | None
    newest_hour_energy: float | None
    """kWh of the newest row's hour from the imported sums (§5.4); None if unknown."""
    last_success: datetime
    next_poll: datetime
    cursor: datetime | None
    backfill_done: bool
    held_back_from: datetime | None
    imported_hours: int
    rejected_rows: dict[str, int]
    meter_changes: tuple[MeterAnomaly, ...]


class LampoVahtiCoordinator(DataUpdateCoordinator[CoordinatorData]):
    """Fetches one location's rows and keeps its heat energy statistic up to date."""

    config_entry: LampoVahtiConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: LampoVahtiConfigEntry,
        client: LampoVahtiClient,
    ) -> None:
        """Set up; the sync state is loaded in `_async_setup`."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.title}",
            update_interval=POLL_RETRY_INTERVAL,  # replaced after every refresh
        )
        self.client = client
        self.location_id: int = entry.data[CONF_LOCATION_ID]
        self.statistic_id = statistic_id(self.location_id)
        self._backfill_days: int = entry.data.get(
            CONF_BACKFILL_DAYS, DEFAULT_BACKFILL_DAYS
        )
        self._metadata = statistic_metadata(self.location_id, entry.title)
        self.cost_statistic_id = cost_statistic_id(self.location_id)
        self._cost_metadata = cost_statistic_metadata(
            self.location_id, entry.title, hass.config.currency
        )
        self._cost_lock = asyncio.Lock()
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, storage_key(entry.entry_id)
        )
        self.state = SyncState()
        self._newest_row: ConsumptionRow | None = None
        self._newest_hour_energy: float | None = None
        self._imported_hours = 0
        self._rejected: Counter[RejectReason] = Counter()
        self._meter_changes: list[MeterAnomaly] = []

    async def _async_setup(self) -> None:
        """Run by the first refresh at setup."""
        await self.async_load_state()

    async def async_load_state(self) -> None:
        """Load the sync state saved by an earlier run."""
        stored = await self._store.async_load()
        if stored is None:
            return
        try:
            self.state = SyncState.from_dict(stored)
        except (KeyError, TypeError, ValueError) as err:
            _LOGGER.warning(
                "Saved sync state of %s is unreadable (%s); starting over. Existing "
                "statistics are kept and new hours line up with them",
                self.config_entry.title,
                err,
            )
            self.state = SyncState()

    async def _async_update_data(self) -> CoordinatorData:
        now = dt_util.utcnow()
        newest_date = self._newest_row.date if self._newest_row else None
        # Pessimistic schedule first, so an unexpected error still polls on time.
        self._schedule(now, next_poll_time(now, newest_date))
        try:
            if not self.state.backfill_done:
                await self._async_backfill(now)
            else:
                await self._async_sync(now)
            if self.state.held_back_from is not None:
                await self._async_refetch_held_back(now)
        except LampoVahtiAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except LampoVahtiRateLimitError as err:
            self._schedule(
                now,
                next_poll_time(
                    now, newest_date, rate_limited=True, retry_after=err.retry_after
                ),
            )
            raise UpdateFailed(str(err)) from err
        except LampoVahtiError as err:
            raise UpdateFailed(str(err)) from err

        newest_date = self._newest_row.date if self._newest_row else None
        next_poll = next_poll_time(now, newest_date)
        self._schedule(now, next_poll)
        return CoordinatorData(
            newest_row=self._newest_row,
            newest_hour_energy=self._newest_hour_energy,
            last_success=now,
            next_poll=next_poll,
            cursor=self.state.cursor,
            backfill_done=self.state.backfill_done,
            held_back_from=self.state.held_back_from,
            imported_hours=self._imported_hours,
            rejected_rows={str(k): v for k, v in sorted(self._rejected.items())},
            meter_changes=tuple(self._meter_changes),
        )

    def _schedule(self, now: datetime, next_poll: datetime) -> None:
        self.update_interval = next_poll - now + POLL_MARGIN

    async def _async_backfill(self, now: datetime) -> None:
        """Import history in 31-day chunks, oldest first, saving after each (§5.2)."""
        state = self.state
        if state.backfill_next is None:
            start = (
                floor_hour(now) - timedelta(days=self._backfill_days) - BACKFILL_EXTRA
            )
            existing = await async_get_newest_hour(self.hass, self.statistic_id)
            if existing is not None:
                segment = segment_from_existing_hour(*existing)
                state.segments = [segment]
                start = max(start, segment.start)
                _LOGGER.info(
                    "%s already has hours up to %s; new hours continue from there",
                    self.statistic_id,
                    existing[0].isoformat(),
                )
            state.cursor = now  # rows changed from now on come in the steady state
            state.backfill_oldest = start
            state.backfill_next = start
            await self._async_save()

        end = floor_hour(now) + HOUR
        while state.backfill_next < end:
            chunk_start = state.backfill_next
            chunk_end = min(chunk_start + BACKFILL_CHUNK, end)
            rows = await self.client.async_get_consumptions(
                location_id=self.location_id, start=chunk_start, end=chunk_end
            )
            pending = await self._async_import(rows, now)
            if pending is not None and state.held_back_from is None:
                state.held_back_from = pending.date
            state.backfill_next = chunk_end
            await self._async_save()
            if chunk_end < end:
                await asyncio.sleep(BACKFILL_REQUEST_PAUSE)
        state.backfill_done = True
        await self._async_save()

    async def _async_sync(self, now: datetime) -> None:
        """Steady state: rows changed since the cursor (§5.2)."""
        state = self.state
        cursor = state.cursor or now - timedelta(days=1)
        rows = await self.client.async_get_consumptions(
            location_id=self.location_id, modified_since=cursor
        )
        pending = await self._async_import(rows, now)
        if pending is not None and state.held_back_from is None:
            state.held_back_from = pending.date
        # Advance the cursor only after the rows were written (cursor safety).
        newest_modified = max(
            (r.modified_at for r in rows if r.modified_at is not None), default=None
        )
        if newest_modified is not None and newest_modified > cursor:
            state.cursor = newest_modified
        await self._async_save()

    async def _async_refetch_held_back(self, now: datetime) -> None:
        """Re-check an unconfirmed reading drop with fresh rows from its hour (§4.4)."""
        state = self.state
        assert state.held_back_from is not None
        rows = await self.client.async_get_consumptions(
            location_id=self.location_id,
            start=state.held_back_from,
            end=floor_hour(now) + HOUR,
        )
        pending = await self._async_import(rows, now)
        state.held_back_from = None if pending is None else pending.date
        await self._async_save()

    async def _async_import(
        self, rows: list[ConsumptionRow], now: datetime
    ) -> MeterAnomaly | None:
        """Check and write rows. Returns an unconfirmed reading drop, if any."""
        state = self.state
        filtered = filter_rows(rows, location_id=self.location_id, now=now)
        self._rejected.update(filtered.rejected)
        if not filtered.rows:
            return None
        newest = filtered.rows[-1]
        if self._newest_row is None or newest.date >= self._newest_row.date:
            self._newest_row = newest

        if not state.segments:
            state.segments = [initial_segment(filtered.rows[0])]
        state.segments = with_serial(state.segments, filtered.rows)
        known = await async_get_sums(
            self.hass,
            self.statistic_id,
            hour_start(filtered.rows[0].date) - KNOWN_HOURS_WINDOW,
        )

        batch = filtered.rows
        to_write = []
        pending: MeterAnomaly | None = None
        while True:
            plan = check_rows(batch, segments=state.segments, known_sums=known)
            self._rejected.update(plan.rejected)
            statistics = rows_to_statistics(plan.rows, state.segments)
            to_write.extend(statistics)
            known |= {s["start"]: s["sum"] for s in statistics}
            anomaly = plan.anomaly
            if anomaly is None:
                break
            if not anomaly.confirmed:
                pending = anomaly
                _LOGGER.info(
                    "Meter reading of %s dropped at the hour ending %s; waiting to "
                    "see whether the meter changed",
                    self.config_entry.title,
                    anomaly.date.isoformat(),
                )
                break
            state.segments.append(segment_after_anomaly(anomaly))
            self._meter_changes.append(anomaly)
            _LOGGER.warning(
                "The meter of %s seems to have changed at the hour ending %s (%s); "
                "readings continue from the previous total",
                self.config_entry.title,
                anomaly.date.isoformat(),
                anomaly.kind,
            )
            self._async_create_meter_change_issue(anomaly)
            batch = plan.held_back

        await async_write_statistics(self.hass, self._metadata, to_write)
        self._imported_hours += len(to_write)
        if to_write:
            await self._async_update_costs(min(s["start"] for s in to_write))
        # `known` now holds every imported hour from the batch's window on, which
        # includes the newest row's hour and the one before it if they were imported.
        assert self._newest_row is not None
        self._newest_hour_energy = hour_energy(
            self._newest_row.date, known, state.segments
        )
        return pending

    @property
    def current_price(self) -> float | None:
        """The most recently set heat price per MWh, or None if none is set (§5.8)."""
        if not self.state.prices:
            return None
        return max(self.state.prices, key=lambda p: p.valid_from).price_per_mwh

    async def async_set_price(self, price_per_mwh: float) -> None:
        """Set the heat price from the next hour on (§5.8).

        The first price also prices all imported history, so it computes the whole cost
        statistic. Later prices only apply to hours not imported yet.
        """
        first = not self.state.prices
        valid_from = floor_hour(dt_util.utcnow()) + HOUR
        self.state.prices = with_price(self.state.prices, valid_from, price_per_mwh)
        await self._async_save()
        _LOGGER.info(
            "Heat price of %s set to %s per MWh from %s",
            self.config_entry.title,
            price_per_mwh,
            valid_from.isoformat(),
        )
        if first:
            await self._async_update_costs(None)

    async def _async_update_costs(self, from_start: datetime | None) -> None:
        """Recompute the cost statistic from `from_start` (a statistic start) on.

        The cost sum of an hour depends on every hour before it, so all hours from
        `from_start` to the newest are recomputed, continuing from the last earlier hour
        that has both an energy and a cost sum. If there is none (no costs yet, or a
        gap of more than `KNOWN_HOURS_WINDOW`), or `from_start` is None, everything is
        recomputed from the oldest energy hour.
        """
        if not self.state.prices:
            return
        async with self._cost_lock:
            previous: tuple[datetime, float] | None = None
            if from_start is not None:
                window = from_start - KNOWN_HOURS_WINDOW
                energy = await async_get_sums(self.hass, self.statistic_id, window)
                costs = await async_get_sums(self.hass, self.cost_statistic_id, window)
                before = [s for s in energy if s < from_start and s in costs]
                if before:
                    previous = (max(before), costs[max(before)])
            if previous is None:
                energy = await async_get_sums(
                    self.hass, self.statistic_id, _ALL_HISTORY
                )
            statistics = cost_statistics(energy, self.state.prices, previous=previous)
            await async_write_statistics(self.hass, self._cost_metadata, statistics)

    @property
    def device_info(self) -> DeviceInfo:
        """The location's device, shared by all its entities (§5.4)."""
        return DeviceInfo(
            identifiers={(DOMAIN, str(self.location_id))},
            manufacturer=DEVICE_MANUFACTURER,
            model=DEVICE_MODEL,
            name=self.config_entry.title,
        )

    def _async_create_meter_change_issue(self, anomaly: MeterAnomaly) -> None:
        """Tell the user, for information only: importing has already continued."""
        start = dt_util.as_local(hour_start(anomaly.date))
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            meter_change_issue_id(self.config_entry.entry_id, anomaly.date),
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="meter_changed",
            translation_placeholders={
                "location": self.config_entry.title,
                "hour": start.strftime("%Y-%m-%d %H:%M"),
            },
        )

    async def _async_save(self) -> None:
        await self._store.async_save(self.state.as_dict())


def meter_change_issue_prefix(entry_id: str) -> str:
    """Common start of the repair issue ids of one entry's meter changes."""
    return f"meter_changed_{entry_id}_"


def meter_change_issue_id(entry_id: str, row_date: datetime) -> str:
    """Repair issue id of a meter change; one issue per change."""
    return f"{meter_change_issue_prefix(entry_id)}{int(row_date.timestamp())}"


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat().replace("+00:00", "Z")


def _from_iso(value: str | None) -> datetime | None:
    return None if value is None else parse_timestamp(value)
