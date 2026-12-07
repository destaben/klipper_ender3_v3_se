# GitHub Copilot Instructions — Ender 3 V3 SE Klipper

## Project Overview

This repository manages an **Ender 3 V3 SE** 3D printer running **Klipper** firmware with a full Docker Compose stack. The stack includes:

- **Klipper** — firmware host (custom fork: [0xD34D/klipper_ender3_v3_se](https://github.com/0xD34D/klipper_ender3_v3_se), no stock-display support)
- **Moonraker** — Klipper API server (v0.9.3)
- **Mainsail** — web UI (v2.12.0) exposed via Traefik on port 80
- **Traefik** (v3.6) — reverse proxy and HTTP router
- **Node Exporter** + **cAdvisor** — host and container metrics
- **Klipper Connect** — optional Prusa Connect bridge, behind the `prusa-connect` profile (see `docs/prusa-connect.md`)
- **mmu-fallback** + **mmu-virtual** — optional virtual Pico MMU, behind the `mmu-fallback` profile (see `docs/virtual-mmu.md`)

## Hardware

| Component | Details |
|---|---|
| Printer | Creality Ender 3 V3 SE |
| MCU board | Creality 4.2.2 (STM32F103 or GD32F303) |
| Display | Not driven by Klipper (fork has no display support) |
| Probe | BLTouch (offset X:-23.0, Y:-14.5, Z:3.035 saved via SAVE_CONFIG) |
| Steppers | TMC2209 (UART) on X, Y, Z (extruder has no UART section) |
| Accelerometer | LIS2DW (optional, disabled by default via `#[include lis2dw.cfg]`) |
| Extruder | Direct drive, rotation_distance: 7.44 |
| Build volume | 230×230×250 mm |
| MMU | Pico MMU (LH Stinger) — 4-lane multicolor, connected via `PICO_MMU` MCU |
| Filament cutter | Servo-based cutter at X:225 |

## Repository Structure

```
.
├── .github/
│   ├── copilot-instructions.md   # This file
│   └── agents/                   # Copilot coding agent prompts
│       ├── klipper-config.md
│       ├── docker-services.md
│       └── firmware.md
├── config/                       # All Klipper/Moonraker config files
│   ├── printer.cfg               # Main printer config (includes all others)
│   ├── moonraker.conf
│   ├── mainsail.cfg
│   ├── lis2dw.cfg                # Accelerometer (disabled by default)
│   ├── timelapse.cfg
│   ├── macros/                   # G-code macros
│   │   ├── START_PRINT.cfg
│   │   ├── END_PRINT.cfg
│   │   ├── M600.cfg
│   │   ├── sp_mmu.cfg            # Pico MMU settings & user macros
│   │   ├── sp_mmu/
│   │   │   └── sp_mmu_code.cfg  # Pico MMU core logic (not globbed; included by sp_mmu.cfg)
│   │   ├── servo_cutter.cfg      # Servo filament cutter
│   │   └── ...
│   └── helpers/                  # Helper configs
│       ├── maintain.cfg          # KlipperMaintenance
│       ├── prtouch.cfg           # Probe/BLTouch helpers
│       └── shakeandtune.cfg      # Shake&Tune resonance analysis
├── Dockerfile-klipper
├── Dockerfile-moonraker
├── Dockerfile-klipper-connect
├── Dockerfile-mmu-fallback       # Optional virtual Pico MMU image (watcher + virtual MCU)
├── mmu-fallback/                 # Watcher (mmu_link.py), run_virtual.sh and unit tests
├── print-rescue/                 # Read-only print rescue planner (phase 1) and unit tests
├── scripts/                      # rpi-metrics.sh (Pi health metrics), install-rpi-cron.sh, klipper-wait-mmu.sh (klipper start wait) and unit tests
├── textfile/                     # node-exporter textfile collector output (git-ignored)
├── serial-links/                 # Tracked default symlink for the Pico MMU serial path
├── sim/                          # Virtual printer: boots the config to "ready" in CI
├── patches/klipper-connect/      # Local patch for the Prusa Connect bridge, and its tests
├── docs/                         # Setup and upgrade notes (prusa-connect.md, virtual-mmu.md, print-rescue*.md, ...)
├── docker-compose.yaml
├── config.ender3_v3_se           # Pre-built firmware .config for make
├── build_firmware.sh             # Builds Klipper .bin for flashing
├── setup_services.sh             # Installs Docker, clones deps, installs the rpi-metrics cron line, starts stack
├── set_static_wifi.sh            # Sets static WiFi IP via nmcli
```

## Key Configuration Facts

- **MCU serial**: `/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0`
- **Pico MMU MCU serial**: `/run/klipper/mmu`, a symlink to `/dev/serial/by-id/usb-Klipper_stm32g0b1xx_5A00320017504D4636383420-if00` (or to a virtual MCU with the optional `mmu-fallback` profile)
- **Firmware target**: STM32F103, 28KiB bootloader, USART1 (PA10/PA9) + USART2
- **Bed mesh**: 5×5 bicubic, min (30,30) max (190,190)
- **Input shaper** (calibrated): X=MZV@49.6 Hz, Y=MZV@38.4 Hz
- **PID** (calibrated): extruder kp=20.070 ki=2.193 kd=45.909; bed kp=62.105 ki=0.519 kd=1856.165
- **Pressure advance**: 0.08
- **Firmware retraction**: 0.5 mm at 40 mm/s

## Plugins & Integrations

| Plugin | Purpose | Mount path |
|---|---|---|
| [Shake&Tune](https://github.com/Frix-x/klippain-shaketune) | Resonance analysis | built into Klipper image |
| [KlipperMaintenance](https://github.com/3DCoded/KlipperMaintenance) | Maintenance tracking | `./KlipperMaintenance/maintain.py` |
| [Chopper Resonance Tuner](https://github.com/MRX8024/chopper-resonance-tuner) | TMC chopper tuning | `./chopper-resonance-tuner/` |
| [Moonraker Timelapse](https://github.com/mainsail-crew/moonraker-timelapse) | Print timelapses | `./moonraker-timelapse/component/timelapse.py` |

## Docker Volumes & Paths

| Host path | Container path | Service |
|---|---|---|
| `./config` | `/opt/printer_data/config` | klipper |
| `./config` | `/opt/printer_data/config` | moonraker |
| `./gcodes` | `/opt/printer_data/gcodes` | klipper, moonraker |
| `./moonraker/database` | `/opt/printer_data/database` | moonraker |
| `./moonraker/logs` | `/opt/printer_data/logs` | moonraker |
| `./config/klipper_connect.conf` | `/data/config/klipper_connect.conf` | klipper-connect |
| `./klipper-connect` | `/data/klipper_connect` | klipper-connect |
| `./gcodes` | `/data/gcodes` | klipper-connect |
| `./textfile` | `/textfile` (ro) | node-exporter |
| `./KlipperMaintenance/maintain.py` | `/home/klipper/klipper/klippy/extras/maintain.py` | klipper |
| `./chopper-resonance-tuner/` | `/home/klipper/chopper-resonance-tuner` (and `gcode_shell_command.py` into `klippy/extras`) | klipper |
| `./moonraker-timelapse/component/timelapse.py` | `/opt/moonraker/moonraker/components/timelapse.py` | moonraker |
| `${MMU_LINK_DIR:-./serial-links}` (a host path, or the `mmu-links` tmpfs volume) | `/run/klipper` (ro in klipper, rw in the sidecars) | klipper, mmu-fallback, mmu-virtual (`mmu-fallback` profile) |
| `./scripts/klipper-wait-mmu.sh` | `/usr/local/bin/klipper-wait-mmu.sh` (ro; first step of klipper's `command`) | klipper |
| `/dev` | `/dev` (ro in mmu-fallback) | klipper, mmu-fallback, mmu-virtual (the last two are `mmu-fallback` profile only) |

## Coding Conventions

- **Config files** use Klipper `.cfg` syntax (INI-like). Section headers are `[section_name]`, G-code macros use Jinja2 templating (`{% %}`, `{{ }}`).
- **Shell scripts** use `bash` with `set -e`. Keep them idempotent. The exception is a script that runs inside a container, such as `scripts/klipper-wait-mmu.sh`: it is POSIX `sh` (dash), so no bash-only syntax (`[[ ]]`, arrays).
- **Docker**: Always use `docker compose` (v2 plugin syntax), not `docker-compose`.
- **No secrets** should be committed. Credentials live in gitignored files (`config/moonraker.secrets`, `config/klipper_connect.conf`). USB serial paths and LAN addresses are literal values in `config/`, not secrets.
- When editing `printer.cfg`, never modify the `#*# <--- SAVE_CONFIG --->` block — Klipper manages it automatically.
- `printer.cfg` globs `macros/*.cfg` and `helpers/*.cfg`, so a new top-level file there loads without an include. Files in a subdirectory (such as `macros/sp_mmu/`) are included explicitly by their parent file.

## Common Tasks

### Rebuild and restart all services
```bash
sudo bash setup_services.sh
```

### Build firmware
```bash
sudo bash build_firmware.sh
# Output: klipper/out/klipper_<timestamp>.bin — copy to SD card to flash
```

### Restart a single service
```bash
docker compose restart klipper
```

### View Klipper logs
```bash
docker compose logs -f klipper
```

### Apply config changes (no rebuild needed)
Klipper picks up `.cfg` changes on `FIRMWARE_RESTART` or via Mainsail → "Save & Restart".
