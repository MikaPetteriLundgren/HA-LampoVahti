# LämpöVahti for Home Assistant — design brief

Status: approved design. Phases 1–5 implemented in code and tests; the manual tests of phase 5
(`scripts/develop`, then the home instance) are still to do.
Owner: Miksu Lundgren.
Target: Home Assistant 2026.10 or newer, Python 3.14.

## 1. Goal

A custom integration (`custom_components/lampovahti`, domain `lampovahti`) that brings district
heating data from Salon Kaukolämpö's LämpöVahti API into Home Assistant so that:

1. Heat energy appears on the **Energy dashboard** with every hour in the **correct hour**,
   including history from before the integration was installed.
2. Late, out-of-order and corrected data from the provider is handled without manual work.
3. Supply and return temperature, flow rate and the meter reading are available as sensors.

When these pull in different directions, **fresh data comes first**: new hours should reach Home
Assistant as soon as the provider publishes them (§5.2), and nothing in normal operation waits
for the user (§4.4). Correct history is valuable, but secondary.

### Non-goals (for v1)

- Controlling anything (the API is read-only).
- Estimated (gap-filled) rows. Only real readings (`status=read`) are imported. See §3.6.
- Fixed fees (Salon Kaukolämpö's basic fee by contracted power). The Energy dashboard only
  handles per-energy prices; costs come from a price per MWh the user enters (§5.8, phase 6).
- Publishing to HACS's default store. The repo is HACS-compatible as a custom repository.

## 2. The API

Base URL: `https://api-lampovahti.salonkaukolampo.fi/external/api`
OpenAPI schema (public, no key needed): `/external/api/schema/`
Interactive docs: `/external/api/docs/`

- **Auth:** header `X-API-Key: <key>`. Keys are created by the user in the LämpöVahti portal's
  Account section.
- **Rate limits:** 60 requests/minute and 10,000 requests/day per key. Exceeding returns HTTP 429.
- **`GET /v1/locations/`** — locations the key can see. Paginated (`page`, `page_size` 1–2000,
  default 200). Fields: `id`, `name`, `address`, `postal_code`, `city`.
- **`GET /v1/consumptions/`** — hourly rows. Paginated (`page`, `page_size` 1000–50000,
  default 10000). Query parameters:
  - `start`, `end`: UTC ISO 8601, `end` exclusive. Required unless `modified_since` is given.
  - `modified_since`: UTC ISO 8601. Returns rows with `modified_at >= value`, ordered by
    `modified_at` ascending.
  - `location_id`: optional; omitting returns all locations. **Always pass it.**
  - `status`: `read` (default) or `estimated` (also include gap-filled rows).
- **Response envelope:** `{count, next, previous, results}`. `next` is an absolute URL or null.
- **Row fields:**

| Field | Type | Meaning |
|---|---|---|
| `location_id` | int | |
| `date` | str, UTC | **End** of the hour the row describes (confirmed, §3.1) |
| `consumption` | int, Wh | Energy used during the hour |
| `reading_total` | float or null, Wh | Cumulative meter reading at `date`. Null on estimated rows |
| `flow_temperature` | float or null, °C | Supply temperature, point sample |
| `return_temperature` | float or null, °C | Return temperature, point sample |
| `flow` | float or null, m³/h | Flow rate, point sample |
| `serial_number` | str | Meter serial; empty string if unknown |
| `status` | `read` or `estimated` | |
| `modified_at` | str or null, UTC | When the row last changed on the provider side |

## 3. Facts established from real data

Source: one week of real data (16–23 Nov 2026, 178 rows), now in
`tests/fixtures/consumptions_week.json` with the serial number and location id replaced.

### 3.1 Hour alignment — `date` is the END of the hour

The row dated `2026-11-17T21:00:00Z` (8 kWh) is shown in the LämpöVahti portal as
22:00–23:00 Helsinki time, i.e. 20:00–21:00 UTC. Therefore:

- A row describes the interval **[`date` − 1 h, `date`)**.
- `reading_total` is the meter value at `date`.
- `consumption[n] == reading_total[n] − reading_total[n−1]` held for all 177 consecutive pairs.

Home Assistant labels hourly statistics by the **start** of the hour, so:

> **statistic `start` = `date` − 1 hour.** This is the single most important rule in the design.

### 3.2 Resolution

The meter counts in whole kWh. `consumption` is always a multiple of 1000 Wh and `reading_total`
is always a whole number of kWh. Typical hours are 1–3 kWh with occasional 7–8 kWh spikes.

### 3.3 Publication timing

- Normally an hour appears about **1 h 15 min after it ends** (rows land at :15 past the hour).
- **Nightly batch:** the hours ending 00:00, 01:00 and 02:00 UTC are published together at about
  03:15 UTC.
- **Outages happen:** in the sample, 33 consecutive hours were published 1–1.5 days late.

### 3.4 Late data arrives out of order

The 33 late hours arrived in two batches, and **the newer half arrived first**:
hours ending 16 Nov 19:00 – 17 Nov 14:00 UTC got `modified_at` 17 Nov 15:15, and the older hours
ending 16 Nov 06:00 – 18:00 got `modified_at` 17 Nov 16:15. The integration must never assume that
`modified_at` order matches `date` order.

### 3.5 Temperatures and flow are point samples

When no heat is drawn, return temperature falls to about 24 °C and flow to about 0.02 m³/h. They
behave like instantaneous samples at `date`, not hourly averages. Present them as "latest reading",
not as hourly means.

### 3.6 Estimated rows

Fetching the same week with `status=estimated` returned exactly the same 178 rows, all `read`. No
estimated rows exist in the sample. v1 ignores estimated rows: real readings arriving later fix
the totals automatically (§4.2), and estimates would only be overwritten.

## 4. Statistics design

### 4.1 Statistic

One external statistic per location:

```python
StatisticMetaData(
    statistic_id=f"{DOMAIN}:heat_energy_{location_id}",
    source=DOMAIN,
    name=f"{location_name} heat energy",
    unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    unit_class=EnergyConverter.UNIT_CLASS,  # "energy"
    mean_type=StatisticMeanType.NONE,
    has_sum=True,
)
```

Written with `homeassistant.components.recorder.statistics.async_add_external_statistics`.
`mean_type` and `unit_class` are mandatory from HA 2026.11 (checked against HA 2026.10.4 source);
do not use the deprecated `has_mean`.

The Energy dashboard has no district-heating category. The user adds this statistic under
**Gas consumption**, which accepts energy units (kWh). Document this in the README.

### 4.2 Sums follow the meter reading — every hour is independent

For a row with `reading_total` R (Wh) that belongs to meter segment *s* (§4.4):

```python
StatisticData(
    start=row.date - timedelta(hours=1),  # §3.1
    state=R / 1000,  # kWh, the meter reading
    sum=R / 1000 + s.offset_kwh,  # kWh
)
```

The offset is a constant per segment. For the first segment it is minus the reading of the oldest
imported row, so **the oldest statistic has `sum` 0**.

Why the sum must start at 0: when no earlier statistic exists, Home Assistant reports the first
hour's change as its whole `sum` (checked in `tests/test_ha_assumptions.py`). With the bare meter
reading as `sum`, the Energy dashboard would show the entire meter total (about 19 MWh in the
reference data) in the oldest imported hour, and in its day, month and year.

Using the meter reading plus a constant (rather than accumulating `consumption`) is the key
robustness decision:

- **Each hour's statistic depends only on its own row and its segment.** Importing hours in any
  order, twice, or after a gap always gives the same final state. No "rewrite everything after the
  changed hour" logic is needed.
- The dashboard shows hour *h* as `sum(h) − sum(h−1)`. If an hour is missing, its energy shows up
  in the next existing hour; when the missing hour arrives later, the split becomes correct.
- The oldest imported hour is the baseline and shows 0. Backfill starts a few hours earlier than
  the history the user asked for to compensate (`BACKFILL_EXTRA`, §5.2).
- Rows older than the first segment are rejected, because their `sum` would be negative.
- The first segment is created from the oldest row of the first batch that has any rows, during
  backfill or, if the backfill found nothing, in the steady state.

`consumption` is not used for statistics or sensors, only for validation (§4.3). The provider
publishes the newest row with `consumption` 0 and fills it in later without changing
`modified_at` (seen on every fresh hour on 2026-11-27), so it cannot be relied on.

### 4.3 Row validation

Applied in a pure function before anything is written. Rows rejected by these per-row checks are
logged at debug level with the reason. Every rejection, including the §4.4 skips (logged at
warning level), is counted in diagnostics.

- Skip rows whose `location_id` differs from the config entry's location.
- Skip `status != "read"` and rows with `reading_total is None`.
- Skip rows whose `date` is not on a whole UTC hour.
- Skip rows dated in the future (more than 5 minutes ahead of now).
- Deduplicate by `date`, keeping the row with the latest `modified_at`. A null `modified_at`
  counts as oldest; on a tie the row that came last in the response wins.
- Consistency check: if the hour before is known and in the same segment,
  `sum(h) − sum(h−1) == consumption / 1000`. A mismatch is logged at warning level but the row is
  still imported (`reading_total` is the source of truth). Exception: on the newest hour,
  `consumption` 0 with a rising reading is the provider's normal "not filled in yet" (§4.2) and
  is logged at debug level only.

"Known" includes hours already imported, not just the current batch. The coordinator passes the
already-imported sums from `KNOWN_HOURS_WINDOW` (7 days) before the batch's oldest row onwards to
the pure check. In steady state a batch is one or two
rows, and late rows are *older* than what was already imported, so each row must be compared with
its neighbours in `date` order, never with the newest known row.

### 4.4 Meter changes

The sync state (§5.3) holds a list of **meter segments**, each with `start` (the `date` of its
first row), `serial_number` and `offset_kwh`. A row belongs to the last segment whose `start` is
not after its `date`. The first segment is created from the oldest imported row (§4.2).

Fresh data matters more than waiting for the user (§1), so a meter change is handled
**automatically**: importing never waits for the user to confirm anything. The checks walk the
already-imported hours and the new rows in `date` order (not arrival order). Only new rows
trigger them; already-imported hours are never rewritten by these checks.

- **Serial change:** a row's `serial_number` differs from its segment's. An empty serial means
  "unknown" and never counts. A new serial is a clear sign of a new meter, so it is acted on at
  once.
- **Reading went backwards:** a row's sum is lower than the highest earlier sum. A single bad row
  must not cause a permanent jump on the dashboard, so this needs confirmation:
  - if a later hour returns to the earlier level, the low rows were a glitch: they are skipped
    (warning logged, counted);
  - if the reading stays lower for `DECREASE_CONFIRM_HOURS` (3) available hours in a row, it is a
    meter reset or replacement;
  - until one of these is known, rows from the first low hour on are held back, and each sync also
    fetches from that hour with `start`/`end` (the held-back rows may be older than the cursor).
    The hour is saved as `held_back_from` in the sync state (§5.3) so this survives a restart.
    In this rare case energy statistics are delayed by about three hours; sensors keep updating
    from the newest row.
- **Late row above a later imported hour:** a late or corrected row whose sum would be higher than
  an already-imported later hour is skipped (warning logged, counted), because writing it would
  leave that later hour lower than an earlier one.

When a change is confirmed:

- A new segment starts at that hour. If the reading went down, `offset_kwh = previous sum − new
  reading`, so new readings continue from the old sum (the change hour itself shows 0). If it did
  not (only the serial changed), the current offset is kept, so no energy is lost. Importing
  continues in the same sync.
- Raise a Home Assistant repair issue for information only (not fixable, the user can ignore it):
  "The meter seems to have changed at …; readings continue from the previous total." Log a
  warning with the hours involved. The issue (`meter_changed`) is persistent, has one id per
  change (`meter_changed_<entry_id>_<timestamp>`), shows the start of the change hour in local
  time, and is deleted when the config entry is removed.
- A late or corrected row from before the change still uses the old segment's offset, so it
  lands correctly. This is why the offset is per segment, not a single value.

In every case, no statistic is written whose sum would be lower than the sum of an earlier hour.

## 5. Architecture

```
custom_components/lampovahti/
  __init__.py        async_setup_entry / async_unload_entry, entry.runtime_data
  manifest.json
  const.py
  api.py             LampoVahtiClient — no Home Assistant imports
  models.py          dataclasses: Location, ConsumptionRow — no Home Assistant imports
  statistics.py      pure: rows -> validated rows -> StatisticData; plus the recorder writer
  coordinator.py     DataUpdateCoordinator: backfill, incremental sync, cursor
  sensor.py          entities from the latest row
  config_flow.py     user, location, reauth, reconfigure
  diagnostics.py     redacted diagnostics
  strings.json
  translations/en.json, translations/fi.json
  brand/             icon.png, icon@2x.png, dark_icon.png, dark_icon@2x.png
```

`brand/` holds the integration's icon (256 × 256 and 512 × 512 PNG, transparent, light and dark
theme). Home Assistant 2026.10 serves a custom integration's brand images from this folder, so
no submission to the central brands repository is needed; logos fall back to the icon. The SVG
sources are in `docs/brand/`.

