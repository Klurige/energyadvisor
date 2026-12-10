"""The translations must stay in step with strings.json."""

import json
from pathlib import Path

import pytest

COMPONENT = Path(__file__).parent.parent / "custom_components" / "energyadvisor"


def _load(name: str) -> dict:
    return json.loads((COMPONENT / name).read_text(encoding="utf-8"))


def _keys(data: dict, prefix: str = "") -> set[str]:
    keys = set()
    for key, value in data.items():
        path = f"{prefix}.{key}" if prefix else key
        keys |= _keys(value, path) if isinstance(value, dict) else {path}
    return keys


def test_english_translation_is_strings_json():
    assert _load("translations/en.json") == _load("strings.json")


@pytest.mark.parametrize(
    "path", sorted(p.name for p in (COMPONENT / "translations").glob("*.json"))
)
def test_every_translation_has_exactly_the_keys_of_strings_json(path):
    expected = _keys(_load("strings.json"))
    actual = _keys(_load(f"translations/{path}"))
    assert sorted(expected - actual) == [], "missing"
    assert sorted(actual - expected) == [], "not in strings.json"
