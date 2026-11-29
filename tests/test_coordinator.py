"""Coordinator tests with a real recorder (docs/DESIGN.md §5.2, §5.3, §6.2)."""

from __future__ import annotations

from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
import logging
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder import Recorder
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import CONF_API_KEY, EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.recorder import get_instance
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)

from custom_components.lampovahti.const import (
    CONF_BACKFILL_DAYS,
    CONF_LOCATION_ID,
    DOMAIN,
    POLL_MARGIN,
)
from custom_components.lampovahti.coordinator import (
    LampoVahtiCoordinator,
    SyncState,
    next_poll_time,
    storage_key,
)
from custom_components.lampovahti.models import ConsumptionRow
from custom_components.lampovahti.statistics import (
    MeterSegment,
    initial_segment,
    rows_to_statistics,
    statistic_id,
    statistic_metadata,
)

from .fake_api import FakeApi, ts

STAT_ID = statistic_id(1001)
ALL_PUBLISHED = datetime(2026, 11, 23, 11, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)


@pytest.fixture(autouse=True)
def _environment(
    recorder_mock: Recorder, enable_custom_integrations: None
) -> Generator[None]:
    """Real recorder; no pause between backfill requests."""
    with patch("custom_components.lampovahti.coordinator.BACKFILL_REQUEST_PAUSE", 0):
        yield


@pytest.fixture
def api(
    aioclient_mock: AiohttpClientMocker, week_rows: list[dict[str, Any]]
) -> FakeApi:
    """The real week, served as it was published."""
    return FakeApi(aioclient_mock, week_rows)


@pytest.fixture
def rows(week_rows: list[dict[str, Any]]) -> list[ConsumptionRow]:
    """The real week as parsed rows."""
    return [ConsumptionRow.from_api(r) for r in week_rows]


def _entry(backfill_days: int = 10) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="Kotitalo",
        unique_id="1001",
        data={
            CONF_API_KEY: "test-key",
            CONF_LOCATION_ID: 1001,
            CONF_BACKFILL_DAYS: backfill_days,
        },
    )


async def _setup(hass: HomeAssistant, backfill_days: int = 10) -> MockConfigEntry:
    entry = _entry(backfill_days)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _sums(hass: HomeAssistant) -> dict[datetime, float]:
    await async_wait_recording_done(hass)
    result = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2026, 10, 1, tzinfo=UTC),
        None,
        {STAT_ID},
        "hour",
        None,
        {"sum"},
    )
    return {
        datetime.fromtimestamp(r["start"], UTC): r["sum"]
        for r in result.get(STAT_ID, [])
    }


def _one_shot(rows: list[ConsumptionRow]) -> dict[datetime, float]:
    segment = initial_segment(rows[0])
    return {s["start"]: s["sum"] for s in rows_to_statistics(rows, [segment])}


def _stored(hass_storage: dict[str, Any], entry: MockConfigEntry) -> SyncState:
    return SyncState.from_dict(hass_storage[storage_key(entry.entry_id)]["data"])


def _coordinator(entry: MockConfigEntry) -> LampoVahtiCoordinator:
    return entry.runtime_data


# --- Poll schedule (pure) ----------------------------------------------------------


def _t(hhmm: str, day: int = 23) -> datetime:
    hour, minute = hhmm.split(":")
    return datetime(2026, 11, day, int(hour), int(minute), tzinfo=UTC)


@pytest.mark.parametrize(
    ("now", "newest", "expected"),
    [
        (_t("10:17"), _t("09:00"), _t("11:17")),  # on time
        (_t("10:17"), _t("08:00"), _t("10:22")),  # missing: first retry
        (_t("10:22"), _t("08:00"), _t("10:27")),
        (_t("10:27"), _t("08:00"), _t("10:32")),
        (_t("10:32"), _t("08:00"), _t("11:17")),  # retries used up
        (_t("10:40"), None, _t("11:17")),  # set up after the retry window
        (_t("10:05"), _t("08:00"), _t("10:17")),  # 09:17 cycle expects 08:00
        (_t("10:05"), _t("07:00"), _t("10:17")),  # its retries have passed
        (_t("10:16"), None, _t("10:17")),
        (_t("01:17"), _t("23:00", 22), _t("01:22")),  # nightly batch: retries...
        (_t("01:32"), _t("23:00", 22), _t("02:17")),  # ...then hourly
    ],
)
def test_next_poll_time(
    now: datetime, newest: datetime | None, expected: datetime
) -> None:
    assert next_poll_time(now, newest) == expected