### 5.1 `api.py`

- `LampoVahtiClient(session: aiohttp.ClientSession, api_key: str, base_url: str = DEFAULT)`.
- `async_get_locations() -> list[Location]`
- `async_get_consumptions(*, location_id, start=None, end=None, modified_since=None)
  -> list[ConsumptionRow]` — follows `next` until null. Needs `modified_since`, or both `start`
  and `end`; anything else is a programming error (`ValueError`). Times must be timezone-aware
  and are sent as UTC ISO 8601 with `Z`, keeping microseconds (the cursor has them). Rows are
  returned in API order; `status` is not sent, so the API's default `read` applies (§3.6).
- Exceptions (in `api.py`): `LampoVahtiError` base; `LampoVahtiAuthError` (401/403);
  `LampoVahtiRateLimitError` (429, with `retry_after` in seconds from the `Retry-After` header,
  given either as seconds or as an HTTP date, None if absent or unreadable);
  `LampoVahtiConnectionError` (timeouts, connection errors, 5xx); `LampoVahtiResponseError`
  (any other unexpected status, unparseable body, wrong envelope, a row or location that
  `models.py` cannot parse, or a `next` link that repeats).
- **Security:** before following `next`, check that its scheme, host and port match `base_url`.
  Redirects are not followed (a 3xx is a `LampoVahtiResponseError`), because aiohttp would send
  the `X-API-Key` header on to the redirect target. Never send the API key to any other host.
  Test both.
