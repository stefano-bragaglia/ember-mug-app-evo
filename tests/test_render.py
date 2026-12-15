from typing import Any

import pytest

from ember_mug_app.config import DEFAULT_CONFIG
from ember_mug_app.config import c_to_f
from ember_mug_app.config import f_to_c
from ember_mug_app.drinklog import DrinkTracker
from ember_mug_app.drinklog import render_html
from ember_mug_app.drinklog import render_panel_html


@pytest.mark.parametrize("use_f", [True, False])
@pytest.mark.parametrize("connected", [True, False])
def test_panel_renders_without_any_drinks(tracker: DrinkTracker, use_f: bool, connected: Any) -> None:
    rows = tracker.all_rows()
    status = {"connected": connected, "status": "Connected" if connected else "Mug not reachable"}
    page = render_panel_html(
        rows,
        tracker.daily_summary(rows=rows),
        status,
        use_f=use_f,
        presets_f=DEFAULT_CONFIG["presets_f"],
    )
    assert page.startswith("<!DOCTYPE html>") or "<html" in page
    assert ("°F" if use_f else "°C") in page


@pytest.mark.parametrize("use_f", [True, False])
def test_report_renders_without_any_drinks(tracker: DrinkTracker, use_f: bool) -> None:
    rows = tracker.all_rows()
    page = render_html(rows, tracker.daily_summary(rows=rows), use_f=use_f, mug={"name": "Mug", "model": "Mug 2"})
    assert "</html>" in page


def test_temperature_conversions_round_trip() -> None:
    assert c_to_f(0) == 32
    assert c_to_f(100) == 212
    assert f_to_c(c_to_f(57.5)) == pytest.approx(57.5)
