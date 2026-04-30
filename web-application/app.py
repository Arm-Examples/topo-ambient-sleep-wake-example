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
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import interactions

STATIC_DIR = Path(__file__).resolve().parent / "static"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            self._json(200, {"status": "ok"})
        elif self.path == "/telemetry":
            try:
                self._json(200, interactions.read_telemetry())
            except OSError as e:
                self._json(500, {"error": str(e)})
        elif self.path == "/last-sleep":
            result = interactions.get_last_sleep_result()
            self._json(200, result or {"status": "no sleep attempted yet"})
        elif self.path == "/":
            self._send_static("index.html", "text/html; charset=utf-8")
        elif self.path == "/styles.css":
            self._send_static("styles.css", "text/css; charset=utf-8")
        elif self.path == "/app.js":
            self._send_static("app.js", "application/javascript; charset=utf-8")
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        if self.path == "/test-exti":
            # Fire EXTI2 line 60 only — no sleep — to verify M0+ wa_cpu1_sev_count increments.
            before = {}
            after = {}
            try:
                before = interactions.read_telemetry()
            except OSError:
                pass
            result = interactions.trigger_exti2_line60()
            time.sleep(0.1)  # give M0+ IRQ handler time to run
            try:
                after = interactions.read_telemetry()
            except OSError:
                pass
            delta = after.get("wa_cpu1_sev_count", 0) - before.get(
                "wa_cpu1_sev_count", 0
            )
            self._json(
                200,
                {
                    "exti2": result,
                    "wa_cpu1_sev_before": before.get("wa_cpu1_sev_count"),
                    "wa_cpu1_sev_after": after.get("wa_cpu1_sev_count"),
                    "delta": delta,
                    "telemetry": after,
                },
            )
            return

        if self.path not in ("/sleep", "/poke"):
            self._json(404, {"error": "not found"})
            return

        length = int(self.headers.get("Content-Length", 0))
        if length:
            try:
                body = json.loads(self.rfile.read(length))
            except json.JSONDecodeError as e:
                self._json(400, {"error": f"invalid json: {e.msg}"})
                return
        else:
            body = {}
        delay_s = max(1, min(int(body.get("delay_s", 5)), 3600))

        try:
            interactions.write_shm(delay_s)
        except OSError as e:
            self._json(500, {"error": f"write_shm: {e}"})
            return

        notify_recovery = ""
        try:
            interactions.notify_m0plus()
        except OSError as e:
            # Final fallback: hard reset M0 and retry once before failing request.
            notify_recovery = interactions.restart_m0_remoteproc()
            interactions.wait_for_m0_heartbeat(timeout_s=2.5)
            try:
                interactions.notify_m0plus()
            except OSError:
                self._json(
                    500,
                    {"error": f"notify_m0plus: {e}", "recovery": "Failed to reboot"},
                )
                return

        telemetry = {}
        try:
            telemetry = interactions.read_telemetry()
        except OSError:
            pass

        if self.path == "/sleep":
            m33_status = interactions.stop_m33_remoteproc()
            sleep_state = interactions.select_sleep_state()
            interactions.standby_later(sleep_state, 1.5)
            self._json(
                200,
                {
                    "status": "sleeping",
                    "delay_s": delay_s,
                    "telemetry": telemetry,
                    "m33": m33_status,
                    "sleep_state": sleep_state,
                    "notify_recovery": notify_recovery,
                },
            )
        else:
            self._json(
                200,
                {
                    "status": "sent",
                    "delay_s": delay_s,
                    "telemetry": telemetry,
                    "notify_recovery": notify_recovery,
                },
            )

    def _json(self, code: int, data: dict) -> None:
        self._send(code, "application/json", json.dumps(data).encode())

    def _send_static(self, rel_path: str, content_type: str) -> None:
        path = (STATIC_DIR / rel_path).resolve()
        if not path.is_file() or STATIC_DIR.resolve() not in path.parents:
            self._json(404, {"error": "not found"})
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
