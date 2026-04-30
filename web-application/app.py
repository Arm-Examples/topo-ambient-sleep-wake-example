#!/usr/bin/env python3
"""
A-class sleep/wake web app for the M0+ standby/wakeup demo.

Serves a page that lets the user set a wakeup delay, writes the value to
the shared memory region used by the M0+, notifies the M0+ via IPCC2,
then triggers A35 standby.  The page polls /health until the board
reconnects, showing a live "sleeping..." indicator.
"""

import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import interactions

STATIC_DIR = Path(__file__).resolve().parent / "static"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            self._respond_json(200, {"status": "ok"})
        elif self.path == "/telemetry":
            try:
                self._respond_json(200, interactions.read_telemetry())
            except OSError as e:
                self._respond_json(500, {"error": str(e)})
        elif self.path == "/":
            self._send_static("index.html", "text/html; charset=utf-8")
        elif self.path == "/styles.css":
            self._send_static("styles.css", "text/css; charset=utf-8")
        elif self.path == "/app.js":
            self._send_static("app.js", "application/javascript; charset=utf-8")
        else:
            self._respond_json(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/sleep":
            self._respond_json(404, {"error": "not found"})
            return

        length = int(self.headers.get("Content-Length", 0))
        if length:
            try:
                body = json.loads(self.rfile.read(length))
            except json.JSONDecodeError as e:
                self._respond_json(400, {"error": f"invalid json: {e.msg}"})
                return
        else:
            body = {}
        delay_s = max(1, min(int(body.get("delay_s", 5)), 3600))

        try:
            interactions.update_m0_with_sleep_time(delay_s)
        except OSError as e:
            self._respond_json(
                500, {"error": f"update_m0: {e}", "recovery": "Failed to reboot"}
            )
            return

        telemetry = {}
        try:
            telemetry = interactions.read_telemetry()
        except OSError:
            pass

        m33_status = interactions.stop_m33_remoteproc()
        self._respond_json(
            200,
            {
                "status": "sleeping",
                "delay_s": delay_s,
                "telemetry": telemetry,
                "m33": m33_status,
            },
        )
        interactions.standby()

    def _respond_json(self, code: int, data: dict) -> None:
        self._send(code, "application/json", json.dumps(data).encode())

    def _send_static(self, rel_path: str, content_type: str) -> None:
        path = (STATIC_DIR / rel_path).resolve()
        if not path.is_file() or STATIC_DIR.resolve() not in path.parents:
            self._respond_json(404, {"error": "not found"})
            return
        self._send(200, content_type, path.read_bytes())

    def _send(self, code: int, content_type: str, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):  # just a demo application
        pass


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    print(f"listening on :{port}", flush=True)
    HTTPServer(("0.0.0.0", port), Handler).serve_forever()
