#!/usr/bin/env python3
"""Cross-platform (Windows/Linux) USB capture card viewer with FastAPI & MJPEG streaming."""

import asyncio
import fractions
import io
import logging
import os
import re
import struct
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
from fastapi.responses import FileResponse, Response, StreamingResponse
from PIL import Image
from pydantic import BaseModel, Field
from rich.console import Console
from rich.logging import RichHandler
from rich.table import Table

DEFAULT_SAVE_PATH = Path(__file__).resolve().parent / "captures" / "latest_capture.png"
INDEX_HTML_PATH = Path(__file__).resolve().parent / "index.html"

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
        self._started_at = 0.0
        self._seq = 0
        self._active = False
        self._last_frame_bytes = 0
        self._bytes_total = 0
        self._last_encoded_seq = 0
        self._dropped_packets = 0
        self._jpeg_cache: dict[tuple[int | None, int], tuple[int, bytes]] = {}

    def start(self, codec: str | None = None) -> None:
        with self._cond:
            self._frame = None
            self._jpeg_bytes = None
            self._shape = None
            self._codec = codec
            self._timestamp = 0.0
            self._started_at = time.monotonic()
            self._active = True
            self._last_frame_bytes = 0
            self._bytes_total = 0
            self._last_encoded_seq = 0
            self._dropped_packets = 0
            self._jpeg_cache.clear()
            self._cond.notify_all()

    def record_dropped(self) -> None:
        with self._cond:
            self._dropped_packets += 1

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
        sz = len(jpeg_bytes)
        with self._cond:
            self._frame = None
            self._jpeg_bytes = jpeg_bytes
            if shape and shape[0] > 0 and shape[1] > 0:
                self._shape = shape
            self._timestamp = time.time()
            self._seq += 1
            self._last_frame_bytes = sz
            self._bytes_total += sz
            self._jpeg_cache.clear()
            self._cond.notify_all()

    def clear(self) -> None:
        with self._cond:
            self._frame = None
            self._jpeg_bytes = None
            self._shape = None
            self._timestamp = 0.0
            self._started_at = 0.0
            self._active = False
            self._jpeg_cache.clear()
            self._cond.notify_all()

    def stats(self) -> dict:
        with self._cond:
            uptime = round(time.monotonic() - self._started_at, 1) if (self._active and self._started_at) else None
            return {
                "shape": self._shape,
                "timestamp": self._timestamp,
                "seq": self._seq,
                "codec": self._codec,
                "active": self._active,
                "passthrough": self._codec == "mjpeg" and self._jpeg_bytes is not None,
                "frame_bytes": self._last_frame_bytes or None,
                "bytes_total": self._bytes_total,
                "dropped_packets": self._dropped_packets,
                "uptime_seconds": uptime,
            }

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

        if frame is not None:
            encoded = encode_mjpeg_av(frame, norm_w, _quality_to_qscale(quality))
        else:
            img = self._materialize_pil(frame, jpeg_bytes, norm_w)
            if img is None:
                return None
            encoded = encode_image(img, "JPEG", quality)

        with self._cond:
            if self._seq == seq:
                if len(self._jpeg_cache) >= 16:
                    self._jpeg_cache.clear()
                self._jpeg_cache[cache_key] = (seq, encoded)
                if self._codec != "mjpeg" and seq != self._last_encoded_seq:
                    self._last_encoded_seq = seq
                    self._last_frame_bytes = len(encoded)
                    self._bytes_total += len(encoded)
        return encoded

    def wait_next_raw(
        self, last_seq: int, timeout: float = 1.0
    ) -> tuple[av.VideoFrame | None, bytes | None, int, bool]:
        with self._cond:
            if self._seq == last_seq and self._active:
                self._cond.wait(timeout=timeout)
            active = self._active
            if (self._frame is None and self._jpeg_bytes is None) or self._seq == last_seq:
                return None, None, self._seq, active
            return self._frame, self._jpeg_bytes, self._seq, active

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


