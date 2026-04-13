#!/usr/bin/env python3
"""Run N sleep/wake cycles against the power-test board, reporting failures to wake."""

import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime

TARGET = "http://10.2.2.26:8080"
CYCLES = 32
SLEEP_DELAY_S = 10
POST_WAKE_WAIT_S = 60
WAKE_TIMEOUT_S = 120  # generous upper bound; sleep itself is 10s


def log(msg: str) -> None:
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def http_get(path: str, timeout: float = 5.0) -> dict:
    req = urllib.request.Request(TARGET + path)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def http_post(path: str, body: dict, timeout: float = 15.0) -> dict:
    data = json.dumps(body).encode()
    req = urllib.request.Request(
        TARGET + path, data=data, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def wait_for_wake(deadline_s: float) -> float | None:
    """Poll /health until it responds. Returns elapsed seconds or None on timeout."""
    start = time.monotonic()
    while time.monotonic() - start < deadline_s:
        try:
            http_get("/health", timeout=3.0)
            return time.monotonic() - start
        except (urllib.error.URLError, TimeoutError, OSError, ConnectionError):
            time.sleep(1.0)
    return None


def main() -> int:
    log(f"Starting {CYCLES} sleep cycles (delay={SLEEP_DELAY_S}s, post-wake wait={POST_WAKE_WAIT_S}s)")

    # Confirm board reachable before starting.
    try:
        tele = http_get("/telemetry")
        log(f"Initial telemetry: {tele}")
    except Exception as e:
        log(f"FATAL: board not reachable at start: {e}")
        return 1

    failures = []

    for cycle in range(1, CYCLES + 1):
        log(f"=== Cycle {cycle}/{CYCLES} ===")

        try:
            resp = http_post("/sleep", {"delay_s": SLEEP_DELAY_S})
            log(f"  /sleep response: sleep_state={resp.get('sleep_state')} "
                f"recovery={resp.get('notify_recovery')!r} "
                f"hb={resp.get('telemetry', {}).get('cm0_heartbeat')}")
        except Exception as e:
            # /sleep often closes the connection mid-response; that's fine if board sleeps.
            log(f"  /sleep request errored (likely expected as board sleeps): {e}")

        # Give it the sleep duration before polling.
        time.sleep(SLEEP_DELAY_S)

        log(f"  Polling /health (timeout {WAKE_TIMEOUT_S}s)...")
        elapsed = wait_for_wake(WAKE_TIMEOUT_S)
        if elapsed is None:
            log(f"  !!! FAILED TO WAKE on cycle {cycle} after {WAKE_TIMEOUT_S}s !!!")
            failures.append(cycle)
            log("  Aborting remaining cycles.")
            break

        log(f"  Wake confirmed after {elapsed:.1f}s")

        try:
            tele = http_get("/telemetry")
            log(f"  Post-wake telemetry: hb={tele.get('cm0_heartbeat')} "
                f"rx={tele.get('cm0_rx_count')} "
                f"tx={tele.get('cm0_wake_notify_tx_count')}")
        except Exception as e:
            log(f"  telemetry read failed post-wake: {e}")

        if cycle < CYCLES:
            log(f"  Waiting {POST_WAKE_WAIT_S}s before next cycle...")
            time.sleep(POST_WAKE_WAIT_S)

    log("=" * 50)
    if failures:
        log(f"RESULT: FAILED on cycles {failures}")
        return 2
    log(f"RESULT: all {CYCLES} cycles woke successfully")
    return 0


if __name__ == "__main__":
    sys.exit(main())
