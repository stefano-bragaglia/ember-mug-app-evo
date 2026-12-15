import json
from pathlib import Path
from typing import Any

import pytest
from helpers import BASE
from helpers import a_cup
from helpers import noon
from helpers import pour_cup
from helpers import sample
from helpers import state

from ember_mug_app import drinklog
from ember_mug_app.drinklog import DrinkTracker
from ember_mug_app.drinklog import fmt_dur
from ember_mug_app.drinklog import render_html
from ember_mug_app.drinklog import render_panel_html
from ember_mug_app.drinklog import step_series
from ember_mug_app.drinklog import svg_gauge
from ember_mug_app.drinklog import svg_line_chart

# ---- small helpers ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (None, "—"),
        (0, "0 min"),
        (59, "0 min"),
        (60, "1 min"),
        (3599, "59 min"),
        (3600, "1h 00m"),
        (3725, "1h 02m"),
        (90000, "25h 00m"),
    ],
)
def test_fmt_dur(seconds: Any, text: str) -> None:
    assert fmt_dur(seconds) == text


def test_step_series_holds_each_target_until_the_next() -> None:
    assert step_series([(0, 55.0), (100, 60.0)], duration=300) == [
        (0, 55.0),
        (100, 55.0),
        (100, 60.0),
        (300, 60.0),
    ]


def test_step_series_with_no_targets_is_empty() -> None:
    assert step_series([], duration=300) == []


def test_empty_chart_says_so() -> None:
    assert svg_line_chart([], [], "Temp", str) == '<p class="muted">no samples</p>'


def test_chart_draws_a_line_dots_and_a_secondary_series() -> None:
    svg = svg_line_chart(
        [(0, 50.0), (60, 55.0)], [(0, 60.0), (60, 60.0)], "Temperature", lambda v: f"{v:.0f}°", duration=60
    )
    assert svg.startswith("<svg") and svg.endswith("</svg>")
    assert 'class="series-1"' in svg
    assert 'class="series-2 dashed"' in svg
    assert svg.count("<circle") == 2
    assert "1 min: 55°" in svg


def test_chart_can_hide_dots_and_escape_its_label() -> None:
    svg = svg_line_chart([(0, 1.0), (10, 2.0)], [], "<b>x</b>", str, dots=False)
    assert "<circle" not in svg
    assert "&lt;b&gt;" in svg and "<b>" not in svg


def test_chart_with_a_flat_series_still_has_a_vertical_range() -> None:
    svg = svg_line_chart([(0, 5.0), (60, 5.0)], [], "flat", str, y_min=5.0, y_max=5.0)
    assert "nan" not in svg and "inf" not in svg


def test_gauge_with_value_and_target() -> None:
    svg = svg_gauge(55.0, 60.0, lo=49, hi=63, label="Temp", unit="°C")
    assert 'class="g-fill"' in svg and 'class="g-target"' in svg
    assert ">55<" in svg and ">°C<" in svg and ">Temp<" in svg


def test_gauge_without_a_value_shows_a_dash_and_no_fill() -> None:
    svg = svg_gauge(None, None, lo=0, hi=100, label="Level", unit="%")
    assert 'class="g-fill"' not in svg and 'class="g-target"' not in svg
    assert ">—<" in svg


def test_gauge_clamps_out_of_range_values() -> None:
    assert "nan" not in svg_gauge(500.0, -50.0, lo=0, hi=100, label="x", unit="")


def test_gauge_escapes_its_label() -> None:
    assert "&lt;script&gt;" in svg_gauge(1.0, None, lo=0, hi=10, label="<script>", unit="")


# ---- full pages with drinks in them --------------------------------------------------------------------------------


@pytest.fixture
def busy_day(tracker: DrinkTracker) -> Any:
    pour_cup(tracker, noon())  # a finished cup
    pour_cup(tracker, noon() + 7200, end_level=20)  # a cup left to go cold
    tracker.mark_pour(noon() + 14400)  # one in progress
    return tracker


