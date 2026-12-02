# metroclock (Raspberry Pi, Python)

The reference implementation: Python 3 + Flask, driving the matrix through hzeller/rpi-rgb-led-matrix (`rgbmatrix` is built from source on the Pi, not installed via pip).

## Working here
- This code runs on the Pi (hostname `metroclock`, user `zaid`). Display and GPIO code can't run on this Mac; tell me what to run on the Pi instead.
- Entry: `main.py` -> `core/app.py`. Widgets live in `widgets/`, each with an update/draw interface (`core/widget.py`).
- Config: `config.py`. Fields in `RUNTIME_EDITABLE_FIELDS` can change live; `METROCLOCK_*` env vars override the file.
- The render loop runs at ~50 fps with deadline-based sleep. Don't add blocking I/O to the render path.
- Changing a config name or API endpoint affects the firmware and iOS app: update `API_CONTRACT.md` and flag it.
- Pin dependency versions in `requirements.txt`.

## Deploying and releases
- Updates reach the Pi with `scripts/update_pi.sh` (run on the Pi; `deploy.sh` wraps it). Setup steps are in `SETUP_PI.md`.
- Releases use release-please, so commit messages must follow Conventional Commits (`feat:`, `fix:`, `perf:`, `refactor:`, `docs:`). Suggest one when you summarize a change.
