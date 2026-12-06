# Capture Card Viewer

A lightweight USB UVC capture card viewer built with Python and OpenCV. It displays a live, resizable preview window while exposing a local HTTP frame server and CLI so snapshots can be grabbed on demand—without screen-scraping or keeping the preview window uncovered.

## Tested Hardware & Environment

- **Capture Device:** USB UVC HDMI video capture card (DirectShow on Windows 11)
- **Runtime:** Python 3.11+ managed via `uv` (`opencv-python`)

## 1. Setup

```powershell
uv sync
```

## 2. Run the Live Viewer

> **Note:** On Windows, only one application can open a USB UVC capture device at a time. Close the Windows **Camera** app (or any other viewer) before starting `viewer.py`.

List available capture devices:
```powershell
uv run python viewer.py --list-devices
```

Start the viewer (defaults: `--device 0`, `1920x1080`, HTTP on `127.0.0.1:8765`):
```powershell
uv run python viewer.py
```

Press `q` or `Esc` (or close the window) to exit.

## 3. Grab Snapshots via CLI or HTTP

While `viewer.py` is running, grab a downscaled `1280px`-wide PNG to `captures\latest_capture.png`:

```powershell
uv run python grab_frame.py
```

Override width (`0` for native capture resolution) or output path:
```powershell
uv run python grab_frame.py --width 1024 --out C:\path\to\frame.png
```

### Local HTTP Endpoints (`http://127.0.0.1:8765`)

- `GET /health` — JSON status, frame dimensions, and frame age
- `GET /frame.png?width=1280` — returns raw PNG bytes
- `GET /save?width=1280` — saves PNG to `captures\latest_capture.png` (or `?out=...`)
