# LämpöVahti for Home Assistant

A custom Home Assistant integration that brings your district heating data from
**Salon Kaukolämpö's LämpöVahti** service into Home Assistant: hourly heat energy for the
Energy dashboard, optional costs, and live readings from the heat meter.

Every hour lands in the right place on the Energy dashboard, including history and data that
arrives late.

> Not affiliated with Salon Kaukolämpö. Uses the official LämpöVahti API with your own API key.

## Features

- **Heat energy on the Energy dashboard,** hour by hour, with up to 10 years of history
  imported at setup.
- **Heat cost** from a price per MWh you enter (optional).
- **Sensors:** meter reading, last hour's energy, supply and return temperature, temperature
  difference, flow rate and time of the latest reading.
- **Handles real-world data:** late, out-of-order and corrected hours, outages and meter
  replacements are dealt with automatically.

## Requirements

- Home Assistant 2026.10 or newer
- A LämpöVahti API key

## Installation

**HACS (recommended):** HACS → ⋮ → **Custom repositories** → add
`https://github.com/MikaPetteriLundgren/HA-LampoVahti` with type **Integration** → install
**LämpöVahti** → restart Home Assistant.

**Manual:** copy `custom_components/lampovahti` into your Home Assistant `config/custom_components/`
folder and restart Home Assistant.

## Setup

1. Create an API key at **<https://salonkaukolampo.fi/lampovahti/>** (sign in to LämpöVahti and
   open your account settings).
2. In Home Assistant, go to **Settings → Devices & services → Add integration → LämpöVahti**.
3. Paste the API key, choose the location and how many days of history to import (default 365).

## Energy dashboard

Home Assistant has no district heating category, so heat is added as gas:

**Settings → Dashboards → Energy → Gas consumption → Add gas source** → pick
**"LämpöVahti heat energy"**.

Pick the statistic, not the "Meter reading" sensor, which is only for display.

## Costs (optional)

1. On the LämpöVahti device page, under **Configuration**, set **Heat price** to your energy
   price per MWh, including VAT.
2. In the gas source, choose **Use an entity tracking the total costs** → pick
   **"LämpöVahti heat cost"**.

The first price also prices the imported history. A new price applies from the next hour on;
earlier costs stay as they were. The basic fee (based on contracted power) is not included.

## Good to know

- **Freshness:** LämpöVahti publishes each hour about 1 h 15 min after it ends. The integration
  checks right after publication, so new hours appear about 1 h 20 min after they end.
- **Meter replacement or reset:** detected automatically. The Energy dashboard continues from
  the previous total, and a notice under **Settings → Repairs** tells you when it happened.
- **Removing the integration** keeps the imported history. To delete it, remove the
  "heat energy" and "heat cost" statistics in **Developer tools → Statistics**.

## Development

Requires Python 3.14 on Linux (on Windows, use WSL). For `scripts/develop`, install a C compiler
once (`sudo apt install build-essential`).

```bash
scripts/setup     # create .venv and install test dependencies
scripts/test      # run the test suite (coverage gate 95 %)
scripts/develop   # throwaway Home Assistant at http://localhost:8123
```

The design is documented in [`docs/DESIGN.md`](docs/DESIGN.md). CI runs the tests, `hassfest`
and HACS validation.
