---
name: printer-ops
description: Use when asked to check, restart, diagnose, or send G-code to the live Ender 3 V3 SE running from this repo's Docker stack (Klipper + Moonraker behind Traefik). Covers reading state, FIRMWARE_RESTART, sending G-code, reading logs, and the safety rules for a real machine. Also covers updating the MCU firmware. Trigger on "flash the MCU", "update the MMU firmware", "restart klipper", "send G28", "why did it shut down", "check the printer", "home it", "FIRMWARE_RESTART".
---

# Operating the live printer

The Pi that runs this repo's stack is wired to the real printer. Anything you send moves metal or heats a nozzle. Everything below goes through Moonraker's HTTP API (Traefik forwards `/printer`, `/server`, `/api`, `/machine`, `/access`, `/websocket` on port 80). Moonraker is **not** published on 7125 on the host.

## Safety rules (read first)

1. Only run G-code the user asked for. Do not heat, home, move, extrude or drive the MMU on your own initiative. Reading state, `QUERY_PROBE`, `M115`, and `FIRMWARE_RESTART` of an idle printer are fine only after the user has said restarts are allowed in this session.
2. Before anything that restarts or moves: read `print_stats.state`. If it is `printing` or `paused`, stop and ask. Also check hotend and bed temperatures.
3. The user may be at the printer. Prefer small, reversible steps. After a failure, do not retry in a loop: diagnose first (see below).
4. Never edit the `SAVE_CONFIG` block of `printer.cfg`. Config changes go through a branch/PR; the live checkout is a deployment target.
5. Do not run heavy work (Docker builds, firmware compiles) on this Pi while Klipper is connected. The 1 GB Pi starves the USB serial link and Klipper shuts down with `Lost communication with MCU` or `Timer too close`. Stop Klipper first (`docker stop klipper`).

## Read state

```bash
# Klippy state and message (ready | startup | error | shutdown)
curl -s http://localhost/printer/info | python3 -I -c "import sys,json; r=json.load(sys.stdin)['result']; print(r['state'], '|', r['state_message'][:600])"

# Print state, temperatures, homed axes, position
curl -s 'http://localhost/printer/objects/query?print_stats&webhooks&toolhead&extruder&heater_bed' |
  python3 -I -c "import sys,json; d=json.load(sys.stdin)['result']['status']; print(d['print_stats']['state'], d['webhooks']['state'], round(d['extruder']['temperature']), round(d['heater_bed']['temperature']), repr(d['toolhead']['homed_axes']), d['toolhead']['position'][:3])"

# Config warnings (deprecations etc.)
curl -s 'http://localhost/printer/objects/query?configfile' | python3 -I -c "import sys,json; print(json.load(sys.stdin)['result']['status']['configfile'].get('warnings'))"

# MMU memory (loaded lane) lives INSIDE the klipper container, not on a volume
docker exec klipper cat /home/klipper/printer_data/sp_mmu_data.cfg
```

`printer.cfg` values that Klipper owns are visible under `configfile.settings` (for example `settings.bltouch.z_offset`, `settings.maintain.interval`).

## Send G-code

```bash
# One command. It returns when Klipper finishes it, so long moves (G28) need a long --max-time.
curl -s -X POST --max-time 170 'http://localhost/printer/gcode/script' --data-urlencode 'script=G28'

# Responses/errors printed by Klipper are in the G-code store (filter the noisy maintenance lines):
curl -s 'http://localhost/server/gcode_store?count=20' | python3 -I -c "
import sys,json
for m in json.load(sys.stdin)['result']['gcode_store']:
    if 'Maintenance' not in m['message']: print(m['type'][:7], '|', m['message'][:300])"
```

The HTTP reply to `gcode/script` is `{"result": "ok"}` or `{"error": {"message": ...}}` (for example `Probe triggered prior to movement`). Use `--data-urlencode` for scripts with spaces or `=`.

Safe read-only/diagnostic commands: `QUERY_PROBE`, `M115`, `MAINTAIN_STATUS`, `SP_*` status macros.