def encode_mjpeg_av(frame: av.VideoFrame, max_width: int | None, qscale: int = 2) -> bytes:
    """Fast C-level MJPEG encode via PyAV (yuvj422p 4:2:2), skipping RGB24 and Pillow."""
    target_w = frame.width
    target_h = frame.height
    if max_width and max_width > 0 and frame.width > max_width:
        target_w = max(2, max_width & ~1)
        target_h = max(2, round(frame.height * (target_w / float(frame.width))) & ~1)
    fv = frame.reformat(width=target_w, height=target_h, format="yuvj422p")
    enc = av.CodecContext.create("mjpeg", "w")
    enc.width = target_w
    enc.height = target_h
    enc.pix_fmt = "yuvj422p"
    enc.time_base = fractions.Fraction(1, 30)
    q = max(2, min(31, int(qscale)))
    enc.qmin = q
    enc.qmax = q
    enc.global_quality = q * 118
    enc.open()
    pkts = enc.encode(fv) + enc.encode(None)
    return b"".join(bytes(p) for p in pkts)


def _quality_to_qscale(quality: int) -> int:
    """Map 1..100 UI quality slider to FFmpeg MJPEG qscale (2=best .. 12=light)."""
    if quality >= 93:
        return 2
    if quality >= 87:
        return 3
    if quality >= 78:
        return 4
    if quality >= 65:
        return 6
    return max(2, min(16, round(16 - (quality / 100.0) * 14)))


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


_proc_lock = threading.Lock()
_proc_prev_cpu: tuple[float, int] | None = None


def _process_stats() -> tuple[float | None, float | None]:
    """Return (interval_cpu_pct, rss_mb) on Linux via /proc; (None, None) elsewhere."""
    global _proc_prev_cpu
    if not sys.platform.startswith("linux"):
        return None, None
    cpu_pct: float | None = None
    rss_mb: float | None = None
    try:
        with open("/proc/self/stat", "r", encoding="ascii") as f:
            fields = f.read().rsplit(")", 1)[1].split()
        ticks = int(fields[11]) + int(fields[12])
        now = time.monotonic()
        hz = os.sysconf(os.sysconf_names["SC_CLK_TCK"])
        with _proc_lock:
            if _proc_prev_cpu is not None:
                prev_t, prev_ticks = _proc_prev_cpu
                dt = now - prev_t
                if dt >= 0.25:
                    cpu_pct = round(max(0.0, ((ticks - prev_ticks) / hz) / dt * 100.0), 1)
                    _proc_prev_cpu = (now, ticks)
            else:
                _proc_prev_cpu = (now, ticks)
    except Exception:
        pass
    try:
        with open("/proc/self/status", "r", encoding="ascii") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    rss_mb = round(int(line.split()[1]) / 1024.0, 1)
                    break
    except Exception:
        pass
    return cpu_pct, rss_mb


def _probe_v4l2_modes(device_path: str) -> dict[str, dict[str, list[int]]]:
    """Query supported discrete formats, resolutions, and FPS via V4L2 ioctls."""
    import fcntl
    import os
    vidioc_enum_fmt = 0xC0405602
    vidioc_enum_framesizes = 0xC02C564A
    vidioc_enum_frameintervals = 0xC034564B
    fourcc_map = {"MJPG": "mjpeg", "YUYV": "yuyv"}
    modes: dict[str, dict[str, list[int]]] = {}
    fd = os.open(device_path, os.O_RDONLY)
    try:
        for i in range(16):
            buf = bytearray(64)
            struct.pack_into("<II", buf, 0, i, 1)
            try:
                fcntl.ioctl(fd, vidioc_enum_fmt, buf)
            except OSError:
                break
            fcc_raw = bytes(buf[44:48])
            fcc = fcc_raw.decode("ascii", "replace")
            fmt_key = fourcc_map.get(fcc, fcc.lower())
            res_map: dict[str, list[int]] = {}
            for j in range(64):
                fb = bytearray(44)
                struct.pack_into("<I4s", fb, 0, j, fcc_raw)
                try:
                    fcntl.ioctl(fd, vidioc_enum_framesizes, fb)
                except OSError:
                    break
                if struct.unpack_from("<I", fb, 8)[0] != 1:  # DISCRETE only
                    continue
                w, h = struct.unpack_from("<II", fb, 12)
                fps_vals: list[int] = []
                for k in range(32):
                    ib = bytearray(52)
                    struct.pack_into("<I4sII", ib, 0, k, fcc_raw, w, h)
                    try:
                        fcntl.ioctl(fd, vidioc_enum_frameintervals, ib)
                    except OSError:
                        break
                    if struct.unpack_from("<I", ib, 16)[0] != 1:
                        continue
                    num, den = struct.unpack_from("<II", ib, 20)
                    if num > 0:
                        fps_i = int(round(den / num))
                        if fps_i not in fps_vals:
                            fps_vals.append(fps_i)
                if fps_vals:
                    res_map[f"{w}x{h}"] = sorted(fps_vals, reverse=True)
            if res_map:
                modes[fmt_key] = res_map
    finally:
        os.close(fd)
    return modes


