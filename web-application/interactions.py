import errno
import mmap
import os
import struct
import threading
import time
from pathlib import Path
from typing import Any

IPC_SHM_PHYS = 0x200C6000
IPC_CMD_PHYS = IPC_SHM_PHYS + 0x200
IPC_HB_PHYS = IPC_SHM_PHYS + 0x100
IPC_RX_DELAY = IPC_SHM_PHYS + 0x104
IPC_RX_COUNT = IPC_SHM_PHYS + 0x108
IPC_WA_EXTI9 = IPC_SHM_PHYS + 0x10C
IPC_WA_CPU1 = IPC_SHM_PHYS + 0x110
IPC_WA_LPTIM4 = IPC_SHM_PHYS + 0x114
IPC_WAKE_TX = IPC_SHM_PHYS + 0x118
MBOX_DEV = Path("/dev/mailbox0")
IPCC_CH1S = 1 << 16  # CH1S: notify M0+ on channel 1
EXTI2_SWIER2 = 0x46230028  # EXTI2 SWIER for lines 32..63
EXTI2_LINE60 = 1 << 28  # line 60 => bit 28 in SWIER2
IPCC2_WAKEUP = Path("/sys/bus/platform/devices/46250000.mailbox/power/wakeup")
IPCC2_BASE = 0x46250000
IPCC2_C1TOC2SR = IPCC2_BASE + 0x00C  # M0+-to-A35 channel status flags (read)
IPCC2_C2SCR = (
    IPCC2_BASE + 0x018
)  # A35 set/clear register; bit 0 = CH1C, clears C1TOC2SR.CH1F
PAGE_SIZE = 0x1000

_DEV_MEM = Path("/dev/mem")
_SYS_POWER_STATE = Path("/sys/power/state")
_SYS_POWER_MEM_SLEEP = Path("/sys/power/mem_sleep")
_REMOTEPROC_DIR = Path("/sys/class/remoteproc")

_ipcc_send_lock = threading.Lock()
_RECOVERABLE_MAILBOX_ERRNOS = {errno.ETIMEDOUT, errno.EBUSY, errno.EAGAIN}


