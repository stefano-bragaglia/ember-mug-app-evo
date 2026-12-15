import json
from datetime import datetime
from datetime import timedelta
from pathlib import Path

from helpers import BASE
from helpers import END_OF_BATCH
from helpers import a_cup
from helpers import feed_all
from helpers import feed_live
from helpers import noon
from helpers import pour_cup
from helpers import sample
from helpers import state

from ember_mug_app.drinklog import CUP_MIN_LEVEL
from ember_mug_app.drinklog import EPOCH_MIN
from ember_mug_app.drinklog import LIVE_LATENCY_S
from ember_mug_app.drinklog import Drink
from ember_mug_app.drinklog import DrinkTracker
from ember_mug_app.drinklog import Reassembler
from ember_mug_app.drinklog import drinks_from_capture

# ---- a live drink ---------------------------------------------------------------------------------------------


def test_a_live_drink_is_in_progress_and_saved_to_current_drink_json(tracker: DrinkTracker) -> None:
    a_cup(tracker)
    [row] = tracker.all_rows()
    assert row["in_progress"] is True
    assert tracker.current_path.exists()
    assert json.loads(tracker.current_path.read_text())["id"] == row["id"]
    assert tracker.daily_path.exists()


def test_emptying_the_mug_finishes_the_drink(tracker: DrinkTracker) -> None:
    end = a_cup(tracker)
    tracker.mark_empty(end + 60)
    [row] = tracker.all_rows()
    assert row["in_progress"] is False
    assert row["end_reason"] == "emptied"
    assert tracker.current is None
    assert not tracker.current_path.exists()


def test_drink_metrics_come_from_the_mugs_own_samples(tracker: DrinkTracker) -> None:
    end = a_cup(tracker, end_level=5)
    tracker.mark_empty(end + 60)
    [row] = tracker.all_rows()
    assert row["start_level"] == 25
    assert row["end_level"] == 5
    assert row["consumed_ml"] == round(20 / 30 * 295)
    assert row["is_cup"] is True
    assert row["abandoned"] is False
    assert row["first_target_c"] == 60.0
    assert row["reached_target_after_s"] == 1250
    assert row["last_temp_c"] == 45.0
    assert row["duration_s"] == 1250 + LIVE_LATENCY_S + 60  # up to the moment it was emptied
    assert row["set_downs"] == 0
    assert row["targets_set"] == [(8, 60.0)]
    assert row["mug_samples"] == [(600, 25, 55.0), (1200, 5, 45.0)]


def test_a_live_drink_is_anchored_by_record_latency(tracker: DrinkTracker) -> None:
    a_cup(tracker)
    [row] = tracker.all_rows()
    assert row["anchor"] == "live"
    # earliest estimate: arrival - t - latency, taken from the first (filling) record
    assert row["poured_ts"] == BASE


def test_a_full_mug_left_to_go_cold_is_abandoned(tracker: DrinkTracker) -> None:
    end = a_cup(tracker, end_level=CUP_MIN_LEVEL + 10)
    tracker.mark_empty(end + 60)
    [row] = tracker.all_rows()
    assert row["abandoned"] is True


def test_a_rinse_is_not_a_cup(tracker: DrinkTracker) -> None:
    feed_all(tracker, [state(2, 5), sample(CUP_MIN_LEVEL - 1, 30.0, 600)])
    [row] = tracker.all_rows()
    assert row["is_cup"] is False


def test_a_second_pour_finishes_the_first_drink(tracker: DrinkTracker) -> None:
    a_cup(tracker)
    feed_live(tracker, BASE + 7200, [(state(2, 3), 3), (sample(26, 52.0, 600), 600)])
    first, second = tracker.all_rows()
    assert first["in_progress"] is False
    assert first["end_reason"] == "next pour"
    assert second["in_progress"] is True


def test_unknown_records_are_ignored(tracker: DrinkTracker) -> None:
    tracker.feed_packet(bytes([0x09, 1, 2]), BASE)
    assert tracker.all_rows() == []


