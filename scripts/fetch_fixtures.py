"""Fetch live samples from the LämpöVahti API for manual comparison.

Reads LAMPOVAHTI_API_KEY and LAMPOVAHTI_LOCATION_ID from .env (or the environment)
and writes redacted JSON to tests/fixtures/live/ (git-ignored). Also saves the public
OpenAPI schema to docs/openapi.json.

Usage:  .venv/bin/python scripts/fetch_fixtures.py [--days 7]
"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

BASE_URL = "https://api-lampovahti.salonkaukolampo.fi/external/api"
ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "tests" / "fixtures" / "live"
REDACT_ROW = {"serial_number": "TEST00000001"}
REDACT_LOCATION = ("name", "address", "postal_code", "city")


def _load_env() -> None:
    env = ROOT / ".env"
    if not env.exists():
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep and not key.strip().startswith("#"):
            os.environ.setdefault(key.strip(), value.strip())


def _get(url: str, api_key: str | None) -> dict[str, Any]:
    base = urlsplit(BASE_URL)
    target = urlsplit(url)
    if (target.scheme, target.netloc) != (base.scheme, base.netloc):
        raise SystemExit(f"Refusing to send the API key to {target.netloc}")
    headers = {"Accept": "application/json"}
    if api_key:
        headers["X-API-Key"] = api_key
    with urlopen(Request(url, headers=headers), timeout=30) as resp:
        return json.load(resp)


def _get_all(path: str, params: dict[str, Any], api_key: str) -> dict[str, Any]:
    url: str | None = f"{BASE_URL}{path}?{urlencode(params)}"
    results: list[dict[str, Any]] = []
    while url:
        page = _get(url, api_key)
        results.extend(page["results"])
        url = page.get("next")
    return {"count": len(results), "next": None, "previous": None, "results": results}


def _redact(payload: dict[str, Any], fake_location_id: int) -> dict[str, Any]:
    for index, row in enumerate(payload["results"]):
        if "location_id" in row:
            row["location_id"] = fake_location_id
            row.update(REDACT_ROW)
        else:
            row["id"] = fake_location_id + index
            for key in REDACT_LOCATION:
                row[key] = "REDACTED"
    return payload


def _write(name: str, payload: dict[str, Any]) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / name
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", "utf-8")
    print(f"wrote {path.relative_to(ROOT)} ({payload.get('count', '?')} rows)")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=7)
    args = parser.parse_args()

    _load_env()
    api_key = os.environ.get("LAMPOVAHTI_API_KEY", "")
    location = os.environ.get("LAMPOVAHTI_LOCATION_ID", "")
    if not api_key or not location:
        raise SystemExit("Set LAMPOVAHTI_API_KEY and LAMPOVAHTI_LOCATION_ID in .env")

    schema = _get(f"{BASE_URL}/schema/", None)
    (ROOT / "docs" / "openapi.json").write_text(
        json.dumps(schema, indent=2) + "\n", "utf-8"
    )
    print("wrote docs/openapi.json")

    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    start = (now - timedelta(days=args.days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    end = (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    since = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    common = {"location_id": location, "page_size": 10000}

    _write("locations.json", _redact(_get_all("/v1/locations/", {}, api_key), 1001))
    for name, extra in (
        ("consumptions_read.json", {"start": start, "end": end}),
        (
            "consumptions_estimated.json",
            {"start": start, "end": end, "status": "estimated"},
        ),
        ("consumptions_modified.json", {"modified_since": since}),
    ):
        payload = _get_all("/v1/consumptions/", common | extra, api_key)
        _write(name, _redact(payload, 1001))


if __name__ == "__main__":
    main()
