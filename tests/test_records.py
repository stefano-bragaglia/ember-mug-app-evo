from typing import Any

import pytest
from helpers import BASE
from helpers import END_OF_BATCH
from helpers import i16
from helpers import sample
from helpers import single
from helpers import split
from helpers import state
from helpers import target

from ember_mug_app.drinklog import EPOCH_MIN
from ember_mug_app.drinklog import LIQUID_STATES
from ember_mug_app.drinklog import Reassembler
from ember_mug_app.drinklog import Record
from ember_mug_app.drinklog import reassemble_rows
from ember_mug_app.drinklog import starts_new_drink


def feed(raw: bytes, burst: bool = False) -> Any:
    return Reassembler().feed(raw, BASE, burst=burst)


# ---- reassembling notifications into records -----------------------------------------------------------------------


def test_single_packet_record() -> None:
    [r] = feed(state(2, 7))
    assert (r.kind, r.sub, r.t, r.payload) == (0x05, 2, 7, b"")
    assert r.arrived == BASE
    assert r.burst is False
    assert len(r.raw_packets) == 1


def test_record_split_over_two_notifications() -> None:
    start, end = split(0x10, 0, 600, bytes([25]) + i16(5500))
    ra = Reassembler()
    assert ra.feed(start, BASE, burst=False) == []
    [r] = ra.feed(end, BASE + 0.1, burst=False)
    assert (r.kind, r.t, r.payload) == (0x10, 600, bytes([25]) + i16(5500))
    assert r.arrived == BASE  # the arrival time of the first part
    assert len(r.raw_packets) == 2


def test_end_of_batch_marker_yields_nothing() -> None:
    assert feed(END_OF_BATCH) == []


def test_empty_notification_yields_nothing() -> None:
    assert feed(b"") == []


def test_end_without_a_start_is_kept_as_an_unknown_record() -> None:
    _, end = split(0x10, 0, 600, bytes([25]) + i16(5500))
    [r] = feed(end)
    assert r.kind == -1


def test_unknown_packet_type_is_kept_as_unknown_record() -> None:
    [r] = feed(bytes([0x09, 0x01, 0x02]))
    assert r.kind == -1
    assert r.payload == bytes([0x09, 0x01, 0x02])


def test_too_short_body_is_an_unknown_record() -> None:
    [r] = feed(bytes([0x01, 0x00, 3, 0x00, 0x05, 0x02]))
    assert r.kind == -1


def test_body_that_does_not_start_with_zero_is_unknown() -> None:
    body = bytes([0x01, 0x05, 0x02, 0, 0, 0, 7, 0])
    [r] = feed(bytes([0x01, 0x00, len(body)]) + body)
    assert r.kind == -1


def test_burst_flag_is_carried_through() -> None:
    [r] = feed(state(2, 1), burst=True)
    assert r.burst is True


# ---- record fields -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("sub", "label"), list(LIQUID_STATES.items()))
def test_state_records_use_the_state_names(sub: int, label: str) -> None:
    [r] = feed(state(sub, 1))
    assert r.fields() == {"state": label}
    assert r.describe(str) == f"state → {label}"


def test_unknown_state_number_is_shown_as_is() -> None:
    [r] = feed(state(99, 1))
    assert r.fields() == {"state": "99"}


def test_target_records() -> None:
    [app_set] = feed(target(57.5, 10))
    [engaged] = feed(target(60.0, 20, kind=0x0F))
    assert app_set.fields() == {"target_c": 57.5}
    assert engaged.fields() == {"target_c": 60.0}
    assert app_set.describe(lambda c: f"{c}C") == "app set target 57.5C"
    assert engaged.describe(lambda c: f"{c}C") == "heater engaged, target 60.0C"


@pytest.mark.parametrize("null", [0x7FFF, 0xFFFF])
def test_null_values_are_none(null: Any) -> None:
    [r] = feed(single(0x07, 0, 5, null.to_bytes(2, "big")))
    assert r.fields() == {"target_c": None}