def test_end_of_batch_does_not_start_a_drink(tracker: DrinkTracker) -> None:
    tracker.feed_packet(END_OF_BATCH, BASE)
    assert tracker.all_rows() == []
    assert tracker.current is None


def test_split_notifications_are_reassembled_by_the_tracker(tracker: DrinkTracker) -> None:
    from helpers import i16
    from helpers import split

    start, end = split(0x10, 0, 600, bytes([25]) + i16(5500))
    tracker.feed_packet(state(2, 5), BASE)
    assert tracker.feed_packet(start, BASE + 60) == []
    [rec] = tracker.feed_packet(end, BASE + 61)
    assert rec.kind == 0x10


def test_finalize_with_nothing_to_finalize_is_a_no_op(tracker: DrinkTracker) -> None:
    tracker.finalize("emptied", BASE)
    assert tracker.rows == []
    tracker.mark_empty(BASE)
    assert tracker.rows == []
    assert not tracker.drinks_path.exists()


# ---- persistence ----------------------------------------------------------------------------------------------


def test_finished_drinks_survive_a_restart(tracker: DrinkTracker, tmp_path: Path) -> None:
    end = a_cup(tracker)
    tracker.mark_empty(end + 60)
    reloaded = DrinkTracker(
        drinks_path=tracker.drinks_path,
        current_path=tracker.current_path,
        daily_path=tracker.daily_path,
        history_path=tracker.history_path,
    )
    assert [r["id"] for r in reloaded.rows] == [r["id"] for r in tracker.rows]


def test_finalizing_the_same_drink_twice_replaces_its_row(tracker: DrinkTracker) -> None:
    end = a_cup(tracker)
    tracker.finalize("emptied", end + 60)
    tracker.finalize("emptied", end + 120)
    assert len(tracker.rows) == 1
    assert len(tracker.drinks_path.read_text().splitlines()) == 1


def test_history_loader_skips_broken_lines(tracker: DrinkTracker) -> None:
    tracker.history_path.parent.mkdir(parents=True)
    tracker.history_path.write_text('{"ts": 1}\nnot json\n{"ts": 2}\n')
    assert [h["ts"] for h in tracker.load_history()] == [1, 2]


def test_missing_files_mean_no_drinks_and_no_history(tracker: DrinkTracker) -> None:
    assert tracker.rows == []
    assert tracker.load_history() == []


def test_app_readings_refine_level_and_temperature(tracker: DrinkTracker) -> None:
    """With history.jsonl from the running app, levels and temperatures come from it instead of the mug samples."""
    a_cup(tracker)
    t0 = BASE
    tracker.history_path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {"ts": t0 + 5, "current_c": 70.0, "target_c": 60.0, "state": "HEATING", "level": 28},
        {"ts": t0 + 100, "current_c": 58.0, "target_c": 60.0, "state": "TARGET_TEMPERATURE", "level": 27},
        {"ts": t0 + 900, "current_c": 49.0, "target_c": 60.0, "state": "COOLING", "level": 14},
    ]
    tracker.history_path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    tracker.mark_empty(t0 + 2000)
    [row] = tracker.all_rows()
    assert row["start_level"] == 28
    assert row["end_level"] == 14
    assert row["consumed_ml"] == round(14 / 30 * 295)
    assert row["last_temp_c"] == 49.0
    assert row["reached_target_after_s"] == 100  # from the app's TARGET_TEMPERATURE state, > 30 s after the pour


# ---- the app seeing the pour ------------------------------------------------------------------------------------


def test_mark_pour_anchors_a_new_drink_at_the_observed_time(tracker: DrinkTracker) -> None:
    tracker.mark_pour(BASE)
    [row] = tracker.all_rows()
    assert row["poured_ts"] == BASE
    assert row["anchor"] == "app"
    assert row["in_progress"] is True


def test_mark_pour_on_a_young_drink_claims_it(tracker: DrinkTracker) -> None:
    tracker.feed_packet(state(2, 5), BASE)
    tracker.mark_pour(BASE + 10)
    rows = tracker.all_rows()
    assert len(rows) == 1
    assert rows[0]["anchor"] == "app"


