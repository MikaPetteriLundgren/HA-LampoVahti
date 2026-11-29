"""Config flow for LämpöVahti (docs/DESIGN.md §5.5).

One config entry per location, `unique_id = str(location_id)`. Steps: `user` (API key),
`location` (location if several, history to import), `reauth_confirm` and `reconfigure`
(new API key that must still see the entry's location).
"""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_API_KEY
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
import voluptuous as vol

from .api import (
    LampoVahtiAuthError,
    LampoVahtiClient,
    LampoVahtiConnectionError,
    LampoVahtiRateLimitError,
    LampoVahtiResponseError,
)
from .const import (
    CONF_BACKFILL_DAYS,
    CONF_LOCATION_ID,
    DEFAULT_BACKFILL_DAYS,
    DOMAIN,
    MAX_BACKFILL_DAYS,
    NAME,
)
from .models import Location

_LOGGER = logging.getLogger(__name__)

API_KEY_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_API_KEY): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        )
    }
)


class LampoVahtiConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for LämpöVahti."""

    VERSION = 1

    def __init__(self) -> None:
        """Start with no key and no locations."""
        self._api_key = ""
        self._locations: list[Location] = []
        self._key_has_several_locations = False

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the API key and check it by listing the key's locations."""
        errors: dict[str, str] = {}
        if user_input is not None:
            api_key = user_input[CONF_API_KEY].strip()
            locations, error = await self._async_get_locations(api_key)
            if error is not None:
                errors["base"] = error
            else:
                configured = self._async_current_ids(include_ignore=False)
                self._locations = [
                    loc for loc in locations if str(loc.id) not in configured
                ]
                if not self._locations:
                    return self.async_abort(reason="all_configured")
                self._api_key = api_key
                self._key_has_several_locations = len(locations) > 1
                return await self.async_step_location()
        return self.async_show_form(
            step_id="user", data_schema=API_KEY_SCHEMA, errors=errors
        )

    async def async_step_location(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick the location (only if there are several) and the history to import."""
        if user_input is not None:
            if len(self._locations) == 1:
                location = self._locations[0]
            else:
                chosen = int(user_input[CONF_LOCATION_ID])
                location = next(loc for loc in self._locations if loc.id == chosen)
            await self.async_set_unique_id(str(location.id))
            self._abort_if_unique_id_configured()
            return self.async_create_entry(
                title=(
                    f"{NAME} {location.name}"
                    if self._key_has_several_locations
                    else NAME
                ),
                data={
                    CONF_API_KEY: self._api_key,
                    CONF_LOCATION_ID: location.id,
                    CONF_BACKFILL_DAYS: int(user_input[CONF_BACKFILL_DAYS]),
                },
            )

        fields: dict[vol.Marker, Any] = {}
        if len(self._locations) > 1:
            fields[vol.Required(CONF_LOCATION_ID)] = SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=str(loc.id), label=loc.name)
                        for loc in self._locations
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )
        fields[vol.Required(CONF_BACKFILL_DAYS, default=DEFAULT_BACKFILL_DAYS)] = (
            NumberSelector(
                NumberSelectorConfig(
                    min=0, max=MAX_BACKFILL_DAYS, step=1, mode=NumberSelectorMode.BOX
                )
            )
        )
        return self.async_show_form(
            step_id="location",
            data_schema=vol.Schema(fields),
            description_placeholders={
                "locations": ", ".join(loc.name for loc in self._locations)
            },
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start reauthentication after the API rejected the key."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for a new API key."""
        return await self._async_step_new_key(
            "reauth_confirm", self._get_reauth_entry(), user_input
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the API key."""
        return await self._async_step_new_key(
            "reconfigure", self._get_reconfigure_entry(), user_input
        )

    async def _async_step_new_key(
        self,
        step_id: str,
        entry: ConfigEntry,
        user_input: dict[str, Any] | None,
    ) -> ConfigFlowResult:
        """Shared by reauth and reconfigure: the new key must see the same location."""
        errors: dict[str, str] = {}
        if user_input is not None:
            api_key = user_input[CONF_API_KEY].strip()
            locations, error = await self._async_get_locations(api_key)
            if error is None and entry.data[CONF_LOCATION_ID] not in {
                loc.id for loc in locations
            }:
                error = "location_not_found"
            if error is None:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_API_KEY: api_key}
                )
            errors["base"] = error
        return self.async_show_form(
            step_id=step_id,
            data_schema=API_KEY_SCHEMA,
            errors=errors,
            description_placeholders={"location": entry.title},
        )

    async def _async_get_locations(
        self, api_key: str
    ) -> tuple[list[Location], str | None]:
        """Return (locations, None) or ([], error key)."""
        client = LampoVahtiClient(async_get_clientsession(self.hass), api_key)
        try:
            locations = await client.async_get_locations()
        except LampoVahtiAuthError:
            return [], "invalid_auth"
        except LampoVahtiConnectionError, LampoVahtiRateLimitError:
            return [], "cannot_connect"
        except LampoVahtiResponseError as err:
            _LOGGER.warning("Unexpected answer from the LämpöVahti API: %s", err)
            return [], "unknown"
        except Exception:
            _LOGGER.exception("Unexpected error while checking the LämpöVahti API key")
            return [], "unknown"
        if not locations:
            return [], "no_locations"
        return locations, None
