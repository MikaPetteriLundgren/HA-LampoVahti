"""Executable checks of what docs/DESIGN.md §4 assumes about Home Assistant's recorder.

These run against the real recorder from pytest-homeassistant-custom-component, so a
Home Assistant upgrade that breaks the statistics approach fails here first.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.components.recorder import Recorder
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers.recorder import get_instance
from homeassistant.util.unit_conversion import EnergyConverter
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.lampovahti.const import DOMAIN, ROW_DATE_TO_HOUR_START

STATISTIC_ID = f"{DOMAIN}:heat_energy_1001"

METADATA = StatisticMetaData(
    statistic_id=STATISTIC_ID,
    source=DOMAIN,
    name="Kotitalo heat energy",
    unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    unit_class=EnergyConverter.UNIT_CLASS,
    mean_type=StatisticMeanType.NONE,
    has_sum=True,
)

PERIOD_START = datetime(2026, 11, 15, tzinfo=UTC)  # before the oldest row
PERIOD_END = datetime(2026, 11, 24, tzinfo=UTC)


def _to_statistic(row: dict[str, Any], offset_kwh: float) -> StatisticData:
    """The conversion rule from DESIGN.md §4.2, inlined for this check only."""
    kwh = row["reading_total"] / 1000
    start = datetime.fromisoformat(row["date"]) + ROW_DATE_TO_HOUR_START
    return StatisticData(start=start, state=kwh, sum=kwh + offset_kwh)


def _baseline_offset(rows: list[dict[str, Any]]) -> float:
    """Offset that gives the oldest row sum 0 (§4.2)."""
    return -rows[0]["reading_total"] / 1000


async def _read_back(hass: HomeAssistant, period: str = "hour") -> list[Any]:
    result = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        PERIOD_START,
        PERIOD_END,
        {STATISTIC_ID},
        period,
        None,
        {"state", "sum", "change"},
    )
    return result.get(STATISTIC_ID, [])


async def test_first_hour_change_counts_from_zero(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    week_rows: list[dict[str, Any]],
) -> None:
    """Why the oldest sum must be 0 (§4.2).

    With no earlier statistic, Home Assistant reports the first hour's change as its
    whole sum. A bare meter reading as sum would put the meter total on the dashboard.
    """
    async_add_external_statistics(
        hass, METADATA, [_to_statistic(r, 0.0) for r in week_rows]
    )
    await async_wait_recording_done(hass)

    first_hour = (await _read_back(hass))[0]
    first_day = (await _read_back(hass, "day"))[0]
    meter_total = week_rows[0]["reading_total"] / 1000
    assert first_hour["change"] == meter_total
    assert first_day["change"] > meter_total


async def test_baseline_sum_gives_correct_hourly_change(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    week_rows: list[dict[str, Any]],
) -> None:
    """Readings plus the baseline offset give per-hour changes equal to consumption."""
    offset = _baseline_offset(week_rows)
    async_add_external_statistics(
        hass, METADATA, [_to_statistic(r, offset) for r in week_rows]
    )
    await async_wait_recording_done(hass)

    stats = await _read_back(hass)
    assert len(stats) == len(week_rows)
    assert stats[0]["sum"] == 0.0
    assert stats[0]["change"] == 0.0
    assert stats[0]["state"] == week_rows[0]["reading_total"] / 1000

    by_start = {datetime.fromtimestamp(s["start"], UTC): s for s in stats}
    spike = by_start[datetime(2026, 11, 17, 20, tzinfo=UTC)]
    assert spike["change"] == 8.0  # the portal's 22-23 Helsinki hour
    for row in week_rows[1:]:
        start = datetime.fromisoformat(row["date"]) - timedelta(hours=1)
        assert by_start[start]["change"] == row["consumption"] / 1000

    days = await _read_back(hass, "day")
    total_after_first = sum(r["consumption"] for r in week_rows[1:]) / 1000
    assert sum(d["change"] for d in days) == total_after_first


async def test_out_of_order_and_repeated_imports_converge(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    week_rows: list[dict[str, Any]],
) -> None:
    """Every hour is independent: order and repetition do not matter (§4.2)."""
    offset = _baseline_offset(week_rows)
    half = len(week_rows) // 2
    newer, older = week_rows[half:], week_rows[:half]
    for batch in (newer, older, newer):
        async_add_external_statistics(
            hass, METADATA, [_to_statistic(r, offset) for r in batch]
        )
        await async_wait_recording_done(hass)

    stats = await _read_back(hass)
    assert [s["sum"] for s in stats] == [
        r["reading_total"] / 1000 + offset for r in week_rows
    ]
