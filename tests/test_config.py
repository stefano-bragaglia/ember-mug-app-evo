import json
from datetime import datetime
from typing import Any

import pytest

from ember_mug_app import config


def test_defaults_without_a_file() -> None:
    assert config.load_config() == config.DEFAULT_CONFIG


def test_legacy_config_is_copied_once() -> None:
    config.LEGACY_CONFIG_PATH.write_text(json.dumps({"temperature_unit": "C"}))
    assert config.load_config()["temperature_unit"] == "C"
    config.LEGACY_CONFIG_PATH.write_text(json.dumps({"temperature_unit": "F"}))
    assert config.load_config()["temperature_unit"] == "C"


def test_presets_are_clamped_to_the_mug_range() -> None:
    config.save_config({"presets_f": {"Low": 1, "High": 999}})
    assert config.load_config()["presets_f"] == {"Low": config.MIN_TEMP_F, "High": config.MAX_TEMP_F}


def test_invalid_json_falls_back_to_defaults() -> None:
    config.CONFIG_PATH.parent.mkdir(parents=True)
    config.CONFIG_PATH.write_text("{")
    assert config.load_config() == config.DEFAULT_CONFIG


@pytest.mark.parametrize(("hour", "label"), [(23, "Night"), (2, "Night"), (12, None)])
def test_schedule_rule_wraps_past_midnight(hour: Any, label: str) -> None:
    cfg = {"schedule": [{"label": "Night", "start": "22:00", "end": "05:00", "temp_f": 130}]}
    rule = config.schedule_rule_for(cfg, datetime(2026, 1, 1, hour))
    assert (rule and rule["label"]) == label
