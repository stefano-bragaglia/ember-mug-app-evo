import json
from types import SimpleNamespace
from typing import Any

import pytest

from ember_mug_app import history
from ember_mug_app.history import TemperatureHistory


def read_log() -> Any:
    return [json.loads(line) for line in history.HISTORY_PATH.read_text().splitlines()]


def test_add_appends_to_memory_and_to_the_jsonl_log(clock: SimpleNamespace) -> None:
    h = TemperatureHistory(hours=1)
    h.add(55.0, 60.0, "HEATING", battery=80, on_base=True, level=20)
    assert list(h.samples) == [(clock.now, 55.0, 60.0, "HEATING")]
    assert list(h.battery) == [(clock.now, 80, True)]
    assert read_log() == [
        {
            "ts": clock.now,
            "current_c": 55.0,
            "target_c": 60.0,
            "state": "HEATING",
            "battery": 80,
            "on_base": True,
            "level": 20,
        }
    ]


def test_identical_readings_are_logged_at_most_once_a_minute(clock: SimpleNamespace) -> None:
    h = TemperatureHistory(hours=1)
    h.add(55.0, 60.0, "HEATING")
    clock.now += 30
    h.add(55.0, 60.0, "HEATING")
    assert len(h.samples) == 1
    clock.now += 31  # a minute has passed since the sample
    h.add(55.0, 60.0, "HEATING")
    assert len(h.samples) == 2


def test_a_changed_reading_is_logged_immediately(clock: SimpleNamespace) -> None:
    h = TemperatureHistory(hours=1)
    h.add(55.0, 60.0, "HEATING")
    clock.now += 1
    h.add(55.2, 60.0, "HEATING")
    assert len(h.samples) == 2


def test_rounding_hides_sub_tenth_degree_noise(clock: SimpleNamespace) -> None:
    h = TemperatureHistory(hours=1)
    h.add(55.01, 60.0, "HEATING")
    clock.now += 1
    h.add(55.04, 60.0, "HEATING")
    assert len(h.samples) == 1


def test_old_samples_fall_out_of_the_window(clock: SimpleNamespace) -> None:
    h = TemperatureHistory(hours=1)
    h.add(50.0, None, "COOLING", battery=90)
    clock.now += 3601
    h.add(40.0, None, "COOLING", battery=89)
    assert [s[1] for s in h.samples] == [40.0]
    assert [b[1] for b in h.battery] == [89]


def test_samples_without_a_battery_reading_do_not_touch_the_battery_series(clock: SimpleNamespace) -> None:
    h = TemperatureHistory(hours=1)
    h.add(50.0, None, "COOLING")
    assert not h.battery


def test_load_restores_recent_rows_and_skips_old_or_broken_ones(clock: SimpleNamespace) -> None:
    history.SUPPORT_DIR.mkdir(parents=True)
    now = clock.now
    rows = [
        json.dumps({"ts": now - 7200, "current_c": 1, "state": "OLD"}),
        "{not json",
        json.dumps({"ts": now - 60, "current_c": 52.5, "target_c": 55, "state": "HEATING", "battery": 70}),
        json.dumps({"ts": now - 30, "current_c": 53.0}),
    ]
    history.HISTORY_PATH.write_text("\n".join(rows) + "\n")
    h = TemperatureHistory(hours=1)
    assert [s[1] for s in h.samples] == [52.5, 53.0]
    assert h.samples[1][3] == ""  # missing state becomes an empty string
    assert [(b[1], b[2]) for b in h.battery] == [(70, False)]


def test_missing_history_file_is_fine() -> None:
    assert not TemperatureHistory(hours=1).samples