- Timeouts: 30 s per request (`REQUEST_TIMEOUT_SECONDS`).
- Timestamps are parsed by `models.py` (timezone-aware UTC, `Z` and `+00:00` both accepted).
- The session comes from `async_get_clientsession(hass)` in the integration; the client itself
  (`api.py`) and `models.py` must not import Home Assistant (a test checks this). Error messages
  never include the API key.

### 5.2 `coordinator.py`

`LampoVahtiCoordinator(DataUpdateCoordinator[CoordinatorData])`, one per config entry.

- **Poll schedule, timed to publication (§3.3):** freshness comes first, so poll just after
  rows are published instead of on a fixed interval. Poll at `POLL_MINUTE` (:17) past every hour.
  If the newest expected hour (the one ending at the start of the previous clock hour) has not
  arrived, retry every `POLL_RETRY_INTERVAL` (5 min) up to `POLL_RETRIES` (3) times — :22, :27,
  :32 — then wait for the next :17. New data typically appears 1 h 17 min after the hour ends,
  and at most about 1 h 32 min unless the provider is late. That is at most 96 requests/day,
  far inside the 10,000/day limit. Schedule the next poll after each refresh (set
  `update_interval` to the time until it, plus `POLL_MARGIN` of 2 s: Home Assistant rounds the
  refresh time down to the second, which could otherwise fire a poll just before :17). The
  schedule is set before the work starts too, so even an unexpected error keeps it.