def test_mark_pour_after_an_old_drink_starts_a_new_one(tracker: DrinkTracker) -> None:
    a_cup(tracker)  # last_t is 1250 s: well past the 3 minute "young" limit
    tracker.mark_pour(BASE + 4000)
    first, second = tracker.all_rows()
    assert first["end_reason"] == "next pour"
    assert second["poured_ts"] == BASE + 4000


def test_the_mugs_filling_record_joins_the_apps_placeholder_drink(tracker: DrinkTracker) -> None:
    tracker.mark_pour(BASE)
    tracker.feed_packet(state(2, 5), BASE + 20)  # the mug's own 'filling' record, a little later
    [row] = tracker.all_rows()  # one drink: the record joined the app's placeholder instead of ending it
    assert row["anchor"] == "app"
    assert row["poured_ts"] == BASE
    assert len(row["records"]) == 1


# ---- a mug with a clock (absolute timestamps) -----------------------------------------------------------------


def test_drinks_from_a_mug_with_a_clock_use_its_own_timestamps(tracker: DrinkTracker) -> None:
    t = EPOCH_MIN + 5_000_000
    feed_all(tracker, [state(2, t), sample(25, 55.0, t + 600), sample(20, 45.0, t + 1200)])
    tracker.mark_empty(t + 1200)
    [row] = tracker.all_rows()
    assert row["anchor"] == "clock"
    assert row["poured_ts"] == float(t)
    assert row["mug_samples"] == [(600, 25, 55.0), (1200, 20, 45.0)]  # relative to the pour
    assert row["duration_s"] == 1200


def test_drink_add_rebases_absolute_times_once() -> None:
    d = Drink()
    r = Reassembler().feed(state(2, EPOCH_MIN + 10), BASE, burst=False)[0]
    d.add(r)
    assert d.clock_base == EPOCH_MIN + 10
    assert (r.t, r.t_abs) == (0, EPOCH_MIN + 10)


def test_drink_with_no_records_has_an_unanchored_id() -> None:
    assert Drink().id.startswith("unanchored-")


# ---- summaries ------------------------------------------------------------------------------------------------


def test_daily_summary_counts_cups_and_volume(tracker: DrinkTracker) -> None:
    pour_cup(tracker, noon())
    pour_cup(tracker, noon() + 3600)
    s = tracker.daily_summary()
    assert s["cups"] == 2
    assert s["consumed_ml"] == 2 * round(22 / 30 * 295)
    assert s["in_progress"] is False
    assert s["abandoned"] == 0
    assert len(s["drinks"]) == 2
    assert s["first_pour"] < s["last_pour"]
    assert s["avg_time_to_target_s"] == 500
    assert s["avg_duration_s"] > 0


def test_daily_summary_only_counts_the_requested_day(tracker: DrinkTracker) -> None:
    pour_cup(tracker, noon(days_ago=1))
    assert tracker.daily_summary()["cups"] == 0
    assert tracker.daily_summary(day=datetime.now() - timedelta(days=1))["cups"] == 1


def test_daily_summary_ignores_rinses(tracker: DrinkTracker) -> None:
    pour_cup(tracker, noon(), start_level=4, end_level=2)
    assert tracker.daily_summary()["cups"] == 0


def test_daily_summary_counts_abandoned_cups(tracker: DrinkTracker) -> None:
    pour_cup(tracker, noon(), end_level=20)  # emptied, but the last sample still showed a full-ish mug
    assert tracker.daily_summary()["abandoned"] == 1


def test_a_cup_in_progress_shows_in_the_summary(tracker: DrinkTracker) -> None:
    tracker.mark_pour(noon())
    feed_live(tracker, noon(), [(sample(25, 55.0, 600), 600)])
    s = tracker.daily_summary()
    assert s["in_progress"] is True
    assert s["avg_duration_s"] is None  # nothing finished yet


def test_today_line_without_cups(tracker: DrinkTracker) -> None:
    assert tracker.today_line() == "Today: no cups yet"


