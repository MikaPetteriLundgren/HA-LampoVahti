"""Brand icons shipped with the integration (custom_components/lampovahti/brand/)."""

from __future__ import annotations

from http import HTTPStatus
from pathlib import Path
import struct

from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

# Importing from the package also makes Home Assistant's custom-integration scan find
# this repository's custom_components instead of the test plugin's sample folder.
from custom_components.lampovahti.const import DOMAIN

BRAND = Path(__file__).parent.parent / "custom_components" / "lampovahti" / "brand"


@pytest.mark.parametrize(
    ("name", "size"),
    [
        ("icon.png", 256),
        ("dark_icon.png", 256),
        ("icon@2x.png", 512),
        ("dark_icon@2x.png", 512),
    ],
)
def test_icon_is_a_square_transparent_png(name: str, size: int) -> None:
    data = (BRAND / name).read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = struct.unpack(">II", data[16:24])
    assert (width, height) == (size, size)
    assert data[25] == 6  # colour type RGBA: transparent background


@pytest.mark.parametrize(
    ("requested", "served"),
    [
        ("icon.png", "icon.png"),
        ("dark_icon.png", "dark_icon.png"),
        ("icon@2x.png", "icon@2x.png"),
        ("dark_icon@2x.png", "dark_icon@2x.png"),
        ("logo.png", "icon.png"),  # no logo: Home Assistant falls back to the icon
        ("dark_logo.png", "dark_icon.png"),
    ],
)
async def test_home_assistant_serves_the_icons(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    enable_custom_integrations: None,
    requested: str,
    served: str,
) -> None:
    assert await async_setup_component(hass, "brands", {})
    client = await hass_client()
    response = await client.get(f"/api/brands/integration/{DOMAIN}/{requested}")
    assert response.status == HTTPStatus.OK
    assert await response.read() == (BRAND / served).read_bytes()