Not read-only: `BLTOUCH_DEBUG COMMAND=pin_up|pin_down|reset|touch_mode` moves the probe pin. Check that the nozzle and bed are clear first, and never run it during a rescue without checking.

## Restart

Before any restart (`firmware_restart`, `FIRMWARE_RESTART`, `SAVE_CONFIG`, `docker restart klipper`), check the job queue. `[job_queue] load_on_startup: True` starts the next queued job on every Klippy `ready`, so a restart with jobs queued starts a print:

```bash
curl -s http://localhost/server/job_queue/status | python3 -I -c "import sys,json; r=json.load(sys.stdin)['result']; print(r['queue_state'], [j['filename'] for j in r['queued_jobs']])"
```

If it lists jobs, stop and ask the user (or have them empty the queue) before restarting.

```bash
curl -s -X POST --max-time 20 http://localhost/printer/firmware_restart   # = FIRMWARE_RESTART; also reloads printer.cfg
```

Wait for the state to *change*. Polling right away reads the old `shutdown` state. Poll until `ready` (or `error`):

```bash
for i in $(seq 1 45); do s=$(curl -s --max-time 3 http://localhost/printer/info | python3 -I -c "import sys,json; print(json.load(sys.stdin)['result']['state'])" 2>/dev/null); [ "$s" = ready ] && break; sleep 3; done; echo "$s"
```

Gotchas learned on this printer:

- After an MCU `shutdown`, the MCU stays shut down until reset. A freshly started Klippy then reports `error: Can not update MCU 'mcu' config as it is shutdown`. That is expected; send `firmware_restart`.
- If `gcode/script` and `firmware_restart` hang (Moonraker logs `Request 'gcode/script' pending: N seconds`), Klippy is stuck on an earlier request. `docker restart klipper` (the container filesystem, including the MMU memory file, is preserved), wait for `error`, then `firmware_restart`.
- Recreating the container (`docker compose up --force-recreate`) loses `sp_mmu_data.cfg`. Copy it out with `docker cp` first and back in before starting.
- The live stack uses prebuilt images tagged in `docker-compose.yaml`; a local override (`docker-compose.override.yaml`) can point `klipper` at a locally built image.

## Power plug and power-on from the queue

The Home Assistant plug (`[power printer]`, device `printer`) powers the Ender's MCU. The Pico MMU is powered separately and stays on. With the plug off, Klippy is in `shutdown`/`error`.

```bash
curl -s http://localhost/machine/device_power/devices                       # status on/off
curl -s -X POST 'http://localhost/machine/device_power/off?printer'          # cuts power to the printer MCU
```

Only switch the plug off when `print_stats.state` is not `printing`/`paused` and both heater targets are 0. Never switch it on or off for a reason other than a test the user asked for.

How a print reaches a powered-off printer (`config/moonraker.conf`): a queued job (Mainsail "Add to queue", or "Upload and print" from a slicer, via `queue_gcode_uploads`) switches the plug on, Moonraker sends `FIRMWARE_RESTART` 12 s later (`restart_delay`, a fixed timer) and `[job_queue] load_on_startup` starts the job when Klippy is `ready`. A direct "Print" in Mainsail does not go through the queue and does not power the printer on. A Start from Prusa Connect follows the same path while the printer is off: the `klipper-connect` bridge queues the file instead of rejecting it (local patch in `patches/klipper-connect/`, in the image pinned in `docker-compose.yaml`; only when that profile runs). The verified flow and its limits are in `docs/prusa-connect.md`, "Starting a print with the printer powered off". While the printer is on, a Connect start is unchanged.

Safe end-to-end test (used on 2026-11-05: upload at t=0, plug on t≈3 s, `FIRMWARE_RESTART` t≈12 s, `ready` and `printing` t≈18 s, `complete` t≈21 s, one restart only): with the printer idle, cold and the queue empty, switch the plug off, then upload an inert file with the slicer's call and watch `/printer/info`, the plug status, `/server/job_queue/status` and `print_stats`:

