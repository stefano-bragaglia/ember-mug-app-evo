"""
Find your Ember mug and (optionally) write its address into config.json.

    uv run python -m ember_mug_app.find_mug          # looks for a mug already paired with this Mac
    uv run python -m ember_mug_app.find_mug --pair   # looks for a mug in pairing mode (blue flashing LED)

You normally don't need this: the app scans by name and saves the address
itself. It's here for troubleshooting.
"""

import asyncio
import contextlib
import json
import sys
from typing import Any

from ember_mug.data import ModelInfo
from ember_mug.scanner import discover_devices
from ember_mug.scanner import find_device
from ember_mug.utils import get_model_info_from_advertiser_data
from ember_mug.utils import guess_model_from_name

from .config import CONFIG_PATH
from .config import migrate_legacy_config


async def main() -> int:
    """Look for a mug (in pairing mode with `--pair`), print what was found and offer to save its address."""
    pairing = "--pair" in sys.argv
    if pairing:
        print("🔍 Looking for a mug in pairing mode (hold the button 6-8s until the LED flashes blue)…")
        found = await discover_devices(wait=10)
    else:
        print("🔍 Looking for an Ember mug that is awake and paired with this Mac (15s)…")
        device, adv = await find_device(timeout=15)
        found = [(device, adv)] if device else []

    if not found:
        print("❌ No mug found.")
        print("   • Wake it up: lift it or set it on the coaster")
        print("   • Turn Bluetooth OFF on your phone (the mug only talks to one device)")
        print("   • If it was never paired with this Mac, run with --pair")
        return 1

    for device, adv in found:
        model = get_model_info_from_advertiser_data(adv) if adv else ModelInfo(guess_model_from_name(device.name))
        print(f"✅ {device.name or 'Ember device'} — {model.name}")
        print(f"   Address: {device.address}")

    answer = await asyncio.to_thread(input, "\nSave this address to config.json? [Y/n] ")
    if answer.strip().lower() in ("", "y", "yes"):
        _save_address(found[0][0].address)
    return 0


def _save_address(address: str) -> None:
    """Write the mug's address into config.json, keeping the other settings."""
    migrate_legacy_config()
    config: dict[str, Any] = {}
    if CONFIG_PATH.exists():
        with contextlib.suppress(json.JSONDecodeError):
            config = json.loads(CONFIG_PATH.read_text())
    config["mug_address"] = address
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(config, indent=2) + "\n")
    print(f"📝 Wrote {CONFIG_PATH}")


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