def _probe_dshow_modes(target: str) -> dict[str, dict[str, list[int]]]:
    """Query supported resolutions and FPS on Windows dshow via FFmpeg list_options."""
    res_map: dict[str, set[int]] = {}
    with av.logging.Capture() as logs:
        av.logging.set_level(av.logging.INFO)
        try:
            av.open(target, format="dshow", options={"list_options": "true"})
        except av.FFmpegError:
            pass
    raw = "".join(msg for _, mod, msg in logs if mod == "dshow")
    for line in raw.splitlines():
        m = re.search(r"pixel_format=\S+\s+min s=(\d+x\d+) fps=([\d.]+)\s+max s=\d+x\d+ fps=([\d.]+)", line)
        if not m:
            continue
        res, lo_s, hi_s = m.group(1), float(m.group(2)), float(m.group(3))
        hi = int(round(hi_s))
        lo = int(round(lo_s))
        vals = res_map.setdefault(res, set())
        for candidate in (60, 50, 30, 25, 20, 15, 10, hi, lo):
            if lo <= candidate <= hi:
                vals.add(candidate)
    if not res_map:
        return {}
    return {"auto": {k: sorted(v, reverse=True) for k, v in res_map.items()}}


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
        stream_mode: str = "mjpeg",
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
        self.stream_mode = stream_mode

        self._lock = threading.Lock()
        self._reconfig_lock = threading.Lock()
        self._viewers = 0
        self._last_activity = 0.0
        self._container: av.container.InputContainer | None = None
        self._stop_event: threading.Event | None = None
        self._thread: threading.Thread | None = None
        self._idle_timer: threading.Timer | None = None
        self._last_error: str | None = None
        self._active_target: str | None = None
        self._modes: dict[str, dict[str, list[int]]] = {}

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
                if not self._modes:
                    try:
                        probed = (
                            _probe_v4l2_modes(target)
                            if fmt == "v4l2"
                            else _probe_dshow_modes(target)
                        )
                        if probed:
                            self._modes = probed
                    except Exception as probe_exc:
                        logger.debug("Startup mode probe failed: %s", probe_exc)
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


    def get_modes(self) -> dict[str, dict[str, list[int]]]:
        with self._lock:
            if self._modes:
                return self._modes
            is_active = self._thread is not None and self._thread.is_alive()
            target = self._active_target
        if is_active and sys.platform == "win32":
            return {}
        try:
            if target is None:
                fmt, target = self._resolve()
            else:
                fmt = "dshow" if sys.platform == "win32" else "v4l2"
            probed = _probe_v4l2_modes(target) if fmt == "v4l2" else _probe_dshow_modes(target)
        except Exception as exc:
            logger.debug("Mode probe failed: %s", exc)
            return {}
        if probed:
            with self._lock:
                self._modes = probed
        return probed

    def config(self) -> dict:
        with self._lock:
            return {
                "width": self.width,
                "height": self.height,
                "fps": self.fps,
                "input_format": self.input_format,
                "stream_fps": self.stream_fps,
                "stream_mode": self.stream_mode,
                "platform": sys.platform,
                "backend": "dshow" if sys.platform == "win32" else "v4l2",
            }

    def reconfigure(
        self,
        width: int | None = None,
        height: int | None = None,
        fps: int | None = None,
        input_format: str | None = None,
        stream_fps: float | None = None,
    ) -> dict:
        with self._reconfig_lock:
            with self._lock:
                prev = (self.width, self.height, self.fps, self.input_format, self.stream_fps)
                new_w = self.width if width is None else width
                new_h = self.height if height is None else height
                new_fps = self.fps if fps is None else fps
                new_fmt = self.input_format if input_format is None else input_format.lower()
                new_sfps = self.stream_fps if stream_fps is None else max(0.0, stream_fps)
                was_running = self._thread is not None and self._thread.is_alive()

            if new_fmt not in ("auto", "mjpeg", "yuyv", "yuyv422"):
                raise ValueError(f"Unsupported input_format: {new_fmt!r}")

            hw_changed = (new_w, new_h, new_fps, new_fmt) != prev[:4]
            with self._lock:
                self.width = new_w
                self.height = new_h
                self.fps = new_fps
                self.input_format = new_fmt
                self.stream_fps = new_sfps

            if hw_changed and was_running:
                self.stop_capture()
                try:
                    self.start_capture()
                except Exception:
                    # Roll back to previous working hardware settings
                    with self._lock:
                        self.width, self.height, self.fps, self.input_format, self.stream_fps = prev
                    try:
                        self.start_capture()
                    except Exception:
                        pass
                    raise

            return self.config()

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


