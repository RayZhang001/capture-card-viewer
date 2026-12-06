#!/usr/bin/env python3
"""Live USB capture card viewer with a FastAPI/uvicorn HTTP & MJPEG server."""

import asyncio
import logging
import threading
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated

import cv2
import typer
import uvicorn
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, Response, StreamingResponse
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
    help="Live USB capture card viewer + FastAPI frame server.",
)


class FrameStore:
    """Thread-safe holder for the latest captured frame with change notifications."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._frame = None
        self._timestamp = 0.0
        self._seq = 0

    def update(self, frame) -> None:
        with self._cond:
            self._frame = frame
            self._timestamp = time.time()
            self._seq += 1
            self._cond.notify_all()

    def get_resized(self, max_width: int | None):
        with self._cond:
            if self._frame is None:
                return None, 0.0, self._seq
            frame = self._frame.copy()
            ts = self._timestamp
            seq = self._seq
        return resize_frame(frame, max_width), ts, seq

    def wait_next(self, last_seq: int, max_width: int | None, timeout: float = 1.0):
        with self._cond:
            if self._seq == last_seq:
                self._cond.wait(timeout=timeout)
            if self._frame is None or self._seq == last_seq:
                return None, self._seq
            frame = self._frame.copy()
            seq = self._seq
        return resize_frame(frame, max_width), seq


def resize_frame(frame, max_width: int | None):
    if max_width and max_width > 0 and frame.shape[1] > max_width:
        h, w = frame.shape[:2]
        new_h = max(1, round(h * (max_width / float(w))))
        return cv2.resize(frame, (max_width, new_h), interpolation=cv2.INTER_AREA)
    return frame


def encode_image(frame, ext: str, quality: int = 85) -> bytes:
    params = [cv2.IMWRITE_JPEG_QUALITY, quality] if ext == ".jpg" else []
    ok, buf = cv2.imencode(ext, frame, params)
    if not ok:
        raise RuntimeError(f"Failed to encode frame as {ext}")
    return buf.tobytes()


def create_app(store: FrameStore, default_save_path: Path) -> FastAPI:
    app = FastAPI(title="Capture Card Viewer", version="0.2.0")

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return (
            "<!doctype html><html><body style='margin:0;background:#111;display:flex;"
            "justify-content:center;align-items:center;height:100vh'>"
            "<img src='/stream.mjpeg?width=1280' style='max-width:100%;max-height:100vh'/>"
            "</body></html>"
        )

    @app.get("/health")
    def health() -> dict:
        frame, ts, seq = store.get_resized(None)
        return {
            "ok": frame is not None,
            "shape": list(frame.shape[:2]) if frame is not None else None,
            "age_seconds": round(time.time() - ts, 3) if ts else None,
            "seq": seq,
        }

    @app.get("/frame.png")
    def frame_png(width: int = Query(1280, ge=0)) -> Response:
        frame, _, _ = store.get_resized(width or None)
        if frame is None:
            raise HTTPException(status_code=503, detail="No frame captured yet")
        return Response(content=encode_image(frame, ".png"), media_type="image/png")

    @app.get("/frame.jpg")
    def frame_jpg(
        width: int = Query(1280, ge=0),
        quality: int = Query(85, ge=1, le=100),
    ) -> Response:
        frame, _, _ = store.get_resized(width or None)
        if frame is None:
            raise HTTPException(status_code=503, detail="No frame captured yet")
        return Response(content=encode_image(frame, ".jpg", quality), media_type="image/jpeg")

    @app.get("/save")
    def save_frame(
        width: int = Query(1280, ge=0),
        out: str | None = Query(None),
    ) -> dict:
        frame, _, _ = store.get_resized(width or None)
        if frame is None:
            raise HTTPException(status_code=503, detail="No frame captured yet")
        png_bytes = encode_image(frame, ".png")
        out_path = Path(out) if out else default_save_path
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(png_bytes)
        return {
            "saved": str(out_path),
            "width": int(frame.shape[1]),
            "height": int(frame.shape[0]),
            "bytes": len(png_bytes),
        }

    @app.get("/stream.mjpeg")
    async def stream_mjpeg(
        width: int = Query(1280, ge=0),
        quality: int = Query(80, ge=1, le=100),
    ) -> StreamingResponse:
        async def generate() -> AsyncIterator[bytes]:
            last_seq = 0
            while True:
                frame, last_seq = await asyncio.to_thread(
                    store.wait_next, last_seq, width or None, 1.0
                )
                if frame is None:
                    continue
                jpg = encode_image(frame, ".jpg", quality)
                yield (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    + f"Content-Length: {len(jpg)}\r\n\r\n".encode("ascii")
                    + jpg
                    + b"\r\n"
                )

        return StreamingResponse(
            generate(),
            media_type="multipart/x-mixed-replace; boundary=frame",
        )

    return app


def print_devices(max_index: int = 6) -> None:
    table = Table(title="Video Capture Devices (DirectShow)")
    table.add_column("Index", justify="right", style="cyan")
    table.add_column("Status", style="green")
    table.add_column("Resolution")

    for idx in range(max_index):
        cap = cv2.VideoCapture(idx, cv2.CAP_DSHOW)
        if cap.isOpened():
            ok, frame = cap.read()
            if ok and frame is not None:
                h, w = frame.shape[:2]
                table.add_row(str(idx), "available", f"{w}x{h}")
            else:
                table.add_row(str(idx), "opened (no frame)", "-")
            cap.release()

    console.print(table)


@cli.command()
def run(
    list_devices: Annotated[
        bool, typer.Option("--list-devices", help="Probe camera indices 0..5 and exit.")
    ] = False,
    device: Annotated[
        int, typer.Option("--device", help="Video capture device index.")
    ] = 0,
    width: Annotated[
        int, typer.Option("--width", help="Requested capture width.")
    ] = 1920,
    height: Annotated[
        int, typer.Option("--height", help="Requested capture height.")
    ] = 1080,
    port: Annotated[
        int, typer.Option("--port", help="Local HTTP server port.")
    ] = 8765,
    out: Annotated[
        Path, typer.Option("--out", help="Default path for /save.")
    ] = DEFAULT_SAVE_PATH,
) -> None:
    if list_devices:
        print_devices()
        raise typer.Exit()

    cap = cv2.VideoCapture(device, cv2.CAP_DSHOW)
    if not cap.isOpened():
        logger.error(
            "Failed to open capture device %d. Close the Windows Camera app (or other viewer) if it is using the capture card.",
            device,
        )
        raise typer.Exit(code=1)

    cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)

    store = FrameStore()
    app = create_app(store, out)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    threading.Thread(target=server.run, daemon=True).start()

    win_name = f"Capture Card Viewer (device {device}) - q/Esc to quit"
    cv2.namedWindow(win_name, cv2.WINDOW_NORMAL)
    cv2.resizeWindow(win_name, 1280, 720)

    logger.info("Streaming device %d; FastAPI server on http://127.0.0.1:%d", device, port)
    try:
        while True:
            ok, frame = cap.read()
            if ok and frame is not None:
                store.update(frame)
                cv2.imshow(win_name, frame)

            key = cv2.waitKey(1) & 0xFF
            if key in (ord("q"), 27):
                break
            if cv2.getWindowProperty(win_name, cv2.WND_PROP_VISIBLE) < 1:
                break
    finally:
        server.should_exit = True
        cap.release()
        cv2.destroyAllWindows()


if __name__ == "__main__":
    cli()