@pytest.mark.parametrize(
    ("retry_after", "expected"),
    [(None, _t("11:17")), (120, _t("11:17")), (7200, _t("12:20"))],
)
def test_next_poll_time_after_rate_limit(
    retry_after: float | None, expected: datetime
) -> None:
    now = _t("10:20")
    assert (
        next_poll_time(now, _t("09:00"), rate_limited=True, retry_after=retry_after)
        == expected
    )


def test_an_outage_day_polls_at_most_96_times() -> None:
    now = _t("00:00")
    polls = 0
    while (now := next_poll_time(now, _t("00:00", 20))) < _t("00:00", 24):
        polls += 1
    assert polls == 96


# --- Backfill ----------------------------------------------------------------------


async def test_first_run_backfills_and_matches_one_shot_import(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
    api: FakeApi,
    rows: list[ConsumptionRow],
) -> None:
    freezer.move_to(ALL_PUBLISHED)
    entry = await _setup(hass)
    assert entry.state is ConfigEntryState.LOADED

    assert await _sums(hass) == _one_shot(rows)
    assert min(await _sums(hass)) == datetime(2026, 11, 15, 23, tzinfo=UTC)
    assert next(iter((await _sums(hass)).values())) == 0.0  # baseline (§4.2)

    state = _stored(hass_storage, entry)
    assert state.backfill_done
    assert state.cursor == ALL_PUBLISHED
    assert state.backfill_oldest == datetime(2026, 11, 13, 8, tzinfo=UTC)
    assert state.segments == [initial_segment(rows[0])]
    assert state.held_back_from is None

    data = _coordinator(entry).data
    assert data.newest_row == rows[-1]
    assert data.imported_hours == 178
    assert data.rejected_rows == {}
    assert data.next_poll == _t("11:17")
    assert _coordinator(entry).update_interval == timedelta(minutes=17) + POLL_MARGIN
    assert api.requests[0] == {
        "location_id": "1001",
        "start": "2026-11-13T08:00:00Z",
        "end": "2026-11-23T12:00:00Z",
    }


async def test_backfill_skips_empty_chunks(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    api: FakeApi,
    rows: list[ConsumptionRow],
) -> None:
    """History shorter than backfill_days: the oldest chunk is empty (§5.2)."""
    freezer.move_to(ALL_PUBLISHED)
    await _setup(hass, backfill_days=40)
    assert [r["start"] for r in api.requests] == [
        "2026-10-14T08:00:00Z",
        "2026-11-14T08:00:00Z",
    ]
    assert await _sums(hass) == _one_shot(rows)


async def test_zero_backfill_days_still_imports_the_latest_hours(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    api: FakeApi,
    rows: list[ConsumptionRow],
) -> None:
    freezer.move_to(ALL_PUBLISHED)
    await _setup(hass, backfill_days=0)
    sums = await _sums(hass)
    assert set(sums) == set(_one_shot(rows[-2:]))  # 08:00 (baseline) and 09:00
    assert sums[min(sums)] == 0.0


async def test_restart_mid_backfill_resumes(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
    api: FakeApi,
    rows: list[ConsumptionRow],
) -> None:
    freezer.move_to(ALL_PUBLISHED)
    api.next_responses = [
        {"json": {"count": 0, "next": None, "previous": None, "results": []}},
        {"status": HTTPStatus.INTERNAL_SERVER_ERROR},
    ]
    entry = await _setup(hass, backfill_days=40)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    state = _stored(hass_storage, entry)
    assert not state.backfill_done
    assert state.backfill_next == datetime(2026, 11, 14, 8, tzinfo=UTC)

    api.requests.clear()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert [r["start"] for r in api.requests] == ["2026-11-14T08:00:00Z"]
    assert await _sums(hass) == _one_shot(rows)


