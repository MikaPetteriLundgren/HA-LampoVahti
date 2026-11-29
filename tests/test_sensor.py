"""Sensor tests (docs/DESIGN.md §5.4)."""

from __future__ import annotations

from datetime import UTC, datetime
from http import HTTPStatus
import json
from pathlib import Path
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.sensor import ATTR_STATE_CLASS, SensorStateClass
from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    EntityCategory,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)

from custom_components.lampovahti.const import DOMAIN
from custom_components.lampovahti.models import ConsumptionRow
from custom_components.lampovahti.sensor import ATTR_READING_TIME, SENSORS

from .common import ALL_PUBLISHED, async_setup_location
from .fake_api import FakeApi

pytestmark = pytest.mark.usefixtures(
    "recorder_mock", "enable_custom_integrations", "no_backfill_pause"
)


@pytest.fixture
def api(
    aioclient_mock: AiohttpClientMocker, week_rows: list[dict[str, Any]]
) -> FakeApi:
    """The real week, served as it was published."""
    return FakeApi(aioclient_mock, week_rows)


def _entity_id(hass: HomeAssistant, key: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"1001_{key}")
    assert entity_id is not None, key
    return entity_id


def _states(hass: HomeAssistant) -> dict[str, str]:
    return {d.key: hass.states.get(_entity_id(hass, d.key)).state for d in SENSORS}


async def test_sensors_show_the_newest_row(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    api: FakeApi,
    week_rows: list[dict[str, Any]],
) -> None:
    freezer.move_to(ALL_PUBLISHED)
    await async_setup_location(hass)
    newest = ConsumptionRow.from_api(week_rows[-1])
    before = ConsumptionRow.from_api(week_rows[-2])

    assert _states(hass) == {
        "meter_reading": str(newest.reading_total / 1000),
        "last_hour_energy": str((newest.reading_total - before.reading_total) / 1000),
        "flow_temperature": str(newest.flow_temperature),
        "return_temperature": str(newest.return_temperature),
        "temperature_difference": str(
            round(newest.flow_temperature - newest.return_temperature, 2)
        ),
        "flow_rate": str(newest.flow),
        "last_reading": "2026-11-23T09:00:00+00:00",
    }
    for description in SENSORS:
        state = hass.states.get(_entity_id(hass, description.key))
        assert state.attributes[ATTR_READING_TIME] == "2026-11-23T09:00:00+00:00"


@pytest.mark.parametrize(
    ("key", "unit", "device_class", "state_class"),
    [
        ("meter_reading", "kWh", "energy", None),
        ("last_hour_energy", "kWh", "energy", None),
        ("flow_temperature", "°C", "temperature", SensorStateClass.MEASUREMENT),
        ("return_temperature", "°C", "temperature", SensorStateClass.MEASUREMENT),
        (
            "temperature_difference",
            "°C",
            "temperature_delta",
            SensorStateClass.MEASUREMENT,
        ),
        ("flow_rate", "m³/h", "volume_flow_rate", SensorStateClass.MEASUREMENT),
        ("last_reading", None, "timestamp", None),
    ],
)
async def test_sensor_classes(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    api: FakeApi,
    key: str,
    unit: str | None,
    device_class: str,
    state_class: SensorStateClass | None,
) -> None:
    """Energy sensors have no state class, so HA builds no wrong-hour statistics."""
    freezer.move_to(ALL_PUBLISHED)
    await async_setup_location(hass)
    attributes = hass.states.get(_entity_id(hass, key)).attributes
    assert attributes.get(ATTR_UNIT_OF_MEASUREMENT) == unit
    assert attributes.get(ATTR_DEVICE_CLASS) == device_class
    assert attributes.get(ATTR_STATE_CLASS) == state_class