- **Setup while Home Assistant starts:** the recorder writes nothing until Home Assistant has
  started, and a refresh waits for its rows to be written (cursor safety, below). A first refresh
  during startup would therefore hold up startup until the bootstrap timeout (5 min) cancels the
  entry — this happened in the dev instance on 2026-11-29. So when Home Assistant is not yet
  running, `async_setup_entry` only loads the saved state and runs the first refresh once
  Home Assistant has started (`async_at_started`); until then the sensors are unavailable. When
  the entry is added or reloaded while Home Assistant is running, the first refresh runs during
  setup as before.
- **Polling without entities:** a `DataUpdateCoordinator` only schedules refreshes while it has
  listeners. The statistic must stay up to date even with every sensor disabled, so
  `async_setup_entry` registers one listener that does nothing.
- **First run (backfill):** when no sync state exists, fetch history with `start`/`end` in
  31-day chunks, oldest first, from `backfill_days` plus `BACKFILL_EXTRA` (3 h) ago up to the end
  of the current hour. The extra hours mean even `backfill_days = 0` imports the latest published
  hours plus a baseline hour. The API's own history limit is unknown, so empty chunks are simply
  skipped — both leading ones (history shorter than `backfill_days`) and ones in the middle (an
  outage). Do not stop at an empty chunk: going oldest first, the first chunks are the likeliest
  to be empty. After each chunk, write its statistics and save progress (`backfill_next`), so a
  restart resumes instead of starting over. Pause `BACKFILL_REQUEST_PAUSE` (1 s) between chunk
  requests, well inside 60 requests/minute.
- **Statistic already exists:** removing the integration keeps its statistics (§5.3). If the
  statistic already has hours when the backfill starts, create the first segment from the
  **newest** existing hour (`start` = that hour's row `date`, `offset_kwh` = its `sum` − its
  `state`) and start the backfill there. New hours line up with the old ones, and hours that are
  already imported are not fetched again. The newest hour is used rather than the oldest because
  it carries the offset of the latest meter segment, and `get_last_statistics` finds it without
  reading the whole history. The segment's serial is filled in from the first row that has one.
