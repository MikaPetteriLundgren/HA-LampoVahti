"""Heat price entity and cost statistic, with a real recorder (docs/DESIGN.md §5.8)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.energy import (
    data as energy_data,
    validate as energy_validate,
)
from homeassistant.components.recorder.statistics import (
    get_metadata,
    statistics_during_period,
)
from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.recorder import get_instance
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)

from custom_components.lampovahti.const import DOMAIN
from custom_components.lampovahti.coordinator import (
    LampoVahtiCoordinator,
    SyncState,
)
from custom_components.lampovahti.statistics import (
    PricePeriod,
    StatisticMeanType,
    cost_statistic_id,
    cost_statistics,
    statistic_id,
)

from .common import ALL_PUBLISHED, async_setup_location
from .fake_api import FakeApi, ts

pytestmark = pytest.mark.usefixtures(
    "recorder_mock", "enable_custom_integrations", "no_backfill_pause"
)

ENERGY_ID = statistic_id(1001)
COST_ID = cost_statistic_id(1001)
HOUR = timedelta(hours=1)


@pytest.fixture
def api(
    aioclient_mock: AiohttpClientMocker, week_rows: list[dict[str, Any]]
) -> FakeApi:
    """The real week, served as it was published."""
    return FakeApi(aioclient_mock, week_rows)


def _at(hhmm: str, day: int = 23) -> datetime:
    hour, minute = hhmm.split(":")
    return datetime(2026, 11, day, int(hour), int(minute), tzinfo=UTC)


async def _sums(hass: HomeAssistant, stat_id: str) -> dict[datetime, float]:
    await async_wait_recording_done(hass)
    result = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2026, 10, 1, tzinfo=UTC),
        None,
        {stat_id},
        "hour",
        None,
        {"sum"},
    )
    return {
        datetime.fromtimestamp(r["start"], UTC): r["sum"]
        for r in result.get(stat_id, [])
    }


def _price_entity(hass: HomeAssistant) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        "number", DOMAIN, "1001_heat_price"
    )
    assert entity_id is not None
    return entity_id


async def _set_price(hass: HomeAssistant, value: float) -> None:
    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": _price_entity(hass), "value": value},
        blocking=True,
    )
    await hass.async_block_till_done()


def _coordinator(entry: MockConfigEntry) -> LampoVahtiCoordinator:
    return entry.runtime_data


async def _assert_costs_match_a_full_recompute(
    hass: HomeAssistant, prices: list[PricePeriod]
) -> dict[datetime, float]:
    """The written costs equal a from-scratch computation over the energy hours."""
    energy = await _sums(hass, ENERGY_ID)
    costs = await _sums(hass, COST_ID)
    expected = {
        s["start"]: s["sum"] for s in cost_statistics(energy, prices, previous=None)
    }
    assert costs == pytest.approx(expected)
    return costs


def _new_rows(
    rows: list[dict[str, Any]], count: int, modified_at: str
) -> list[dict[str, Any]]:
    """`count` hours after the last row, 1 kWh each (consumption not filled in)."""
    last = rows[-1]
    return [
        last
        | {
            "date": (ts(last["date"]) + (i + 1) * HOUR)
            .isoformat()
            .replace("+00:00", "Z"),
            "consumption": 0,
            "reading_total": last["reading_total"] + (i + 1) * 1000,
            "modified_at": modified_at,
        }
        for i in range(count)
    ]


async def test_without_a_price_there_is_no_cost(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, api: FakeApi
) -> None:
    freezer.move_to(ALL_PUBLISHED)
    await async_setup_location(hass)
    assert hass.states.get(_price_entity(hass)).state == STATE_UNKNOWN
    assert await _sums(hass, COST_ID) == {}


async def test_first_price_prices_the_whole_history(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, api: FakeApi
) -> None:
    freezer.move_to(ALL_PUBLISHED)
    entry = await async_setup_location(hass)
    freezer.move_to(_at("11:30"))
    await _set_price(hass, 100.0)

    state = hass.states.get(_price_entity(hass))
    assert state.state == "100.0"
    assert state.attributes[ATTR_UNIT_OF_MEASUREMENT] == "EUR/MWh"
    prices = _coordinator(entry).state.prices
    assert prices == [PricePeriod(_at("12:00"), 100.0)]  # from the next hour on

    costs = await _assert_costs_match_a_full_recompute(hass, prices)
    energy = await _sums(hass, ENERGY_ID)
    assert costs.keys() == energy.keys()
    for start, energy_sum in energy.items():  # one price: cost = energy * price
        assert costs[start] == pytest.approx(energy_sum * 100.0 / 1000)


async def test_a_new_price_applies_from_the_next_hour(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, api: FakeApi
) -> None:
    freezer.move_to(ALL_PUBLISHED)
    entry = await async_setup_location(hass)
    freezer.move_to(_at("11:30"))
    await _set_price(hass, 100.0)
    freezer.move_to(_at("12:30"))
    await _set_price(hass, 200.0)
    assert hass.states.get(_price_entity(hass)).state == "200.0"

    # Hours starting 09:00-13:00 arrive later; the price changed at 13:00.
    api.rows.extend(_new_rows(api.rows, 5, "2026-11-23T15:15:00Z"))
    freezer.move_to(_at("15:17") + timedelta(seconds=2))
    await _coordinator(entry).async_refresh()

    prices = _coordinator(entry).state.prices
    assert prices == [
        PricePeriod(_at("12:00"), 100.0),
        PricePeriod(_at("13:00"), 200.0),
    ]
    costs = await _assert_costs_match_a_full_recompute(hass, prices)
    assert costs[_at("12:00")] - costs[_at("11:00")] == pytest.approx(0.1)
    assert costs[_at("13:00")] - costs[_at("12:00")] == pytest.approx(0.2)


async def test_late_rows_recompute_the_costs_after_them(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    api: FakeApi,
) -> None:
    """A filled gap changes the cost sums of every later hour."""
    gap = api.rows[150:155]
    del api.rows[150:155]
    freezer.move_to(ALL_PUBLISHED)
    entry = await async_setup_location(hass)
    freezer.move_to(_at("11:30"))
    await _set_price(hass, 100.0)

    # As if the price had been 100 since long ago and changed to 300 inside the gap:
    # the costs written so far match this up to the gap, and the gap's hours and every
    # later one must now cost more.
    coordinator = _coordinator(entry)
    change = ts(gap[2]["date"]) - HOUR
    coordinator.state.prices = [
        PricePeriod(datetime(2026, 11, 1, tzinfo=UTC), 100.0),
        PricePeriod(change, 300.0),
    ]
    before = await _sums(hass, COST_ID)

    api.rows.extend(g | {"modified_at": "2026-11-23T11:40:00Z"} for g in gap)
    freezer.move_to(_at("11:45"))
    await coordinator.async_refresh()

    costs = await _assert_costs_match_a_full_recompute(hass, coordinator.state.prices)
    newest = max(costs)
    assert costs[newest] != pytest.approx(before[newest])


async def test_missing_costs_are_rebuilt_with_the_next_hours(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, api: FakeApi
) -> None:
    """No earlier cost to continue from (deleted, or an earlier write failed)."""
    freezer.move_to(ALL_PUBLISHED)
    entry = await async_setup_location(hass)
    freezer.move_to(_at("11:30"))
    await _set_price(hass, 100.0)
    get_instance(hass).async_clear_statistics([COST_ID])
    assert await _sums(hass, COST_ID) == {}

    api.rows.extend(_new_rows(api.rows, 2, "2026-11-23T12:15:00Z"))
    freezer.move_to(_at("12:17") + timedelta(seconds=2))
    await _coordinator(entry).async_refresh()

    costs = await _assert_costs_match_a_full_recompute(
        hass, _coordinator(entry).state.prices
    )
    assert costs.keys() == (await _sums(hass, ENERGY_ID)).keys()


async def test_prices_survive_a_restart(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, api: FakeApi
) -> None:
    freezer.move_to(ALL_PUBLISHED)
    entry = await async_setup_location(hass)
    freezer.move_to(_at("11:30"))
    await _set_price(hass, 87.5)

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(_price_entity(hass)).state == "87.5"
    assert _coordinator(entry).state.prices == [PricePeriod(_at("12:00"), 87.5)]


def test_sync_state_saved_before_prices_existed_still_loads() -> None:
    saved = SyncState().as_dict()
    del saved["prices"]
    assert SyncState.from_dict(saved).prices == []


async def test_energy_dashboard_accepts_the_cost_statistic(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, api: FakeApi
) -> None:
    """Checked with Home Assistant's own Energy validation (§5.8)."""
    freezer.move_to(ALL_PUBLISHED)
    await async_setup_location(hass)
    freezer.move_to(_at("11:30"))
    await _set_price(hass, 100.0)
    await async_wait_recording_done(hass)

    metadata = await get_instance(hass).async_add_executor_job(
        partial(get_metadata, hass, statistic_ids={COST_ID})
    )
    meta = metadata[COST_ID][1]
    assert meta["unit_of_measurement"] == "EUR"
    assert meta["has_sum"]
    assert meta["mean_type"] is StatisticMeanType.NONE
    assert meta["name"] == "Kotitalo heat cost"

    assert await async_setup_component(hass, "energy", {})
    manager = await energy_data.async_get_manager(hass)
    await manager.async_update(
        {
            "energy_sources": [
                {
                    "type": "gas",
                    "stat_energy_from": ENERGY_ID,
                    "stat_cost": COST_ID,
                    "entity_energy_price": None,
                    "number_energy_price": None,
                }
            ]
        }
    )
    result = await energy_validate.async_validate(hass)
    assert result.as_dict()["energy_sources"] == [[]]
