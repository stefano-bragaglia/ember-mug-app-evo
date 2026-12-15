import json
from datetime import datetime
from datetime import time
from pathlib import Path
from typing import Any

import pytest

from ember_mug_app import config


def rule_label(cfg: dict[str, Any], when: datetime) -> str:
    """Return the label of the schedule rule covering `when`."""
    rule = config.schedule_rule_for(cfg, when)
    assert rule is not None
    return rule["label"]


def write_config(data: Any) -> Any:
    config.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    config.CONFIG_PATH.write_text(data if isinstance(data, str) else json.dumps(data))


def test_save_then_load_round_trips_known_keys() -> None:
    cfg = config.load_config()
    cfg["mug_address"] = "AA:BB"
    cfg["temperature_unit"] = "C"
    config.save_config(cfg)
    again = config.load_config()
    assert again["mug_address"] == "AA:BB"
    assert again["temperature_unit"] == "C"
    assert config.CONFIG_PATH.read_text().endswith("}\n")


def test_unknown_keys_in_the_file_are_dropped() -> None:
    write_config({"temperature_unit": "C", "mystery": 1})
    cfg = config.load_config()
    assert "mystery" not in cfg
    assert cfg["temperature_unit"] == "C"


def test_loading_never_mutates_the_defaults() -> None:
    cfg = config.load_config()
    cfg["presets_f"]["Hot"] = 1
    cfg["schedule"].append({"x": 1})
    assert config.DEFAULT_CONFIG["presets_f"]["Hot"] == 140
    assert len(config.DEFAULT_CONFIG["schedule"]) == 3


@pytest.mark.parametrize("placeholder", ["YOUR-MUG-MAC-ADDRESS-HERE", None])
def test_placeholder_address_means_no_mug(placeholder: Any) -> None:
    write_config({"mug_address": placeholder})
    assert config.load_config()["mug_address"] == ""


@pytest.mark.parametrize("bad", ["K", "", None, 1])
def test_invalid_unit_falls_back_to_fahrenheit(bad: Any) -> None:
    write_config({"temperature_unit": bad})
    assert config.load_config()["temperature_unit"] == "F"


def test_non_numeric_presets_are_skipped() -> None:
    write_config({"presets_f": {"Good": 135, "Bad": "hot", "Worse": None}})
    assert config.load_config()["presets_f"] == {"Good": 135}


def test_all_presets_invalid_restores_the_defaults() -> None:
    write_config({"presets_f": {"Bad": "hot"}})
    assert config.load_config()["presets_f"] == config.DEFAULT_PRESETS_F


def test_empty_presets_restore_the_defaults() -> None:
    write_config({"presets_f": {}})
    assert config.load_config()["presets_f"] == config.DEFAULT_PRESETS_F


def test_original_config_format_is_translated() -> None:
    write_config({"default_temp_presets": {"cold": 120, "very_hot": 145, "custom": 130}})
    assert config.load_config()["presets_f"] == {"Cold": 120, "Very Hot": 145, "Custom": 130}


def test_new_presets_win_over_the_original_format() -> None:
    write_config({"default_temp_presets": {"cold": 120}, "presets_f": {"Mine": 131}})
    assert config.load_config()["presets_f"] == {"Mine": 131}


def test_non_list_schedule_becomes_empty() -> None:
    write_config({"schedule": "morning"})
    assert config.load_config()["schedule"] == []


def test_save_config_survives_an_unwritable_location(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("a file, not a folder")
    monkeypatch.setattr(config, "CONFIG_PATH", blocker / "config.json")
    config.save_config({"a": 1})  # logs a warning, must not raise


def test_legacy_config_is_not_used_when_a_current_one_exists() -> None:
    write_config({"temperature_unit": "C"})
    config.LEGACY_CONFIG_PATH.write_text(json.dumps({"temperature_unit": "F"}))
    assert config.load_config()["temperature_unit"] == "C"


# ---- helpers ---------------------------------------------------------------------------------------------------


def test_temperature_conversions() -> None:
    assert config.c_to_f(0) == 32
    assert config.f_to_c(212) == 100
    assert config.f_to_c(config.MIN_TEMP_F) == pytest.approx(config.MIN_TEMP_C, abs=0.6)
    assert config.f_to_c(config.MAX_TEMP_F) == pytest.approx(config.MAX_TEMP_C, abs=0.6)


@pytest.mark.parametrize(
    ("text", "expected"),
    [("07:30", time(7, 30)), ("0:0", time(0, 0)), ("24:00", None), ("noon", None), ("7", None), (None, None)],
)
def test_parse_hhmm(text: str, expected: Any) -> None:
    assert config.parse_hhmm(text) == expected


def test_schedule_rules_with_bad_data_are_skipped() -> None:
    cfg = {
        "schedule": [
            {"label": "no end", "start": "05:00", "temp_f": 130},
            {"label": "no temp", "start": "05:00", "end": "11:00"},
            {"label": "garbage", "start": "x", "end": "y", "temp_f": 130},
            {"label": "ok", "start": "05:00", "end": "11:00", "temp_f": 135},
        ]
    }
    assert rule_label(cfg, datetime(2026, 1, 1, 8)) == "ok"


def test_schedule_end_is_exclusive_and_start_is_inclusive() -> None:
    cfg = {"schedule": [{"label": "A", "start": "05:00", "end": "11:00", "temp_f": 140}]}
    assert rule_label(cfg, datetime(2026, 1, 1, 5, 0)) == "A"
    assert config.schedule_rule_for(cfg, datetime(2026, 1, 1, 11, 0)) is None
    assert config.schedule_rule_for(cfg, datetime(2026, 1, 1, 4, 59)) is None


def test_first_matching_rule_wins() -> None:
    cfg = {
        "schedule": [
            {"label": "First", "start": "08:00", "end": "12:00", "temp_f": 140},
            {"label": "Second", "start": "09:00", "end": "10:00", "temp_f": 130},
        ]
    }
    assert rule_label(cfg, datetime(2026, 1, 1, 9, 30)) == "First"


def test_no_schedule_means_no_rule() -> None:
    assert config.schedule_rule_for({}, datetime(2026, 1, 1, 9)) is None
    assert config.schedule_rule_for({"schedule": []}, datetime(2026, 1, 1, 9)) is None


def test_led_names_map_to_rgb() -> None:
    assert config.LED_BY_NAME["white"] == (255, 255, 255)
    assert config.LED_BY_NAME["red"] == (255, 0, 0)
    assert set(config.LED_BY_NAME) >= {"red", "orange", "yellow", "green", "cyan", "blue", "purple", "pink"}


def test_every_default_preset_is_inside_the_mugs_range() -> None:
    assert all(config.MIN_TEMP_F <= v <= config.MAX_TEMP_F for v in config.DEFAULT_PRESETS_F.values())


def test_every_default_schedule_temperature_is_inside_the_mugs_range() -> None:
    assert all(config.MIN_TEMP_F <= r["temp_f"] <= config.MAX_TEMP_F for r in config.DEFAULT_CONFIG["schedule"])
