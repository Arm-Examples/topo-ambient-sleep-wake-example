"""
Hardware control for the CM0+ standby/wakeup demo (STM32MP257F-DK).

  IPC_SHM_PHYS = 0x200C6000  (LPSRAM4, 8K shared memory)
  MBOX_DEV     = /dev/mailbox0
  IPCC_CH1S    = bit 16      (channel 1 occupied: A35 -> M0+)
"""

import errno
import glob
import mmap
import os
import struct
import threading
import time

IPC_SHM_PHYS = 0x200C6000
IPC_CMD_PHYS = IPC_SHM_PHYS + 0x200
IPC_HB_PHYS = IPC_SHM_PHYS + 0x100
IPC_RX_DELAY = IPC_SHM_PHYS + 0x104
IPC_RX_COUNT = IPC_SHM_PHYS + 0x108
IPC_WA_EXTI9 = IPC_SHM_PHYS + 0x10C
IPC_WA_CPU1 = IPC_SHM_PHYS + 0x110
IPC_WA_LPTIM4 = IPC_SHM_PHYS + 0x114
IPC_WAKE_TX = IPC_SHM_PHYS + 0x118
MBOX_DEV = "/dev/mailbox0"
IPCC_CH1S = 1 << 16  # CH1S: notify M0+ on channel 1
EXTI2_SWIER2 = 0x46230028  # EXTI2 SWIER for lines 32..63
EXTI2_LINE60 = 1 << 28  # line 60 => bit 28 in SWIER2
IPCC2_WAKEUP = "/sys/bus/platform/devices/46250000.mailbox/power/wakeup"
PAGE_SIZE = 0x1000

_last_sleep_result: dict = {}
_ipcc_send_lock = threading.Lock()


def get_last_sleep_result() -> dict:
    return _last_sleep_result


def _devmem_write(phys: int, data: bytes) -> None:
    page_base = phys & ~(PAGE_SIZE - 1)
    page_offset = phys - page_base
    map_len = ((page_offset + len(data) + PAGE_SIZE - 1) // PAGE_SIZE) * PAGE_SIZE
    fd = os.open("/dev/mem", os.O_RDWR | os.O_SYNC)
    try:
        mm = mmap.mmap(
            fd,
            map_len,
            mmap.MAP_SHARED,
            mmap.PROT_READ | mmap.PROT_WRITE,
            offset=page_base,
        )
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
    page_base = phys & ~(PAGE_SIZE - 1)
    page_offset = phys - page_base
    map_len = ((page_offset + size + PAGE_SIZE - 1) // PAGE_SIZE) * PAGE_SIZE
    fd = os.open("/dev/mem", os.O_RDONLY | os.O_SYNC)
    try:
        mm = mmap.mmap(fd, map_len, mmap.MAP_SHARED, mmap.PROT_READ, offset=page_base)
        data = mm[page_offset : page_offset + size]
        mm.close()
        return data
    finally:
        os.close(fd)


def write_shm(delay_s: int) -> None:
    _devmem_write(IPC_CMD_PHYS, str(delay_s).encode() + b"\x00")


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


def notify_m0plus() -> None:
    """Retries up to 6 times; on first ETIMEDOUT/EBUSY resets M0 to clear stale IPCC state."""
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
                if e.errno in (errno.ETIMEDOUT, errno.EBUSY, errno.EAGAIN):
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


def arm_ipcc2_wakeup() -> None:
    """Enable IPCC2 as a wakeup source so M0+ TX notification can wake the A35."""
    try:
        with open(IPCC2_WAKEUP, "w") as f:
            f.write("enabled\n")
    except OSError:
        pass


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
    """Pick /sys/power/state: prefer standby (STM32MP2 CStandby), then mem (Standby1)."""
    with open("/sys/power/state", "r") as f:
        states = set(f.read().split())
    if "mem" in states:
        return "mem"
    raise OSError(f"no supported sleep state in {sorted(states)}")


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


def stop_m33_remoteproc():
    """Stop the M33 remoteproc if running to avoid deep suspend EBUSY."""
    m33_state_path = find_remoteproc_state_path("m33")
    if m33_state_path is None:
        assert "m33_not_found"

    with open(m33_state_path, "r") as f:
        state = f.read().strip()

    if state == "offline":
        return
    elif state != "running":
        raise RuntimeError(f"m33 in unknown state: {state}")

    with open(m33_state_path, "w") as f:
        f.write("stop\n")
    time.sleep(1)

    with open(m33_state_path, "r") as f:
        state = f.read().strip()
    if state != "offline":
        raise RuntimeError(f"failed to stop m33: {state}")


def restart_m0_remoteproc():
    m0_state_path = find_remoteproc_state_path("m0")
    if m0_state_path is None:
        assert "m0 could not be found"

    with open(m0_state_path, "r") as f:
        state = f.read().strip()
    if state == "running":
        with open(m0_state_path, "w") as f:
            f.write("stop\n")
        time.sleep(1)
    elif state == "offline":
        pass
    else:
        raise RuntimeError(f"Unknown State of m0: {state}")

    with open(m0_state_path, "r") as f:
        state = f.read().strip()

    if state != "offline":
        raise RuntimeError(f"Could not stop m0: {state}")

    with open(m0_state_path, "w") as f:
        f.write("start\n")
    time.sleep(1)
    with open(m0_state_path, "r") as f:
        state = f.read().strip()
        if state != "running":
            raise RuntimeError(f"m0 did not restart: {state}")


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
