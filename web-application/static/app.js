const sleep = (delay_ms) =>
  new Promise((resolve) => setTimeout(resolve, delay_ms));

let reconnect_start_ms = 0;
let last_reconnect_ms = null;

function read_delay_input() {
  return parseInt(document.getElementById("delay").value, 10);
}

function set_status(message, css_class) {
  const element = document.getElementById("status");
  element.textContent = message;
  element.className = css_class || "";
}

function set_buttons(enabled) {
  const standby_btn = document.getElementById("btn-standby");
  if (standby_btn) standby_btn.disabled = !enabled;
}

function render_reconnect_info() {
  const element = document.getElementById("reconnect-info");
  if (last_reconnect_ms == null) {
    element.textContent = "Last reconnect: n/a";
    return;
  }
  element.textContent =
    "Last reconnect time: " + (last_reconnect_ms / 1000).toFixed(2) + "s";
}

function render_telemetry(telemetry) {
  const lines = [
    "Delay string sent to M0 via shared memory: " +
      JSON.stringify(telemetry.shm_delay_str),
    "CM0 heartbeat: " + telemetry.cm0_heartbeat,
    "CM0 last received delay: " + telemetry.cm0_last_delay,
    "CM0 IPCC RX count: " + telemetry.cm0_rx_count,
    "WA EXTI2 line9 (PZ9 rise) count: " + telemetry.wa_exti9_count,
    "WA CPU1_SEV IRQ count: " + telemetry.wa_cpu1_sev_count,
    "WA LPTIM4 IRQ count: " + telemetry.wa_lptim4_irq_count,
    "CM0 wake notify TX count: " + telemetry.cm0_wake_notify_tx_count,
  ];
  document.getElementById("telemetry").textContent = lines.join("\n");
}

async function refresh_telemetry() {
  try {
    const response = await fetch("/telemetry", {
      signal: AbortSignal.timeout(2000),
    });
    if (!response.ok) return;
    render_telemetry(await response.json());
  } catch {}
}

async function send_delay(delay_seconds) {
  return fetch("/sleep", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ delay_s: delay_seconds }),
  });
}

async function start_test() {
  const delay_seconds = read_delay_input();
  if (!delay_seconds || delay_seconds < 10) return;
  reconnect_start_ms = Date.now();
  set_buttons(false);
  set_status("Primary CPU entering standby...");

  try {
    const response = await send_delay(delay_seconds);
    if (response.status === 400) {
      const body = await response.json().catch(() => ({}));
      console.log("400:", body.error);
      set_buttons(true);
      return;
    }
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      console.log("error:", body.error);
      set_status("Error");
      set_buttons(true);
      return;
    }
    const data = await response.json();
    if (data.telemetry) render_telemetry(data.telemetry);
    if (data.status === "sleeping") {
      set_status("Primary CPU entering standby...", "sleeping");
    }
  } catch {
    // Board may already be going down.
    set_status("Primary CPU entering standby...", "sleeping");
  }

  // Give the board time to enter standby before we start polling.
  await sleep(3000);
  poll_until_back();
}

async function poll_until_back() {
  let was_sleeping = false;
  let sleeping_start_ms = 0;
  let sleeping_timer = null;

  while (true) {
    try {
      const response = await fetch("/health", {
        signal: AbortSignal.timeout(2000),
      });
      if (response.ok && was_sleeping) {
        if (sleeping_timer) {
          clearInterval(sleeping_timer);
          sleeping_timer = null;
        }
        last_reconnect_ms = Math.max(0, Date.now() - reconnect_start_ms);
        set_status("Reconnected. M0+ successfully woke the A35.", "ok");
        render_reconnect_info();
        set_buttons(true);
        refresh_telemetry();
        return;
      }
    } catch {
      if (!was_sleeping) {
        was_sleeping = true;
        sleeping_start_ms = Date.now();
        const render_sleeping_seconds = () => {
          const sleeping_seconds = Math.max(
            1,
            Math.floor((Date.now() - sleeping_start_ms) / 1000) + 1,
          );
          const label = sleeping_seconds === 1 ? "second" : "seconds";
          set_status(
            "Board A-Class sleeping... (" +
              sleeping_seconds +
              " " +
              label +
              "...)",
            "sleeping",
          );
        };
        render_sleeping_seconds();
        sleeping_timer = setInterval(render_sleeping_seconds, 1000);
      }
    }
    await sleep(1000);
  }
}

refresh_telemetry();
render_reconnect_info();
setInterval(refresh_telemetry, 500);
