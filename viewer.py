#!/usr/bin/env python3
"""Cross-platform (Windows/Linux) USB capture card viewer with FastAPI & MJPEG streaming."""

import asyncio
import io
import logging
import re
import sys
import threading
import time
import webbrowser
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Annotated

import av
import typer
import uvicorn
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from PIL import Image
from rich.console import Console
from rich.logging import RichHandler
from rich.table import Table

DEFAULT_SAVE_PATH = Path(__file__).resolve().parent / "captures" / "latest_capture.png"

logging.basicConfig(
    level=logging.INFO,
    format="%(message)s",
    handlers=[RichHandler(rich_tracebacks=True, show_path=False)],
)
logger = logging.getLogger("capture-card-viewer")
console = Console()

cli = typer.Typer(
    add_completion=False,
    context_settings={"help_option_names": ["-h", "--help"]},
    help="Cross-platform USB capture card viewer + FastAPI/MJPEG frame server.",
)


class FrameStore:
    """Thread-safe holder for the latest raw VideoFrame or MJPEG packet with JPEG cache."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._frame: av.VideoFrame | None = None
        self._jpeg_bytes: bytes | None = None
        self._shape: tuple[int, int] | None = None
        self._codec: str | None = None
        self._timestamp = 0.0
        self._seq = 0
        self._active = False
        self._jpeg_cache: dict[tuple[int | None, int], tuple[int, bytes]] = {}

    def start(self, codec: str | None = None) -> None:
        with self._cond:
            self._frame = None
            self._jpeg_bytes = None
            self._shape = None
            self._codec = codec
            self._timestamp = 0.0
            self._active = True
            self._jpeg_cache.clear()
            self._cond.notify_all()

    def update(self, frame: av.VideoFrame) -> None:
        with self._cond:
            self._frame = frame
            self._jpeg_bytes = None
            self._shape = (frame.height, frame.width)
            self._timestamp = time.time()
            self._seq += 1
            self._jpeg_cache.clear()
            self._cond.notify_all()

    def update_jpeg(self, jpeg_bytes: bytes, shape: tuple[int, int] | None = None) -> None:
        with self._cond:
            self._frame = None
            self._jpeg_bytes = jpeg_bytes
            if shape and shape[0] > 0 and shape[1] > 0:
                self._shape = shape
            self._timestamp = time.time()
            self._seq += 1
            self._jpeg_cache.clear()
            self._cond.notify_all()

    def clear(self) -> None:
        with self._cond:
            self._frame = None
            self._jpeg_bytes = None
            self._shape = None
            self._timestamp = 0.0
            self._active = False
            self._jpeg_cache.clear()
            self._cond.notify_all()

    def stats(self) -> tuple[tuple[int, int] | None, float, int, str | None, bool]:
        with self._cond:
            return self._shape, self._timestamp, self._seq, self._codec, self._active

    def _materialize_pil(
        self,
        frame: av.VideoFrame | None,
        jpeg_bytes: bytes | None,
        max_width: int | None,
    ) -> Image.Image | None:
        if frame is not None:
            return frame_to_pil(frame, max_width)
        if jpeg_bytes is not None:
            img = Image.open(io.BytesIO(jpeg_bytes))
            img.load()
            if max_width and max_width > 0 and img.width > max_width:
                new_h = max(1, round(img.height * (max_width / float(img.width))))
                img = img.resize((max_width, new_h), Image.Resampling.BILINEAR)
            return img
        return None

    def get_image(self, max_width: int | None) -> tuple[Image.Image | None, int]:
        with self._cond:
            frame = self._frame
            jpeg_bytes = self._jpeg_bytes
            seq = self._seq
        return self._materialize_pil(frame, jpeg_bytes, max_width), seq

    def wait_next(
        self, last_seq: int, max_width: int | None, timeout: float = 1.0
    ) -> tuple[Image.Image | None, int]:
        with self._cond:
            if self._seq == last_seq and self._active:
                self._cond.wait(timeout=timeout)
            if (self._frame is None and self._jpeg_bytes is None) or self._seq == last_seq:
                return None, self._seq
            frame = self._frame
            jpeg_bytes = self._jpeg_bytes
            seq = self._seq
        return self._materialize_pil(frame, jpeg_bytes, max_width), seq

    def _resolve_jpeg(
        self,
        seq: int,
        frame: av.VideoFrame | None,
        jpeg_bytes: bytes | None,
        shape: tuple[int, int] | None,
        max_width: int | None,
        quality: int,
    ) -> bytes | None:
        norm_w = max_width if (max_width and max_width > 0) else None
        # Zero-copy passthrough when capture is already MJPEG and no downscale is needed
        if jpeg_bytes is not None and (
            norm_w is None or (shape is not None and shape[1] > 0 and norm_w >= shape[1])
        ):
            return jpeg_bytes

        cache_key = (norm_w, quality)
        with self._cond:
            cached = self._jpeg_cache.get(cache_key)
            if cached is not None and cached[0] == seq:
                return cached[1]

        img = self._materialize_pil(frame, jpeg_bytes, norm_w)
        if img is None:
            return None
        encoded = encode_image(img, "JPEG", quality)

        with self._cond:
            if self._seq == seq:
                if len(self._jpeg_cache) >= 16:
                    self._jpeg_cache.clear()
                self._jpeg_cache[cache_key] = (seq, encoded)
        return encoded

    def get_jpeg(
        self, max_width: int | None, quality: int
    ) -> tuple[bytes | None, int, bool]:
        with self._cond:
            frame = self._frame
            jpeg_bytes = self._jpeg_bytes
            shape = self._shape
            seq = self._seq
            active = self._active
        if frame is None and jpeg_bytes is None:
            return None, seq, active
        return self._resolve_jpeg(seq, frame, jpeg_bytes, shape, max_width, quality), seq, active

    def wait_next_jpeg(
        self,
        last_seq: int,
        max_width: int | None,
        quality: int,
        timeout: float = 1.0,
    ) -> tuple[bytes | None, int, bool]:
        with self._cond:
            if self._seq == last_seq and self._active:
                self._cond.wait(timeout=timeout)
            active = self._active
            if (self._frame is None and self._jpeg_bytes is None) or self._seq == last_seq:
                return None, self._seq, active
            frame = self._frame
            jpeg_bytes = self._jpeg_bytes
            shape = self._shape
            seq = self._seq
        return self._resolve_jpeg(seq, frame, jpeg_bytes, shape, max_width, quality), seq, active


def frame_to_pil(frame: av.VideoFrame, max_width: int | None) -> Image.Image:
    """Convert and optionally downscale a VideoFrame in C (libswscale) before Pillow."""
    if max_width and max_width > 0 and frame.width > max_width:
        new_h = max(1, round(frame.height * (max_width / float(frame.width))))
        return frame.reformat(width=max_width, height=new_h, format="rgb24").to_image()
    return frame.reformat(format="rgb24").to_image()


def encode_image(img: Image.Image, fmt: str, quality: int = 85) -> bytes:
    buf = io.BytesIO()
    if fmt == "JPEG":
        img.save(buf, format="JPEG", quality=quality)
    else:
        img.save(buf, format="PNG", compress_level=1)
    return buf.getvalue()


def enumerate_devices() -> list[dict[str, str]]:
    """Discover available video capture devices on Windows (dshow) or Linux (v4l2)."""
    devices: list[dict[str, str]] = []
    if sys.platform == "win32":
        with av.logging.Capture() as logs:
            av.logging.set_level(av.logging.INFO)
            try:
                av.open("dummy", format="dshow", options={"list_devices": "true"})
            except av.FFmpegError:
                pass
        raw = "".join(msg for _, mod, msg in logs if mod == "dshow")
        for line in raw.splitlines():
            m = re.match(r'^\s*"(.+?)"\s*\(video\)', line)
            if m:
                devices.append({"id": m.group(1), "backend": "dshow"})
        return devices

    if sys.platform.startswith("linux"):
        paths = sorted(
            Path("/dev").glob("video*"),
            key=lambda p: int(m.group(1)) if (m := re.search(r"(\d+)$", p.name)) else 9999,
        )
        for p in paths:
            try:
                c = av.open(str(p), format="v4l2")
                if c.streams.video:
                    devices.append({"id": str(p), "backend": "v4l2"})
                c.close()
            except av.FFmpegError:
                continue
        return devices

    raise RuntimeError(f"Unsupported platform: {sys.platform}. Supported: Windows and Linux.")


def resolve_target(device: str) -> tuple[str, str]:
    """Resolve an integer index or explicit device name/path into (format, target)."""
    if sys.platform == "win32":
        if device.isdigit():
            devs = enumerate_devices()
            idx = int(device)
            if idx >= len(devs):
                raise RuntimeError(
                    f"Device index {idx} out of range (found {len(devs)} video device(s)). "
                    "Run with --list-devices."
                )
            return "dshow", f"video={devs[idx]['id']}"
        name = device[6:] if device.startswith("video=") else device
        return "dshow", f"video={name}"

    if sys.platform.startswith("linux"):
        if device.isdigit():
            return "v4l2", f"/dev/video{device}"
        return "v4l2", device

    raise RuntimeError(f"Unsupported platform: {sys.platform}. Supported: Windows and Linux.")


def print_devices() -> None:
    devices = enumerate_devices()
    backend = "DirectShow (dshow)" if sys.platform == "win32" else "Video4Linux2 (v4l2)"
    table = Table(title=f"Video Capture Devices ({backend})")
    table.add_column("Index", justify="right", style="cyan")
    table.add_column("Device ID / Name", style="green")
    for idx, dev in enumerate(devices):
        table.add_row(str(idx), dev["id"])
    console.print(table)


class CaptureManager:
    """Manages the capture device lifecycle, supporting continuous or on-demand streaming."""

    def __init__(
        self,
        device: str,
        width: int,
        height: int,
        fps: int,
        store: FrameStore,
        on_demand: bool = False,
        idle_timeout: float = 10.0,
        input_format: str = "auto",
        stream_fps: float = 0.0,
    ) -> None:
        self.device = device
        self.width = width
        self.height = height
        self.fps = fps
        self.store = store
        self.on_demand = on_demand
        self.idle_timeout = max(1.0, idle_timeout)
        self.input_format = input_format.lower()
        self.stream_fps = max(0.0, stream_fps)

        self._lock = threading.Lock()
        self._viewers = 0
        self._last_activity = 0.0
        self._container: av.container.InputContainer | None = None
        self._stop_event: threading.Event | None = None
        self._thread: threading.Thread | None = None
        self._idle_timer: threading.Timer | None = None
        self._last_error: str | None = None
        self._active_target: str | None = None

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    @property
    def viewers(self) -> int:
        with self._lock:
            return self._viewers

    @property
    def last_error(self) -> str | None:
        with self._lock:
            return self._last_error

    def _resolve(self) -> tuple[str, str]:
        if self.device == "auto":
            devs = enumerate_devices()
            if not devs:
                raise RuntimeError("No video capture devices found")
            return devs[0]["backend"], devs[0]["id"]
        return resolve_target(self.device)

    def _open_container(self, fmt: str, target: str) -> av.container.InputContainer:
        base_opts = {"video_size": f"{self.width}x{self.height}", "framerate": str(self.fps)}
        if fmt == "dshow":
            base_opts["rtbufsize"] = "64M"
            # Note: PyAV does not map dshow's `vcodec` option to AVFormatContext.video_codec_id.
            return av.open(target, format=fmt, options=base_opts)

        if fmt == "v4l2" and self.input_format in ("mjpeg", "yuyv", "yuyv422"):
            v4l2_fmt = "mjpeg" if self.input_format == "mjpeg" else "yuyv422"
            opts = {**base_opts, "input_format": v4l2_fmt}
            try:
                return av.open(target, format=fmt, options=opts)
            except Exception as exc:
                logger.warning(
                    "Opening %s with input_format=%s failed (%s); falling back to device default.",
                    target,
                    v4l2_fmt,
                    exc,
                )
        return av.open(target, format=fmt, options=base_opts)

    def _set_error(self, message: str) -> None:
        with self._lock:
            self._last_error = message

    def start_capture(self) -> None:
        with self._lock:
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
            if self._thread is not None and self._thread.is_alive():
                return
            try:
                fmt, target = self._resolve()
                container = self._open_container(fmt, target)
            except Exception as exc:
                self._last_error = str(exc)
                logger.error("Failed to open capture device %r: %s", self.device, exc)
                raise

            codec_name = container.streams.video[0].codec_context.name
            self._last_error = None
            self._active_target = target
            self._container = container
            self._stop_event = threading.Event()
            self.store.start(codec=codec_name)
            self._thread = threading.Thread(
                target=self._run_loop,
                args=(container, self._stop_event),
                daemon=True,
            )
            self._thread.start()
            logger.info("Capture started on %s (%s, codec=%s)", target, fmt, codec_name)

    def _run_loop(
        self,
        container: av.container.InputContainer,
        stop_event: threading.Event,
    ) -> None:
        try:
            capture_loop(
                container,
                self.store,
                stop_event,
                fallback_shape=(self.height, self.width),
                on_error=self._set_error,
            )
        finally:
            try:
                container.close()
            except Exception:
                pass
            with self._lock:
                if self._container is container:
                    self._container = None
                    self._thread = None
                    self._stop_event = None
            self.store.clear()

    def stop_capture(self) -> None:
        with self._lock:
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
            stop_ev = self._stop_event
            thread = self._thread
        if stop_ev is not None:
            stop_ev.set()
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=3.0)
        logger.info("Capture stopped (idle).")

    def acquire(self) -> None:
        with self._lock:
            self._viewers += 1
            self._last_activity = time.monotonic()
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
        if self.on_demand:
            try:
                self.start_capture()
            except Exception:
                self.release()
                raise

    def release(self) -> None:
        with self._lock:
            self._viewers = max(0, self._viewers - 1)
            self._last_activity = time.monotonic()
            if self.on_demand and self._viewers == 0:
                if self._idle_timer is not None:
                    self._idle_timer.cancel()
                self._idle_timer = threading.Timer(self.idle_timeout, self._maybe_stop)
                self._idle_timer.daemon = True
                self._idle_timer.start()

    def _maybe_stop(self) -> None:
        should_stop = False
        with self._lock:
            if (
                self.on_demand
                and self._viewers == 0
                and (time.monotonic() - self._last_activity) >= (self.idle_timeout - 0.1)
                and self._thread is not None
                and self._thread.is_alive()
            ):
                should_stop = True
        if should_stop:
            self.stop_capture()

    def get_image_on_demand(self, max_width: int | None, timeout: float = 5.0) -> Image.Image | None:
        self.acquire()
        try:
            img, seq = self.store.get_image(max_width)
            if img is not None:
                return img
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                remaining = max(0.1, min(0.5, deadline - time.monotonic()))
                img, seq = self.store.wait_next(seq, max_width, timeout=remaining)
                if img is not None:
                    return img
            return None
        finally:
            self.release()


    def get_jpeg_on_demand(
        self, max_width: int | None, quality: int, timeout: float = 5.0
    ) -> bytes | None:
        self.acquire()
        try:
            jpg, seq, _active = self.store.get_jpeg(max_width, quality)
            if jpg is not None:
                return jpg
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                remaining = max(0.1, min(0.5, deadline - time.monotonic()))
                jpg, seq, active = self.store.wait_next_jpeg(
                    seq, max_width, quality, timeout=remaining
                )
                if jpg is not None:
                    return jpg
                if not active:
                    return None
            return None
        finally:
            self.release()


def create_app(store: FrameStore, default_save_path: Path, manager: CaptureManager) -> FastAPI:
    app = FastAPI(title="Capture Card Viewer", version="0.4.0")

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return (
            "<!doctype html><html><head><title>Capture Card Viewer</title></head>"
            "<body style='margin:0;background:#111;display:flex;"
            "justify-content:center;align-items:center;height:100vh'>"
            "<img src='/stream.mjpeg?width=1280' style='max-width:100%;max-height:100vh'/>"
            "</body></html>"
        )

    @app.get("/health")
    def health() -> dict:
        shape, ts, seq, codec, active = store.stats()
        return {
            "ok": True if manager.on_demand else (shape is not None and active),
            "streaming": manager.is_running,
            "active": active,
            "input_codec": codec,
            "viewers": manager.viewers,
            "on_demand": manager.on_demand,
            "shape": list(shape) if shape is not None else None,
            "age_seconds": round(time.time() - ts, 3) if ts else None,
            "seq": seq,
            "last_error": manager.last_error,
        }

    @app.get("/frame.png")
    def frame_png(width: int = Query(1280, ge=0)) -> Response:
        try:
            img = manager.get_image_on_demand(width or None)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"Capture unavailable: {exc}")
        if img is None:
            raise HTTPException(status_code=503, detail="No frame captured yet")
        return Response(content=encode_image(img, "PNG"), media_type="image/png")

    @app.get("/frame.jpg")
    def frame_jpg(
        width: int = Query(1280, ge=0),
        quality: int = Query(85, ge=1, le=100),
    ) -> Response:
        try:
            jpg = manager.get_jpeg_on_demand(width or None, quality)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"Capture unavailable: {exc}")
        if jpg is None:
            raise HTTPException(status_code=503, detail="No frame captured yet")
        return Response(content=jpg, media_type="image/jpeg")

    @app.get("/save")
    def save_frame(
        width: int = Query(1280, ge=0),
        out: str | None = Query(None),
    ) -> dict:
        try:
            img = manager.get_image_on_demand(width or None)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"Capture unavailable: {exc}")
        if img is None:
            raise HTTPException(status_code=503, detail="No frame captured yet")
        png_bytes = encode_image(img, "PNG")
        out_path = Path(out) if out else default_save_path
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(png_bytes)
        return {
            "saved": str(out_path),
            "width": img.width,
            "height": img.height,
            "bytes": len(png_bytes),
        }

    @app.get("/stream.mjpeg")
    async def stream_mjpeg(
        width: int = Query(1280, ge=0),
        quality: int = Query(80, ge=1, le=100),
        fps: float | None = Query(None, ge=0),
    ) -> StreamingResponse:
        try:
            await asyncio.to_thread(manager.acquire)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"Capture unavailable: {exc}")

        eff_fps = manager.stream_fps if fps is None else fps
        min_interval = (1.0 / eff_fps) if eff_fps > 0 else 0.0

        async def generate() -> AsyncIterator[bytes]:
            last_seq = 0
            next_send = 0.0
            try:
                while True:
                    if min_interval > 0.0:
                        wait_s = next_send - time.monotonic()
                        if wait_s > 0.0:
                            await asyncio.sleep(wait_s)
                    jpg, last_seq, active = await asyncio.to_thread(
                        store.wait_next_jpeg, last_seq, width or None, quality, 1.0
                    )
                    if jpg is None:
                        if not active:
                            break
                        continue
                    if min_interval > 0.0:
                        next_send = time.monotonic() + min_interval
                    yield (
                        b"--frame\r\n"
                        b"Content-Type: image/jpeg\r\n"
                        + f"Content-Length: {len(jpg)}\r\n\r\n".encode("ascii")
                        + jpg
                        + b"\r\n"
                    )
            finally:
                manager.release()

        return StreamingResponse(
            generate(),
            media_type="multipart/x-mixed-replace; boundary=frame",
        )

    return app


def capture_loop(
    container: av.container.InputContainer,
    store: FrameStore,
    stop_event: threading.Event,
    fallback_shape: tuple[int, int] | None = None,
    on_error: Callable[[str], None] | None = None,
) -> None:
    stream = container.streams.video[0]
    codec_name = stream.codec_context.name
    shape = (
        (stream.height, stream.width)
        if (stream.height > 0 and stream.width > 0)
        else fallback_shape
    )
    try:
        if codec_name == "mjpeg":
            for pkt in container.demux(stream):
                if stop_event.is_set():
                    break
                if pkt.size <= 0:
                    continue
                raw = bytes(pkt)
                if raw[:2] == b"\xff\xd8" and b"\xff\xd9" in raw[-16:]:
                    store.update_jpeg(raw, shape)
        else:
            for frame in container.decode(stream):
                if stop_event.is_set():
                    break
                store.update(frame)
    except av.FFmpegError as exc:
        if not stop_event.is_set():
            logger.error("Capture stream error: %s", exc)
            if on_error is not None:
                on_error(str(exc))


def run_tk_window(store: FrameStore, title: str, server: uvicorn.Server) -> None:
    try:
        import tkinter as tk
        from PIL import ImageTk
    except ImportError as exc:
        logger.error(
            "Tkinter is unavailable (%s). Omit --window and view http://127.0.0.1:%d/ in your browser.",
            exc,
            server.config.port,
        )
        server.should_exit = True
        return

    root = tk.Tk()
    root.title(title)
    root.geometry("1280x720")
    label = tk.Label(root, bg="black")
    label.pack(fill="both", expand=True)
    last_seq = 0

    def tick() -> None:
        nonlocal last_seq
        target_w = max(320, root.winfo_width()) if root.winfo_width() > 1 else 1280
        img, seq = store.get_image(target_w)
        if img is not None and seq != last_seq:
            last_seq = seq
            tk_img = ImageTk.PhotoImage(img)
            label.configure(image=tk_img)
            label._img = tk_img  # keep reference alive
        root.after(33, tick)

    root.bind("<Escape>", lambda _e: root.destroy())
    root.after(33, tick)
    try:
        root.mainloop()
    finally:
        server.should_exit = True


@cli.command()
def run(
    list_devices: Annotated[
        bool, typer.Option("--list-devices", help="List available video capture devices and exit.")
    ] = False,
    device: Annotated[
        str, typer.Option("--device", help="Device index ('0') or name/path ('USB3 Video' or '/dev/video0').")
    ] = "0",
    width: Annotated[
        int, typer.Option("--width", help="Requested capture width.")
    ] = 1920,
    height: Annotated[
        int, typer.Option("--height", help="Requested capture height.")
    ] = 1080,
    fps: Annotated[
        int, typer.Option("--fps", help="Requested capture frame rate.")
    ] = 60,
    port: Annotated[
        int, typer.Option("--port", help="HTTP server port.")
    ] = 8765,
    host: Annotated[
        str, typer.Option("--host", help="HTTP server bind address (use 0.0.0.0 for LAN access).")
    ] = "127.0.0.1",
    out: Annotated[
        Path, typer.Option("--out", help="Default path for /save.")
    ] = DEFAULT_SAVE_PATH,
    open_browser: Annotated[
        bool, typer.Option("--open", "-o", help="Open live MJPEG preview in default browser.")
    ] = False,
    window: Annotated[
        bool, typer.Option("--window", "-w", help="Open lightweight local Tkinter preview window.")
    ] = False,
    on_demand: Annotated[
        bool, typer.Option("--on-demand", help="Open capture device only while viewers/requests are active.")
    ] = False,
    idle_timeout: Annotated[
        float, typer.Option("--idle-timeout", help="Seconds to keep capture open after last viewer leaves (on-demand mode).")
    ] = 10.0,
    input_format: Annotated[
        str, typer.Option("--input-format", help="Preferred input pixel/codec format on v4l2: auto, mjpeg, or yuyv.")
    ] = "mjpeg" if sys.platform.startswith("linux") else "auto",
    stream_fps: Annotated[
        float, typer.Option("--stream-fps", help="Default max FPS for /stream.mjpeg (0 = uncapped; override with ?fps=).")
    ] = 0.0,
) -> None:
    if list_devices:
        print_devices()
        raise typer.Exit()

    store = FrameStore()
    manager = CaptureManager(
        device=device,
        width=width,
        height=height,
        fps=fps,
        store=store,
        on_demand=on_demand,
        idle_timeout=idle_timeout,
        input_format=input_format,
        stream_fps=stream_fps,
    )

    if not on_demand:
        try:
            manager.start_capture()
        except Exception as exc:
            hint = (
                "Close the Windows Camera app (or other viewer) if it is holding the device."
                if sys.platform == "win32"
                else "Check /dev/video* permissions (video group) and close other V4L2 viewers."
            )
            logger.error("Failed to open capture device %r: %s (%s)", device, exc, hint)
            raise typer.Exit(code=1)

    app = create_app(store, out, manager)
    server = uvicorn.Server(
        uvicorn.Config(app, host=host, port=port, log_level="warning")
    )

    display_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    url = f"http://{display_host}:{port}/"
    if on_demand:
        logger.info("On-demand capture server ready (%s, idle=%ss) at %s", device, idle_timeout, url)
    else:
        logger.info("Streaming %s; live view & API at %s", device, url)

    if open_browser:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()

    try:
        if window:
            threading.Thread(target=server.run, daemon=True).start()
            run_tk_window(store, f"Capture Card Viewer ({device})", server)
        else:
            server.run()
    except KeyboardInterrupt:
        pass
    finally:
        server.should_exit = True
        manager.stop_capture()


if __name__ == "__main__":
    cli()