def pages(tracker: DrinkTracker, use_f: bool = True, connected: Any = True, **status: Any) -> Any:
    rows = tracker.all_rows()
    daily = tracker.daily_summary(rows=rows)
    st = {"connected": connected, "status": "Connected", **status}
    return (
        render_panel_html(
            rows, daily, st, use_f=use_f, presets_f={"Hot": 140}, yesterday=tracker.daily_summary(rows=rows)
        ),
        render_html(rows, daily, use_f=use_f, mug={"name": "Mug", "model": "Mug 2"}),
    )


def test_pages_render_with_a_busy_day(busy_day: Any) -> None:
    for page in pages(busy_day):
        assert "</html>" in page and "nan" not in page


def test_report_in_both_units(busy_day: Any) -> None:
    _, f = pages(busy_day, use_f=True)
    _, c = pages(busy_day, use_f=False)
    assert "°F" in f and "°C" not in f.split("<body", 1)[1].split("<script", 1)[0].replace("°C</", "")
    assert "°C" in c


def test_report_escapes_the_mug_name(tracker: DrinkTracker) -> None:
    page = render_html(tracker.all_rows(), tracker.daily_summary(rows=[]), mug={"name": "<script>alert(1)</script>"})
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;" in page


def test_panel_when_connected_shows_live_readings(tracker: DrinkTracker) -> None:
    panel, _ = pages(
        tracker,
        use_f=True,
        connected=True,
        current_c=55.0,
        current_f=131.0,
        target_c=60.0,
        target_f=140.0,
        liquid_state_label="Heating",
        battery_percent=80,
        liquid_level_percent=70,
    )
    assert "131" in panel and "140" in panel and "Heating" in panel


def test_panel_when_disconnected_shows_the_status_text(tracker: DrinkTracker) -> None:
    panel, _ = pages(tracker, connected=False, status="Mug not reachable — retrying in 5s")
    assert "MUG NOT REACHABLE" in panel.upper()


def test_panel_offers_the_preset_buttons(tracker: DrinkTracker) -> None:
    panel, _ = pages(tracker)
    assert "embermug://set-temp/140" in panel
    assert "embermug://heating-off" in panel
    assert "embermug://open-log" in panel


def test_panel_with_unknown_battery_and_level_does_not_crash(tracker: DrinkTracker) -> None:
    panel, _ = pages(tracker, connected=True, current_c=50.0, target_c=0, liquid_state_label="Standby")
    assert "</html>" in panel


# ---- the drinklog command line --------------------------------------------------------------------------------


def run_main(argv: Any, capsys: pytest.CaptureFixture[str]) -> Any:
    rc = drinklog.main(argv)
    return rc, capsys.readouterr().out


def test_text_summary_with_no_drinks(capsys: pytest.CaptureFixture[str]) -> None:
    rc, out = run_main([], capsys)
    assert rc == 0 and out.strip() == "Today: no cups yet"


def test_text_summary_lists_drinks(tracker: DrinkTracker, capsys: pytest.CaptureFixture[str]) -> None:
    pour_cup(tracker, noon())
    rc, out = run_main([], capsys)
    assert rc == 0
    assert out.startswith("Today: 1 cup")
    assert "cup" in out.splitlines()[1] and "level 25→3" in out.splitlines()[1]


def test_json_output(tracker: DrinkTracker, capsys: pytest.CaptureFixture[str]) -> None:
    pour_cup(tracker, noon())
    rc, out = run_main(["--json"], capsys)
    data = json.loads(out)
    assert rc == 0
    assert data["daily"]["cups"] == 1
    assert "records" not in data["drinks"][0]  # bulky fields are left out


def test_briefing_text_and_json(tracker: DrinkTracker, capsys: pytest.CaptureFixture[str]) -> None:
    pour_cup(tracker, noon())
    rc, out = run_main(["--briefing"], capsys)
    assert rc == 0 and out.splitlines()[0].startswith("Yesterday") and out.splitlines()[1].startswith("Today: 1 cup")
    _, js = run_main(["--briefing", "--json"], capsys)
    assert json.loads(js)["today"]["cups"] == 1


