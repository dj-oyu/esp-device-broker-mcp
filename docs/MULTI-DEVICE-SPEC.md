# Multi-Device & Variable-Purpose Downloader Specification

## 1. Motivation & Target Hardware Topology

A single developer workstation often has multiple ESP devices connected simultaneously, for example:
- **`guition_s3`**: Guition ESP32-S3 board (native USB-Serial/JTAG, `VID=0x303a PID=0x1001`, unique MAC serial)
- **`guition_p4`**: Guition ESP32-P4 board (native USB-Serial/JTAG, `VID=0x303a PID=0x1001`, unique MAC serial)
- **`ch340_downloader`**: External CH340 USB-UART bridge (`VID=0x1a86 PID=0x7523`, USB `location`) wired to a board's UART/GPIO (e.g. flashing/monitoring the ESP32-C6 companion chip on the P4-C6 board, or repurposed later for another target)

All devices must be manageable from **one TOML file, one resident broker process, and one Web Console**, while supporting **concurrent operations across independent devices** (e.g., streaming serial logs from `guition_p4` while flashing `esp32c6` via `ch340_downloader`).

---

## 2. TOML Configuration Schema (`[devices.<id>]`)

```toml
backend = "serial"
port = 8765
state_dir = 'C:\Users\you\AppData\Local\CardputerMcp\state'

[tunnel]
mode = "ingress"

[webui]
mode = "local"
port = 8771
broker_env_file = 'C:\Users\you\AppData\Local\CardputerMcp\webui.env'

[devices.guition_s3]
role = "board"                        # "board" | "downloader"
target = "esp32s3"                    # fixed target chip or "auto"
protocol = "raw-serial"               # "raw-serial" | "pocketjs-hello-v1"
description = "Guition ESP32-S3 main board"
[devices.guition_s3.selector]
vid = 0x303a
pid = 0x1001
serial_number = '1C:29:04:D3:0E:8A'

[devices.guition_p4]
role = "board"
target = "esp32p4"
protocol = "raw-serial"
description = "Guition ESP32-P4 main board"
[devices.guition_p4.selector]
vid = 0x303a
pid = 0x1001
serial_number = '1C:64:65:00:25:BB'

[devices.ch340_downloader]
role = "downloader"
target = "auto"                       # overridable per job (e.g. esp32c6, esp32s3)
protocol = "raw-serial"
description = "CH340 USB-UART wired to P4-C6 GPIO for C6 flashing"
[devices.ch340_downloader.selector]
vid = 0x1a86
pid = 0x7523
location = '1-9:x.0'
```

- Single-device `[serial]` remains accepted for simple 1-board profiles (automatically mapped to `devices["default"]`).
- Multiple `[devices.<id>]` entries cannot share identical selectors (validated at startup).
- Each device gets its own isolated lockfile (`device_lock_path(backend, device_key=device_id)`), its own serial backend, and its own job queue.

---

## 3. Unified WorkSession + Per-Device Exclusive Leases

- **One `WorkSession`, many device leases**:
  - Coordinated via `MultiDeviceLeaseManager` (`lease_manager.py`).
  - A client opens one `WorkSession` and can acquire leases on `guition_p4` AND `ch340_downloader` concurrently.
  - Each device enforces its own `physically_busy` release guard independently: closing a `WorkSession` immediately releases idle devices while protecting any device mid-flash until its operation finishes.
  - Revoking a `WorkSession` atomically revokes every device lease it holds.
- **Default device resolution**:
  - When a request omits `device_id`:
    - If exactly 1 device is registered, route to that device automatically.
    - If multiple devices are registered, require an explicit `device_id` (returning `device_id_required` with the list of registered device IDs).

---

## 4. Variable-Purpose Downloader (`role = "downloader"`)

- A downloader's attached target chip changes over time (`target = "auto"` or default chip like `"esp32c6"`).
- Callers may specify `target_chip` (e.g., `"esp32c6"`) and `project_id` per flash/monitor job.
- Rollback WAL transactions (`flash_tx`) and LKG lookups for downloaders are scoped by `(device_id, target_chip, project_id)` per `ROLLBACK-SPEC.md` INV-6 so flashing an ESP32-C6 never collides with a previous ESP32-S3 session.

---

## 5. Discovery, Status & CLI Wizard (`cardputer init`)

- **`status(view="devices")`**:
  - Non-invasively enumerates connected USB ports once (`enumerate_ports()`) and reports every registered `device_id`:
    - `usb_presence`: `"present"` | `"missing"` | `"ambiguous"`
    - `com_port`: resolved COM port when present (never stored statically in TOML)
    - `role`, `target`, `protocol`, `description`
    - `lease`: current lease owner / remaining seconds (if leased)
    - `rollback`: `store.rollback_state(device_id)` (`clean` / `dirty`, available LKG)
- **`cardputer init` multi-select**:
  - Lists all detected USB devices `[1..N]`.
  - Accepts comma-separated or `all` selection (e.g. `1,2,3` or `all` or `1`).
  - Prompts for each selected device's ID, role (`board` / `downloader`), target chip (`esp32s3` / `esp32p4` / `esp32c6` / `auto`), and optional description, writing `[devices.<id>]` blocks directly into the validated TOML.