- **Steady state:** `modified_since = cursor`. The cursor starts at the time the backfill began,
  so rows changed while the backfill ran come back once more; after that it is the highest
  `modified_at` seen. Because the filter is `>=`, the newest rows come back again each time; that
  is harmless (§4.2).
- **Cursor safety:** advance and save the cursor only after the recorder has written the rows.
  If anything fails, the next run repeats the same request. Do **not** rely on
  `Recorder.async_block_till_done()`: it returns at once when the recorder's queue is empty,
  even while the recorder thread is still running the import it has just taken off the queue
  (found 2026-11-29 through a flaky test). Instead, after queueing the import, queue the
  recorder's own `SynchronizeTask` and wait for it; the recorder runs its queue in order, so it
  completes only after the import is committed. Then read the hours back and compare their
  sums. The recorder re-queues an import after a temporary database error, behind the
  synchronize task, so wait and check up to `WRITE_CHECKS` (3) times; if the hours still cannot
  be read back, the write fails and the cursor stays where it was.
- **Meter changes** (§4.4): a confirmed change adds a segment, logs a warning and is listed in
  the coordinator data, and importing continues in the same refresh. Phase 5 turns the list into
  a repair issue. An unconfirmed drop is saved as `held_back_from`, and every refresh re-fetches
  from that hour until it is resolved.
- **Errors:** auth error → `ConfigEntryAuthFailed` (starts reauth). Rate limit → `UpdateFailed`
  and no poll before `Retry-After` (if given) or the next :17, whichever is later. Connection or
  response errors → `UpdateFailed`; the next poll follows the normal schedule (a retry slot if
  one is left this hour, otherwise the next :17). Errors during backfill keep the progress
  already saved.
- **Data exposed to sensors** (`CoordinatorData`): the newest valid row by `date` (also while
  rows are held back), `last_success`, `next_poll`, `cursor`, `backfill_done`, `held_back_from`,
  the number of hour statistics written, rejected rows by reason, and confirmed meter changes.
- The coordinator is the config entry's `runtime_data`; `LampoVahtiConfigEntry` is defined in
  `coordinator.py`.

### 5.3 Persistent state

`homeassistant.helpers.storage.Store`, key `lampovahti.<entry_id>`, versioned:

```json
{"version": 1, "cursor": "2026-11-23T10:15:25.786388Z", "backfill_done": true,
 "backfill_oldest": "2025-11-22T00:00:00Z", "backfill_next": "2026-11-23T12:00:00Z",
 "held_back_from": null,
 "segments": [{"start": "2025-11-22T00:00:00Z", "serial_number": "…", "offset_kwh": -12345.0}]}
```

`backfill_next` is where the backfill continues after a restart. `held_back_from` is the row
`date` of an unconfirmed reading drop (§4.4), otherwise null. A saved state that cannot be read
is logged and replaced by a fresh one; existing statistics are kept and new hours line up with
them (§5.2).

Removing the config entry removes the store. It does **not** delete the imported statistics;
the user can delete them in Developer tools → Statistics (mention in README).

### 5.4 Sensors

One device per location (manufacturer "Mika-Petteri Lundgren", the integration's author; model
"LämpöVahti"; name = the config entry title, §5.5). Home Assistant shows this as "LämpöVahti by
Mika-Petteri Lundgren". All entities use `_attr_has_entity_name = True` and translation keys.

| Key | Unit | Device class | State class | Source |
|---|---|---|---|---|
| `meter_reading` | kWh | energy | none | `reading_total / 1000` of newest row |
| `last_hour_energy` | kWh | energy | none | `sum(h) − sum(h−1)` of the newest row's hour |
| `flow_temperature` | °C | temperature | measurement | newest row |
| `return_temperature` | °C | temperature | measurement | newest row |
| `temperature_difference` | °C | temperature_delta | measurement | flow − return |
| `flow_rate` | m³/h | volume_flow_rate | measurement | newest row |
| `last_reading` | — | timestamp | — | `date` of newest row |

