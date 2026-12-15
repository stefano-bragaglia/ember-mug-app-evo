"""The connection session: what the app does from finding the mug to dropping it."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from typing import ClassVar

import pytest
from app_stub import make_app
from app_stub import mug_data
from bleak import BleakError
from ember_mug.consts import LiquidState
from ember_mug.consts import MugCharacteristic
from ember_mug.consts import TemperatureUnit

from ember_mug_app import app


class SessionMug:
    """Records every call the session makes, in order, and ends the session after one polling round."""

    instances: ClassVar[list["SessionMug"]] = []

    def __init__(self, device: Any, model_info: Any, use_metric: Any = True) -> None:
        self.device, self.model_info = device, model_info
        self.calls: list[str] = []
        self.fail: set[str] = set()
        self.callbacks = []
        self.client = SimpleNamespace(is_connected=True, writes=[], notifies=[])

        async def write_gatt_char(uuid: Any, payload: bytes, response: Any = True) -> Any:
            self.client.writes.append((uuid, payload))

        async def start_notify(uuid: Any, callback: Any) -> Any:
            self.client.notifies.append((uuid, callback))

        self.client.write_gatt_char, self.client.start_notify = write_gatt_char, start_notify
        self._client = self.client
        self.data = mug_data(LiquidState.HEATING)
        self.data.update_info = lambda **kw: self.calls.append("update_info")
        self.data.temperature_unit = TemperatureUnit.FAHRENHEIT
        self.stop: Any = None  # set by the test: called after one polling round
        SessionMug.instances.append(self)

    def register_callback(self, cb: Any) -> Any:
        self.callbacks.append(cb)

    @asynccontextmanager
    async def connection(self) -> Any:
        self.calls.append("connect")
        try:
            yield self
        finally:
            self.calls.append("disconnect")

    async def _call(self, name: str, result: Any = None) -> Any:
        self.calls.append(name)
        if name in self.fail:
            raise BleakError(f"{name} failed")
        return result

    async def get_meta(self) -> Any:
        return await self._call("get_meta")

    async def get_firmware(self) -> Any:
        return await self._call("get_firmware")

    async def update_initial(self) -> Any:
        return await self._call("update_initial")

    async def update_all(self) -> Any:
        return await self._call("update_all", [])

    async def update_queued_attributes(self) -> Any:
        self.calls.append("poll")
        if self.stop:
            self.stop()
        return []

    async def set_name(self, name: str) -> Any:
        return await self._call(f"set_name:{name}")

    async def set_temperature_unit(self, unit: Any) -> Any:
        return await self._call(f"set_unit:{unit.name}")

    async def set_led_colour(self, colour: Any) -> Any:
        return await self._call("set_led")


@pytest.fixture
def mug_class(monkeypatch: pytest.MonkeyPatch) -> Any:
    SessionMug.instances = []
    monkeypatch.setattr(app, "EmberMug", SessionMug)
    monkeypatch.setattr(app, "get_model_info_from_advertiser_data", lambda adv: SimpleNamespace(name="Ember Mug 2"))
    return SessionMug


@pytest.fixture
def scan(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Control what scanning finds: scan.results is a list of (device, adv) returned by successive scans."""
    state = SimpleNamespace(results=[], requests=[])

    async def find_device(mac: Any = None, timeout: Any = 15) -> Any:
        state.requests.append(mac)
        return state.results.pop(0) if state.results else (None, None)

    monkeypatch.setattr(app, "find_device", find_device)
    return state


