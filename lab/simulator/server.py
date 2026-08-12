#!/usr/bin/env python3
"""Serve the PG Case File simulator."""
from __future__ import annotations

import os
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HOST = os.environ.get("SIM_HOST", "0.0.0.0")
PORT = int(os.environ.get("SIM_PORT", "8796"))


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def log_message(self, fmt: str, *args) -> None:
        print(f"[casefile] {self.address_string()} {fmt % args}")


if __name__ == "__main__":
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"PG Case File simulator → http://127.0.0.1:{PORT}")
    server.serve_forever()