class CaptureConfigUpdate(BaseModel):
    width: int | None = Field(default=None, ge=160, le=3840)
    height: int | None = Field(default=None, ge=120, le=2160)
    fps: int | None = Field(default=None, ge=1, le=120)
    input_format: str | None = Field(default=None)
    stream_fps: float | None = Field(default=None, ge=0, le=120)


def create_app(store: FrameStore, default_save_path: Path, manager: CaptureManager) -> FastAPI:
    app = FastAPI(title="Capture Card Viewer", version="0.5.0")

    @app.get("/")
    def index() -> FileResponse:
        if not INDEX_HTML_PATH.is_file():
            raise HTTPException(status_code=500, detail=f"Missing UI file: {INDEX_HTML_PATH}")
        return FileResponse(INDEX_HTML_PATH, media_type="text/html")

    @app.get("/config")
    def get_config() -> dict:
        return manager.config()

    @app.get("/modes")
    def get_modes() -> dict:
        return {"modes": manager.get_modes()}

    @app.post("/config")
    def update_config(cfg: CaptureConfigUpdate) -> dict:
        try:
            return manager.reconfigure(
                width=cfg.width,
                height=cfg.height,
                fps=cfg.fps,
                input_format=cfg.input_format,
                stream_fps=cfg.stream_fps,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"Reconfigure failed: {exc}")

    @app.get("/health")
    def health() -> dict:
        st = store.stats()
        shape = st["shape"]
        ts = st["timestamp"]
        active = st["active"]
        cpu_pct, rss_mb = _process_stats()
        return {
            "ok": True if manager.on_demand else (shape is not None and active),
            "streaming": manager.is_running,
            "active": active,
            "input_codec": st["codec"],
            "passthrough": st["passthrough"],
            "viewers": manager.viewers,
            "on_demand": manager.on_demand,
            "shape": list(shape) if shape is not None else None,
            "age_seconds": round(time.time() - ts, 3) if ts else None,
            "seq": st["seq"],
            "frame_bytes": st["frame_bytes"],
            "bytes_total": st["bytes_total"],
            "dropped_packets": st["dropped_packets"],
            "uptime_seconds": st["uptime_seconds"],
            "cpu_pct": cpu_pct,
            "rss_mb": rss_mb,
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

    @app.get("/stream.mp4")
    async def stream_mp4(
        crf: int = Query(16, ge=0, le=40),
        pix_fmt: str = Query("yuv420p"),
        gop: int = Query(30, ge=1, le=300),
        fps: float | None = Query(None, ge=0),
    ) -> StreamingResponse:
        if pix_fmt not in ("yuv420p", "yuv422p", "yuv444p"):
            raise HTTPException(status_code=400, detail=f"Unsupported pix_fmt: {pix_fmt}")
        try:
            await asyncio.to_thread(manager.acquire)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"Capture unavailable: {exc}")

        eff_fps = manager.stream_fps if fps is None else fps
        min_interval = (1.0 / eff_fps) if eff_fps > 0 else 0.0

        async def generate() -> AsyncIterator[bytes]:
            class _BufSink:
                def __init__(self) -> None:
                    self.parts: list[bytes] = []

                def write(self, data: bytes) -> int:
                    self.parts.append(bytes(data))
                    return len(data)

                def flush(self) -> None:
                    pass

                def drain(self) -> bytes:
                    if not self.parts:
                        return b""
                    out_b = b"".join(self.parts)
                    self.parts.clear()
                    return out_b

            sink = _BufSink()
            out_container = None
            out_stream = None
            cur_size: tuple[int, int] | None = None
            last_seq = 0
            pts = 0
            next_send = 0.0
            enc_rate = int(round(eff_fps if eff_fps > 0 else max(1, manager.fps)))

            def _init_muxer(w: int, h: int) -> None:
                nonlocal out_container, out_stream, cur_size, pts
                if out_container is not None:
                    try:
                        out_container.close()
                    except Exception:
                        pass
                w_e, h_e = max(2, w & ~1), max(2, h & ~1)
                oc = av.open(
                    sink,
                    mode="w",
                    format="mp4",
                    options={
                        "movflags": "frag_keyframe+empty_moov+default_base_moof+omit_tfhd_offset",
                        "flush_packets": "1",
                        "frag_duration": "1",
                    },
                )
                st = oc.add_stream("libx264", rate=enc_rate)
                st.width = w_e
                st.height = h_e
                st.pix_fmt = pix_fmt
                profile = "baseline" if pix_fmt == "yuv420p" else ("high422" if pix_fmt == "yuv422p" else "high444")
                st.options = {
                    "preset": "ultrafast",
                    "tune": "zerolatency",
                    "crf": str(crf),
                    "g": str(gop),
                    "profile": profile,
                }
                st.codec_context.thread_count = 4
                st.codec_context.thread_type = "SLICE"
                out_container = oc
                out_stream = st
                cur_size = (w_e, h_e)
                pts = 0

            def _encode_one(frame: av.VideoFrame | None, jpg: bytes | None) -> bytes:
                nonlocal pts
                if frame is not None:
                    vf = frame
                elif jpg is not None:
                    img = Image.open(io.BytesIO(jpg))
                    img.load()
                    vf = av.VideoFrame.from_image(img)
                else:
                    return b""
                if out_container is None or cur_size != (vf.width & ~1, vf.height & ~1):
                    _init_muxer(vf.width, vf.height)
                assert out_container is not None and out_stream is not None
                fv = vf.reformat(width=cur_size[0], height=cur_size[1], format=pix_fmt)
                fv.pts = pts
                pts += 1
                for pkt in out_stream.encode(fv):
                    out_container.mux(pkt)
                return sink.drain()

            try:
                while True:
                    if min_interval > 0.0:
                        wait_s = next_send - time.monotonic()
                        if wait_s > 0.0:
                            await asyncio.sleep(wait_s)
                    frame, jpg, last_seq, active = await asyncio.to_thread(
                        store.wait_next_raw, last_seq, 1.0
                    )
                    if frame is None and jpg is None:
                        if not active:
                            break
                        continue
                    chunk = await asyncio.to_thread(_encode_one, frame, jpg)
                    if min_interval > 0.0:
                        next_send = time.monotonic() + min_interval
                    if chunk:
                        yield chunk
            finally:
                if out_container is not None:
                    try:
                        out_container.close()
                    except Exception:
                        pass
                manager.release()

        return StreamingResponse(generate(), media_type="video/mp4")

    @app.get("/stream.tiles")
    async def stream_tiles(
        fmt: str = Query("jpeg"),
        quality: int = Query(95, ge=1, le=100),
        bands: int = Query(16, ge=1, le=64),
        fps: float | None = Query(None, ge=0),
    ) -> StreamingResponse:
        if fmt not in ("jpeg", "png"):
            raise HTTPException(status_code=400, detail="fmt must be 'jpeg' or 'png'")
        try:
            await asyncio.to_thread(manager.acquire)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"Capture unavailable: {exc}")

        eff_fps = manager.stream_fps if fps is None else fps
        min_interval = (1.0 / eff_fps) if eff_fps > 0 else 0.0
        qscale = _quality_to_qscale(quality)
        fmt_code = 1 if fmt == "png" else 0

        async def generate() -> AsyncIterator[bytes]:
            prev_size: tuple[int, int] | None = None
            prev_bands: list[bytes] = []
            last_seq = 0
            next_send = 0.0

            def _diff_and_encode(frame: av.VideoFrame | None, jpg: bytes | None) -> bytes:
                nonlocal prev_size, prev_bands
                if frame is None and jpg is not None:
                    img = Image.open(io.BytesIO(jpg))
                    img.load()
                    frame = av.VideoFrame.from_image(img)
                if frame is None:
                    return b""

                w, h = frame.width, frame.height
                band_h = max(1, h // bands)
                n_bands = (h + band_h - 1) // band_h
                reset = prev_size != (w, h) or len(prev_bands) != n_bands

                # Exact byte diff in native layout when available (yuyv422 is packed 2B/px)
                if frame.format.name == "yuyv422":
                    raw_plane = bytes(frame.planes[0])
                    stride = w * 2
                else:
                    rgb_f = frame.reformat(format="rgb24")
                    raw_plane = bytes(rgb_f.planes[0])
                    stride = w * 3

                cur_slices: list[bytes] = []
                dirty_indices: list[int] = []
                for idx in range(n_bands):
                    y0 = idx * band_h
                    y1 = min(h, y0 + band_h)
                    sl = raw_plane[y0 * stride : y1 * stride]
                    cur_slices.append(sl)
                    if reset or sl != prev_bands[idx]:
                        dirty_indices.append(idx)

                prev_size = (w, h)
                prev_bands = cur_slices
                if not dirty_indices:
                    return b""

                # Merge adjacent dirty strips to reduce encode/header overhead
                merged: list[tuple[int, int]] = []
                for idx in dirty_indices:
                    y0 = idx * band_h
                    y1 = min(h, y0 + band_h)
                    if merged and merged[-1][1] == y0:
                        merged[-1] = (merged[-1][0], y1)
                    else:
                        merged.append((y0, y1))

                # Lazily convert whole frame only once if any strip changed
                rgb_img = frame.reformat(format="rgb24").to_image() if fmt == "png" else None
                yuv_frame = frame.reformat(format="yuvj422p") if fmt == "jpeg" else None
                out_parts: list[bytes] = []
                for y0, y1 in merged:
                    sh = y1 - y0
                    if fmt == "png":
                        assert rgb_img is not None
                        crop = rgb_img.crop((0, y0, w, y1))
                        buf = io.BytesIO()
                        crop.save(buf, format="PNG", compress_level=1)
                        payload = buf.getvalue()
                    else:
                        assert yuv_frame is not None
                        # Crop planar yuvj422p directly in numpy-free Python slicing
                        enc = av.CodecContext.create("mjpeg", "w")
                        enc.width, enc.height, enc.pix_fmt = w, sh, "yuvj422p"
                        enc.time_base = fractions.Fraction(1, 30)
                        enc.qmin = qscale
                        enc.qmax = qscale
                        enc.global_quality = qscale * 118
                        enc.open()
                        sub = av.VideoFrame(w, sh, "yuvj422p")
                        for p_i in range(3):
                            p = yuv_frame.planes[p_i]
                            ls = p.line_size
                            pb = bytes(p)
                            sp = sub.planes[p_i]
                            sls = sp.line_size
                            if ls == sls:
                                sp.update(pb[y0 * ls : y1 * ls])
                            else:
                                rw = w if p_i == 0 else w // 2
                                rows = bytearray(sh * sls)
                                for r in range(sh):
                                    s_off = (y0 + r) * ls
                                    rows[r * sls : r * sls + rw] = pb[s_off : s_off + rw]
                                sp.update(rows)
                        pkts = enc.encode(sub) + enc.encode(None)
                        payload = b"".join(bytes(p) for p in pkts)
                    # Header: [y0:H][sh:H][w:H][h:H][fmt:B][len:I] = 13 bytes
                    out_parts.append(struct.pack("<HHHHBI", y0, sh, w, h, fmt_code, len(payload)))
                    out_parts.append(payload)
                return b"".join(out_parts)

            try:
                while True:
                    if min_interval > 0.0:
                        wait_s = next_send - time.monotonic()
                        if wait_s > 0.0:
                            await asyncio.sleep(wait_s)
                    frame, jpg, last_seq, active = await asyncio.to_thread(
                        store.wait_next_raw, last_seq, 1.0
                    )
                    if frame is None and jpg is None:
                        if not active:
                            break
                        continue
                    blob = await asyncio.to_thread(_diff_and_encode, frame, jpg)
                    if min_interval > 0.0:
                        next_send = time.monotonic() + min_interval
                    if blob:
                        yield blob
            finally:
                manager.release()

        return StreamingResponse(generate(), media_type="application/octet-stream")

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
    pix_fmt = stream.codec_context.pix_fmt
    w = stream.width or (fallback_shape[1] if fallback_shape else 0)
    h = stream.height or (fallback_shape[0] if fallback_shape else 0)
    shape = (h, w) if (h > 0 and w > 0) else fallback_shape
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
                    store.record_dropped()
        elif codec_name == "rawvideo" and pix_fmt == "yuyv422" and w > 0 and h > 0:
            expected = w * h * 2
            for pkt in container.demux(stream):
                if stop_event.is_set():
                    break
                if pkt.size != expected:
                    store.record_dropped()
                    continue
                raw = bytes(pkt)
                frame = av.VideoFrame(w, h, "yuyv422")
                frame.planes[0].update(raw)
                store.update(frame)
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
    stream_mode: Annotated[
        str, typer.Option("--stream-mode", help="Default browser stream mode: mjpeg, h264, h264-422, tiles-jpg, or tiles-png.")
    ] = "mjpeg",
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
        stream_mode=stream_mode,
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
