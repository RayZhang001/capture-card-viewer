# Capture Card Viewer

A lightweight, cross-platform (**Windows & Linux**) USB UVC capture card viewer built with `PyAV`, `Pillow`, `FastAPI`, `Typer`, and `Rich`. It captures raw frames via `dshow` (Windows) or `v4l2` (Linux) and serves a live browser MJPEG stream plus HTTP/CLI snapshot endpoints without screen-scraping.

## Tested Hardware & Environment

- **Capture Device:** USB3 UVC HDMI video capture card (`USB3 Video`, `1920x1080 @ 60 fps`)
- **Platforms:** Windows 11 (`dshow`) and Linux (`v4l2`)
- **Runtime:** Python 3.11+ managed via `uv` (`av`, `pillow`, `fastapi`, `uvicorn`, `typer`, `rich`)

## 1. Setup

```powershell
uv sync
```

*(On Linux, ensure your user belongs to the `video` group if `/dev/video*` requires permission: `sudo usermod -aG video $USER`.)*

## 2. Run the Viewer & Live Stream

> **Note:** On Windows and Linux, only one application can open a USB capture device at a time. Close other viewers (e.g. Windows **Camera**, OBS, `ffplay`) before starting `capture-viewer`.

List available capture devices:
```powershell
uv run capture-viewer --list-devices
```

Start the server in **headless/server-only mode** (the default—no GUI window or X11/Wayland display required; view live stream at `http://127.0.0.1:8765/`):
```powershell
uv run capture-viewer
```

Pass `--open` (`-o`) to automatically open the live stream in your default browser:
```powershell
uv run capture-viewer --open
```

Or open the optional lightweight Tkinter desktop window instead of a browser (`--window` / `-w`, requires `python3-tk` on Linux):
```powershell
uv run capture-viewer --window
```

Select a specific device by index or name/path:
```powershell
uv run capture-viewer --device "USB3 Video"   # Windows
uv run capture-viewer --device /dev/video0    # Linux
```

## 3. Grab Snapshots via CLI or HTTP

While `capture-viewer` is running, grab a downscaled `1280px`-wide PNG to `captures\latest_capture.png`:

```powershell
uv run grab-frame
```

Override width (`0` for native capture resolution) or output path:
```powershell
uv run grab-frame --width 1024 --out /path/to/frame.png
```

### Local HTTP Endpoints (`http://127.0.0.1:8765`)

- `GET /` — browser live preview (`<img src="/stream.mjpeg">`)
- `GET /health` — JSON status, frame dimensions, frame age, and sequence counter
- `GET /frame.png?width=1280` — returns raw PNG bytes
- `GET /frame.jpg?width=1280&quality=85` — returns raw JPEG bytes
- `GET /stream.mjpeg?width=1280&quality=80` — live MJPEG stream (`multipart/x-mixed-replace`)
- `GET /save?width=1280` — saves PNG to `captures\latest_capture.png` (or `?out=...`)
