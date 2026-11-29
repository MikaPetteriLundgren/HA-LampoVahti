"""Translations: English and Finnish cover the same keys and placeholders (§5.7).

Custom integrations are not checked by Home Assistant's translation tooling, so this
test does it: every flow step, error and abort reason the flow uses has a text.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

import pytest

PACKAGE = Path(__file__).parent.parent / "custom_components" / "lampovahti"
PLACEHOLDER = re.compile(r"\{(\w+)\}")


def _load(name: str) -> dict[str, Any]:
    return json.loads((PACKAGE / name).read_text(encoding="utf-8"))


def _flatten(data: dict[str, Any], prefix: str = "") -> dict[str, str]:
    flat: dict[str, str] = {}
    for key, value in data.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            flat |= _flatten(value, path)
        else:
            flat[path] = value
    return flat


def test_strings_and_english_translation_are_identical() -> None:
    assert _load("strings.json") == _load("translations/en.json")


@pytest.mark.parametrize("language", ["fi"])
def test_translation_has_same_keys_and_placeholders(language: str) -> None:
    english = _flatten(_load("strings.json"))
    other = _flatten(_load(f"translations/{language}.json"))
    assert other.keys() == english.keys()
    for key, text in english.items():
        assert set(PLACEHOLDER.findall(other[key])) == set(PLACEHOLDER.findall(text)), (
            key
        )
        assert other[key].strip(), key


def test_every_flow_result_has_a_text() -> None:
    config = _load("strings.json")["config"]
    source = (PACKAGE / "config_flow.py").read_text(encoding="utf-8")
    steps = set(re.findall(r'step_id="(\w+)"', source)) | set(
        re.findall(r'"(reauth_confirm|reconfigure)"', source)
    )
    errors = set(re.findall(r'return \[\], "(\w+)"', source)) | set(
        re.findall(r'error = "(\w+)"', source)
    )
    aborts = set(re.findall(r'reason="(\w+)"', source))
    # Raised by Home Assistant helpers on our behalf.
    aborts |= {"already_configured", "reauth_successful", "reconfigure_successful"}

    assert steps == set(config["step"])
    assert errors == set(config["error"])
    assert aborts == set(config["abort"])
    for step_id, step in config["step"].items():
        assert set(step["data"]) <= {"api_key", "location_id", "backfill_days"}, step_id
