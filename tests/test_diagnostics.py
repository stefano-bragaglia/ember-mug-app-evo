"""The research helpers kept in the app: battery temperature, raw probes and the GATT dump."""

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest
from app_stub import make_app
from ember_mug.consts import MugCharacteristic

from ember_mug_app import app

BASE_UUID = "fc54{}-236c-4c94-8fa9-944a3e5353fa"


class FakeClient:
    def __init__(self, reads: Any = None, connected: Any = True) -> None:
        self.is_connected = connected
        self.reads = reads or {}
        self.log: list[tuple[Any, ...]] = []

    async def read_gatt_char(self, uuid: Any) -> Any:
        self.log.append(("read", uuid))
        value = self.reads.get(uuid, b"")
        if isinstance(value, Exception):
            raise value
        return bytearray(value)

    async def write_gatt_char(self, uuid: Any, data: Any, response: Any = True) -> Any:
        self.log.append(("write", uuid, bytes(data)))


def with_client(a: Any, client: Any) -> Any:
    a.mug = SimpleNamespace(_client=client)
    return client


BATTERY = str(MugCharacteristic.BATTERY.uuid)


# ---- battery temperature ---------------------------------------------------------------------------------------


def test_battery_temperature_is_decoded_little_endian() -> None:
    a = make_app(real=("_read_battery_extras",))
    with_client(a, FakeClient({BATTERY: bytes([80, 0, 0xC4, 0x09, 0])}))  # 0x09C4 = 2500 -> 25.00 °C
    asyncio.run(a._read_battery_extras())
    assert a.battery_temp_c == 25.0


@pytest.mark.parametrize("raw", [bytes([80, 0, 0, 0, 0]), bytes([80, 0, 0x10, 0x27, 0])])  # 0 °C and 100 °C
def test_implausible_battery_temperatures_are_ignored(raw: bytes) -> None:
    a = make_app(real=("_read_battery_extras",))
    with_client(a, FakeClient({BATTERY: raw}))
    asyncio.run(a._read_battery_extras())
    assert a.battery_temp_c is None


def test_short_battery_reads_leave_the_value_alone() -> None:
    a = make_app(real=("_read_battery_extras",))
    a.battery_temp_c = 21.0
    with_client(a, FakeClient({BATTERY: bytes([80, 0])}))
    asyncio.run(a._read_battery_extras())
    assert a.battery_temp_c == 21.0


def test_a_failed_battery_read_is_swallowed() -> None:
    a = make_app(real=("_read_battery_extras",))
    with_client(a, FakeClient({BATTERY: OSError("gone")}))
    asyncio.run(a._read_battery_extras())


def test_battery_read_needs_a_live_client() -> None:
    a = make_app(real=("_read_battery_extras",))
    a.mug = None
    asyncio.run(a._read_battery_extras())
    client = with_client(a, FakeClient(connected=False))
    asyncio.run(a._read_battery_extras())
    assert client.log == []


# ---- probes ----------------------------------------------------------------------------------------------------


def test_probe_read_reads_the_named_characteristic() -> None:
    a = make_app()
    client = with_client(a, FakeClient({BASE_UUID.format("000e"): b"\x01\x02"}))
    asyncio.run(a._probe({"op": "read", "char": "000e"}))
    assert client.log == [("read", BASE_UUID.format("000e"))]


def test_probe_set_clock_writes_the_time(clock: SimpleNamespace) -> None:
    a = make_app()
    client = with_client(a, FakeClient())
    asyncio.run(a._probe({"op": "set_clock"}))
    writes = [entry for entry in client.log if entry[0] == "write"]
    [(_, uuid, payload)] = writes
    assert uuid == BASE_UUID.format("0006")
    assert int.from_bytes(payload[:4], "little") == int(clock.now)


def test_probe_register_selects_reads_and_restores_the_address() -> None:
    a = make_app()
    client = with_client(a, FakeClient({BASE_UUID.format("0010"): b"\x09", BASE_UUID.format("0011"): b"\xaa\xbb"}))
    asyncio.run(a._probe({"op": "register", "addr": 7}))
    writes = [entry for entry in client.log if entry[0] == "write"]
    assert writes == [("write", BASE_UUID.format("0010"), b"\x07"), ("write", BASE_UUID.format("0010"), b"\x09")]


def test_probe_register_survives_a_failing_data_read() -> None:
    a = make_app()
    client = with_client(
        a, FakeClient({BASE_UUID.format("0010"): b"\x09", BASE_UUID.format("0011"): OSError("denied")})
    )
    asyncio.run(a._probe({"op": "register", "addr": 7}))
    assert client.log[-1] == ("write", BASE_UUID.format("0010"), b"\x09")  # the address is still restored


def test_probe_unknown_op_and_no_connection_do_nothing() -> None:
    a = make_app()
    client = with_client(a, FakeClient())
    asyncio.run(a._probe({"op": "mystery"}))
    assert client.log == []
    a.mug = None
    asyncio.run(a._probe({"op": "read", "char": "000e"}))


# ---- GATT dump -------------------------------------------------------------------------------------------------


def test_gatt_dump_writes_json_with_bytes_and_errors_made_readable() -> None:
    a = make_app()

    async def discover_services() -> Any:
        return {"svc": [{"char": b"\x01\xff", "err": ValueError("nope"), "plain": 3}]}

    a.mug = SimpleNamespace(discover_services=discover_services)
    asyncio.run(a._dump_gatt())
    dump = json.loads((app.SUPPORT_DIR / "gatt.json").read_text())
    entry = dump["services"]["svc"][0]
    assert entry == {"char": {"hex": "01 ff", "len": 2}, "err": {"error": "nope"}, "plain": 3}
    assert "dumped_at" in dump


def test_gatt_dump_without_a_mug_does_nothing() -> None:
    a = make_app()
    a.mug = None
    asyncio.run(a._dump_gatt())
    assert not (app.SUPPORT_DIR / "gatt.json").exists()
