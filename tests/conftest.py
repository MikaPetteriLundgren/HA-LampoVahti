"""Shared test helpers and fixtures.

Tests that set up the integration in Home Assistant must request the
`enable_custom_integrations` fixture (from pytest-homeassistant-custom-component).
It is not autouse, so pure unit tests run without a `hass` instance.

Tests that need a real recorder request `recorder_mock` BEFORE `hass`:

    async def test_x(recorder_mock: Recorder, hass: HomeAssistant) -> None: ...
"""

from __future__ import annotations

from collections.abc import Generator
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.syrupy import HomeAssistantSnapshotExtension
from syrupy.assertion import SnapshotAssertion

FIXTURES_DIR = Path(__file__).parent / "fixtures"


@pytest.fixture
def snapshot(snapshot: SnapshotAssertion) -> SnapshotAssertion:
    """Always use Home Assistant's snapshot extension (files in tests/snapshots/).

    Both syrupy and the Home Assistant test plugin define `snapshot`, and which one
    wins depends on the order the plugins load, which differs between installs. That
    once made CI look in the wrong folder. A conftest fixture always wins.
    """
    return snapshot.use_extension(HomeAssistantSnapshotExtension)


def load_json_fixture(name: str) -> dict[str, Any]:
    """Load a JSON fixture from tests/fixtures."""
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


@pytest.fixture
def week_payload() -> dict[str, Any]:
    """One real week of consumption rows (redacted), as the API returns it."""
    return load_json_fixture("consumptions_week.json")


@pytest.fixture
def week_rows(week_payload: dict[str, Any]) -> list[dict[str, Any]]:
    """The rows of the real week, oldest first."""
    return week_payload["results"]


@pytest.fixture
def no_backfill_pause() -> Generator[None]:
    """Skip the 1 s pause between backfill requests."""
    with patch("custom_components.lampovahti.coordinator.BACKFILL_REQUEST_PAUSE", 0):
        yield