```bash
printf 'M117 power-on queue test\nG4 P2000\nM117 test done\n' > "$TMPDIR/poweron_test.gcode"   # no heating, no motion
curl -s -F "file=@$TMPDIR/poweron_test.gcode" -F "print=true" http://localhost/server/files/upload   # expect "print_queued": true
curl -s -X DELETE http://localhost/server/files/gcodes/poweron_test.gcode                        # clean up afterwards
```

The file has no `START_PRINT`, so it exercises the power-on chain only, not heating, homing or the MMU.

## Updating the MCU firmware

Both physical MCUs can be flashed from the Pi, unattended: follow `docs/firmware-update.md`. It needs the owner's approval. Before the first power-on, have the owner confirm that the SD card in the main board has no `.bin`: the bootloader flashes any it has not seen, at **every** power-on, including one done only to read the card. The Pi cannot power-cycle the MMU, so if it hangs, someone has to press its RESET.

## A board missing from USB

Once its crontab line is installed (it is not by any setup script), `firmware/usb_recover.py` restarts Klipper after switching the USB root port off and on, only while idle. Check `~/fw-update/usb_recover.log` before diagnosing an unexpected Klipper restart. See "Doing it automatically" in `docs/firmware-update.md`.

## Logs and diagnosis

```bash
docker logs --since 10m --timestamps klipper 2>&1 | grep -v 'Stats ' | tail -60   # Klippy log (stdout)
docker logs --since 10m moonraker 2>&1 | tail -30
vcgencmd get_throttled; vcgencmd measure_temp; uptime; free -m    # host health
```

- `Timer too close` / `Lost communication with MCU`: look for `Reactor ... busy for` lines just before it (something blocked Klippy's main loop) and for host load/swap/thermal throttling (`get_throttled` bit `0x8` = soft temperature limit, `0x1`/`0x10000` = under-voltage).
- The KlipperMaintenance timer does blocking HTTP calls to Moonraker inside the reactor; it is disabled (`[maintain] interval: 0`) because it stalled G28.
- Kernel time to wall clock: `dmesg` times are seconds since boot; convert with `/proc/uptime`.
- `Probe triggered prior to movement` during G28: the CR Touch is latched in an alarm (LED blinks red after `pin_down`). It happened after a `Timer too close` shutdown in the middle of a probing move, and `FIRMWARE_RESTART` plus `BLTOUCH_DEBUG COMMAND=reset` did not clear it; a full power-off/on at the printer switch did. Test with `reset`, `pin_down`, `touch_mode`, `QUERY_PROBE` (healthy = `open`). `pin_down` then `QUERY_PROBE` alone reads `TRIGGERED` on this probe even when healthy, so it is not a valid test. See `docs/klipper-mmu-upgrade.md`.
- `ch341-uart ... urb stopped: -32` in the kernel log is a USB serial read stall. The symptom and the diagnosis are established; its root cause is UNKNOWN. See [the 2026-11-07 incident](../../../docs/print-rescue-incident-2026-11-07.md).
- Pass UTC with a `Z` suffix to `docker logs --since/--until`; without it the times are local.
- After an errored, timed-out or cancelled command, re-read the position, homed axes and probe state before the next move ([docs/print-rescue.md](../../../docs/print-rescue.md)).
- Homing rules around a part, and the resume procedure after a shutdown: [docs/print-rescue.md](../../../docs/print-rescue.md).

## Rollback

During the 2026-10 upgrade a `rollback.sh` was kept in a backup directory next to the repo (outside it, not versioned). It restores the previous image and the `main` config, and refuses to run during a print. Reuse the same pattern for future upgrades: tag the running image, back up the config and `sp_mmu_data.cfg`, and keep a script that undoes the switch.

## Host tool quirks (Claude Code)

- Broad Docker filters such as `docker ps --filter ancestor=ubuntu:22.04` also match the Klipper and Moonraker containers (their images derive from it). Address containers by exact ID or name.
- Edits to the shared checkout require a worktree; commit there, push, then fast-forward the live checkout (`git pull --ff-only`).