async def test_device_and_names(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, api: FakeApi
) -> None:
    freezer.move_to(ALL_PUBLISHED)
    entry = await async_setup_location(hass)
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert len(devices) == 1
    device = devices[0]
    assert device.identifiers == {(DOMAIN, "1001")}
    assert (device.manufacturer, device.model, device.name) == (
        "Mika-Petteri Lundgren",
        "LämpöVahti",
        "Kotitalo",
    )
    entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    assert {e.unique_id for e in entities} == {f"1001_{d.key}" for d in SENSORS} | {
        "1001_heat_price"
    }
    assert all(e.device_id == device.id for e in entities)
    assert all(e.has_entity_name for e in entities)
    assert hass.states.get(_entity_id(hass, "meter_reading")).name == (
        "Kotitalo Meter reading"
    )
    last_reading = er.async_get(hass).async_get(_entity_id(hass, "last_reading"))
    assert last_reading.entity_category is EntityCategory.DIAGNOSTIC


async def test_missing_values_are_unknown(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    aioclient_mock: AiohttpClientMocker,
    week_rows: list[dict[str, Any]],
) -> None:
    newest = week_rows[-1] | {"flow_temperature": None, "flow": None}
    FakeApi(aioclient_mock, [*week_rows[:-1], newest])
    freezer.move_to(ALL_PUBLISHED)
    await async_setup_location(hass)
    states = _states(hass)
    assert states["flow_temperature"] == STATE_UNKNOWN
    assert states["temperature_difference"] == STATE_UNKNOWN
    assert states["flow_rate"] == STATE_UNKNOWN
    assert states["return_temperature"] != STATE_UNKNOWN


async def test_unavailable_before_any_row_and_while_the_api_fails(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    api: FakeApi,
) -> None:
    freezer.move_to(datetime(2026, 11, 16, 0, 0, tzinfo=UTC))  # nothing published yet
    entry = await async_setup_location(hass, backfill_days=0)
    coordinator = entry.runtime_data
    assert set(_states(hass).values()) == {STATE_UNAVAILABLE}

    freezer.move_to(ALL_PUBLISHED)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert STATE_UNAVAILABLE not in _states(hass).values()

    api.next_responses = [{"status": HTTPStatus.SERVICE_UNAVAILABLE}]
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert set(_states(hass).values()) == {STATE_UNAVAILABLE}

    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert STATE_UNAVAILABLE not in _states(hass).values()


async def test_sensors_follow_new_hours(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    api: FakeApi,
) -> None:
    """A fresh row has consumption 0 (filled in later); the reading change is shown."""
    freezer.move_to(ALL_PUBLISHED)
    entry = await async_setup_location(hass)
    last = api.rows[-1]
    api.rows.append(
        last
        | {
            "date": "2026-11-23T10:00:00Z",
            "consumption": 0,
            "reading_total": last["reading_total"] + 3000,
            "modified_at": "2026-11-23T11:15:00Z",
        }
    )
    freezer.move_to(datetime(2026, 11, 23, 11, 17, 2, tzinfo=UTC))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    states = _states(hass)
    assert states["last_hour_energy"] == "3.0"
    assert states["last_reading"] == "2026-11-23T10:00:00+00:00"


async def test_last_hour_energy_unknown_after_a_gap(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    api: FakeApi,
) -> None:
    """Without the hour before, the newest hour's energy is unknown, not a guess."""
    freezer.move_to(ALL_PUBLISHED)
    entry = await async_setup_location(hass)
    last = api.rows[-1]
    api.rows.append(
        last
        | {
            "date": "2026-11-23T11:00:00Z",  # the hour ending 10:00 is missing
            "consumption": 0,
            "reading_total": last["reading_total"] + 5000,
            "modified_at": "2026-11-23T12:15:00Z",
        }
    )
    freezer.move_to(datetime(2026, 11, 23, 12, 17, 2, tzinfo=UTC))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    states = _states(hass)
    assert states["last_hour_energy"] == STATE_UNKNOWN
    assert states["meter_reading"] == str((last["reading_total"] + 5000) / 1000)


def test_every_sensor_has_a_name_in_every_language() -> None:
    package = Path(__file__).parent.parent / "custom_components" / "lampovahti"
    for name in ("strings.json", "translations/en.json", "translations/fi.json"):
        sensors = json.loads((package / name).read_text(encoding="utf-8"))["entity"][
            "sensor"
        ]
        assert set(sensors) == {d.key for d in SENSORS}, name
        assert all(s["name"] for s in sensors.values()), name