@pytest.fixture
def fast(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The polling loop sleeps a second per round: make that instant."""
    real_sleep = asyncio.sleep

    async def sleep(_seconds: Any = 0) -> Any:
        await real_sleep(0)

    monkeypatch.setattr(app.asyncio, "sleep", sleep)


def a_device(address: str = "AA:BB", name: str = "Ember Ceramic Mug") -> Any:
    return SimpleNamespace(address=address, name=name), SimpleNamespace()


def session_app(scan: Any, device: Any = None, **config: Any) -> Any:
    a = make_app(mug_address="AA:BB", **config)
    scan.results = [device or a_device()]
    return a


def run_session(a: Any, mug_class: Any, *, tweak: Any = None) -> Any:
    """Run one session; the fake mug stops it after the first polling round."""

    async def go() -> Any:
        original = mug_class.__init__

        def init(self: Any, *args: Any, **kw: Any) -> Any:
            original(self, *args, **kw)
            self.stop = a._stop.set
            if tweak:
                tweak(self)

        mug_class.__init__ = init
        try:
            await a._session()
        finally:
            mug_class.__init__ = original

    asyncio.run(go())
    return mug_class.instances[-1]


# ---- the connect sequence ------------------------------------------------------------------------------------------


def test_the_protected_read_happens_before_the_regular_reads(scan: Any, mug_class: Any, fast: Any) -> None:
    """update_initial reads the DSK, which makes macOS pair; it must run on every connect, before update_all."""
    mug = run_session(session_app(scan), mug_class)
    order = [c for c in mug.calls if c in ("get_meta", "get_firmware", "update_initial", "update_all", "poll")]
    assert order == ["get_meta", "get_firmware", "update_initial", "update_all", "poll"]


def test_a_failing_protected_read_does_not_stop_the_session(scan: Any, mug_class: Any, fast: Any) -> None:
    mug = run_session(session_app(scan), mug_class, tweak=lambda m: m.fail.add("update_initial"))
    assert "update_all" in mug.calls and "poll" in mug.calls


def test_failing_info_reads_do_not_stop_the_session(scan: Any, mug_class: Any, fast: Any) -> None:
    mug = run_session(session_app(scan), mug_class, tweak=lambda m: m.fail.update({"get_meta", "get_firmware"}))
    assert "update_initial" in mug.calls and "update_all" in mug.calls


def test_session_marks_connected_then_cleans_up(scan: Any, mug_class: Any, fast: Any) -> None:
    a = session_app(scan)
    statuses = []
    a._render_later = lambda: statuses.append((a.status_text, a.connected))
    run_session(a, mug_class)
    assert ("Searching for mug…", False) in statuses
    assert ("Connecting…", False) in statuses
    assert ("Connected", True) in statuses
    assert a.connected is False and a.mug is None
    assert a._seen_but_refused is False


def test_the_mug_gets_the_apps_callback_and_data(scan: Any, mug_class: Any, fast: Any) -> None:
    a = session_app(scan)
    mug = run_session(a, mug_class)
    assert mug.callbacks == [a._on_mug_data]


def test_the_mug_clock_is_set_on_connect(scan: Any, mug_class: Any, fast: Any, clock: SimpleNamespace) -> None:
    mug = run_session(session_app(scan), mug_class)
    [(uuid, payload)] = mug.client.writes
    assert uuid == str(MugCharacteristic.DATE_TIME_AND_ZONE.uuid)
    assert int.from_bytes(payload[:4], "little") == int(clock.now)
    assert len(payload) == 5


def test_the_statistics_stream_is_subscribed(scan: Any, mug_class: Any, fast: Any) -> None:
    a = session_app(scan)
    mug = run_session(a, mug_class)
    [(uuid, callback)] = mug.client.notifies
    assert uuid == str(MugCharacteristic.STATISTICS.uuid)
    assert callback == a._on_statistics


def test_display_unit_is_synced_to_the_mug(scan: Any, mug_class: Any, fast: Any) -> None:
    mug = run_session(session_app(scan, temperature_unit="C"), mug_class)
    assert "set_unit:CELSIUS" in mug.calls


def test_unit_sync_can_be_turned_off(scan: Any, mug_class: Any, fast: Any) -> None:
    mug = run_session(session_app(scan, temperature_unit="C", sync_unit_to_mug=False), mug_class)
    assert not any(c.startswith("set_unit") for c in mug.calls)


def test_a_pending_rename_is_applied_once(scan: Any, mug_class: Any, fast: Any) -> None:
    a = session_app(scan)
    a.pending_name = "Morning"
    mug = run_session(a, mug_class)
    assert "set_name:Morning" in mug.calls
    assert not a.pending_name


def test_a_failed_rename_is_dropped_not_retried_forever(scan: Any, mug_class: Any, fast: Any) -> None:
    a = session_app(scan)
    a.pending_name = "Morning"
    run_session(a, mug_class, tweak=lambda m: m.fail.add("set_name:Morning"))
    assert not a.pending_name


def test_the_saved_led_colour_is_re_applied(scan: Any, mug_class: Any, fast: Any) -> None:
    mug = run_session(session_app(scan, led_colour=[0, 0, 255]), mug_class)
    assert "set_led" in mug.calls


# ---- finding the mug -------------------------------------------------------------------------------------------


def test_the_address_is_saved_when_it_changes(scan: Any, mug_class: Any, fast: Any) -> None:
    a = make_app(mug_address="")
    scan.results = [a_device("NEW:ADDR")]
    run_session(a, mug_class)
    assert a.config["mug_address"] == "NEW:ADDR"
    assert json.loads(app.CONFIG_PATH.read_text())["mug_address"] == "NEW:ADDR"


def test_the_address_is_not_rewritten_when_unchanged(scan: Any, mug_class: Any, fast: Any) -> None:
    run_session(session_app(scan), mug_class)
    assert not app.CONFIG_PATH.exists()


def test_a_saved_address_is_searched_for_first(scan: Any, mug_class: Any, fast: Any) -> None:
    run_session(session_app(scan), mug_class)
    assert scan.requests == ["AA:BB"]


def test_if_the_saved_mug_is_not_seen_any_ember_mug_is_used(scan: Any, mug_class: Any, fast: Any) -> None:
    a = make_app(mug_address="OLD")
    scan.results = [(None, None), a_device("OTHER")]
    run_session(a, mug_class)
    assert scan.requests == ["OLD", None]
    assert a.config["mug_address"] == "OTHER"


def test_a_mug_macos_already_holds_is_found_without_scanning(
    scan: Any, mug_class: Any, fast: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After pairing, macOS keeps the connection and the mug stops advertising: scans see nothing."""
    held = SimpleNamespace(address="AA:BB", name="Ember Ceramic Mug")

    async def find_connected(address: str) -> Any:
        return held

    monkeypatch.setattr(app, "_find_connected_mug", find_connected)
    a = make_app(mug_address="AA:BB")
    scan.results = []  # scans find nothing
    mug = run_session(a, mug_class)
    assert mug.device is held
    assert "update_initial" in mug.calls


def test_no_mug_anywhere_raises_and_names_the_likely_causes(
    scan: Any, mug_class: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def nothing(address: str) -> Any:
        return None

    monkeypatch.setattr(app, "_find_connected_mug", nothing)
    a = make_app(mug_address="AA:BB")
    scan.results = []
    with pytest.raises(BleakError, match="asleep, out of range, or connected to your phone"):
        asyncio.run(a._session())


def test_the_session_ends_when_the_mug_disconnects(scan: Any, mug_class: Any, fast: Any) -> None:
    a = session_app(scan)

    def drop(mug: Any) -> Any:
        mug.stop = lambda: setattr(mug.client, "is_connected", False)

    with pytest.raises(BleakError, match="disconnected"):
        run_session(a, mug_class, tweak=drop)


def test_a_reconnect_request_ends_the_session_cleanly(scan: Any, mug_class: Any, fast: Any) -> None:
    a = session_app(scan)
    mug = run_session(a, mug_class, tweak=lambda m: setattr(m, "stop", a._reconnect_requested.set))
    assert "disconnect" in mug.calls


# ---- the retry loop --------------------------------------------------------------------------------------------


def loop_app(outcomes: Any, **overrides: Any) -> Any:
    """An app whose sessions raise the given exceptions in turn; the loop stops after the last one."""
    a = make_app(**overrides)
    sleeps = []
    queue = list(outcomes)

    async def session() -> Any:
        outcome = queue.pop(0)
        if not queue:
            a._stop.set()
        if outcome is not None:
            raise outcome

    async def sleep(seconds: Any) -> Any:
        sleeps.append(seconds)

    a._session = session
    a._sleep_or_reconnect = sleep
    a.sleeps = sleeps
    return a


def test_connection_errors_back_off_and_say_why() -> None:
    a = loop_app([BleakError("nope"), BleakError("nope"), BleakError("nope"), TimeoutError()])
    asyncio.run(a._ble_main())
    assert a.sleeps == [5, 10, 20, 40]  # doubling each time
    assert a.status_text.startswith("Mug not reachable — retrying in")
    assert a.connected is False


def test_backoff_never_exceeds_a_minute() -> None:
    a = loop_app([BleakError("x")] * 8)
    asyncio.run(a._ble_main())
    assert max(a.sleeps) == 60


def test_a_mug_that_refuses_us_is_reported_as_held_by_another_device() -> None:
    a = loop_app([BleakError("refused"), BleakError("refused")])
    a._seen_but_refused = True
    asyncio.run(a._ble_main())
    assert "another device" in a.status_text
    assert max(a.sleeps) <= 20


def test_an_unexpected_error_is_reported_and_retried() -> None:
    a = loop_app([RuntimeError("boom"), RuntimeError("boom")])
    asyncio.run(a._ble_main())
    assert a.status_text == "Error — see log"
    assert a.sleeps == [5, 10]


def test_a_successful_session_resets_the_backoff() -> None:
    a = loop_app([BleakError("x"), BleakError("x"), None, BleakError("x")])
    asyncio.run(a._ble_main())
    assert a.sleeps == [5, 10, 5]  # after the successful session the backoff starts over


def test_while_handed_off_the_app_stays_off_the_mug(clock: SimpleNamespace) -> None:
    a = make_app()
    a.paused_until = clock.now + 100
    sessions = []

    async def session() -> Any:
        sessions.append(1)

    async def sleep(seconds: Any) -> Any:
        clock.now += 200  # the hand-off expires
        a._stop.set()

    a._session = session
    a._sleep_or_reconnect = sleep
    a.take_back = lambda: a.events.append("take_back")
    asyncio.run(a._ble_main())
    assert sessions == []


def test_sleep_or_reconnect_wakes_on_request() -> None:
    a = make_app()

    async def go() -> Any:
        a._reconnect_requested.set()
        await asyncio.wait_for(a._sleep_or_reconnect(30), timeout=1)

    asyncio.run(go())


def test_sleep_or_reconnect_times_out_quietly() -> None:
    a = make_app()
    asyncio.run(a._sleep_or_reconnect(0.01))


# ---- mug clock and statistics ---------------------------------------------------------------------------------------


def test_the_clock_is_not_set_when_the_link_is_down(clock: SimpleNamespace) -> None:
    a = make_app()
    mug = SessionMug(None, None)
    mug.client.is_connected = False
    asyncio.run(a._set_mug_clock(mug))
    assert mug.client.writes == []


def test_a_failing_clock_write_is_swallowed(clock: SimpleNamespace) -> None:
    a = make_app()
    mug = SessionMug(None, None)

    async def boom(*args: Any, **kw: Any) -> Any:
        raise BleakError("write failed")

    mug.client.write_gatt_char = boom
    asyncio.run(a._set_mug_clock(mug))


def test_a_failing_subscription_is_swallowed() -> None:
    a = make_app()
    mug = SessionMug(None, None)

    async def boom(*args: Any, **kw: Any) -> Any:
        raise BleakError("no notify")

    mug.client.start_notify = boom
    asyncio.run(a._subscribe_statistics(mug))


def test_statistics_packets_are_captured_and_fed_to_the_tracker(clock: SimpleNamespace) -> None:
    a = make_app()
    a.data = mug_data(LiquidState.HEATING, level=20, current=50.0, target=60.0, percent=80.0, on_base=True)
    fed = []
    a.tracker.feed_packet = lambda raw, ts: fed.append((raw, ts)) or []
    a._on_statistics(None, bytearray(b"\x05"))
    [line] = app.STATS_CAPTURE_PATH.read_text().splitlines()
    row = json.loads(line)
    assert row["hex"] == "05"
    assert row["len"] == 1
    assert row["state"] == "HEATING"
    assert row["current_c"] == 50.0
    assert row["battery"] == 80.0
    assert row["on_base"] is True
    assert fed == [(b"\x05", clock.now)]
    assert a.rendered == 1


def test_statistics_before_any_data_are_still_captured(clock: SimpleNamespace) -> None:
    a = make_app()
    a.tracker.feed_packet = lambda raw, ts: []
    a._on_statistics(None, bytearray(b"\x05"))
    row = json.loads(app.STATS_CAPTURE_PATH.read_text())
    assert row["state"] is None and row["current_c"] is None


def test_a_failing_tracker_does_not_break_the_stream(clock: SimpleNamespace) -> None:
    a = make_app()

    def boom(raw: bytes, ts: float) -> Any:
        raise ValueError("bad packet")

    a.tracker.feed_packet = boom
    a._on_statistics(None, bytearray(b"\x01\x02"))
    assert app.STATS_CAPTURE_PATH.exists()
    assert a.rendered == 1


# ---- while connected ---------------------------------------------------------------------------------------------


def test_a_full_refresh_runs_when_it_is_due(scan: Any, mug_class: Any, fast: Any) -> None:
    a = session_app(scan, full_refresh_seconds=0)
    mug = run_session(a, mug_class)
    assert mug.calls.count("update_all") == 2  # once on connect, once from the polling loop
    assert ("save",) in a.tracker.calls  # the drink state is saved with it


def test_no_full_refresh_before_it_is_due(scan: Any, mug_class: Any, fast: Any) -> None:
    mug = run_session(session_app(scan, full_refresh_seconds=3600), mug_class)
    assert mug.calls.count("update_all") == 1


def test_a_failing_state_save_does_not_end_the_session(scan: Any, mug_class: Any, fast: Any) -> None:
    a = session_app(scan, full_refresh_seconds=0)

    def boom() -> Any:
        raise OSError("disk full")

    a.tracker.save_state = boom
    mug = run_session(a, mug_class)
    assert "poll" in mug.calls


def test_changes_reported_by_the_mug_are_recorded(scan: Any, mug_class: Any, fast: Any) -> None:
    a = session_app(scan)
    renders = []
    a._render_later = lambda: renders.append(1)

    def tweak(mug: Any) -> Any:
        async def changed() -> Any:
            mug.calls.append("poll")
            mug.stop()
            return ["Current Temp changed"]

        mug.update_queued_attributes = changed

    run_session(a, mug_class, tweak=tweak)
    assert len(renders) >= 5  # the extra render after a change is on top of the connect-time ones