def test_ten_minute_sample() -> None:
    [r] = feed(sample(22, 55.25, 600))
    assert r.fields() == {"level": 22, "temp_c": 55.25}
    assert r.describe(lambda c: f"{c}C") == "sample: level 22/30, 55.25C"


def test_sample_with_empty_payload() -> None:
    [r] = feed(single(0x10, 0, 600))
    assert r.fields() == {"level": None, "temp_c": None}


def test_snapshot_record() -> None:
    payload = bytes([0, 0, 0x01, 0x02]) + i16(2250) + bytes([0, 0, 0xAA, 0xBB])
    [r] = feed(single(0x15, 0, 1, payload))
    f = r.fields()
    assert f["a_raw"] == 0x0102
    assert f["b_c"] == 22.5
    assert f["tail_hex"] == "aa bb"
    assert r.describe(str) == "snapshot: A=258, B=22.5 °C, tail aa bb"


def test_unknown_kind_is_shown_as_hex() -> None:
    [r] = feed(single(0x42, 0, 1, b"\x01\x02"))
    assert r.name == "kind 0x42"
    assert r.fields() == {"hex": "01 02"}
    assert r.describe(str).startswith("unknown")


@pytest.mark.parametrize(
    ("kind", "name"),
    [
        (0x05, "state change"),
        (0x07, "target set by app"),
        (0x0F, "heater engaged"),
        (0x10, "10-min sample"),
        (0x15, "snapshot"),
    ],
)
def test_record_names(kind: int, name: str) -> None:
    assert Record(kind, 0, 0, b"", 0.0).name == name


def test_record_json_round_trip() -> None:
    [r] = feed(sample(20, 50.0, 600))
    r.t_abs = 1_900_000_000
    again = Record.from_json(r.to_json())
    assert again == r


def test_record_from_json_tolerates_missing_optional_keys() -> None:
    r = Record.from_json({"kind": 5, "sub": 2, "t": 1, "payload": "", "arrived": 1.0})
    assert r.burst is False
    assert r.raw_packets == []
    assert r.t_abs is None


# ---- reassembling a capture ----------------------------------------------------------------------------------------


def row(raw: bytes, ts: float) -> dict[str, Any]:
    return {"hex": raw.hex(" "), "ts": ts}


def test_reassemble_rows_handles_spaced_hex() -> None:
    records = reassemble_rows([row(state(2, 1), BASE), row(sample(25, 50.0, 600), BASE + 600)])
    assert [r.kind for r in records] == [0x05, 0x10]
    assert not any(r.burst for r in records)


def test_four_packets_within_three_seconds_are_a_backlog_burst() -> None:
    rows = [row(state(2, i), BASE + i * 0.5) for i in range(4)]
    assert all(r.burst for r in reassemble_rows(rows))


def test_three_packets_within_three_seconds_are_not_a_burst() -> None:
    rows = [row(state(2, i), BASE + i * 0.5) for i in range(3)]
    assert not any(r.burst for r in reassemble_rows(rows))


# ---- when does a new drink start? ----------------------------------------------------------------------------------


def rec(kind: int, sub: int, t: int) -> Any:
    return Record(kind, sub, t, b"", BASE)


def test_filling_state_near_zero_starts_a_drink() -> None:
    assert starts_new_drink(rec(0x05, 2, 5), last_t=900)


def test_filling_state_late_in_a_drink_does_not() -> None:
    assert not starts_new_drink(rec(0x05, 2, 120), last_t=100)


def test_other_records_do_not_start_a_drink() -> None:
    assert not starts_new_drink(rec(0x10, 0, 200), last_t=100)


def test_time_running_backwards_starts_a_drink() -> None:
    assert starts_new_drink(rec(0x10, 0, 100), last_t=700)


def test_small_backwards_jitter_does_not() -> None:
    assert not starts_new_drink(rec(0x10, 0, 90), last_t=100)


def test_with_a_clock_only_a_filling_record_starts_a_drink() -> None:
    t = EPOCH_MIN + 5000
    assert starts_new_drink(rec(0x05, 2, t), last_t=EPOCH_MIN + 4000)
    assert not starts_new_drink(rec(0x10, 0, t), last_t=EPOCH_MIN + 9000)
