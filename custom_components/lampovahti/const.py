"""Constants for the LämpöVahti integration."""

from __future__ import annotations

from datetime import timedelta
from typing import Final

DOMAIN: Final = "lampovahti"

# Config entry and device name (DESIGN.md §5.5). Location names from the API are often a
# person's name or address, so they are only added when a key has several locations.
NAME: Final = "LämpöVahti"
# Shown as "<model> by <manufacturer>" on the device and integration pages (§5.4).
DEVICE_MODEL: Final = "LämpöVahti"
DEVICE_MANUFACTURER: Final = "Mika-Petteri Lundgren"

DEFAULT_BASE_URL: Final = "https://api-lampovahti.salonkaukolampo.fi/external/api"

CONF_LOCATION_ID: Final = "location_id"
CONF_BACKFILL_DAYS: Final = "backfill_days"

DEFAULT_BACKFILL_DAYS: Final = 365
MAX_BACKFILL_DAYS: Final = 3650
# Poll just after the provider publishes at about :15 past the hour (DESIGN.md §5.2).
POLL_MINUTE: Final = 17
POLL_RETRY_INTERVAL: Final = timedelta(minutes=5)
POLL_RETRIES: Final = 3

# Home Assistant rounds the refresh time down to the second; poll slightly after :17.
POLL_MARGIN: Final = timedelta(seconds=2)

# A reading drop must persist this many hours before it counts as a meter change (§4.4).
DECREASE_CONFIRM_HOURS: Final = 3

# Backfill (§5.2): extra hours before the requested history, so even 0 days imports the
# latest published hours plus a baseline hour; pause between chunk requests (seconds).
BACKFILL_EXTRA: Final = timedelta(hours=3)
BACKFILL_REQUEST_PAUSE: Final = 1.0

# Already-imported hours read back around a batch for the continuity checks (§4.3).
KNOWN_HOURS_WINDOW: Final = timedelta(days=7)
BACKFILL_CHUNK: Final = timedelta(days=31)
REQUEST_TIMEOUT_SECONDS: Final = 30

# A row's `date` is the END of the hour it describes (docs/DESIGN.md §3.1).
ROW_DATE_TO_HOUR_START: Final = timedelta(hours=-1)

STORAGE_VERSION: Final = 1

# Heat price entered by the user, per MWh in Home Assistant's currency (§5.8).
PRICE_MAX: Final = 10000.0
PRICE_STEP: Final = 0.01
