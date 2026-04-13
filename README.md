# CM0+ Demo

Deploys the STM32MP257F-DK `CM0PLUS_DEMO` firmware to the Cortex-M0+ coprocessor via [topo](https://github.com/topolabs/topo) and the `remoteproc-runtime`.

The M0+ prints `Hello from CM0+` over LPUART1 every 2 seconds and supports wakeup-request signalling to the A35 via IPCC.

## Requirements

- STM32MP257F-DK board running Linux with topo agent
- [topo CLI](https://github.com/topolabs/topo) installed locally
- Docker running locally (for the cross-compilation build)
- USB-C cable to the ST-Link connector (CN21) for serial output

## Deploy

```sh
topo deploy --target root@<board-ip>
```

The Dockerfile cross-compiles the firmware inside a `debian:bookworm-slim` container using `gcc-arm-none-eabi`, then produces a `FROM scratch` image containing only the ELF. The `io.containerd.remoteproc.v1` runtime on the board loads it into `/sys/class/remoteproc/remoteproc1` (name `m0`) and starts the M0+.

## Verify it's working

### Serial output via LPUART1

LPUART1 is the M0+ serial console. It is wired directly to the ST-Link USB bridge — it does **not** appear in the A35 Linux console. Connect a USB-C cable to the **ST-Link connector (CN21)** on the board and open the serial port at 115200 8N1.

On macOS:

```sh
# List the ST-Link ports — look for the lower-numbered one (virtual COM, not SWD)
ls /dev/tty.usbmodem*

# Open it (replace with your actual device)
screen /dev/tty.usbmodem1234 115200
```

Expected output (every 2 seconds):

```
**** CM0PLUS Example application ****
(1) Hello from CM0+
(2) Hello from CM0+
(3) Hello from CM0+
...
```

### Remoteproc state on the board

```sh
ssh root@<board-ip>
cat /sys/class/remoteproc/remoteproc1/state   # should print: running
cat /sys/class/remoteproc/remoteproc1/name    # should print: m0
```

### If UART is silent

1. Confirm M0 firmware is actually running on the board:

```sh
ssh root@<board-ip>
for r in /sys/class/remoteproc/remoteproc*; do
  echo "== $r =="; cat "$r/name" "$r/state" 2>/dev/null; echo
done
dmesg | grep -Ei 'remoteproc|firmware|m0|cm0' | tail -n 80
```

2. Confirm you are on the ST-Link VCP port at `115200 8N1` (macOS):

```sh
ls /dev/cu.usbmodem*
picocom -b 115200 /dev/cu.usbmodemXXXX
```

3. Verify the deployed service is bound to remoteproc name `m0` (from `compose.yaml` annotation).

4. The R61/PZ9 hardware mod is only needed for low-power workaround validation, not for basic `Hello from CM0+` UART output.

## IPCC wakeup protocol

The M0+ listens on IPCC channel 1 (RX). When the A35 sends a notification, the M0+ reads a delay value (in seconds, as a decimal string) from the shared memory region at `0x200C6000`, then waits that many seconds and sends a wakeup notification back to the A35 on IPCC channel 1 (TX).

From the A35:

```sh
# Write delay (e.g. 10 seconds) to shared memory
devmem2 0x200C6000 b 0x31   # ASCII '1'
devmem2 0x200C6001 b 0x30   # ASCII '0'
devmem2 0x200C6002 b 0x00   # null terminator

# Trigger IPCC channel 1 TX to notify M0+
# (application-specific; use your IPCC driver or write to IPCC registers directly)
```

On LPUART1 you will see:

```
(N) A35 wakeup request in 10s
... (10 second delay) ...
(N) Send A35 wakeup request
(N) A35 wakeup request done !
```

## Power-test web app

A small web app runs on the A35 and drives the full standby cycle for you:

1. You set the wakeup delay in the browser.
2. The app writes the delay to shared memory, notifies the M0+ via IPCC2, then triggers `standby`.
3. The page shows a live "sleeping…" indicator while the board is down.
4. Once the M0+ wakes the A35 and the web server is back, the page reconnects and reports success.

The app is opt-in via the `power` Docker Compose profile so it doesn't start on a normal deploy.

### Deploy with the power-test service

```sh
# Hardware mod (R61 bridge) and A35 EXTI2 wakeup configuration required — see below.
topo deploy --target root@<board-ip> --profile power
```

If topo does not support `--profile`, deploy normally first, then on the board:

```sh
docker compose --profile power up -d power-test
```

### Use the web app

Open `http://<board-ip>:8080` in a browser, set the delay, and click **Start Standby Test**.
While the board sleeps, the page polls `/health` every second and shows the attempt count.
When the M0+ fires its wakeup and the A35 returns, the page reconnects automatically.

---

## Low-power workaround test (hardware mod required)

The M0+ includes an errata workaround (`lowpower_wa`) that places the core in WFI for < 800 µs during A35 D1/D2 domain low-power transitions (Standby 1 / LPLV-Stop 2). Without this, the M0+ can crash when the A35 enters or exits these states.

### Hardware modification

Bridge resistor **R61** to **mkB.INT** on the PCB. This routes the `PWR_ON` signal to **GPIOZ9 / PZ9**, which the M0+ monitors via EXTI2 line 9.

> Without this mod the `lowpower_wa_Init()` call at startup is a no-op and the M0+ may crash during A35 Standby cycles — but the basic hello-world demo runs fine without it.

### Software requirement (A35 side)

Before the A35 enters Standby, it must assert **EXTI2 SWIER line 60** (for CPU1) or **line 59** (for CPU2) to interrupt the M0+ and trigger the workaround window.

### Test procedure

1. Apply the R61 hardware mod.
2. Deploy this topo project.
3. Confirm `Hello from CM0+` is printing on LPUART1.
4. Force the A35 into Standby (after asserting EXTI2 SWIER):

   ```sh
   echo standby > /sys/power/state
   ```

5. Wake the A35 (via RTC alarm or wake-up pin).
6. Confirm `Hello from CM0+` is still printing — if it is, the M0+ survived the low-power transition.

Without the workaround (or without the hardware mod), the M0+ serial output will stop after the A35 enters Standby.

## Notes on firmware size

The standard ST toolchain (ARM GNU Toolchain) produces a ~12 KB binary. Debian's `gcc-arm-none-eabi` packages a larger newlib `libc` that inflates the binary when `printf`/`sscanf` are used. The `main.c` in this project uses direct `HAL_UART_Transmit` calls instead, keeping the `.text` section to ~14.8 KB and within the 16 KB LPSRAM region reserved by the device tree (`cm0-cube-fw@200C0000`).
