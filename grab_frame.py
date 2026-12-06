#!/usr/bin/env python3
"""Fetch a frame from the running capture-card-viewer HTTP server and save it to disk."""

import argparse
import json
import sys
import urllib.request
from pathlib import Path
from urllib.parse import urlencode

DEFAULT_OUT_PATH = Path(__file__).resolve().parent / "captures" / "latest_capture.png"


def main() -> int:
    parser = argparse.ArgumentParser(description="Grab a frame from capture-card-viewer.")
    parser.add_argument("--port", type=int, default=8765, help="Viewer HTTP port (default: 8765).")
    parser.add_argument("--width", type=int, default=1280, help="Output width (0 = native, default: 1280).")
    parser.add_argument(
        "--out",
        default=str(DEFAULT_OUT_PATH),
        help=f"Output PNG path (default: {DEFAULT_OUT_PATH}).",
    )
    args = parser.parse_args()

    params = {"width": str(args.width), "out": args.out}
    url = f"http://127.0.0.1:{args.port}/save?{urlencode(params)}"

    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        print(json.dumps(data))
        return 0
    except Exception as exc:
        print(f"Failed to grab frame from {url}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