Every sensor has an attribute `reading_time` (the row's `date`).

`last_hour_energy` is the change of the imported sum over the newest row's hour, i.e. the same
number the Energy dashboard shows for that hour, not `consumption` (which is 0 when the row is
first published, §4.2). It is **unknown** when that hour or the one before it is not imported
(a gap, or a reading drop still held back) or when a meter change lies between them.

**Energy sensors deliberately have no state class.** With `total_increasing`, Home Assistant would
build its own statistics for them, stamped at poll time — the wrong hours — and they would appear
in the Energy dashboard picker next to the correct external statistic. The external statistic
(§4.1) is the only energy statistic this integration creates.

Implementation details:

- `unique_id = f"{location_id}_{key}"`; device identifier `(DOMAIN, str(location_id))`.
- A sensor is **unavailable** until the coordinator has a row, and while the last refresh
  failed (the default for coordinator entities). A value that is null in the newest row is
  **unknown**; the temperature difference is unknown if either temperature is.
- `last_reading` is a diagnostic entity. The temperature difference is rounded to 0.01 °C.
  Display precision: 0 decimals for kWh, 1 for °C, 3 for m³/h.
- The sensors only read coordinator data (`PARALLEL_UPDATES = 0`).

### 5.5 Config flow

1. **User step:** API key (password field, surrounding whitespace stripped). Validate by calling
   `async_get_locations()`. Errors: `invalid_auth` (401/403), `cannot_connect` (connection,
   timeout, 5xx, 429), `no_locations`, `unknown` (unexpected answer or exception, logged without
   the key). Locations that already have an entry are left out; if none remain, abort
   `all_configured`. Ignored entries do not count, so an ignored location can still be added.
2. **Location step:** always shown, because it asks `backfill_days` (number box, 0–3650,
   default 365). The location selector is part of it only when several locations remain.
3. One config entry per location: title "LämpöVahti", or "LämpöVahti <location name>" when the
   key sees several locations. Location names from the API are often a person's name or
   address, so they are left out unless needed to tell entries apart. The title also names the
   device, the sensors' entity ids and the statistic ("LämpöVahti heat energy").
   `unique_id = str(location_id)`, data
   `api_key`, `location_id`, `backfill_days`. Abort `already_configured` if the location was
   added meanwhile.
4. **Reauth** (`reauth_confirm`): asks for a new key; the key must still see the entry's
   location, otherwise error `location_not_found`. On success the entry is updated and reloaded.
5. **Reconfigure:** the same, started by the user to change the API key.

### 5.6 Diagnostics

Config entry diagnostics with `async_redact_data`: redact `api_key`, `serial_number`, `address`,
`postal_code`, `city`, and also the location name (the entry `title`), because users often name
a location by its street address. Include the sync state, the coordinator data (counts,
rejections by reason, meter changes, the newest row), the last update result and the statistic
id. A snapshot test pins the output and a test checks that no key, serial, name or address
appears in it.

### 5.7 Translations

`strings.json` (English) plus `translations/en.json` (an identical copy: custom integrations are
served from `translations/`) and `translations/fi.json` (Finnish). Texts are literal, without
`[%key:…%]` references, which Home Assistant only resolves for core integrations. A test keeps
the three files in step and checks that every step, error and abort reason the flow uses has a
text.

### 5.8 Heat price and cost statistic (phase 6)

**Why not a price entity:** the Energy dashboard calculates costs from a fixed price or a price
entity only when the energy source is an entity. For an external statistic it silently computes
nothing (`energy/sensor.py`: no cost sensor unless `valid_entity_id(stat_energy)`), and the
settings dialog disables both price options. It does accept a **cost statistic** ("Use an
entity tracking the total costs", any statistic with a sum, external ones included). So the
integration computes the costs itself (checked against HA 2026.10.4).

- **Price input:** a `number` entity "Heat price" (`heat_price`, entity category config, box
  mode, 0–10,000 in steps of 0.01) on the location's device, in `<currency>/MWh` with Home
  Assistant's currency. The price includes VAT; fixed fees are out of scope (§1). Unknown until
  the user sets one; without a price there is no cost statistic.
- **Price history:** saved in the sync state (§5.3) as `prices`, a list of
  (`valid_from`, `price_per_mwh`), where `valid_from` is a statistic start. A new price applies
  from the **next** clock hour (`floor(now) + 1 h`); a price set again within the same hour
  replaces it. The hour's price is the last period starting at or before it; hours before the
  first period use the first price, so imported history is priced too. A late row (an outage)
  gets the price of its own hour. States saved before phase 6 have no `prices` and load as
  empty. The entity shows the price set most recently.
- **Cost statistic:** external statistic `lampovahti:heat_cost_<location_id>`, name
  "<entry title> heat cost", unit = Home Assistant's currency, `unit_class` None (money has no
  converter), `mean_type` NONE, `has_sum` true, written with `sum` only. Each hour's cost is the
  energy statistic's sum change times that hour's price / 1000; the oldest energy hour is the
  baseline with cost 0, like the energy (§4.2). A gap's energy is priced at the hour after it,
  as the Energy dashboard shows it there. Starts are the energy statistic's starts, so the hours
  line up exactly.
- **When costs are written:** unlike the energy, an hour's cost sum depends on every earlier
  hour. After every energy write, costs are recomputed from the earliest written hour to the
  newest, continuing from the last earlier hour (within `KNOWN_HOURS_WINDOW`) that has both an
  energy and a cost sum. If there is none (no costs yet, the cost statistic deleted, or an
  earlier cost write failed), all costs are recomputed from the oldest energy hour. Setting the
  first price recomputes everything; later prices only affect hours not yet imported. Cost
  writes use the same read-back check as energy writes (§5.2); if one fails, the refresh fails
  and the next poll repeats both. A lock keeps a price change and a poll from writing costs at
  the same time.
- The README explains how to select the cost statistic in the Energy dashboard and that the
  basic fee is not included.

## 6. Testing strategy

Tooling: `pytest-homeassistant-custom-component` (pins Home Assistant and brings `hass`,
`aioclient_mock`, `recorder_mock`, `freezer`, `snapshot`/syrupy, and `pytest-socket`, which blocks
real network access in tests). **Coverage target: ≥ 95 % line coverage**, enforced in CI.

### 6.1 Layers

1. **Pure unit tests** — `models.py`, row validation and row → statistic conversion. No `hass`.
2. **API client tests** — every endpoint, pagination, every error class, the `next`-host check.
3. **Integration tests with a real recorder** — `recorder_mock`, then read back with
   `statistics_during_period` after `async_wait_recording_done`. This is what proves the
   Energy dashboard will be right.
4. **Config flow tests** — every step and error, reauth, reconfigure, duplicate abort.
5. **Sensor and diagnostics tests** — states, attributes, unavailable handling; snapshot tests
   for diagnostics output.

### 6.2 Required test cases

Hour alignment and values:
- The row dated 2026-11-17T21:00Z becomes a statistic starting 20:00Z with an 8 kWh change.
- `state` equals `reading_total / 1000`; `sum` equals `reading_total / 1000` plus the segment's
  offset.
- The oldest imported hour has `sum` 0, and Home Assistant reports its change as 0, not the
  meter total.
- Importing the full week gives 178 hourly statistics whose sum increases match
  `consumption` for every hour after the first.

Robustness:
- **Replay test (most important):** using `consumptions_week.json`, simulate the API as it was
  at each moment: at simulated time *t*, the API returns only rows with `modified_at <= t`.
  Run the coordinator on its own poll schedule from 16 Nov 00:00 to 23 Nov 11:00 UTC with
  `freezer`, advancing to each scheduled poll. The
  final statistics must equal a one-shot import of the whole file. This reproduces the nightly
  batches, the 33-hour outage and the reversed batch order from real data.
- The same rows imported twice → identical statistics.
- Rows shuffled into random order → identical statistics.
- A gap that is filled later → correct per-hour values after the fill.
- A corrected row (same `date`, newer `modified_at`, different reading) → statistic updated.
- Estimated rows and null `reading_total` → ignored.
- Off-hour `date`, future `date`, wrong `location_id`, older than the first segment → ignored and
  counted.
- Consumption/reading mismatch → warning logged, reading still used. The newest row with
  `consumption` 0 and a rising reading → debug only; "Last hour energy" shows the reading change,
  and is unknown after a gap.
- A late row older than already-imported hours → checked against its neighbours in `date` order,
  not flagged as going backwards.
- Serial change → new segment at once, import continues from the old sum, informational repair
  issue raised.
- Reading going backwards for 3 hours → same as a serial change. Fewer than 3 hours so far →
  rows held back, nothing lower written. Back to the earlier level → the low rows skipped as a
  glitch, import continues.
- Late row higher than an already-imported later hour → skipped, later hours untouched.
- After a meter change, a late row from before it still uses the old offset.
- Poll schedule: polls at :17; retries at :22, :27, :32 only while the expected hour is missing;
  then the next :17. The nightly batch and an outage don't poll more often than that. A 429
  with `Retry-After` delays the next poll accordingly.
- Cursor is not advanced when the recorder write or the request fails.
- A write returns only after its hours can be read back: also when the recorder is already
  running the import (queue empty), and when it re-queues the import after a database error.
  Hours that cannot be read back (missing or with a different sum) make the write fail. These
  tests hold the recorder thread with events, so the timing is reproduced every run.
- Restart mid-backfill resumes from saved progress.
- Backfill skips empty chunks (history shorter than `backfill_days`, or an outage) and still
  imports the rest.
- Integration removed and re-added while its statistic exists → new hours line up with the
  existing ones.
- Heat cost (§5.8): each hour costs its energy times its own price; the first price prices all
  history; a new price applies from the next hour; a gap is priced at the hour after it; late
  rows recompute the costs of every later hour; missing costs are rebuilt; prices survive a
  restart and old saved states without prices load; no price → no cost statistic; Home
  Assistant's Energy validation accepts the energy statistic with the cost statistic.
- Home Assistant restarting with new hours waiting → setup finishes without polling, the poll
  runs once Home Assistant has started and uses the saved cursor.

API and errors:
- Pagination across 3 pages; the API key and query parameters are sent on every page.
- 401 and 403 → `LampoVahtiAuthError` (and, in the coordinator, reauth starts). 429 with
  `Retry-After` in seconds, as an HTTP date, and without it. 500, timeout, connection error,
  invalid JSON, wrong envelope, unparseable row, other 4xx.
- `next` pointing to another host, scheme or port → request refused, key never sent.
- A 3xx redirect is not followed. A `next` link that repeats → error, no endless loop.

Time:
- DST: synthetic rows spanning 2026-03-29 and 2026-10-25 produce continuous UTC hours with no
  duplicates or gaps (the API is UTC, so nothing special should happen — prove it).

### 6.3 Fixtures

`tests/fixtures/`:
- `consumptions_week.json` — real data, redacted (location 1001, serial `TEST00000001`).
  **Reference data — do not edit.** Build variations in test helpers instead.
- `locations_single.json`, `locations_multiple.json`, `consumptions_empty.json` — synthetic.

`scripts/fetch_fixtures.py` refreshes live samples from the real API into
`tests/fixtures/live/` (git-ignored) with redaction, for manual comparison.

## 7. Quality bar

- Follow current Home Assistant integration patterns: `entry.runtime_data`, `has_entity_name`,
  translation keys, async only, no blocking I/O in the event loop, typed code.
- Aim for the Home Assistant integration quality scale's Silver tier rules that apply to a custom
  integration (config flow, unique ids, reauth, test coverage, diagnostics, entity naming,
  translations).
- `ruff check` and `ruff format` clean.
- CI: tests with coverage gate, `hassfest`, HACS validation.

## 8. Testing against a real Home Assistant

- `scripts/develop` runs a throwaway Home Assistant from the `config/` folder in this repo with
  the integration loaded. Use it before installing on the home instance. Its
  `configuration.yaml` sets up only `frontend` and `energy`, which starts faster than
  `default_config`. Home Assistant still imports its voice assistant whenever the web UI loads,
  and that needs `pymicro-vad` and `pyspeex-noise`, which only build with a C compiler. Without
  them the UI hangs on "loading", so WSL needs `sudo apt install build-essential` once.
- Imported statistics land in the Home Assistant database and are not removed with the
  integration. Test on the throwaway instance first; on the home instance, a bad import is fixed
  by deleting the statistic in Developer tools → Statistics and re-adding the integration.

## 9. Implementation phases

Each phase ends with all tests passing and coverage ≥ 95 % for the code written so far.

1. **Models and statistics core** — `models.py`, validation and conversion in `statistics.py`
   (pure parts), with the unit tests from §6.2 that don't need `hass`.
2. **API client** — `api.py` with its tests.
3. **Integration skeleton** — `__init__.py`, `config_flow.py`, translations; config flow tests.
4. **Coordinator and recorder writing** — poll schedule, backfill, incremental sync, automatic
   meter-change segments, store, error handling; the recorder-backed tests including the replay
   test.
5. **Sensors, diagnostics, meter-change repair issue** (informational) — with their tests. Then
   manual test with `scripts/develop`, then the home instance. → **v1.0**
6. *(Optional)* Cost statistic (§5.8): a `lampovahti:heat_cost_<id>` statistic from a price
   per MWh entered in a "Heat price" number entity (chosen over an options flow on 2026-11-29:
   it can be changed on the device page and used in automations). Needed because the Energy
   dashboard ignores a fixed price or price entity for an external statistic (checked against
   HA 2026.10.4 source).

## 10. Open questions

- How far back does the API keep history? (Backfill handles this by skipping empty chunks, §5.2.)
- What does a meter replacement look like in the data? (Handled automatically and defensively,
  §4.4.)
- Is publication always at about :15 past the hour? (The poll schedule assumes it, §5.2. If it
  moves, data still arrives, just up to an hour later; `POLL_MINUTE` is one constant.)
- Does the provider ever revise a `read` row's value, or only fill missing hours? (Handled either
  way, §4.2.) Answered for `consumption`: the newest row arrives with 0 and is filled in later
  without a newer `modified_at` (2026-11-27), so nothing relies on `consumption` (§4.2, §5.4).
  Not yet seen for `reading_total`.
