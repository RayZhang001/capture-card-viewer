#!/usr/bin/env python3
"""Live USB capture card viewer with a local HTTP frame server."""

import argparse
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import cv2

DEFAULT_SAVE_PATH = Path(__file__).resolve().parent / "captures" / "latest_capture.png"


class FrameStore:
    """Thread-safe holder for the latest captured frame."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._frame = None
        self._timestamp = 0.0

    def update(self, frame) -> None:
        with self._lock:
            self._frame = frame
            self._timestamp = time.time()

    def get_resized(self, max_width: int | None):
        with self._lock:
            if self._frame is None:
                return None, 0.0
            frame = self._frame.copy()
            ts = self._timestamp

        if max_width and max_width > 0 and frame.shape[1] > max_width:
            h, w = frame.shape[:2]
            new_h = max(1, round(h * (max_width / float(w))))
            frame = cv2.resize(frame, (max_width, new_h), interpolation=cv2.INTER_AREA)
        return frame, ts


def encode_png(frame) -> bytes:
    ok, buf = cv2.imencode(".png", frame)
    if not ok:
        raise RuntimeError("Failed to encode frame as PNG")
    return buf.tobytes()


def make_handler(store: FrameStore, default_save_path: Path):
    class FrameHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def _parse_width(self, qs: dict[str, list[str]]) -> int | None:
            raw = qs.get("width", [None])[0]
            if raw is None:
                return 1280
            val = int(raw)
            return val if val > 0 else None

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)

            if parsed.path == "/health":
                frame, ts = store.get_resized(None)
                payload = {
                    "ok": frame is not None,
                    "shape": list(frame.shape[:2]) if frame is not None else None,
                    "age_seconds": round(time.time() - ts, 3) if ts else None,
                }
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path in ("/frame.png", "/save"):
                width = self._parse_width(qs)
                frame, _ = store.get_resized(width)
                if frame is None:
                    self.send_error(503, "No frame captured yet")
                    return

                png_bytes = encode_png(frame)
                if parsed.path == "/save":
                    out_param = qs.get("out", [None])[0]
                    out_path = Path(out_param) if out_param else default_save_path
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    out_path.write_bytes(png_bytes)
                    body = json.dumps(
                        {
                            "saved": str(out_path),
                            "width": int(frame.shape[1]),
                            "height": int(frame.shape[0]),
                            "bytes": len(png_bytes),
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(png_bytes)))
                self.end_headers()
                self.wfile.write(png_bytes)
                return

            self.send_error(404, "Not found")

    return FrameHandler


def list_devices(max_index: int = 6) -> None:
    for idx in range(max_index):
        cap = cv2.VideoCapture(idx, cv2.CAP_DSHOW)
        if cap.isOpened():
            ok, frame = cap.read()
            if ok and frame is not None:
                h, w = frame.shape[:2]
                print(f"Device {idx}: available ({w}x{h})")
            else:
                print(f"Device {idx}: opened, no frame")
            cap.release()


def main() -> int:
    parser = argparse.ArgumentParser(description="Live USB capture card viewer + HTTP frame server.")
    parser.add_argument("--list-devices", action="store_true", help="Probe camera indices 0..5 and exit.")
    parser.add_argument("--device", type=int, default=0, help="Video capture device index (default: 0).")
    parser.add_argument("--width", type=int, default=1920, help="Requested capture width (default: 1920).")
    parser.add_argument("--height", type=int, default=1080, help="Requested capture height (default: 1080).")
    parser.add_argument("--port", type=int, default=8765, help="Local HTTP server port (default: 8765).")
    parser.add_argument("--out", type=Path, default=DEFAULT_SAVE_PATH, help="Default path for /save.")
    args = parser.parse_args()

    if args.list_devices:
        list_devices()
        return 0

    cap = cv2.VideoCapture(args.device, cv2.CAP_DSHOW)
    if not cap.isOpened():
        print(
            f"Failed to open capture device {args.device}. "
            "Close the Windows Camera app (or other viewer) if it is using the capture card.",
            file=sys.stderr,
        )
        return 1

    cap.set(cv2.CAP_PROP_FRAME_WIDTH, args.width)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, args.height)

    store = FrameStore()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(store, args.out))
    threading.Thread(target=server.serve_forever, daemon=True).start()

    win_name = f"Capture Card Viewer (device {args.device}) - q/Esc to quit"
    cv2.namedWindow(win_name, cv2.WINDOW_NORMAL)
    cv2.resizeWindow(win_name, 1280, 720)

    print(f"Streaming device {args.device}; HTTP frame server on http://127.0.0.1:{args.port}")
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
        server.shutdown()
        cap.release()
        cv2.destroyAllWindows()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