def _devmem_write(phys: int, data: bytes) -> None:
    page_base = phys & ~(PAGE_SIZE - 1)
    page_offset = phys - page_base
    map_len = ((page_offset + len(data) + PAGE_SIZE - 1) // PAGE_SIZE) * PAGE_SIZE
    fd = os.open(_DEV_MEM, os.O_RDWR | os.O_SYNC)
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
    fd = os.open(_DEV_MEM, os.O_RDONLY | os.O_SYNC)
    try:
        mm = mmap.mmap(fd, map_len, mmap.MAP_SHARED, mmap.PROT_READ, offset=page_base)
        data = mm[page_offset : page_offset + size]
        mm.close()
        return data
    finally:
        os.close(fd)


def write_sleep_time_to_shm(delay_s: int) -> None:
    _devmem_write(IPC_CMD_PHYS, str(delay_s).encode() + b"\x00")


def read_u32(phys: int) -> int:
    return int(struct.unpack("<I", _devmem_read(phys, 4))[0])


def read_cstr(phys: int, max_len: int = 16) -> str:
    raw = _devmem_read(phys, max_len)
    end = raw.find(b"\x00")
    if end >= 0:
        raw = raw[:end]
    return raw.decode(errors="replace")


def read_telemetry() -> dict[str, Any]:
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


def _write_ipcc_channel_1() -> None:
    fd = os.open(MBOX_DEV, os.O_WRONLY)
    try:
        os.write(fd, struct.pack("<I", IPCC_CH1S))
    finally:
        os.close(fd)


def _restart_m0_and_wait_for_heartbeat(timeout_s: float) -> None:
    restart_m0_remoteproc()
    if not wait_for_m0_heartbeat(timeout_s=timeout_s):
        raise OSError(errno.ETIMEDOUT, "m0 heartbeat did not advance after restart")


def _send_ipcc_notification() -> None:
    with _ipcc_send_lock:
        last_error: OSError | None = None

        for attempt in range(1, 7):
            try:
                _write_ipcc_channel_1()
                print(f"Write achieved on attempt {attempt}")
                return
            except OSError as e:
                if e.errno not in _RECOVERABLE_MAILBOX_ERRNOS:
                    raise
                last_error = e
                time.sleep(0.2 * attempt)

        assert last_error is not None
        raise last_error


def update_m0_with_sleep_time(delay_s: int) -> None:
    write_sleep_time_to_shm(delay_s)
    try:
        _send_ipcc_notification()
    except OSError:
        _restart_m0_and_wait_for_heartbeat(timeout_s=6)
        _send_ipcc_notification()
        print("Recovery restarted m0 from bad state successfully")


def _ensure_ipcc2_ch1_tx_flag_cleared() -> None:
    if not (read_u32(IPCC2_C1TOC2SR) & 0x1):
        return
    print("ipcc2_ch1_tx flag was not correctly cleared, attempting to clear now.")
    _devmem_write(IPCC2_C2SCR, struct.pack("<I", 0x1))
    if read_u32(IPCC2_C1TOC2SR) & 0x1:
        raise OSError("IPCC2 C1TOC2SR.CH1F did not clear after write to C2SCR")


def enable_ipcc2_wakeup() -> None:
    if IPCC2_WAKEUP.read_text().strip() == "enabled":  # Needed for m0 to wake kernel
        return
    IPCC2_WAKEUP.write_text("enabled\n")


def trigger_exti2_line60() -> None:
    try:
        # Required by CM0 low-power workaround: pulse EXTI2 line 60 just before standby.
        _devmem_write(EXTI2_SWIER2, struct.pack("<I", EXTI2_LINE60))
    except OSError as e:
        raise RuntimeError(f"Failed to pulse exti2 line60:{e}")


def assert_mem_sleep_state_exists() -> str:
    """Gets the 'mem' sleep state, else raises"""
    states = set(_SYS_POWER_STATE.read_text().split())
    if "mem" in states:
        return "mem"
    raise OSError(f"no supported sleep state in {sorted(states)}")


def set_mem_sleep_deep() -> None:
    """Write 'deep' to /sys/power/mem_sleep so 'mem' triggers STM32MP2 Standby1."""
    _SYS_POWER_MEM_SLEEP.write_text("deep\n")


def standby() -> None:
    sleep_state = assert_mem_sleep_state_exists()

    enable_ipcc2_wakeup()

    _ensure_ipcc2_ch1_tx_flag_cleared()

    set_mem_sleep_deep()

    trigger_exti2_line60()

    _SYS_POWER_STATE.write_text(f"{sleep_state}\n")  # This is a blocking syscall


def find_remoteproc_state_path(name_substr: str) -> Path | None:
    """Return /state path for the first remoteproc whose name contains name_substr."""
    for rp in sorted(_REMOTEPROC_DIR.glob("remoteproc*")):
        try:
            name = (rp / "name").read_text().strip().lower()
        except OSError:
            continue
        if name_substr.lower() in name:
            return rp / "state"
    return None


def stop_m33_remoteproc() -> None:
    """Stop the M33 remoteproc if running to avoid deep suspend EBUSY."""
    m33_state_path = find_remoteproc_state_path("m33")
    if m33_state_path is None:
        raise RuntimeError("m33 remoteproc not found")

    state = m33_state_path.read_text().strip()
    if state == "offline":
        return
    if state != "running":
        raise RuntimeError(f"m33 in unknown state: {state}")

    m33_state_path.write_text("stop\n")
    time.sleep(1)

    state = m33_state_path.read_text().strip()
    if state != "offline":
        raise RuntimeError(f"failed to stop m33: {state}")


def restart_m0_remoteproc() -> None:
    m0_state_path = find_remoteproc_state_path("m0")
    if not m0_state_path:
        raise RuntimeError("m0 remoteproc not found")

    state = m0_state_path.read_text().strip()
    if state == "running":
        m0_state_path.write_text("stop\n")
        time.sleep(1)
    elif state != "offline":
        raise RuntimeError(f"Unknown State of m0: {state}")

    state = m0_state_path.read_text().strip()
    if state != "offline":
        raise RuntimeError(f"Could not stop m0: {state}")

    m0_state_path.write_text("start\n")
    time.sleep(1)
    state = m0_state_path.read_text().strip()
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