async def test_existing_statistic_lines_up(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
    api: FakeApi,
    rows: list[ConsumptionRow],
) -> None:
    """Removed and re-added: the statistic survived, the sync state did not (§5.2)."""
    offset = 1000.0 - rows[0].reading_total / 1000
    old = MeterSegment(rows[0].date, "TEST00000001", offset)
    async_add_external_statistics(
        hass,
        statistic_metadata(1001, "Kotitalo"),
        rows_to_statistics(rows[:100], [old]),
    )
    await async_wait_recording_done(hass)

    freezer.move_to(ALL_PUBLISHED)
    entry = await _setup(hass)
    assert api.requests[0]["start"] == rows[99].date.isoformat().replace("+00:00", "Z")
    sums = await _sums(hass)
    expected = {s["start"]: s["sum"] for s in rows_to_statistics(rows, [old])}
    assert sums == expected
    state = _stored(hass_storage, entry)
    assert state.segments == [MeterSegment(rows[99].date, "TEST00000001", offset)]


async def test_unreadable_saved_state_starts_over(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
    api: FakeApi,
    rows: list[ConsumptionRow],
    caplog: pytest.LogCaptureFixture,
) -> None:
    entry = _entry()
    hass_storage[storage_key(entry.entry_id)] = {
        "version": 1,
        "minor_version": 1,
        "key": storage_key(entry.entry_id),
        "data": {"cursor": "garbage"},
    }
    freezer.move_to(ALL_PUBLISHED)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert "unreadable" in caplog.text
    assert await _sums(hass) == _one_shot(rows)


# --- Steady state --------------------------------------------------------------------


def _new_hour(rows: list[dict[str, Any]], modified_at: str) -> dict[str, Any]:
    last = rows[-1]
    date = ts(last["date"]) + HOUR
    return last | {
        "date": date.isoformat().replace("+00:00", "Z"),
        "consumption": 2000,
        "reading_total": last["reading_total"] + 2000,
        "modified_at": modified_at,
    }


async def test_steady_state_imports_new_hours_and_advances_cursor(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
    api: FakeApi,
) -> None:
    freezer.move_to(ALL_PUBLISHED)
    entry = await _setup(hass)
    api.rows.append(_new_hour(api.rows, "2026-11-23T11:15:30.000001Z"))

    freezer.move_to(_t("11:17") + POLL_MARGIN)
    api.requests.clear()
    await _coordinator(entry).async_refresh()
    assert api.requests == [
        {"location_id": "1001", "modified_since": "2026-11-23T11:00:00Z"}
    ]
    sums = await _sums(hass)
    assert (
        sums[datetime(2026, 11, 23, 9, tzinfo=UTC)]
        - sums[datetime(2026, 11, 23, 8, tzinfo=UTC)]
        == 2.0
    )
    state = _stored(hass_storage, entry)
    assert state.cursor == datetime(2026, 11, 23, 11, 15, 30, 1, tzinfo=UTC)
    assert _coordinator(entry).data.next_poll == _t("12:17")


@pytest.mark.parametrize("failure", ["request", "recorder"])
async def test_cursor_is_kept_when_something_fails(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
    api: FakeApi,
    failure: str,
) -> None:
    freezer.move_to(ALL_PUBLISHED)
    entry = await _setup(hass)
    coordinator = _coordinator(entry)
    api.rows.append(_new_hour(api.rows, "2026-11-23T11:15:30Z"))
    freezer.move_to(_t("11:17") + POLL_MARGIN)

    if failure == "request":
        api.next_responses = [{"status": HTTPStatus.BAD_GATEWAY}]
        await coordinator.async_refresh()
    else:
        with patch(
            "custom_components.lampovahti.coordinator.async_write_statistics",
            side_effect=HomeAssistantError("disk full"),
        ):
            await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert _stored(hass_storage, entry).cursor == ALL_PUBLISHED
    # The schedule still holds: the hour ending 10:00 is still missing, retry at 11:22.
    assert coordinator.update_interval == timedelta(minutes=5)

    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert _stored(hass_storage, entry).cursor == ts("2026-11-23T11:15:30Z")
    assert datetime(2026, 11, 23, 9, tzinfo=UTC) in await _sums(hass)


