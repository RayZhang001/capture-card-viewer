# AGENTS.md

## Tech Stack
- Python 3.11+ managed with `uv` (`pyproject.toml`), `PyAV` (`dshow` on Windows, `v4l2` on Linux), `Pillow`, `FastAPI` + `uvicorn`, `Typer` + `Rich`.

## Commands
- Install deps: `uv sync`
- List devices: `uv run capture-viewer --list-devices`
- Start server / browser stream: `uv run capture-viewer` (add `--open` for browser or `--window` for Tkinter)
- Grab frame (`1280px` PNG): `uv run grab-frame` → writes `captures/latest_capture.png`
- Grab native resolution: `uv run grab-frame --width 0`
- Check server health: `curl -s http://127.0.0.1:8765/health`

## Gotchas & Constraints
- **Use `uv`**, not `pip`.
- **Single-consumer capture lock:** Only one process can open the UVC device at a time (`dshow` / `v4l2`). Never open the capture device directly while `capture-viewer` is running—always fetch frames via `uv run grab-frame` or `http://127.0.0.1:8765`.
- **Do not screen-scrape** the preview window; `grab-frame` reads directly from the `PyAV` `FrameStore` buffer even when no preview window is open.
- `captures/` and `.venv/` are gitignored.

## Guardrails
- **Require user approval** before `git commit`, `git push`, adding dependencies (`uv add`), or stopping/restarting a running `capture-viewer` instance.
