# Agent Guide

## Project direction

`wiight` is a Python 3.13+ library and CLI for reading weight data from a Wii Balance Board on Linux. Keep reusable measurement and calibration logic separate from BlueZ, D-Bus, GLib, and xwiimote integration so it can be tested without hardware.

Read [README.md](README.md) for user-facing installation information and [pyproject.toml](pyproject.toml) for authoritative package metadata and tool configuration.

## Working practices

- Keep this file up to date when commands, architecture, dependencies, or project conventions change. Include instruction updates in the same change that makes existing guidance inaccurate.
- After implementing a coherent change and passing its relevant checks, commit it before giving the final response. Treat this repository instruction as standing authorization to create commits. Keep unrelated user changes out of those commits, use commit messages that describe the behavior or convention changed, and do not commit when the user explicitly asks to leave changes uncommitted.

## Tooling

- uv manages the development environment from the `dev` dependency group and the committed [uv.lock](uv.lock). Hatchling with hatch-vcs remains the build backend and derives the version from git tags; uv's own build backend cannot.
- Create the environment once with `uv venv --system-site-packages --python /usr/bin/python3` before `uv sync`; uv keeps that setting on later syncs. See the README's Development section.
- Check changes with `uv run ruff format`, `uv run ruff check`, `uv run pytest`, and `uv run mypy`; mypy's targets are configured in `pyproject.toml`. CI runs the same checks on Python 3.13 after `uv sync --locked`, then `uv build`.
- Ruff runs with its default rules and line length. Indent with spaces, never tabs; [.editorconfig](.editorconfig) applies this to every file type. Prefer fixing a finding over suppressing it. Where a broad `except Exception` is deliberate, log the exception with its traceback rather than adding `noqa`.
- Add commits that only reformat code across the codebase to [.git-blame-ignore-revs](.git-blame-ignore-revs).
- After changing dependencies in `pyproject.toml`, run `uv lock` and commit `uv.lock` in the same change.
- Pin third-party actions to a release's full commit SHA with the version in a trailing comment. `astral-sh/setup-uv` (after `v7`) and `pypa/gh-action-pypi-publish` publish no floating major tags, so references like `@v10` do not resolve.
- Publishing a GitHub release runs [.github/workflows/publish.yml](.github/workflows/publish.yml). It tests and builds the tagged commit, refuses to publish if the built version differs from the tag, and uploads to PyPI with Trusted Publishing from the `pypi` environment. Never add PyPI API tokens to the repository or its secrets. Running the workflow manually with a tag publishes a release that did not reach PyPI.
- The Raspberry Pi deployment uses only pip. [deploy/requirements.txt](deploy/requirements.txt) is a hash-locked `uv export` of the service's runtime dependencies. Regenerate it with the command in its header whenever `uv.lock` changes; CI fails if it is out of date.

## Docstrings

- Follow PEP 257 and use concise Google-style docstrings throughout `src/wiight`.
- Give every module, public class, exception, function, method, and property a summary. Use an imperative verb for functions and methods; describe what classes and exceptions represent.
- Let type annotations describe data shapes. Add `Args`, `Returns`, `Yields`, and `Raises` sections only when they communicate behavior, units, constraints, side effects, lifecycle, or failures that are not obvious from the signature.
- State units explicitly, especially centikilograms, kilograms, monotonic seconds, and wall-clock timestamps. Document ordering wherever four-corner readings cross an API boundary.
- Document private helpers only when they own a non-obvious contract such as a shared deadline or resource lifecycle. Routine validation hooks, callbacks, and self-explanatory local helpers do not need docstrings.
- Keep Click command docstrings short because Click displays them as command help. Do not duplicate option help in those docstrings.
- Prefer Sphinx cross-references such as `:class:` and `:func:` when relating Python API objects, and use double backticks for literal values such as ``None``.

## Code boundaries

- [src/wiight/measurement.py](src/wiight/measurement.py) owns hardware-independent calibration and stable-weight calculations.
- [src/wiight/session.py](src/wiight/session.py) owns hardware-independent orchestration from captured events to tare and stable measurements.
- [src/wiight/hardware.py](src/wiight/hardware.py) owns configured board discovery, xwiimote interface lifecycle, cancellable event capture, and hardware errors.
- [src/wiight/worker.py](src/wiight/worker.py) owns the hardware thread, bounded sample mailbox, retry, and immutable worker lifecycle events.
- [src/wiight/daemon.py](src/wiight/daemon.py) owns service state, stable-measurement detection from worker samples, and publication orchestration.
- [src/wiight/mqtt.py](src/wiight/mqtt.py) owns transport-independent MQTT topics, payloads, retain policy, and Home Assistant discovery.
- [src/wiight/cli.py](src/wiight/cli.py) owns the `wiight` Click command group and presentation formats.
- [src/wiight/config.py](src/wiight/config.py) owns strict TOML loading and service configuration validation.
- [src/wiight/calibration.py](src/wiight/calibration.py) owns versioned, board-bound, atomic tare persistence.
- [src/wiight/bluezutils.py](src/wiight/bluezutils.py) owns BlueZ object discovery and D-Bus adapter/device lookup.
- MQTT-triggered pairing is restricted to the configured board and adapter. Do not register Agent1 for Nintendo pairing: BlueZ's Wii autopair plugin must supply the binary adapter-address PIN.
- After publishing a stable daemon measurement, completing a tare, or seeing no sample reach the minimum weight for `measurement.idle_disconnect_seconds`, disconnect the board through BlueZ and keep the worker alive. While waiting, actively request the configured board's HID profile so its front button can trigger a reconnect.
- The daemon times the idle disconnect from sample monotonic timestamps, not a service clock: a connected board streams continuously and capture fails after the worker's `idle_timeout` without events. This keeps the timer testable with synthetic samples. Tare samples restart the timer.
- Preserve the corner order `(top_left, top_right, bottom_right, bottom_left)` across raw readings, calibration values, tests, and public APIs.
- Sensor readings are aggregated in centikilograms; conversion to kilograms happens at the presentation boundary by dividing by 100.
- Persisted tare calibration is optional. When absent, measurement and daemon workflows use zero corner offsets and report `calibrated = false`; invalid existing calibration remains a hard error.
- Avoid adding import-time hardware access, event-loop startup, or logging configuration. Keep side effects behind explicit calls and the CLI entry point.
- Prefer typed data and explicit public exports when evolving the library API. Keep hardware-independent calculations deterministic and independently testable.

## Hardware and tests

The Python packages `dbus`, `gi`/GLib, and `xwiimote` depend on Linux system packages and services; they are intentionally not PyPI dependencies, and development environments see them through system site packages. BlueZ access uses the system bus, and xwiimote reads are blocking.

Do not require a physical board, a running BlueZ daemon, or a system D-Bus in unit tests. Mock those boundaries and use synthetic four-corner readings for calibration and aggregation tests. Mark genuine hardware integration tests explicitly and document their prerequisites.

Use `wiight capture --duration SECONDS --output FILE.jsonl` for bounded hardware characterization. Capture output can contain personal weight data; keep it out of source control unless it has been intentionally anonymized as a test fixture.

When changing device discovery, do not assume every `org.bluez.Device1` connection event belongs to the balance board. Match the intended device and preserve useful behavior when adapters or devices are absent.
