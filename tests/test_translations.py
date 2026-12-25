"""Translation tests to prevent strings.json and en.json drift."""

from __future__ import annotations

import json
from pathlib import Path

from custom_components.gocoax.binary_sensor import BINARY_SENSOR_DESCRIPTIONS
from custom_components.gocoax.sensor import SENSOR_DESCRIPTIONS

COMPONENT_DIR = (
    Path(__file__).resolve().parent.parent / "custom_components" / "gocoax"
)
STRINGS_PATH = COMPONENT_DIR / "strings.json"
EN_TRANSLATIONS_PATH = COMPONENT_DIR / "translations" / "en.json"


def test_en_translations_match_strings() -> None:
    """Ensure translations/en.json stays in sync with strings.json."""
    strings = json.loads(STRINGS_PATH.read_text(encoding="utf-8"))
    en = json.loads(EN_TRANSLATIONS_PATH.read_text(encoding="utf-8"))
    assert en == strings


def test_setup_abort_reasons_present_in_both_files() -> None:
    """Ensure the setup abort reasons exist in both locale files."""
    for path in (STRINGS_PATH, EN_TRANSLATIONS_PATH):
        data = json.loads(path.read_text(encoding="utf-8"))
        abort = data["config"]["abort"]
        for reason in ("already_configured", "already_in_progress"):
            assert reason in abort, f"Missing config.abort.{reason} in {path.name}"


def test_all_entity_translation_keys_present() -> None:
    """Ensure every entity translation_key has a name in translations/en.json."""
    en = json.loads(EN_TRANSLATIONS_PATH.read_text(encoding="utf-8"))
    entity_translations = en["entity"]

    sensor_keys = [
        *(desc.translation_key for desc in SENSOR_DESCRIPTIONS),
        "phy_tx_rate",
        "phy_rx_rate",
    ]
    binary_sensor_keys = [
        desc.translation_key for desc in BINARY_SENSOR_DESCRIPTIONS
    ]

    for platform, keys in (
        ("sensor", sensor_keys),
        ("binary_sensor", binary_sensor_keys),
    ):
        platform_translations = entity_translations[platform]
        for key in keys:
            assert key is not None, (
                f"Missing translation_key on {platform} description"
            )
            assert key in platform_translations, (
                f"Missing {platform}.{key} in translations/en.json"
            )
            name = platform_translations[key].get("name")
            assert isinstance(name, str) and name.strip(), (
                f"Missing name for {platform}.{key} in translations/en.json"
            )
