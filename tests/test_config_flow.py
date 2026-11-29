"""Tests for the config flow (docs/DESIGN.md §5.5)."""

from __future__ import annotations

from collections.abc import Generator
from http import HTTPStatus
from typing import Any
from unittest.mock import AsyncMock, patch

from homeassistant.components.recorder import Recorder
from homeassistant.config_entries import SOURCE_IGNORE, SOURCE_USER
from homeassistant.const import CONF_API_KEY
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)

from custom_components.lampovahti.api import API_KEY_HEADER
from custom_components.lampovahti.const import (
    CONF_BACKFILL_DAYS,
    CONF_LOCATION_ID,
    DEFAULT_BACKFILL_DAYS,
    DEFAULT_BASE_URL,
    DOMAIN,
)

from .conftest import load_json_fixture

LOCATIONS_URL = f"{DEFAULT_BASE_URL}/v1/locations/"
API_KEY = "test-api-key-not-real"
NEW_KEY = "test-new-key-not-real"


@pytest.fixture(autouse=True)
def _environment(recorder_mock: Recorder, enable_custom_integrations: None) -> None:
    """The integration depends on the recorder, which flows set up first."""


@pytest.fixture
def mock_setup_entry() -> Generator[AsyncMock]:
    """Keep the flow tests from setting up the integration itself."""
    with patch(
        "custom_components.lampovahti.async_setup_entry", return_value=True
    ) as mocked:
        yield mocked


def _mock_locations(aioclient_mock: AiohttpClientMocker, fixture: str) -> None:
    aioclient_mock.clear_requests()
    aioclient_mock.get(LOCATIONS_URL, json=load_json_fixture(fixture))


def _entry(location_id: int = 1001, title: str = "Kotitalo") -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title=title,
        unique_id=str(location_id),
        data={
            CONF_API_KEY: API_KEY,
            CONF_LOCATION_ID: location_id,
            CONF_BACKFILL_DAYS: DEFAULT_BACKFILL_DAYS,
        },
    )


async def _start(hass: HomeAssistant) -> dict[str, Any]:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {}
    return result


# --- User and location steps -------------------------------------------------------


async def test_single_location(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_setup_entry: AsyncMock,
) -> None:
    _mock_locations(aioclient_mock, "locations_single.json")
    result = await _start(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: f"  {API_KEY}\n"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "location"
    assert list(result["data_schema"].schema) == [CONF_BACKFILL_DAYS]
    assert result["description_placeholders"] == {"locations": "Kotitalo"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_BACKFILL_DAYS: 30}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "LämpöVahti"  # not the location name (§5.5)
    assert result["data"] == {
        CONF_API_KEY: API_KEY,
        CONF_LOCATION_ID: 1001,
        CONF_BACKFILL_DAYS: 30,
    }
    assert result["result"].unique_id == "1001"
    assert aioclient_mock.mock_calls[0][3][API_KEY_HEADER] == API_KEY
    assert len(mock_setup_entry.mock_calls) == 1


async def test_backfill_days_default_and_bounds(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_setup_entry: AsyncMock,
) -> None:
    _mock_locations(aioclient_mock, "locations_single.json")
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: API_KEY}
    )
    flow_id = result["flow_id"]
    for too_many in ({CONF_BACKFILL_DAYS: 3651}, {CONF_BACKFILL_DAYS: -1}):
        with pytest.raises(InvalidData):
            await hass.config_entries.flow.async_configure(flow_id, too_many)

    result = await hass.config_entries.flow.async_configure(flow_id, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_BACKFILL_DAYS] == DEFAULT_BACKFILL_DAYS


async def test_zero_backfill_days_is_allowed(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_setup_entry: AsyncMock,
) -> None:
    _mock_locations(aioclient_mock, "locations_single.json")
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: API_KEY}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_BACKFILL_DAYS: 0}
    )
    assert result["data"][CONF_BACKFILL_DAYS] == 0


async def test_several_locations_show_a_selector(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_setup_entry: AsyncMock,
) -> None:
    _mock_locations(aioclient_mock, "locations_multiple.json")
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: API_KEY}
    )
    assert result["step_id"] == "location"
    assert list(result["data_schema"].schema) == [CONF_LOCATION_ID, CONF_BACKFILL_DAYS]
    assert result["description_placeholders"] == {"locations": "Kotitalo, Kesämökki"}

    with pytest.raises(InvalidData):
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_LOCATION_ID: "9999", CONF_BACKFILL_DAYS: 365}
        )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_LOCATION_ID: "1002", CONF_BACKFILL_DAYS: 365}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "LämpöVahti Kesämökki"  # several: name tells apart
    assert result["data"][CONF_LOCATION_ID] == 1002
    assert result["result"].unique_id == "1002"


