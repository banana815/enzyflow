# Repository Guidelines

## Project Structure & Module Organization

- `firmware/` is the ESP32-S3 deployment tree. `main.py` starts AS7341 sampling, `motor_debug.py` opens the motor console, and `firmware/lib/enzyflow/` holds shared board logic.
- `webcontrol/` contains the motor, spectrometer, and integrated platform HTTP services. Page assets and reference images live in `webcontrol/static/`.
- `spectrometer/spectro/` contains the standalone USB spectrometer CLI and processing code, with tests in `spectrometer/tests/`.
- `tests/firmware/` and `tests/webcontrol/` cover board logic and desktop services. See `tools/` for maintenance scripts and `docs/` for manuals.

## Build, Test, and Development Commands

Use Python 3.10 or newer. From the root, run `python3 -m venv .venv` and `.venv/bin/python -m pip install -r webcontrol/requirements.txt`. The HTTP services serve static assets directly.

- `./start-control.sh --demo` starts the simulated motor console on port 8765.
- `./start-spectrometer.sh --demo` starts the simulated spectrometer console on port 8766.
- `./start-platform.sh --demo` starts the integrated demo on port 8770.
- `(cd spectrometer && ./run.sh run --synthetic)` sets up the CLI environment and opens a synthetic spectrum.

## Coding Style & Naming Conventions

Use four spaces in Python, `snake_case` for modules and functions, and `PascalCase` for classes. Keep board code compatible with MicroPython 1.27. Follow the platform JavaScript's two-space indentation and `camelCase` for functions. Check script syntax with `node --check webcontrol/static/app.js`.

## Testing Guidelines

Use `unittest` with `test_*.py` files and `test_*` methods. Cover changes with simulated devices. HTTP tests require temporary loopback ports.

- `python3 tools/test_firmware.py` runs offline firmware tests.
- `.venv/bin/python -m unittest discover -s tests/webcontrol -v` runs desktop service tests.
- `(cd spectrometer && PYTHONPATH=. .venv/bin/python -m unittest discover -s tests)` checks the standalone CLI and processing code after CLI setup.
- Run `node tests/webcontrol/motion_ui.test.cjs` and `node tests/webcontrol/lamp_preview.test.cjs` for browser logic.

## Commit & Pull Request Guidelines

Prefer short, imperative commit subjects such as `Fix spectrometer reconnect`. In pull requests, summarize changes, list validation, link related issues, and include screenshots for UI changes. Record any physical-device checks.

## Local Configuration

Keep virtual environments, `webcontrol/runtime/`, and `spectrometer/runtime/` out of commits. Preserve loopback binding, standalone service isolation, and firmware motion safeguards.

## Documentation Source of Truth

- `README.md` is the project landing page and quick-start guide; keep it concise and link to detailed manuals.
- `docs/project-overview.md` summarizes the course report, system architecture, reported experimental results, and scientific limitations. Keep report-derived measurements clearly distinguished from current software defaults and newly executed tests.
- `docs/platform.md`, `docs/web-control.md`, `docs/motor.md`, `docs/firmware.md`, and `docs/spectrometer.md` are operational references for their respective paths. Avoid duplicating device limits and safety procedures across documents.
- Dated handoff/debug records are historical evidence, not live device state. Do not describe a historical status as current without rechecking the device and current code.
- Test documentation should describe commands and coverage. Do not carry forward old pass counts as current results unless the exact tests were rerun on the current commit.
