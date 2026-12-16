# Changelog

## Unreleased

### Fixed
- **The mug is now paired on macOS.** Before, the mug connected but macOS never stored a pairing, so it only reconnected while in pairing mode. macOS pairs when a protected value is read (the DSK, now read again on every connect) and then asks the user to confirm with a "Connection Request" dialog, but only shows it to a signed app bundle registered as a regular app. The bundle now has a native launcher that runs Python in its own process and is no longer marked `LSUIElement` (the app still hides its Dock icon in code).

### Changed
- Requires the stable `python-ember-mug>=1.5.1` instead of the 1.6.0 beta, which turned out not to be needed.
- Removed the setup window (and *Set Up Mug…*, *Reconnect* in the menu, and `--setup`): the app finds the mug by itself, remembers its address, and macOS asks to confirm pairing on first connect. Units and the name are in the menu.
- Removed the unreachable "Temperature History" window and merged duplicated helpers in the drink-log renderers. Added 450+ tests (coverage 19% → 94%).
- Stricter tooling, checked in CI: Ruff with every rule enabled (McCabe complexity at most 5, docstrings on everything public), `pyrefly` in strict mode, and a 90% coverage gate. Long functions were split into small ones, and a few options (`use_f`, `burst`, `enabled`…) are now keyword-only.
- Fixed: a drink the app saw being poured was ended by the mug's own "filling" record that followed, leaving an empty "next pour" drink and losing the app's more accurate pour time.
- Fixed: *Drink Log…* and `--drink-report` failed if the support folder didn't exist yet.
- The installed app runs from its own copy of Python and the package in `~/Library/Application Support/EmberMug/runtime` (created by `build_app.sh`), so it no longer reads the checkout and macOS doesn't ask for Documents access when the checkout lives there. Rebuild after changing the code.
- `build_app.sh` needs the Xcode Command Line Tools to build the native launcher, and adds the app icon.

## 2.1.0 — 2026-12-13

### Changed
- Code moved into the `src/ember_mug_app/` package and split into modules; run it with `ember-mug-app` or `python -m ember_mug_app`.
- `config.json` moved to `~/Library/Application Support/EmberMug/`; an existing one is copied on first use.
- Dependencies are declared only in `pyproject.toml` and locked in `uv.lock`; `requirements.txt` and the inline script metadata are gone.
- `build_app.sh` runs `uv sync` itself and takes the bundle version from the package. `raycast/ember-mug.sh` uses `.venv` (or `EMBER_MUG_PYTHON`), no longer pipx or the system Python.

### Added
- Tests, Ruff configuration and a CI workflow.

### Fixed
- The "drink left untouched" notification could stay silent after the drink had left the target temperature once.
- Replaced the deprecated `datetime.utcnow()`.

## 2.0.0 — 2026-09-15

A rewrite of the app around push updates, with onboarding, an instrument-panel popover, and the mug's own drink log.

### Added
- **Setup window** on first launch and under *Set Up Mug…*: pairing steps, a live scan listing every Ember device in range with signal strength, °F/°C choice, optional rename.
- **Instrument panel popover** on left-click: gauges for drink temperature (with the target tick), level and battery; state and ready-in estimate; today's totals; one-tap presets with the current one marked; the current drink's temperature trace; recent cups. Right-click (or Control-click) opens the settings menu.
- **Drink log** (`drinklog.py`): decodes the mug's on-device statistics stream (`fc540013`, documented in `docs/statistics-stream.md`) and merges it with the app's own readings into `drinks.jsonl`, `daily.json` and a full-page report. Cups poured while the Mac was away are recorded on the next connect.
- **Hand off to phone**: release the mug for N minutes so the Ember app can take it, then reconnect automatically (`--handoff`, `--takeback`).
- **Ready-in estimate** while heating, a temperature-history window, and readings logged to `history.jsonl`.
- **Time-of-day schedule** (opt-in) applied when the mug is refilled from empty.
- **Mug Info** (name, model, serial, firmware, address) and rename from the menu.
- **CLI and Raycast**: `--status [--brief]`, `--set-temp`, `--heating-off`, `--led`, `--refresh`, `--setup`, `--panel`, `--handoff`, `--takeback`, `--version`; `raycast/ember-mug.sh` script command.
- **Battery temperature** under *Mug Info*, read from the battery characteristic (charging pauses while the pack is hot, which is why a full mug charges slowly).
- Docs: `docs/how-it-works.md` (GATT layout, firmware, connection model) and `docs/statistics-stream.md` (the decoded log format).

### Changed
- Built on `python-ember-mug`: the mug pushes changes instead of the app polling; a full refresh runs once a minute as a safety net.
- Reconnects on its own with backoff when the mug sleeps, and tells "connected to another device" apart from "not reachable".
- Menu bar icon is the system cup symbol (SF Symbol) instead of an emoji; configurable via `menu_icon`.
- LED colour chosen here is remembered and re-applied if the phone app changes it.
- `build_app.sh` launches Python detached instead of `exec`ing it (on recent macOS the status item otherwise never draws) and hides the Dock icon by activation policy.

### Fixed
- Schedule no longer lowers the target on connect or when the mug goes to standby; it only applies on a refill from empty.
- Popover content sized to the screen, labels and ticks readable (≥ 6:1 contrast), real buttons with focus rings, status shown in words as well as colour.

## 1.0.0

Initial release: menu bar temperature and battery, presets, LED colour, notifications.