async def test_restart_polls_once_home_assistant_has_started(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
    api: FakeApi,
) -> None:
    """The recorder writes nothing during startup, so setup must not wait for it.

    Refreshing during setup deadlocked the dev instance until the bootstrap timeout
    cancelled the entry (2026-11-29).
    """
    freezer.move_to(ALL_PUBLISHED)
    entry = await _setup(hass)  # the run before the restart
    assert await hass.config_entries.async_unload(entry.entry_id)
    api.rows.append(_new_hour(api.rows, "2026-11-23T11:15:30Z"))
    freezer.move_to(_t("11:17") + POLL_MARGIN)
    api.requests.clear()

    hass.set_state(CoreState.starting)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert api.requests == []
    assert _coordinator(entry).data is None
    assert _coordinator(entry).state.cursor == ALL_PUBLISHED  # saved state loaded

    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    assert api.requests == [
        {"location_id": "1001", "modified_since": "2026-11-23T11:00:00Z"}
    ]
    assert _coordinator(entry).data.newest_row.date == ts("2026-11-23T10:00:00Z")
    assert datetime(2026, 11, 23, 9, tzinfo=UTC) in await _sums(hass)
    assert _stored(hass_storage, entry).cursor == ts("2026-11-23T11:15:30Z")


async def test_auth_error_starts_reauth(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, api: FakeApi
) -> None:
    freezer.move_to(ALL_PUBLISHED)
    entry = await _setup(hass)
    api.next_responses = [{"status": HTTPStatus.UNAUTHORIZED}]
    await _coordinator(entry).async_refresh()
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [f["context"]["source"] for f in flows] == [SOURCE_REAUTH]


async def test_auth_error_at_setup_starts_reauth(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, api: FakeApi
) -> None:
    freezer.move_to(ALL_PUBLISHED)
    api.next_responses = [{"status": HTTPStatus.FORBIDDEN}]
    entry = await _setup(hass)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [f["context"]["source"] for f in flows] == [SOURCE_REAUTH]


@pytest.mark.parametrize(
    ("headers", "interval"),
    [({"Retry-After": "7200"}, timedelta(hours=2)), ({}, timedelta(minutes=57))],
)
async def test_rate_limit_delays_the_next_poll(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    api: FakeApi,
    headers: dict[str, str],
    interval: timedelta,
) -> None:
    freezer.move_to(ALL_PUBLISHED)
    entry = await _setup(hass)
    coordinator = _coordinator(entry)
    freezer.move_to(_t("11:20"))
    api.next_responses = [{"status": HTTPStatus.TOO_MANY_REQUESTS, "headers": headers}]
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert coordinator.update_interval == interval + POLL_MARGIN


async def test_unexpected_error_keeps_the_schedule(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    api: FakeApi,
    caplog: pytest.LogCaptureFixture,
) -> None:
    freezer.move_to(ALL_PUBLISHED)
    entry = await _setup(hass)
    coordinator = _coordinator(entry)
    freezer.move_to(_t("11:17") + POLL_MARGIN)
    with patch(
        "custom_components.lampovahti.coordinator.async_get_sums",
        side_effect=RuntimeError("boom"),
    ):
        api.rows.append(_new_hour(api.rows, "2026-11-23T11:15:30Z"))
        await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert "Unexpected error" in caplog.text
    assert coordinator.update_interval == timedelta(minutes=5)


# --- Meter changes (§4.4) ----------------------------------------------------------


async def test_serial_change_continues_automatically(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
    week_rows: list[dict[str, Any]],
    rows: list[ConsumptionRow],
    caplog: pytest.LogCaptureFixture,
) -> None:
    changed = week_rows[:120] + [
        r | {"serial_number": "NEW0001"} for r in week_rows[120:]
    ]
    FakeApi(aioclient_mock, changed)
    freezer.move_to(ALL_PUBLISHED)
    entry = await _setup(hass)

    state = _stored(hass_storage, entry)
    assert [s.serial_number for s in state.segments] == ["TEST00000001", "NEW0001"]
    assert await _sums(hass) == _one_shot(rows)  # nothing lost, nothing shifted
    assert len(_coordinator(entry).data.meter_changes) == 1
    assert any(
        r.levelno == logging.WARNING and "seems to have changed" in r.getMessage()
        for r in caplog.records
    )