async def test_configured_locations_are_left_out(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_setup_entry: AsyncMock,
) -> None:
    _entry(1001).add_to_hass(hass)
    _mock_locations(aioclient_mock, "locations_multiple.json")
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: API_KEY}
    )
    # Only Kesämökki is left, so no selector.
    assert list(result["data_schema"].schema) == [CONF_BACKFILL_DAYS]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_BACKFILL_DAYS: 365}
    )
    # The key still has two locations, so the name is kept to tell them apart.
    assert result["title"] == "LämpöVahti Kesämökki"


async def test_all_locations_configured_aborts(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    _entry(1001).add_to_hass(hass)
    _mock_locations(aioclient_mock, "locations_single.json")
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: API_KEY}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "all_configured"


async def test_location_configured_meanwhile_aborts(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    _mock_locations(aioclient_mock, "locations_single.json")
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: API_KEY}
    )
    _entry(1001).add_to_hass(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_BACKFILL_DAYS: 365}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_ignored_location_can_be_added(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_setup_entry: AsyncMock,
) -> None:
    ignored = _entry(1001)
    ignored.source = SOURCE_IGNORE
    ignored.add_to_hass(hass)
    _mock_locations(aioclient_mock, "locations_single.json")
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: API_KEY}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_BACKFILL_DAYS: 365}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize(
    ("mock_kwargs", "error"),
    [
        ({"status": HTTPStatus.UNAUTHORIZED}, "invalid_auth"),
        ({"status": HTTPStatus.FORBIDDEN}, "invalid_auth"),
        ({"status": HTTPStatus.TOO_MANY_REQUESTS}, "cannot_connect"),
        ({"status": HTTPStatus.SERVICE_UNAVAILABLE}, "cannot_connect"),
        ({"exc": TimeoutError()}, "cannot_connect"),
        ({"text": "not json"}, "unknown"),
        ({"json": load_json_fixture("consumptions_empty.json")}, "no_locations"),
    ],
)
async def test_user_step_errors_and_recovery(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_setup_entry: AsyncMock,
    mock_kwargs: dict[str, Any],
    error: str,
) -> None:
    aioclient_mock.get(LOCATIONS_URL, **mock_kwargs)
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: API_KEY}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": error}

    _mock_locations(aioclient_mock, "locations_single.json")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: API_KEY}
    )
    assert result["step_id"] == "location"


async def test_unexpected_error_is_unknown(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    result = await _start(hass)
    with patch(
        "custom_components.lampovahti.config_flow.LampoVahtiClient.async_get_locations",
        side_effect=RuntimeError("boom"),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_API_KEY: API_KEY}
        )
    assert result["errors"] == {"base": "unknown"}
    assert "Unexpected error" in caplog.text
    assert API_KEY not in caplog.text


# --- Reauth and reconfigure ---------------------------------------------------


@pytest.mark.parametrize("step", ["reauth_confirm", "reconfigure"])
async def test_new_key_success(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_setup_entry: AsyncMock,
    step: str,
) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    if step == "reauth_confirm":
        result = await entry.start_reauth_flow(hass)
    else:
        result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == step
    # Home Assistant adds its own "name" placeholder to reauth flows.
    assert result["description_placeholders"]["location"] == "Kotitalo"

    _mock_locations(aioclient_mock, "locations_multiple.json")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: f" {NEW_KEY} "}
    )
    assert result["type"] is FlowResultType.ABORT
    expected = (
        "reauth_successful" if step == "reauth_confirm" else "reconfigure_successful"
    )
    assert result["reason"] == expected
    assert entry.data[CONF_API_KEY] == NEW_KEY
    assert entry.data[CONF_LOCATION_ID] == 1001
    assert aioclient_mock.mock_calls[0][3][API_KEY_HEADER] == NEW_KEY
    assert len(mock_setup_entry.mock_calls) == 1  # reloaded with the new key


@pytest.mark.parametrize("step", ["reauth_confirm", "reconfigure"])
@pytest.mark.parametrize(
    ("mock_kwargs", "error"),
    [
        ({"status": HTTPStatus.UNAUTHORIZED}, "invalid_auth"),
        ({"exc": TimeoutError()}, "cannot_connect"),
        ({"json": load_json_fixture("consumptions_empty.json")}, "no_locations"),
        (
            {
                "json": {
                    "count": 1,
                    "next": None,
                    "previous": None,
                    "results": [{"id": 2002, "name": "Muu kohde"}],
                }
            },
            "location_not_found",
        ),
    ],
)
async def test_new_key_errors_and_recovery(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_setup_entry: AsyncMock,
    step: str,
    mock_kwargs: dict[str, Any],
    error: str,
) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    if step == "reauth_confirm":
        result = await entry.start_reauth_flow(hass)
    else:
        result = await entry.start_reconfigure_flow(hass)

    aioclient_mock.get(LOCATIONS_URL, **mock_kwargs)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: NEW_KEY}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == step
    assert result["errors"] == {"base": error}
    assert entry.data[CONF_API_KEY] == API_KEY

    _mock_locations(aioclient_mock, "locations_single.json")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: NEW_KEY}
    )
    assert result["type"] is FlowResultType.ABORT
    assert entry.data[CONF_API_KEY] == NEW_KEY
