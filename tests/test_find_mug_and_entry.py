import asyncio
import json
import logging
import runpy
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from ember_mug_app import config
from ember_mug_app import find_mug

# ---- find_mug ---------------------------------------------------------------------------------------------------


def device(address: str = "AA:BB", name: str = "Ember Ceramic Mug") -> Any:
    return SimpleNamespace(address=address, name=name), SimpleNamespace()


@pytest.fixture
def scanner(monkeypatch: pytest.MonkeyPatch) -> Any:
    state = SimpleNamespace(found=[], waits=[], timeouts=[], answers=["y"], argv=["find_mug"])

    async def discover_devices(wait: Any) -> Any:
        state.waits.append(wait)
        return state.found

    async def find_device(timeout: Any) -> Any:
        state.timeouts.append(timeout)
        return state.found[0] if state.found else (None, None)

    monkeypatch.setattr(find_mug, "discover_devices", discover_devices)
    monkeypatch.setattr(find_mug, "find_device", find_device)
    monkeypatch.setattr(
        find_mug, "get_model_info_from_advertiser_data", lambda adv: SimpleNamespace(name="Ember Mug 2")
    )
    monkeypatch.setattr("builtins.input", lambda prompt="": state.answers.pop(0))
    monkeypatch.setattr(sys, "argv", state.argv)
    return state


def test_nothing_found_explains_what_to_try(scanner: Any, capsys: pytest.CaptureFixture[str]) -> None:
    assert asyncio.run(find_mug.main()) == 1
    out = capsys.readouterr().out
    assert "No mug found" in out and "--pair" in out


def test_finds_a_paired_mug_and_saves_its_address(scanner: Any, capsys: pytest.CaptureFixture[str]) -> None:
    scanner.found = [device("11:22")]
    assert asyncio.run(find_mug.main()) == 0
    assert json.loads(config.CONFIG_PATH.read_text())["mug_address"] == "11:22"
    assert scanner.timeouts == [15]
    assert "Ember Mug 2" in capsys.readouterr().out


def test_pair_flag_scans_for_devices_in_pairing_mode(scanner: Any) -> None:
    scanner.argv.append("--pair")
    scanner.found = [device("11:22"), device("33:44")]
    assert asyncio.run(find_mug.main()) == 0
    assert scanner.waits == [10]
    assert json.loads(config.CONFIG_PATH.read_text())["mug_address"] == "11:22"  # the first one


def test_declining_does_not_write_anything(scanner: Any) -> None:
    scanner.found = [device()]
    scanner.answers = ["n"]
    assert asyncio.run(find_mug.main()) == 0
    assert not config.CONFIG_PATH.exists()


def test_saving_keeps_the_other_settings(scanner: Any) -> None:
    config.save_config({"temperature_unit": "C"})
    scanner.found = [device("11:22")]
    asyncio.run(find_mug.main())
    saved = json.loads(config.CONFIG_PATH.read_text())
    assert saved == {"temperature_unit": "C", "mug_address": "11:22"}


def test_a_broken_config_file_is_replaced(scanner: Any) -> None:
    config.CONFIG_PATH.parent.mkdir(parents=True)
    config.CONFIG_PATH.write_text("{broken")
    scanner.found = [device("11:22")]
    asyncio.run(find_mug.main())
    assert json.loads(config.CONFIG_PATH.read_text()) == {"mug_address": "11:22"}


# ---- logging and migration -------------------------------------------------------------------------------------------


@pytest.fixture
def clean_logging() -> Any:
    root = logging.getLogger()
    before, level = list(root.handlers), root.level
    yield root
    for handler in list(root.handlers):
        if handler not in before:
            root.removeHandler(handler)
            handler.close()
    root.setLevel(level)


def test_setup_logging_writes_to_the_log_file(clean_logging: Any) -> None:
    config.setup_logging()
    config.log.info("hello from the test")
    for handler in clean_logging.handlers:
        handler.flush()
    assert "hello from the test" in config.LOG_PATH.read_text()
    assert clean_logging.level == logging.INFO


def test_a_failed_legacy_migration_is_survivable(monkeypatch: pytest.MonkeyPatch) -> None:
    config.LEGACY_CONFIG_PATH.write_text(json.dumps({"temperature_unit": "C"}))

    def boom(src: Any, dst: Any) -> Any:
        raise OSError("disk full")

    monkeypatch.setattr(config.shutil, "copyfile", boom)
    assert config.load_config()["temperature_unit"] == "F"  # falls back to defaults


# ---- python -m ember_mug_app -------------------------------------------------------------------------------------------


def test_running_the_package_as_a_module_uses_the_cli(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["ember_mug_app", "--version"])
    with pytest.raises(SystemExit) as exit_:
        runpy.run_module("ember_mug_app", run_name="__main__")
    assert exit_.value.code == 0
    assert "Ember Mug" in capsys.readouterr().out