def test_unwritable_log_does_not_break_add(clock: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    h = TemperatureHistory(hours=1)
    monkeypatch.setattr(history, "SUPPORT_DIR", history.SUPPORT_DIR / "file" / "nested")
    (history.SUPPORT_DIR.parent.parent).mkdir(parents=True)
    (history.SUPPORT_DIR.parent).write_text("a file, so mkdir fails")
    h.add(50.0, None, "COOLING")
    assert len(h.samples) == 1


# ---- battery trend ---------------------------------------------------------------------------------------------


def test_battery_trend_needs_two_samples(clock: SimpleNamespace) -> None:
    h = TemperatureHistory(hours=12)
    assert h.battery_trend() is None
    h.add(50.0, None, "COOLING", battery=80)
    assert h.battery_trend() is None


def test_battery_trend_reports_charge_rate_on_base(clock: SimpleNamespace) -> None:
    h = TemperatureHistory(hours=12)
    h.add(50.0, None, "COOLING", battery=50, on_base=True)
    clock.now += 1800
    h.add(50.1, None, "COOLING", battery=55, on_base=True)
    trend = h.battery_trend()
    assert trend is not None
    assert trend["on_base"] is True
    assert trend["delta"] == 5
    assert trend["minutes"] == pytest.approx(30)
    assert trend["rate_per_hour"] == pytest.approx(10)


def test_battery_trend_rate_is_unknown_in_the_first_five_minutes(clock: SimpleNamespace) -> None:
    h = TemperatureHistory(hours=12)
    h.add(50.0, None, "COOLING", battery=50, on_base=False)
    clock.now += 120
    h.add(50.1, None, "COOLING", battery=49, on_base=False)
    trend = h.battery_trend()
    assert trend is not None
    assert trend["rate_per_hour"] is None
    assert trend["delta"] == -1


def test_battery_trend_only_looks_at_the_current_on_or_off_base_stretch(clock: SimpleNamespace) -> None:
    h = TemperatureHistory(hours=12)
    h.add(50.0, None, "COOLING", battery=30, on_base=False)
    clock.now += 600
    h.add(50.1, None, "COOLING", battery=60, on_base=True)
    clock.now += 600
    h.add(50.2, None, "COOLING", battery=62, on_base=True)
    trend = h.battery_trend()
    assert trend is not None
    assert trend["on_base"] is True
    assert trend["delta"] == 2  # the earlier off-base 30% reading is ignored


def test_battery_trend_with_a_single_sample_in_the_current_stretch(clock: SimpleNamespace) -> None:
    h = TemperatureHistory(hours=12)
    h.add(50.0, None, "COOLING", battery=30, on_base=False)
    clock.now += 60
    h.add(50.1, None, "COOLING", battery=60, on_base=True)
    assert h.battery_trend() == {"on_base": True, "minutes": 0.0, "rate_per_hour": None, "delta": 0.0}


# ---- heating ETA -----------------------------------------------------------------------------------------------


def heat(h: Any, clock: SimpleNamespace, start_c: Any, rate_c_per_s: Any, seconds: Any, step: Any = 10) -> Any:
    for i in range(0, seconds + 1, step):
        h.add(start_c + rate_c_per_s * i, 60.0, "HEATING")
        clock.now += step


def test_eta_extrapolates_the_recent_heating_rate(clock: SimpleNamespace) -> None:
    h = TemperatureHistory(hours=1)
    heat(h, clock, 40.0, 0.05, 120)  # 0.05 °C/s
    current = 40.0 + 0.05 * 120
    eta = h.eta_seconds(current, 60.0)
    assert eta == pytest.approx((60.0 - current) / 0.05, rel=0.01)


def test_eta_is_unknown_with_too_little_data(clock: SimpleNamespace) -> None:
    h = TemperatureHistory(hours=1)
    assert h.eta_seconds(40.0, 60.0) is None
    h.add(40.0, 60.0, "HEATING")
    clock.now += 10
    h.add(41.0, 60.0, "HEATING")
    assert h.eta_seconds(41.0, 60.0) is None  # fewer than 3 samples


def test_eta_is_unknown_when_samples_span_under_half_a_minute(clock: SimpleNamespace) -> None:
    h = TemperatureHistory(hours=1)
    for i in range(4):
        h.add(40.0 + i, 60.0, "HEATING")
        clock.now += 5
    assert h.eta_seconds(43.0, 60.0) is None


def test_eta_is_unknown_when_not_heating_up(clock: SimpleNamespace) -> None:
    h = TemperatureHistory(hours=1)
    heat(h, clock, 60.0, -0.05, 120)  # cooling
    assert h.eta_seconds(54.0, 60.0) is None


def test_eta_is_unknown_when_already_at_target(clock: SimpleNamespace) -> None:
    h = TemperatureHistory(hours=1)
    heat(h, clock, 40.0, 0.05, 120)
    assert h.eta_seconds(60.0, 60.0) is None
    assert h.eta_seconds(61.0, 60.0) is None


def test_eta_ignores_readings_older_than_four_minutes(clock: SimpleNamespace) -> None:
    h = TemperatureHistory(hours=1)
    heat(h, clock, 30.0, 0.05, 60)
    clock.now += 600  # a long gap, then too little recent data
    assert h.eta_seconds(33.0, 60.0) is None
