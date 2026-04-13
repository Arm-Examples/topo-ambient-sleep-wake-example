#!/usr/bin/env python3
"""
Power-test web app for the CM0+ standby/wakeup demo.

Serves a page that lets the user set a wakeup delay, writes the value to
the shared memory region used by the M0+, notifies the M0+ via IPCC2,
then triggers A35 standby.  The page polls /health until the board
reconnects, showing a live "sleeping..." indicator.

Physical addresses (STM32MP257F-DK):
  IPC_SHM_PHYS   = 0x200C6000  (LPSRAM4, 8K shared memory)
  MBOX_DEV       = /dev/mailbox0
  IPCC_CH1S      = bit 16      (set channel 1 occupied: A35 -> M0+)
"""

import json
import mmap
import os
import struct
import threading
import time
import errno
import glob
from http.server import BaseHTTPRequestHandler, HTTPServer

# ── Physical addresses ───────────────────────────────────────────────────────
IPC_SHM_PHYS  = 0x200C6000
IPC_CMD_PHYS  = IPC_SHM_PHYS + 0x200
IPC_HB_PHYS   = IPC_SHM_PHYS + 0x100
IPC_RX_DELAY  = IPC_SHM_PHYS + 0x104
IPC_RX_COUNT  = IPC_SHM_PHYS + 0x108
IPC_WA_EXTI9  = IPC_SHM_PHYS + 0x10C
IPC_WA_CPU1   = IPC_SHM_PHYS + 0x110
IPC_WA_LPTIM4 = IPC_SHM_PHYS + 0x114
IPC_WAKE_TX   = IPC_SHM_PHYS + 0x118
MBOX_DEV      = "/dev/mailbox0"
IPCC_CH1S     = 1 << 16        # CH1S: notify M0+ on channel 1
EXTI2_SWIER2  = 0x46230028     # EXTI2 SWIER for lines 32..63
EXTI2_LINE60  = 1 << 28        # line 60 => bit 28 in SWIER2
SLEEP_MODE    = os.environ.get("SLEEP_MODE", "freeze").strip().lower()

PAGE_SIZE = 0x1000

# ── /dev/mem helpers ─────────────────────────────────────────────────────────

