"""Diagnostics tests (docs/DESIGN.md §5.6)."""

from __future__ import annotations

import json
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.json import JSONEncoder
import pytest
from pytest_homeassistant_custom_component.syrupy import HomeAssistantSnapshotExtension
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)
from syrupy.assertion import SnapshotAssertion

from custom_components.lampovahti.diagnostics import async_get_config_entry_diagnostics

from .common import ALL_PUBLISHED, API_KEY, async_setup_location
from .fake_api import FakeApi

pytestmark = pytest.mark.usefixtures(
    "recorder_mock", "enable_custom_integrations", "no_backfill_pause"
)


async def test_diagnostics(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    aioclient_mock: AiohttpClientMocker,
    week_rows: list[dict[str, Any]],
    snapshot: SnapshotAssertion,
) -> None:
    # One row from another location, so a rejection count shows up.
    FakeApi(aioclient_mock, [*week_rows, week_rows[-1] | {"location_id": 9999}])
    freezer.move_to(ALL_PUBLISHED)
    entry = await async_setup_location(hass)

    result = await async_get_config_entry_diagnostics(hass, entry)
    assert result == snapshot

    text = json.dumps(result, cls=JSONEncoder)
    for secret in (API_KEY, "TEST00000001", "Kotitalo", "Testikatu", "Testikylä"):
        assert secret not in text
    assert result["coordinator_data"]["rejected_rows"] == {"wrong_location": 1}
    assert result["coordinator_data"]["imported_hours"] == 178


def test_snapshot_extension_does_not_depend_on_plugin_order(
    snapshot: SnapshotAssertion,
) -> None:
    # CI once used syrupy's own extension, looked in the wrong folder and failed.
    assert type(snapshot.extension) is HomeAssistantSnapshotExtension
