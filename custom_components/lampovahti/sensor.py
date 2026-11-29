"""Sensors from the newest row (docs/DESIGN.md §5.4).

The energy sensors deliberately have no state class: with one, Home Assistant would
build its own statistics for them, stamped at poll time (the wrong hours), and offer
them in the Energy dashboard next to the correct external statistic (§4.1).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    EntityCategory,
    UnitOfEnergy,
    UnitOfTemperature,
    UnitOfVolumeFlowRate,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import CoordinatorData, LampoVahtiConfigEntry, LampoVahtiCoordinator
from .models import ConsumptionRow

PARALLEL_UPDATES = 0  # all data comes from the coordinator

ATTR_READING_TIME = "reading_time"


@dataclass(frozen=True, kw_only=True)
class LampoVahtiSensorEntityDescription(SensorEntityDescription):
    """A sensor whose value is computed from the newest row (and coordinator data)."""

    value_fn: Callable[[ConsumptionRow, CoordinatorData], float | datetime | None]


def _kwh(value: float | None) -> float | None:
    return None if value is None else value / 1000


def _difference(row: ConsumptionRow, _data: CoordinatorData) -> float | None:
    if row.flow_temperature is None or row.return_temperature is None:
        return None
    return round(row.flow_temperature - row.return_temperature, 2)


SENSORS: tuple[LampoVahtiSensorEntityDescription, ...] = (
    LampoVahtiSensorEntityDescription(
        key="meter_reading",
        translation_key="meter_reading",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        suggested_display_precision=0,
        value_fn=lambda row, _: _kwh(row.reading_total),
    ),
    LampoVahtiSensorEntityDescription(
        key="last_hour_energy",
        translation_key="last_hour_energy",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        suggested_display_precision=0,
        # From the meter reading, not `consumption`: the provider publishes the newest
        # row with consumption 0 and fills it in later (§5.4).
        value_fn=lambda _, data: data.newest_hour_energy,
    ),
    LampoVahtiSensorEntityDescription(
        key="flow_temperature",
        translation_key="flow_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda row, _: row.flow_temperature,
    ),
    LampoVahtiSensorEntityDescription(
        key="return_temperature",
        translation_key="return_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda row, _: row.return_temperature,
    ),
    LampoVahtiSensorEntityDescription(
        key="temperature_difference",
        translation_key="temperature_difference",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE_DELTA,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=_difference,
    ),
    LampoVahtiSensorEntityDescription(
        key="flow_rate",
        translation_key="flow_rate",
        native_unit_of_measurement=UnitOfVolumeFlowRate.CUBIC_METERS_PER_HOUR,
        device_class=SensorDeviceClass.VOLUME_FLOW_RATE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=3,
        value_fn=lambda row, _: row.flow,
    ),
    LampoVahtiSensorEntityDescription(
        key="last_reading",
        translation_key="last_reading",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda row, _: row.date,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: LampoVahtiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the sensors of one location."""
    coordinator = entry.runtime_data
    async_add_entities(
        LampoVahtiSensor(coordinator, description) for description in SENSORS
    )


class LampoVahtiSensor(CoordinatorEntity[LampoVahtiCoordinator], SensorEntity):
    """A value from the location's newest row."""

    _attr_has_entity_name = True
    entity_description: LampoVahtiSensorEntityDescription

    def __init__(
        self,
        coordinator: LampoVahtiCoordinator,
        description: LampoVahtiSensorEntityDescription,
    ) -> None:
        """Bind the sensor to its location's device."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.location_id}_{description.key}"
        self._attr_device_info = coordinator.device_info

    @property
    def _row(self) -> ConsumptionRow | None:
        return self.coordinator.data.newest_row if self.coordinator.data else None

    @property
    def available(self) -> bool:
        """Unavailable until there is a row, and while the API cannot be reached."""
        return super().available and self._row is not None

    @property
    def native_value(self) -> float | datetime | None:
        """The value from the newest row."""
        row = self._row
        data = self.coordinator.data
        return None if row is None else self.entity_description.value_fn(row, data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """When the newest row was measured (the end of its hour)."""
        row = self._row
        return None if row is None else {ATTR_READING_TIME: row.date.isoformat()}
