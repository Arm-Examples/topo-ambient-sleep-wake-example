# STM32MP257F-DK low power sleep/wake demo with Cortex M0+

This demo shows how the always-on Cortex-M0+ can suspend the A35 core when idle and wake it back up on demand, saving significant power in battery or thermally-constrained systems.
The pattern is demonstrated through a simple web app, deployed alongside the M0+ firmware with a single `topo deploy` command using [topo](https://github.com/topolabs/topo).

This repo is based on the [CM0PLUS_DEMO example provided by STMicroelectronics](https://github.com/STMicroelectronics/STM32CubeMP2/tree/main/Projects/STM32MP257F-DK/Demonstrations/CM0PLUS_DEMO) and adapted for use with topo and remoteproc.

## What this project contains

- `cm0plus/`: M0+ firmware, built into a container image loaded by [remoteproc runtime](https://github.com/arm/remoteproc-runtime). Modified to return additional telemetry.
- `power-test/`: A35 web app (`:8080`) to:
  - Select sleep time and initiate sleep.
  - Show debug stats and live telemetry

## Quick deploy and setup

```sh
topo deploy --target root@<stm-board-ip>
```

This builds the CMSIS application and python web container, and deploys both services as containers from `compose.yaml`:
- `cm0plus`
- `power-test`

You can then visit the web page to put the A core to sleep. `http://[host]:8080`

## Verification

If you want to check yourself, you can check that the remoteprocessors have had their firmware deployed by running the following on the target:
```sh
cat /sys/class/remoteproc/remoteproc*/name
cat /sys/class/remoteproc/remoteproc*/state
```

`m0` should be present and `running`. **This application will stop firmware on the M33.**

If you connect to the board over serial (via ST-LINK), you can use a tool such as 
`screen /dev/cu.usbmodem* 115200` 
To watch the dmesg logs as you sleep and wake the board.

## Notes
About 1 in 20 sleep/wakes cycles, the board fails to re-wake. Please press the 'WAKE' button on the board to re-wake.
If you know the cause of this, please drop a PR!

## Licensing
This project is licensed under Apache 2.0.
The low-power-firmware/ directory contains STMicroelectronicesource code licensed under BSD 3-Clause.
See the LICENSE files within that directory.
