# AGENTS.md

## Tech Stack
- - Python 3.11+ managed with `uv` (`pyproject.toml`), OpenCV (`cv2.CAP_DSHOW`), FastAPI + uvicorn, Typer + Rich, Windows 11.

## Commands
- Install deps: `uv sync`
- Grab frame (`1280px` PNG): `uv run grab-frame` → reads `captures\latest_capture.png`
- Grab native resolution: `uv run grab-frame --width 0`
- Check server health: `curl.exe -s http://127.0.0.1:8765/health`

## Gotchas & Constraints
- **Use `uv`**, not `pip`.
- **Single-consumer UVC lock:** On Windows DirectShow, only one process can open the capture card. Never open `cv2.VideoCapture` directly while `viewer.py` is running—always fetch frames via `grab_frame.py` or `http://127.0.0.1:8765`.
- **Do not screen-scrape** `capture-viewer`'s window; `grab-frame` reads directly from the capture buffer even when the window is minimized or covered.
- `captures/` and `.venv/` are gitignored.

## Guardrails
- **Require user approval** before `git commit`, `git push`, adding dependencies (`uv add`), or stopping/restarting a running `viewer.py` instance.
