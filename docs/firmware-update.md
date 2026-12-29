# Updating the MCU firmware from the Pi

Flashes the main board (STM32F103, serial) and the Pico MMU (EBB42, STM32G0B1, USB) from
the Klipper commit the host image uses, with nobody at the printer. Background: #140.

Nothing here heats, homes or moves an axis. It does switch the printer on and off, and
it switches the Pi's USB root port off for 30 s, which disconnects the MMU and the printer.

> **The Pi cannot power-cycle the MMU.** On 2026-12-29 it kept its uptime (48 h) with its USB
> port, the whole hub and the root port switched off, and with the printer off. Switching USB off
> only makes the Pi enumerate it again. If the MMU hangs, someone has to press its RESET.

## Before a run

- Printer idle, job queue empty, MMU plugged in, and the `mmu-fallback` profile enabled (`docs/virtual-mmu.md`).
- No pending `shutdown_after_save` flag: it would switch the printer off in the middle of a run.
- A FAT32 SD card in the **main board** slot, **without any `.bin` in its root**
  (`--card-checked` says you looked; one the board already flashed is harmless, but hard to tell apart).

> **The bootloader flashes any `.bin` whose name differs from the last one, at every
> power-on.** On 2026-12-29 a forgotten `klipperender.bin` replaced the running firmware
> with a build from 2024 as soon as the printer was switched on. Take a used card out, or
> clean it, before switching the printer on.

## Run it

Off the Pi (it has no internet access and 1 GB of RAM):

```bash
docker build -f Dockerfile-firmware --output type=local,dest=fw-bundle .
tar cz fw-bundle firmware | ssh printer 'mkdir -p ~/fw-update && tar xz -m -C ~/fw-update'
```

On the Pi, detached, so that losing the connection does not interrupt a write:

```bash
cd ~/fw-update
IMAGE=$(docker inspect klipper --format '{{.Config.Image}}')
setsid nohup python3 firmware/flash_mcus.py preflight mmu stability mainboard final \
  --card-checked --image "$IMAGE" > out.log 2>&1 < /dev/null &
tail -F out.log
```

| Phase | What it does | Passes when |
|---|---|---|
| `preflight` | Checks the bundle, saves the MMU memory file, stops Klipper, switches USB off and on | The MMU is on the bus afterwards |
| `mmu` | DFU over USB, two reads of the old firmware, write, verify | The MMU reports the new version. If not, the run writes the backup back once and stops |
| `stability` | 20 printer power-ons, counting USB errors | At least one power-on is good, and the MMU comes back after any loss. The count is a result to read |
| `mainboard` | Saves and removes the card's `.bin` files, uploads, power cycle, 60 s wait | The board reports the new version |
| `final` | 5 more power-ons, versions, temperatures, warnings | Both versions match the bundle and all 5 are good |

Each phase can be run on its own. A failed gate ends the run with the printer off and the
containers started, with one exception: if a partial `.bin` may be on the card, the printer
stays **on** and must not be power-cycled (see "Main board" below). Backups, the log and the card's files are in `~/fw-update/out`.

## If something goes wrong

First look at the last lines of `~/fw-update/out/run.log`. Do not repeat a phase blindly.

### The run stopped, both boards answer

Nothing to recover: the stack runs with old or mixed firmware, which Klipper supports.
Fix the cause and run the failed phase again.

### The MMU or the main board is not on the bus

After `device descriptor read/64, error -71` the MMU is still running: on 2026-12-29 its uptime
showed no hang, and the new firmware did not prevent the fault. The main board's
CH340 got the same error on another port, so the fault is on the Pi's side of the bus.

| Switched off for 30 s | MMU | Main board |
|---|---|---|
| Its own port | not recovered | - |
| Hub `1-1`, all ports | recovered, 3 of 3 | not recovered, 1 of 1 |
| Root port (`uhubctl -l 1 -p 1`) | not tried on this fault | recovered, 1 of 1 |

The run uses the root port, which resets everything below it.

1. From the Pi, with the printer off, run `firmware/flash_mcus.py preflight --image "$IMAGE"`: it
   switches the root port off and on. Then `lsusb`.
2. `1d50:614e` is Klipper: fine. `0483:df11` is DFU: run the `mmu` phase again. An
   interrupted write ends here, because page 0 is written last.
3. Neither: at the printer, hold **BOOT**, tap **RESET**, release **BOOT**. It must show as
   `0483:df11`. Then run the `mmu` phase again.

To put the old firmware back: `firmware/flash_mcus.py restore-mmu --image "$IMAGE"`. It writes
back `out/mmu-backup.bin`, which the first `mmu` run saves and later ones never overwrite.

Meanwhile the printer still prints in one colour with the virtual MMU
(`docs/virtual-mmu.md`), if the filament path does not need the MMU motor.

### Main board

The bootloader is never written, so an SD card can always bring the board back.

- **It answers with the old version:** the bootloader ignored the file. Run
  `firmware/flash_mcus.py mainboard --card-checked --image "$IMAGE"` again.
- **It does not answer:** switch the printer off, put the card in a computer (FAT32, 4096-byte
  clusters), delete every `.bin`, copy **one** of these under a name never used before, put it
  back in the main board slot, switch on and wait 60 s without touching the power:
  1. `fw-bundle/main/klipper.bin`, the new firmware.
  2. `fw-bundle/main-rollback/klipper.bin`, the commit it ran before
     (`cecc1bba`) built with the current config: not byte for byte the old firmware.
  3. The `.bin` saved in `out/card/`. The 2024 `klipperender.bin` is known to boot on this board.
- **"a partial .bin may be on the card":** do **not** switch the printer off or on with the card
  in. Take the card out first; the firmware in the board is intact.

### Doing it automatically

`firmware/usb_recover.py` does the root port switch when a board is missing and the kernel
gave up on it. It restarts containers by itself, so install it only with the owner's approval, in the crontab of a user in the `docker` and `adm` groups on the Pi:

```
* * * * * python3 $HOME/klipper_ender3_v3_se/firmware/usb_recover.py >> $HOME/fw-update/usb_recover.log 2>&1
```

It needs `~/fw-update/fw-bundle` (see "Run it"). It stops `klipper` and `mmu-fallback`, switches
the port and starts them again. It never switches the printer. It tries once per failure and at
most 3 times an hour.

It does nothing while any of these is true:

- a job is queued, a heater has a target, or a print is running or paused;
- the printer is on and the print state is not `standby` (a finished, cancelled or failed print
  may still have its automatic power-off pending), or the hotend is above 50 C;
- the print state cannot be read although Klippy is not down;
- `klipper` is stopped, or the default route goes through USB (Ethernet on a Pi 3B+);
- `flash_mcus.py` is running (they share `out/lock`; it exits without a message).

With Klippy down (`startup`, `error`, `shutdown` or `disconnected`) there is no print state to read, and it does act: that is
how an MMU missing at start looks. `--force` skips the detection, not these checks or the limit.
If a run dies half way, the next one switches the port on and starts the containers.

### The Pi hangs or reboots

The watchdog restarts it within about 15 s. The run does not continue, and Docker does not start
containers that the run had stopped: check the log, then `docker start mmu-fallback klipper`. An MMU write that was cut shows up in DFU, see above.

### Klipper does not reach `ready`

`docker logs --since 5m klipper | grep -v Stats | tail -40`. If it names the MMU, use the MMU
section; if it names `mcu`, the main board one. The configuration is not changed by a run.
