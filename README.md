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

- `GET /` — browser live preview with one-click **Sharp** (`1920×1080 @ 10 yuyv + tiles-png`) / **Smooth** (`1920×1080 @ 50 mjpeg`) presets, collapsible capture controls (dynamic resolution/FPS/format from the device, stream mode selector, FPS cap, JPEG quality / H.264 CRF, `1:1`/Fit zoom, lossless `PNG` snapshot link), and a clickable telemetry pill/panel
- `GET /config` — current capture configuration (`width`, `height`, `fps`, `input_format`, `stream_fps`, `stream_mode`, `platform`, `backend`)
- `GET /modes` — supported discrete `(format, resolution, fps)` modes queried from the device
- `POST /config` — update capture settings (JSON body; restarts active capture to apply hardware changes and rolls back if opening the new mode fails)
- `GET /health` — JSON status, `active`, `input_codec`, `passthrough`, `viewers`, frame dimensions, frame age, sequence counter, `frame_bytes`, `bytes_total`, `dropped_packets`, `uptime_seconds`, optional Linux `cpu_pct`/`rss_mb`, and `last_error`
- `GET /frame.png?width=1280` — returns raw PNG bytes
- `GET /frame.jpg?width=1280&quality=85` — returns raw JPEG bytes (uses zero-copy MJPEG passthrough when capture is `mjpeg` and no downscale is needed)
- `GET /stream.mjpeg?width=1280&quality=80&fps=0` — live MJPEG stream (`multipart/x-mixed-replace`; zero-copy passthrough for `mjpeg` input, direct PyAV `yuvj422p` `4:2:2` encoding for `rawvideo` input; omit `fps` to use `--stream-fps`, or pass `0` for uncapped)
- `GET /stream.mp4?crf=16&pix_fmt=yuv420p&gop=30&fps=0` — low-latency `libx264` (`ultrafast`, `zerolatency`) fragmented MP4 stream for browser MSE (`yuv420p`, `yuv422p`, or `yuv444p`)
- `GET /stream.tiles?fmt=jpeg&quality=95&bands=16&fps=0` — dirty-band HTTP stream that diffs horizontal strips and sends only changed regions as `4:2:2` JPEG or lossless PNG (`<13-byte header + payload>`)
- `GET /save?width=1280` — saves PNG to `captures\latest_capture.png` (or `?out=...`)

### Performance & Lifecycle Options

- `--on-demand` / `--idle-timeout 10` — open the capture device only while viewers or snapshot requests are active, and release it after idling.
- `--input-format mjpeg|yuyv|auto` — preferred `v4l2` input format on Linux (defaults to `mjpeg` on Linux with fallback to device default; `auto` on Windows, where PyAV ignores `dshow` `vcodec`). When the device opens as `mjpeg`, raw JPEG packets are forwarded without decoding or re-encoding whenever `width=0` or `width >= capture_width`.
- `--stream-fps 15` — default max FPS for `/stream.mjpeg` (`0` = uncapped) to limit bandwidth and TCP buffering over remote links.
- `--host 0.0.0.0` — HTTP bind address (defaults to `127.0.0.1`; pass `0.0.0.0` to expose on LAN as well).