def _devmem_write(phys: int, data: bytes) -> None:
    page_base   = phys & ~(PAGE_SIZE - 1)
    page_offset = phys - page_base
    map_len     = ((page_offset + len(data) + PAGE_SIZE - 1) // PAGE_SIZE) * PAGE_SIZE
    fd = os.open("/dev/mem", os.O_RDWR | os.O_SYNC)
    try:
        mm = mmap.mmap(fd, map_len, mmap.MAP_SHARED,
                       mmap.PROT_READ | mmap.PROT_WRITE, offset=page_base)
        mm[page_offset : page_offset + len(data)] = data
        # On some kernels /dev/mem-backed mappings can raise EINVAL on flush
        # even though the write succeeded.
        try:
            mm.flush()
        except OSError as e:
            if e.errno != errno.EINVAL:
                raise
        mm.close()
    finally:
        os.close(fd)


def _devmem_read(phys: int, size: int) -> bytes:
    page_base   = phys & ~(PAGE_SIZE - 1)
    page_offset = phys - page_base
    map_len     = ((page_offset + size + PAGE_SIZE - 1) // PAGE_SIZE) * PAGE_SIZE
    fd = os.open("/dev/mem", os.O_RDONLY | os.O_SYNC)
    try:
        mm = mmap.mmap(fd, map_len, mmap.MAP_SHARED, mmap.PROT_READ, offset=page_base)
        data = mm[page_offset : page_offset + size]
        mm.close()
        return data
    finally:
        os.close(fd)


def write_shm(delay_s: int) -> None:
    """Write decimal delay string (null-terminated) to shared memory."""
    _devmem_write(IPC_CMD_PHYS, str(delay_s).encode() + b"\x00")


def notify_m0plus() -> None:
    """Notify M0+ via mailbox cdev with retry and recovery on timeout."""
    with _ipcc_send_lock:
        attempts = 0
        recovered = False
        last_err: OSError | None = None

        while attempts < 6:
            attempts += 1
            try:
                fd = os.open(MBOX_DEV, os.O_WRONLY)
                try:
                    os.write(fd, struct.pack("<I", IPCC_CH1S))
                finally:
                    os.close(fd)
                return
            except OSError as e:
                last_err = e
                # Common failure after suspend/resume cycles:
                # "Failed to send message via mailbox" -> ETIMEDOUT/EBUSY.
                if e.errno in (errno.ETIMEDOUT, errno.EBUSY, errno.EAGAIN):
                    # On first timeout, reset M0 to clear stale IPCC channel state.
                    if not recovered:
                        restart_m0_remoteproc()
                        recovered = True
                        wait_for_m0_heartbeat(timeout_s=2.5)
                    time.sleep(0.15 * attempts)
                    continue
                raise

        if last_err is not None:
            raise last_err
        raise OSError("notify_m0plus failed without errno")


def read_u32(phys: int) -> int:
    return struct.unpack("<I", _devmem_read(phys, 4))[0]


def read_cstr(phys: int, max_len: int = 16) -> str:
    raw = _devmem_read(phys, max_len)
    end = raw.find(b"\x00")
    if end >= 0:
        raw = raw[:end]
    return raw.decode(errors="replace")


def read_telemetry() -> dict:
    return {
        "shm_delay_str": read_cstr(IPC_CMD_PHYS, 16),
        "cm0_heartbeat": read_u32(IPC_HB_PHYS),
        "cm0_last_delay": read_u32(IPC_RX_DELAY),
        "cm0_rx_count": read_u32(IPC_RX_COUNT),
        "wa_exti9_count": read_u32(IPC_WA_EXTI9),
        "wa_cpu1_sev_count": read_u32(IPC_WA_CPU1),
        "wa_lptim4_irq_count": read_u32(IPC_WA_LPTIM4),
        "cm0_wake_notify_tx_count": read_u32(IPC_WAKE_TX),
    }


def trigger_exti2_line60() -> str:
    """Trigger EXTI2 SWIER line 60 (CPU1 SEV) before entering standby.

    Returns "ok" on success, or an error string on failure.
    """
    try:
        _devmem_write(EXTI2_SWIER2, struct.pack("<I", EXTI2_LINE60))
        return "ok"
    except OSError as e:
        return f"error:{e}"


def select_sleep_state() -> str:
    """Pick /sys/power/state from policy: default freeze, deep via SLEEP_MODE=deep."""
    with open("/sys/power/state", "r") as f:
        states = set(f.read().split())
    if SLEEP_MODE == "deep":
        if "standby" in states:
            return "standby"
        if "mem" in states:
            return "mem"
    if "freeze" in states:
        return "freeze"
    if "mem" in states:
        return "mem"
    raise OSError(f"no supported sleep state in {sorted(states)}")


IPCC2_WAKEUP = "/sys/bus/platform/devices/46250000.mailbox/power/wakeup"

# Last sleep attempt result — read via /last-sleep
_last_sleep_result: dict = {}
_ipcc_send_lock = threading.Lock()


def arm_ipcc2_wakeup() -> None:
    """Enable IPCC2 as a wakeup source so M0+ TX notification can wake the A35."""
    try:
        with open(IPCC2_WAKEUP, "w") as f:
            f.write("enabled\n")
    except OSError:
        pass  # best-effort; log nothing to avoid noise


def set_mem_sleep_deep() -> str:
    """Write 'deep' to /sys/power/mem_sleep so 'mem' triggers STM32MP2 Standby1.

    Returns the value read back after writing, or an error string.
    Without this, 'mem' defaults to s2idle (Suspend-to-Idle) — NOT Standby1.
    """
    try:
        with open("/sys/power/mem_sleep", "w") as f:
            f.write("deep\n")
        with open("/sys/power/mem_sleep", "r") as f:
            return f.read().strip()
    except OSError as e:
        return f"error:{e}"


def standby_later(state: str, delay_s: float = 1.5) -> None:
    """Trigger A35 standby after a brief pause so the HTTP response can escape."""
    def go():
        global _last_sleep_result
        result = {
            "state": state,
            "armed_ipcc2_wakeup": False,
            "mem_sleep_after": "",
            "exti2": "not-run",
            "state_write": "not-run",
        }
        try:
            time.sleep(delay_s)
            arm_ipcc2_wakeup()
            result["armed_ipcc2_wakeup"] = True

            # Must set mem_sleep=deep so "mem" -> STM32MP2 Standby1, not s2idle.
            if state == "mem":
                result["mem_sleep_after"] = set_mem_sleep_deep()

            # Required by CM0 low-power workaround: pulse EXTI2 line 60 just before standby.
            result["exti2"] = trigger_exti2_line60()

            with open("/sys/power/state", "w") as f:
                f.write(f"{state}\n")
            result["state_write"] = "ok"
        except OSError as e:
            result["state_write"] = f"error:{e}"
        except Exception as e:
            result["state_write"] = f"error:{e}"
        finally:
            _last_sleep_result = result

    threading.Thread(target=go, daemon=True).start()


def find_remoteproc_state_path(name_substr: str) -> str | None:
    """Return /state path for the first remoteproc whose name contains name_substr."""
    for rp in sorted(glob.glob("/sys/class/remoteproc/remoteproc*")):
        name_path = os.path.join(rp, "name")
        state_path = os.path.join(rp, "state")
        try:
            with open(name_path, "r") as f:
                name = f.read().strip().lower()
        except OSError:
            continue
        if name_substr.lower() in name:
            return state_path
    return None


def stop_m33_remoteproc() -> str:
    """Stop the M33 remoteproc if running to avoid deep suspend EBUSY."""
    m33_state_path = find_remoteproc_state_path("m33")
    if not m33_state_path:
        return "m33_not_found"

    try:
        with open(m33_state_path, "r") as f:
            state = f.read().strip()
    except OSError as e:
        return f"m33_state_read_failed:{e}"

    if state != "running":
        return f"m33_state:{state}"

    try:
        with open(m33_state_path, "w") as f:
            f.write("stop\n")
    except OSError as e:
        return f"m33_stop_failed:{e}"

    try:
        with open(m33_state_path, "r") as f:
            state_after = f.read().strip()
    except OSError as e:
        return f"m33_state_verify_failed:{e}"
    return f"m33_state:{state_after}"


def restart_m0_remoteproc() -> str:
    """Best-effort M0 reset used to recover from mailbox channel wedging."""
    m0_state_path = find_remoteproc_state_path("m0")
    if not m0_state_path:
        return "m0_not_found"
    try:
        with open(m0_state_path, "w") as f:
            f.write("stop\n")
        time.sleep(0.6)
        with open(m0_state_path, "w") as f:
            f.write("start\n")
        time.sleep(0.6)
        with open(m0_state_path, "r") as f:
            state = f.read().strip()
        return f"m0_state:{state}"
    except OSError as e:
        return f"m0_restart_failed:{e}"


def wait_for_m0_heartbeat(timeout_s: float = 2.5) -> bool:
    """Wait until CM0 heartbeat starts moving again after restart."""
    try:
        hb0 = read_u32(IPC_HB_PHYS)
    except OSError:
        hb0 = None
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        time.sleep(0.2)
        try:
            hb = read_u32(IPC_HB_PHYS)
            if hb0 is None or hb != hb0:
                return True
        except OSError:
            pass
    return False


# ── HTML ─────────────────────────────────────────────────────────────────────

HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>CM0+ Power Test</title>
<style>
* { box-sizing: border-box; }
body {
  font-family: "SF Mono","Fira Code",monospace;
  background: #0d1117; color: #e6edf3;
  max-width: 520px; margin: 60px auto; padding: 0 24px;
}
h1  { font-size: 1.1rem; color: #7ee787; margin: 0 0 4px; }
p   { color: #8b949e; font-size: 0.85rem; margin: 0 0 28px; }
label { display: block; font-size: 0.8rem; color: #8b949e; margin-bottom: 6px; }
input[type=number] {
  background: #161b22; border: 1px solid #30363d; color: #e6edf3;
  padding: 6px 10px; font-size: 1rem; font-family: inherit;
  border-radius: 4px; width: 110px;
}
button {
  display: block; margin-top: 16px; padding: 8px 20px;
  background: #238636; color: #fff; border: none; border-radius: 4px;
  font-size: 0.9rem; font-family: inherit; cursor: pointer;
}
button:disabled { background: #21262d; color: #484f58; cursor: default; }
#status {
  margin-top: 28px; padding: 14px 16px;
  border: 1px solid #30363d; border-radius: 4px;
  font-size: 0.85rem; min-height: 48px;
  background: #161b22; color: #8b949e;
}
#status.sleeping { color: #f0883e; border-color: #f0883e55; }
#status.ok  { color: #7ee787; border-color: #7ee78755; }
#status.err { color: #f85149; border-color: #f8514955; }
#reconnect-info {
  margin-top: 10px; color: #8b949e; font-size: 0.8rem;
}
</style>
</head>
<body>
<h1>CM0+ Power Test</h1>
<p>Sets a wakeup delay on the M0+, puts the A35 into standby, then waits for the M0+ to wake it back up.<br>Connect LPUART1 (115200) via ST-Link USB-C to watch the M0+ output throughout.</p>

<label for="delay">Wakeup delay (seconds)</label>
<input id="delay" type="number" value="10" min="1" max="3600">
<button id="btn-standby" onclick="startTest()">Start Standby Test</button>
<button id="btn-send" onclick="sendOnly()">Send Delay Only</button>

<div id="status">Ready.</div>
<div id="reconnect-info">Last reconnect: n/a</div>
<pre id="telemetry">Loading telemetry…</pre>

<script>
const sleep = ms => new Promise(r => setTimeout(r, ms));
let reconnectStartedAt = 0;
let lastReconnectMs = null;

function setStatus(msg, cls) {
  const el = document.getElementById('status');
  el.textContent = msg;
  el.className = cls || '';
}

function setButtons(on) {
  document.getElementById('btn-standby').disabled = !on;
  document.getElementById('btn-send').disabled = !on;
}

function renderReconnectInfo() {
  const el = document.getElementById('reconnect-info');
  if (lastReconnectMs == null) {
    el.textContent = 'Last reconnect: n/a';
    return;
  }
  el.textContent = 'Last reconnect time: ' + (lastReconnectMs / 1000).toFixed(2) + 's';
}

function renderTelemetry(t) {
  const lines = [
    'Shared memory delay string: ' + JSON.stringify(t.shm_delay_str),
    'CM0 heartbeat: ' + t.cm0_heartbeat,
    'CM0 last received delay: ' + t.cm0_last_delay,
    'CM0 IPCC RX count: ' + t.cm0_rx_count,
    'WA EXTI2 line9 (PZ9 rise) count: ' + t.wa_exti9_count,
    'WA CPU1_SEV IRQ count: ' + t.wa_cpu1_sev_count,
    'WA LPTIM4 IRQ count: ' + t.wa_lptim4_irq_count,
    'CM0 wake notify TX count: ' + t.cm0_wake_notify_tx_count,
  ];
  document.getElementById('telemetry').textContent = lines.join('\\n');
}

async function refreshTelemetry() {
  try {
    const r = await fetch('/telemetry', {signal: AbortSignal.timeout(2000)});
    if (!r.ok) return;
    const t = await r.json();
    renderTelemetry(t);
  } catch {}
}

async function sendDelay(standby) {
  const delay_s = parseInt(document.getElementById('delay').value, 10);
  if (!delay_s || delay_s < 1) return null;
  const path = standby ? '/sleep' : '/poke';
  const r = await fetch(path, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({delay_s}),
  });
  if (!r.ok) {
    throw new Error('HTTP ' + r.status);
  }
  return await r.json();
}

async function startTest() {
  const delay_s = parseInt(document.getElementById('delay').value, 10);
  if (!delay_s || delay_s < 1) return;
  reconnectStartedAt = Date.now();
  setButtons(false);
  setStatus('Sending command\u2026');

  try {
    const d = await sendDelay(true);
    if (d.telemetry) renderTelemetry(d.telemetry);
    if (d.status === 'sleeping') {
      setStatus('Board entering standby. M0+ will wake it in ' + delay_s + 's\u2026', 'sleeping');
    }
  } catch {
    // Response didn't arrive — board may already be going down.
    setStatus('Board entering standby\u2026', 'sleeping');
  }

  // Give the board a moment to actually enter standby before we start polling.
  await sleep(3000);
  pollUntilBack();
}

async function pollUntilBack() {
  let attempts = 0;
  let wasSleeping = false;

  while (true) {
    try {
      const r = await fetch('/health', {signal: AbortSignal.timeout(2000)});
      if (r.ok) {
        if (wasSleeping) {
          lastReconnectMs = Math.max(0, Date.now() - reconnectStartedAt);
          setStatus('Reconnected. M0+ successfully woke the A35.', 'ok');
          renderReconnectInfo();
          setButtons(true);
          refreshTelemetry();
          return;
        }
      }
    } catch {
      wasSleeping = true;
      attempts++;
      setStatus('Board sleeping\u2026 (' + attempts + ' poll' + (attempts === 1 ? '' : 's') + ')', 'sleeping');
    }
    await sleep(1000);
  }
}

async function sendOnly() {
  const delay_s = parseInt(document.getElementById('delay').value, 10);
  if (!delay_s || delay_s < 1) return;
  setButtons(false);
  setStatus('Sending delay without standby\u2026');
  try {
    const d = await sendDelay(false);
    if (d.telemetry) renderTelemetry(d.telemetry);
    setStatus('Sent delay=' + delay_s + ' to shared memory and notified M0+.', 'ok');
  } catch {
    setStatus('Failed to send delay.', 'err');
  } finally {
    setButtons(true);
  }
}

refreshTelemetry();
renderReconnectInfo();
setInterval(refreshTelemetry, 1000);
</script>
</body>
</html>
"""

# ── HTTP server ───────────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            self._json(200, {"status": "ok"})
        elif self.path == "/telemetry":
            try:
                self._json(200, read_telemetry())
            except OSError as e:
                self._json(500, {"error": str(e)})
        elif self.path == "/last-sleep":
            self._json(200, _last_sleep_result or {"status": "no sleep attempted yet"})
        else:
            self._send(200, "text/html", HTML.encode())

    def do_POST(self):
        if self.path == "/test-exti":
            # Fire EXTI2 line 60 only — no sleep — to verify M0+ wa_cpu1_sev_count increments.
            before = {}
            after  = {}
            try:
                before = read_telemetry()
            except OSError:
                pass
            result = trigger_exti2_line60()
            time.sleep(0.1)  # give M0+ IRQ handler time to run
            try:
                after = read_telemetry()
            except OSError:
                pass
            delta = after.get("wa_cpu1_sev_count", 0) - before.get("wa_cpu1_sev_count", 0)
            self._json(200, {
                "exti2": result,
                "wa_cpu1_sev_before": before.get("wa_cpu1_sev_count"),
                "wa_cpu1_sev_after":  after.get("wa_cpu1_sev_count"),
                "delta": delta,
                "telemetry": after,
            })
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
            write_shm(delay_s)
        except OSError as e:
            self._json(500, {"error": f"write_shm: {e}"})
            return

        notify_recovery = ""
        try:
            notify_m0plus()
        except OSError as e:
            # Final fallback: hard reset M0 and retry once before failing request.
            notify_recovery = restart_m0_remoteproc()
            wait_for_m0_heartbeat(timeout_s=2.5)
            try:
                notify_m0plus()
            except OSError:
                self._json(500, {"error": f"notify_m0plus: {e}", "recovery": notify_recovery})
                return

        telemetry = {}
        try:
            telemetry = read_telemetry()
        except OSError:
            pass

        if self.path == "/sleep":
            m33_status = stop_m33_remoteproc()
            sleep_state = select_sleep_state()
            standby_later(sleep_state, 1.5)
            self._json(200, {
                "status": "sleeping",
                "delay_s": delay_s,
                "telemetry": telemetry,
                "m33": m33_status,
                "sleep_state": sleep_state,
                "sleep_mode": SLEEP_MODE,
                "notify_recovery": notify_recovery,
            })
        else:
            self._json(200, {
                "status": "sent",
                "delay_s": delay_s,
                "telemetry": telemetry,
                "notify_recovery": notify_recovery,
            })

    def _json(self, code: int, data: dict) -> None:
        self._send(code, "application/json", json.dumps(data).encode())

    def _send(self, code: int, content_type: str, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):  # suppress access logs
        pass


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    print(f"power-test listening on :{port}", flush=True)
    HTTPServer(("0.0.0.0", port), Handler).serve_forever()
