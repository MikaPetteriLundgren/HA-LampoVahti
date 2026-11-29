"""The heat price the user enters by hand (docs/DESIGN.md §5.8).

The Energy dashboard ignores a fixed price or a price entity for an external statistic,
so the integration turns this price into its own cost statistic instead.
"""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import PRICE_MAX, PRICE_STEP
from .coordinator import LampoVahtiConfigEntry, LampoVahtiCoordinator

PARALLEL_UPDATES = 0  # the value is local; setting it never calls the API


async def async_setup_entry(
    hass: HomeAssistant,
    entry: LampoVahtiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the heat price of one location."""
    async_add_entities([LampoVahtiHeatPrice(entry.runtime_data)])


class LampoVahtiHeatPrice(NumberEntity):
    """Heat price per MWh; a new value applies from the next hour on."""

    _attr_has_entity_name = True
    _attr_translation_key = "heat_price"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = 0.0
    _attr_native_max_value = PRICE_MAX
    _attr_native_step = PRICE_STEP
    _attr_should_poll = False

    def __init__(self, coordinator: LampoVahtiCoordinator) -> None:
        """Bind the price to its location's device."""
        self._coordinator = coordinator
        self._attr_unique_id = f"{coordinator.location_id}_heat_price"
        self._attr_device_info = coordinator.device_info
        self._attr_native_unit_of_measurement = (
            f"{coordinator.hass.config.currency}/MWh"
        )

    @property
    def native_value(self) -> float | None:
        """The price set most recently; unknown until one is set."""
        return self._coordinator.current_price

    async def async_set_native_value(self, value: float) -> None:
        """Save the price and, for the first one, price the imported history."""
        await self._coordinator.async_set_price(value)
        self.async_write_ha_state()
