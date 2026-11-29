"""Config entry diagnostics (docs/DESIGN.md §5.6).

Everything that identifies the user or the meter is redacted: the API key, the meter
serial, the address fields and the location name (users often name a location by its
street address).
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .coordinator import LampoVahtiConfigEntry

TO_REDACT = {
    "api_key",
    "serial_number",
    "address",
    "postal_code",
    "city",
    "title",
    "location_name",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: LampoVahtiConfigEntry
) -> dict[str, Any]:
    """Return redacted diagnostics for one location."""
    coordinator = entry.runtime_data
    data = coordinator.data
    return async_redact_data(
        {
            "entry": {
                "title": entry.title,
                "data": dict(entry.data),
            },
            "statistic_id": coordinator.statistic_id,
            "last_update_success": coordinator.last_update_success,
            "last_exception": (
                None
                if coordinator.last_exception is None
                else repr(coordinator.last_exception)
            ),
            "sync_state": coordinator.state.as_dict(),
            "coordinator_data": None
            if data is None
            else {
                "last_success": data.last_success,
                "next_poll": data.next_poll,
                "cursor": data.cursor,
                "backfill_done": data.backfill_done,
                "held_back_from": data.held_back_from,
                "imported_hours": data.imported_hours,
                "rejected_rows": data.rejected_rows,
                "meter_changes": [asdict(change) for change in data.meter_changes],
                "newest_row": None
                if data.newest_row is None
                else asdict(data.newest_row),
            },
        },
        TO_REDACT,
    )