async def test_reading_drop_waits_then_continues(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
    week_rows: list[dict[str, Any]],
) -> None:
    """A meter reset: one low hour first, then two more an hour later each."""
    drop = week_rows[120]["reading_total"] - 5000
    reset = week_rows[:120] + [
        r | {"reading_total": r["reading_total"] - drop} for r in week_rows[120:123]
    ]
    for index, row in enumerate(reset[120:]):
        row["modified_at"] = f"2026-11-23T1{1 + index}:15:00Z"
    api = FakeApi(aioclient_mock, reset)

    freezer.move_to(_t("11:20"))
    entry = await _setup(hass)
    coordinator = _coordinator(entry)
    state = _stored(hass_storage, entry)
    assert state.held_back_from == ts(reset[120]["date"])
    assert len(await _sums(hass)) == 120

    freezer.move_to(_t("12:20"))
    await coordinator.async_refresh()
    assert _stored(hass_storage, entry).held_back_from == ts(reset[120]["date"])

    freezer.move_to(_t("13:20"))
    api.requests.clear()
    await coordinator.async_refresh()
    assert api.requests[-1]["start"] == reset[120]["date"]  # the re-fetch
    state = _stored(hass_storage, entry)
    assert state.held_back_from is None
    assert len(state.segments) == 2
    sums = await _sums(hass)
    assert len(sums) == 123
    ordered = [sums[k] for k in sorted(sums)]
    assert ordered == sorted(ordered)  # nothing lower than an earlier hour


async def test_late_older_row_keeps_the_newest_row(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    aioclient_mock: AiohttpClientMocker,
    week_rows: list[dict[str, Any]],
    rows: list[ConsumptionRow],
) -> None:
    """A gap filled late: imported in place, sensors keep showing the newest hour."""
    late = week_rows[80] | {"modified_at": "2026-11-23T11:15:00Z"}
    FakeApi(aioclient_mock, [*week_rows[:80], late, *week_rows[81:]])
    freezer.move_to(ALL_PUBLISHED)
    entry = await _setup(hass)
    assert len(await _sums(hass)) == 177

    freezer.move_to(_t("11:17") + POLL_MARGIN)
    await _coordinator(entry).async_refresh()
    assert await _sums(hass) == _one_shot(rows)
    assert _coordinator(entry).data.newest_row == rows[-1]


async def test_reading_drop_first_seen_in_steady_state(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
    api: FakeApi,
) -> None:
    freezer.move_to(ALL_PUBLISHED)
    entry = await _setup(hass)
    low = _new_hour(api.rows, "2026-11-23T11:15:30Z") | {"reading_total": 5000.0}
    api.rows.append(low)
    freezer.move_to(_t("11:17") + POLL_MARGIN)
    await _coordinator(entry).async_refresh()
    assert _stored(hass_storage, entry).held_back_from == ts(low["date"])
    assert ts(low["date"]) - HOUR not in await _sums(hass)


# --- Replay (§6.2, the most important test) -----------------------------------


@pytest.mark.timeout(600)
async def test_replay_of_the_real_week_matches_one_shot_import(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    api: FakeApi,
    rows: list[ConsumptionRow],
) -> None:
    """At each poll the fake API shows only rows already published at that moment.

    This replays the nightly batches, the 33-hour outage and the reversed batch order
    exactly as they happened, on the coordinator's own poll schedule.
    """
    freezer.move_to(datetime(2026, 11, 16, 0, 0, tzinfo=UTC))
    entry = await _setup(hass, backfill_days=1)
    coordinator = _coordinator(entry)
    polls = 1
    while coordinator.data.next_poll < ALL_PUBLISHED:
        freezer.move_to(coordinator.data.next_poll + POLL_MARGIN)
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        polls += 1

    assert await _sums(hass) == _one_shot(rows)
    assert coordinator.data.newest_row == rows[-1]
    assert coordinator.data.meter_changes == ()
    days = (ALL_PUBLISHED - datetime(2026, 11, 16, tzinfo=UTC)) / timedelta(days=1)
    assert polls <= 96 * days
    assert len(api.requests) == polls  # one backfill chunk, then one per poll


# --- Lifecycle -----------------------------------------------------------------------


async def test_setup_keeps_polling_and_remove_deletes_state(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
    api: FakeApi,
) -> None:
    freezer.move_to(ALL_PUBLISHED)
    entry = await _setup(hass)
    coordinator = _coordinator(entry)
    assert isinstance(coordinator, LampoVahtiCoordinator)
    assert coordinator.client is not None
    assert coordinator._listeners  # polls even without any entity
    assert storage_key(entry.entry_id) in hass_storage

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not coordinator._listeners
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert storage_key(entry.entry_id) not in hass_storage