def test_briefing_in_celsius_uses_millilitres(tracker: DrinkTracker, capsys: pytest.CaptureFixture[str]) -> None:
    pour_cup(tracker, noon())
    _, out = run_main(["--briefing", "--celsius"], capsys)
    assert " ml" in out and " oz" not in out


def test_html_output_creates_the_folder_and_the_page(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    target = tmp_path / "new" / "folder" / "log.html"
    rc, out = run_main(["--html", str(target)], capsys)
    assert rc == 0 and "Wrote" in out
    assert target.read_text().rstrip().endswith("</html>")


def test_html_output_picks_up_the_mug_from_the_status_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    drinklog.SUPPORT_DIR.mkdir(parents=True)
    (drinklog.SUPPORT_DIR / "status.json").write_text(json.dumps({"name": "Kitchen Mug", "model": "Ember Mug 2"}))
    target = tmp_path / "log.html"
    run_main(["--html", str(target)], capsys)
    assert "Kitchen Mug" in target.read_text()


def test_rebuilding_from_a_capture_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    capture = tmp_path / "capture.jsonl"
    packets = [state(2, 5), sample(25, 55.0, 600), sample(20, 45.0, 1200)]
    capture.write_text(
        "".join(json.dumps({"hex": p.hex(" "), "ts": BASE + i * 60}) + "\n" for i, p in enumerate(packets))
    )
    rc, out = run_main(["--from-capture", "--capture", str(capture), "--json"], capsys)
    assert rc == 0
    assert json.loads(out)["drinks"][0]["start_level"] == 25


def test_a_missing_capture_file_is_an_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = drinklog.main(["--from-capture", "--capture", str(tmp_path / "nope.jsonl")])
    assert rc == 2
    assert "Cannot read capture" in capsys.readouterr().err


def test_the_drink_in_progress_file_is_included(tracker: DrinkTracker, capsys: pytest.CaptureFixture[str]) -> None:
    a_cup(tracker)  # leaves a drink in progress and writes current-drink.json
    tracker_rows = tracker.all_rows()
    rc, out = run_main(["--json"], capsys)
    assert rc == 0
    assert len(json.loads(out)["drinks"]) == len(tracker_rows)


def test_modules_agree_on_where_the_capture_lives() -> None:
    from ember_mug_app import config

    assert drinklog.CAPTURE_PATH == config.STATS_CAPTURE_PATH


# ---- the panel's "yesterday" line ----------------------------------------------------------------------------------

DAILY = {"cups": 0, "consumed_ml": 0, "avg_time_to_target_s": None, "avg_duration_s": None}


def yesterday_panel(**summary: Any) -> Any:
    base = {"cups": 3, "consumed_ml": 355, "first_pour": None, "last_pour": None, "abandoned": 0}
    return render_panel_html([], DAILY, {}, use_f=summary.pop("use_f", True), yesterday={**base, **summary})


def test_the_yesterday_line_is_absent_without_cups() -> None:
    assert 'class="panel yday"' not in yesterday_panel(cups=0)
    assert 'class="panel yday"' not in render_panel_html([], DAILY, {}, yesterday=None)


def test_the_yesterday_line_shows_cups_volume_span_and_cold_cups() -> None:
    page = yesterday_panel(first_pour="2026-12-14T07:12:00", last_pour="2026-12-14T15:40:00", abandoned=1)
    assert "3 cups · 12 oz · 07:12–15:40 · 1 went cold" in page


def test_the_yesterday_line_uses_millilitres_in_celsius() -> None:
    assert "3 cups · 355 ml" in yesterday_panel(use_f=False)


def test_a_single_pour_has_no_range_and_one_cup_is_singular() -> None:
    page = yesterday_panel(cups=1, first_pour="2026-12-14T07:12:00", last_pour="2026-12-14T07:12:00")
    assert "1 cup · 12 oz · 07:12<" in page


def test_missing_volume_does_not_break_the_line() -> None:
    assert "3 cups<" in yesterday_panel(consumed_ml=None)
