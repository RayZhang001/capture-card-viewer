# Capture Card Viewer

A lightweight USB UVC capture card viewer built with Python and OpenCV. It displays a live, resizable preview window while exposing a local HTTP frame server and CLI so snapshots can be grabbed on demand—without screen-scraping or keeping the preview window uncovered.

## Tested Hardware & Environment

- **Capture Device:** USB UVC HDMI video capture card (DirectShow on Windows 11)
- **Runtime:** Python 3.11+ managed via `uv` (`opencv-python`, `fastapi`, `uvicorn`, `typer`, `rich`)

## 1. Setup

```powershell
uv sync
```

## 2. Run the Live Viewer

> **Note:** On Windows, only one application can open a USB UVC capture device at a time. Close the Windows **Camera** app (or any other viewer) before starting `viewer.py`.

List available capture devices:
```powershell
uv run capture-viewer --list-devices
```

Start the viewer (defaults: `--device 0`, `1920x1080`, HTTP on `127.0.0.1:8765`):
```powershell
uv run capture-viewer
```

Press `q` or `Esc` (or close the window) to exit.

## 3. Grab Snapshots via CLI or HTTP

While `capture-viewer` is running, grab a downscaled `1280px`-wide PNG to `captures\latest_capture.png`:

```powershell
uv run grab-frame
```

Override width (`0` for native capture resolution) or output path:
```powershell
uv run grab-frame --width 1024 --out C:\path\to\frame.png
```

### Local HTTP Endpoints (`http://127.0.0.1:8765`)

- `GET /` — browser live preview (`<img src="/stream.mjpeg">`)
- `GET /health` — JSON status, frame dimensions, frame age, and sequence counter
- `GET /frame.png?width=1280` — returns raw PNG bytes
- `GET /frame.jpg?width=1280&quality=85` — returns raw JPEG bytes
- `GET /stream.mjpeg?width=1280&quality=80` — live MJPEG stream (`multipart/x-mixed-replace`)
- `GET /save?width=1280` — saves PNG to `captures\latest_capture.png` (or `?out=...`)
