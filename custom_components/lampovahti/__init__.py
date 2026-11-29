"""The LämpöVahti integration (docs/DESIGN.md).

Setting up an entry creates the API client and the coordinator, runs the first refresh
(which backfills on a first run), stores the coordinator in `entry.runtime_data` and
adds the sensors. While Home Assistant is still starting, the first refresh waits until
it has started (§5.2).
"""

from __future__ import annotations

from homeassistant.const import CONF_API_KEY, Platform
from homeassistant.core import CoreState, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store

from .api import LampoVahtiClient
from .const import DOMAIN, STORAGE_VERSION
from .coordinator import (
    LampoVahtiConfigEntry,
    LampoVahtiCoordinator,
    meter_change_issue_prefix,
    storage_key,
)

PLATFORMS: list[Platform] = [Platform.NUMBER, Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: LampoVahtiConfigEntry) -> bool:
    """Set up one location from a config entry."""
    client = LampoVahtiClient(async_get_clientsession(hass), entry.data[CONF_API_KEY])
    coordinator = LampoVahtiCoordinator(hass, entry, client)
    entry.runtime_data = coordinator
    if hass.state is CoreState.running:
        await coordinator.async_config_entry_first_refresh()
    else:
        # The recorder writes nothing until Home Assistant has started, and a refresh
        # waits for its rows to be written (cursor safety), so refreshing now would
        # hold up startup until it times out. Poll as soon as startup is done instead.
        await coordinator.async_load_state()

        async def _async_first_refresh(_hass: HomeAssistant) -> None:
            await coordinator.async_refresh()

        entry.async_on_unload(async_at_started(hass, _async_first_refresh))

    # A coordinator only schedules refreshes while it has listeners. The statistic must
    # stay up to date even with every sensor disabled, so keep one listener always.
    entry.async_on_unload(coordinator.async_add_listener(_keep_polling))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: LampoVahtiConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: LampoVahtiConfigEntry) -> None:
    """Delete the sync state and repair issues; statistics stay (§5.3)."""
    await Store(hass, STORAGE_VERSION, storage_key(entry.entry_id)).async_remove()
    prefix = meter_change_issue_prefix(entry.entry_id)
    for domain, issue_id in list(ir.async_get(hass).issues):
        if domain == DOMAIN and issue_id.startswith(prefix):
            ir.async_delete_issue(hass, DOMAIN, issue_id)


@callback
def _keep_polling() -> None:
    """Listener that does nothing; see async_setup_entry."""