def test_today_line_in_ounces_and_millilitres(tracker: DrinkTracker) -> None:
    pour_cup(tracker, noon())
    ml = round(22 / 30 * 295)
    assert tracker.today_line(use_f=True) == f"Today: 1 cup · {ml / 29.57:.0f} oz · poured 12:00"
    assert tracker.today_line(use_f=False) == f"Today: 1 cup · {ml} ml · poured 12:00"


def test_today_line_pluralises(tracker: DrinkTracker) -> None:
    pour_cup(tracker, noon())
    pour_cup(tracker, noon() + 3600)
    assert tracker.today_line().startswith("Today: 2 cups")


def test_day_line_with_everything(tracker: DrinkTracker) -> None:
    summary = {
        "cups": 3,
        "consumed_ml": 295,
        "first_pour": "2026-12-14T07:12:00",
        "last_pour": "2026-12-14T15:40:00",
        "avg_time_to_target_s": 1320,
        "abandoned": 1,
        "in_progress": True,
    }
    assert tracker.day_line(summary, "Yesterday", use_f=False) == (
        "Yesterday: 3 cups · 295 ml · 07:12–15:40 · ~22 min to target · 1 left to go cold · one in progress"
    )


def test_day_line_single_pour_has_no_range(tracker: DrinkTracker) -> None:
    summary = {
        "cups": 1,
        "consumed_ml": 0,
        "first_pour": "2026-12-14T07:12:00",
        "last_pour": "2026-12-14T07:12:00",
        "avg_time_to_target_s": None,
        "abandoned": 0,
        "in_progress": False,
    }
    assert tracker.day_line(summary, "Today") == "Today: 1 cup · 07:12"


def test_day_line_without_cups(tracker: DrinkTracker) -> None:
    assert tracker.day_line({"cups": 0}, "Yesterday") == "Yesterday: no cups"


def test_briefing_has_both_days_and_the_week(tracker: DrinkTracker) -> None:
    pour_cup(tracker, noon())
    pour_cup(tracker, noon(days_ago=1))
    pour_cup(tracker, noon(days_ago=10))
    b = tracker.briefing()
    assert b["today"]["cups"] == 1
    assert b["yesterday"]["cups"] == 1
    assert b["week_cups"] == 2  # the 10-day-old cup is outside the week
    assert b["week_ml"] == 2 * round(22 / 30 * 295)
    assert b["today_line"].startswith("Today: 1 cup")
    assert b["yesterday_line"].startswith("Yesterday: 1 cup")


def test_all_rows_are_sorted_by_pour_time(tracker: DrinkTracker) -> None:
    pour_cup(tracker, noon() + 7200)
    pour_cup(tracker, noon())
    times = [r["poured_ts"] for r in tracker.all_rows()]
    assert times == sorted(times)


# ---- rebuilding from a raw capture ---------------------------------------------------------------------------------


def test_drinks_are_rebuilt_from_a_raw_capture() -> None:
    packets = [state(2, 5), sample(25, 55.0, 600), sample(20, 45.0, 1200)]
    rows = [{"hex": p.hex(" "), "ts": BASE + i * 60} for i, p in enumerate(packets)]
    [drink] = drinks_from_capture(rows, history=[])
    assert drink["start_level"] == 25
    assert drink["end_level"] == 20
    assert drink["in_progress"] is True


def test_rebuilding_splits_drinks_at_each_pour() -> None:
    packets = [state(2, 5), sample(25, 55.0, 600), state(2, 2), sample(24, 55.0, 600)]
    rows = [{"hex": p.hex(" "), "ts": BASE + i * 600} for i, p in enumerate(packets)]
    drinks = drinks_from_capture(rows, history=[])
    assert len(drinks) == 2


def test_rebuilding_from_nothing_gives_nothing() -> None:
    assert drinks_from_capture([], history=[]) == []


def test_pytest_did_not_touch_the_real_support_folder() -> None:
    from ember_mug_app import config

    assert "pytest" in str(config.SUPPORT_DIR)
