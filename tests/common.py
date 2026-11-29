"""Shared helpers for tests that set up the integration with the fake API."""

from __future__ import annotations

from datetime import UTC, datetime

from homeassistant.const import CONF_API_KEY
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.lampovahti.const import (
    CONF_BACKFILL_DAYS,
    CONF_LOCATION_ID,
    DOMAIN,
)

API_KEY = "test-api-key-not-real"
ALL_PUBLISHED = datetime(2026, 11, 23, 11, 0, tzinfo=UTC)
"""By now every row of the reference week has been published."""


def make_entry(backfill_days: int = 10) -> MockConfigEntry:
    """The config entry of the reference location."""
    return MockConfigEntry(
        domain=DOMAIN,
        title="Kotitalo",
        unique_id="1001",
        data={
            CONF_API_KEY: API_KEY,
            CONF_LOCATION_ID: 1001,
            CONF_BACKFILL_DAYS: backfill_days,
        },
    )


async def async_setup_location(
    hass: HomeAssistant, backfill_days: int = 10
) -> MockConfigEntry:
    """Add and set up the reference location's entry."""
    entry = make_entry(backfill_days)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry
