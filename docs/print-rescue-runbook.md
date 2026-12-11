# Print rescue runbook: resume a stopped print in one pass, without AI

> **Owner decision 2026-12-07: use it, one command.** `rescue_now.py` (below) runs the whole procedure after a stop. The head box is
> still owner-stated, so it runs with `--allow-unverified` and **25 mm** on every side (the largest margin that still leaves a probe spot
> on this bed for a part the size of the 2026-11-08 vase; 30 mm leaves none). Validated live on 2026-12-07: a 50-layer calibration cube
> stopped with `M112` 35 % in, rescued through the power cycle, the probe spot and a full resume (see "Live test 2026-12-07" below).
> Still open before it can be called finished: handoff findings 1 (a safety review of `rescue_run.py`) and 4 (the second job builder),
> which `rescue_now.py` does not use; the head dimensions measured with calipers; and the CR Touch alarm path, which the 2026-12-07 test
> did not hit.

Status: **prototype, validated live three times** (2026-11-08 twice by hand, 2026-12-07 end-to-end by a script). It moves the machine. Read
[print-rescue.md](print-rescue.md) for the design, the refusal catalogue (R01-R22) and the known issues; this file is the
procedure with every number and where it came from. Placeholders: `<host>` is the Moonraker host, `<alias>` an ssh alias,
`<dir>` a scratch directory outside the repo (captures contain host data and must not be committed).

**Rules that hold for every step**

1. Someone stands at the printer with a finger on the emergency stop for the whole run. The scripts never replace that.
2. Nothing is restarted or power-cycled before the evidence is captured (step 1).
3. **Heat the bed first** and hold it (`M140 S<bed>` and `SET_IDLE_TIMEOUT TIMEOUT=14400`) as soon as Klippy answers: a part left on a
   cooling bed detaches (the vase did, 2026-11-07).
4. The nozzle is never lowered toward the part with an unmeasured guess: Z comes from a probe at a bare-bed spot, and the head box
   comes from the profile.
5. The CR Touch rules in "CR Touch" below are not optional.

## 0. What you need

| Item | Value on this printer | Source |
|---|---|---|
| Machine | Ender 3 V3 SE, Klipper fork, CR Touch (BLTouch mode), Moonraker + Mainsail | repo |
| Probe offsets from the nozzle | x -23, y -14.5 | `printer.cfg` `[bltouch]` |
| `z_offset` (nozzle height above the bed at the probe trigger) | 2.96 mm (the live value is compared with the profile before moving: R14) | `printer.cfg` SAVE_CONFIG block |
| Axis limits | X -6..230, Y -14..230, Z max 250; `z_min` for probing -3 | `printer.cfg` |
| Bed / nozzle temperatures | the file's own `M140`/`M104` (60 / 220 for the vase), NOT `START_PRINT`'s first-layer 65 / 230 | the G-code |
| Probe spot used | nozzle **X134 Y215** (probe point X111 Y200.5), bare bed, outside the part's bed-mesh area | used live, 2026-11-07 and 2026-11-08 |
| Hot dwell limit over the part | 30 s | profile `thermal.max_hot_dwell_over_part_s` |
| Probe speed | 5 mm/s | profile `probe.rescue_probe_speed` |

### Head footprint (distances from the nozzle tip) - OWNER-STATED, NOT MEASURED WITH CALIPERS

| Direction | mm | Note |
|---|---|---|
| Left (-X) | 70 | cooling fan |
| Right (+X) | 100 | with the cutter lever extended |
| Back (+Y) | 65 | counting the X crossbar (about 30 to the carriage) |
| Front (-Y) | 50 | |
| Lowest point | nozzle level | worst case |
| CR Touch pin deployed | extends `z_offset` (2.96) below the nozzle tip | derived: the nozzle is 2.96 above the bed when the pin triggers |

These live in `print-rescue/profiles/creality-ender3-v3-se.json` (`head_footprint`, source `user`). While they are not measured the planner
refuses motion (R13) and `rescue_run.py` refuses unless `--allow-unverified` is passed; it then adds `--margin` (default 10 mm) on every
side. **Measure them with calipers (left, right with and without the lever, back, front, lowest point of the fan duct vs the nozzle tip)
and enter them as `source: measured` with `method` and `measured_on`; that removes the flag.** A first live attempt with the placeholder
box (+-25/+-20) put the fan on the part: never run on the placeholder.

### Part geometry - computed, not drawn

`rescue_job.py` takes the part box from every extrusion (`G1` with X/Y and positive `E`) of the G-code up to the resume line. For the
2026-11-08 vase: X 71.07-148.93, Y 71.07-148.93 over all layers (a ring of radius 34.9-37.5 around X110 Y110 at the stop height), top at
the current layer Z. Never check a gap or a paper test over a point that is not on a printed bead (the vase is hollow inside).

## 1. Capture the evidence (before any restart)

Docker logs rotate (5 MB x 2: about an hour). Do this first, from any machine that can reach the printer:

```bash
mkdir -p <dir>/capture && cd <dir>/capture
ssh <alias> 'docker logs klipper 2>&1'    > klippy.log
ssh <alias> 'docker logs moonraker 2>&1'  > moonraker.log
ssh <alias> 'journalctl -k --no-pager'    > kernel.log        # volatile across a Pi reboot
curl -s http://<host>/printer/info                          > info.json
curl -s 'http://<host>/printer/objects/query?print_stats&virtual_sdcard&toolhead&heater_bed&extruder' > objects.json
curl -s http://<host>/server/job_queue/status               > queue.json
curl -s 'http://<host>/server/history/list?limit=3'         > history.json
```

Pause or empty the Moonraker job queue (`POST /server/job_queue/pause`) so nothing starts on restart. Keep a kernel stream running for
the next print: `ssh <alias> 'journalctl -k -f --no-pager' >> <dir>/kernel-stream.log &` (a Pi reboot kills it; relaunch it).

## 2. Bring the machine back

| What you see | Cause | Do |
|---|---|---|
| Klippy `shutdown`, `Lost communication with MCU 'mcu'` | the `-32` stall (probably the old USB cables, not proven; see [the incident's Resolution](print-rescue-incident-2026-11-07.md#resolution-issue-124)) | `SET_IDLE_TIMEOUT TIMEOUT=14400` and `M140 S<bed>` if it answers; otherwise power-cycle the printer (Moonraker device `printer` off >= 25 s, on) |
| After a Pi reboot Klippy says `Include file '/run/klipper/mmu_temp.cfg' does not exist` | boot race: Klippy starts before `mmu-fallback` writes it | `POST /printer/restart` |
| `Can not update MCU 'PICO_MMU' config as it is shutdown` | the MMU Pico stays powered by the Pi and keeps its shutdown | `POST /printer/firmware_restart` (about 60 s to `ready`) |
| Pi and board down, then back on their own | mains power cut (the log just ends, no `shutdown` line) | as above, then use `--exit-pos` in step 3 |
| The Moonraker `printer` device reads `off` and its status query errors | the plug is a Home Assistant switch; the query fails when HA/DNS is down | trust it only after the query succeeds |

No `sudo` on the Pi for the ssh user: reboot the Pi with `POST /machine/reboot`.

## 3. Build the job and the resume file

`print-rescue/rescue_job.py` reads the ORIGINAL G-code and the Klippy log of the stop. The log contains the host's exact state at a
`Lost communication` shutdown: `gcode state: ... last_position=[x, y, z, e]`, `Virtual sdcard (N)`, `Upcoming (M)`,
`Exiting SD card print (position P)`. Byte `P` is the end of the last dispatched line.

```bash
python3 print-rescue/rescue_job.py \
  --gcode  <original>.gcode \
  --log    <dir>/capture/klippy.log \
  --exit-file <file that was printing>.gcode \      # omit if it was the original; give the resume file if you resumed before
  --polls  <dir>/poll.csv  \                        # or: --rate-bps <bytes/s>
  --overlap-s 3 \
  --out-dir <dir>/job --resume-name resume_<name>.gcode
```

* **Power cut:** the log has no exit line. Use `--exit-pos <file_position>` from the last Moonraker poll (`poll.csv` column `file_pos`, or
  `virtual_sdcard.file_position`), and add the bytes the file advanced between that poll and the cut (rate x seconds).
* **Overlap:** the MCU keeps running its queue after the link dies, so the physical stop is at or before the dispatched end by at most
  Klipper's lookahead (about 2 s of print time). Bytes are not seconds (the vase's file rate varied 516-5317 B/s), so the overlap is a
  bounded margin: `overlap_s x measured rate` bytes. The default 3 s equals `stop_estimation.max_overlap_s`. The rate depends on the
  window used: the tool uses the last 100 s of `printing` polls. **For incident 6 the run used `--rate-bps 1543`, which gives resume line
  810522 and a file byte-identical to the one that printed; the default window (1843 B/s) would have chosen line 810482.**
* The resume line is always a plain extrusion `G1 X.. Y.. E<positive>` (never a wipe retraction), so the nozzle restarts mid-bead on
  printed material with the filament at its nominal position. The park point is the position after the previous G0/G1 move (X and Y tracked separately, so a G0 travel counts).
* The resume file keeps the slicer header and thumbnails, then a state-only preamble: `CANCEL_PRINTER_SHUTDOWN`, `M117`, `G90 G21 M83`,
  `EXCLUDE_OBJECT_DEFINE`, pressure advance, velocity limit, `M106`, `M140`/`M104` from the file, `G92 E0`, `EXCLUDE_OBJECT_START`, `G17`,
  the last feed rate, `SET_PRINT_STATS_INFO TOTAL_LAYER/CURRENT_LAYER` (and one per later layer). No motion, heating, mesh or probe.
  Moonraker then reads slicer, layer count and thumbnails from it (checked: `OrcaSlicer`, 500 layers, 2 thumbnails); the estimated time
  still shows the full job.

Read `job/job.json` before going on: `stop.exit_line_text` must be the line you expect (a travel after a wipe, or a bead), `resume.text`
a bead, `part` the box you expect, `temps` the file's temperatures. Upload without starting:

```bash
curl -X POST http://<host>/server/files/upload -F file=@<dir>/job/resume_<name>.gcode -F print=false
```

## 4. Run the rescue (finger on the emergency stop)

### One command: `rescue_now.py`

```bash
python3 print-rescue/rescue_now.py --host <host> --ssh <alias> [--wait-request] [--dry-run-only] [--margin 25]
```

It does steps 1-3 of this runbook in order and stops at the first failure: capture the evidence (Klippy, Moonraker and kernel logs over
ssh) and pause the job queue only if something is queued; tie the stop to the last history job and download the G-code that printed (size
and mtime must match the history); build `job.json` + the resume file; bring Klippy back to `ready`, **asking before every power cycle or
restart**; hold the bed hot (`SET_IDLE_TIMEOUT`, `M140`); upload the resume file without starting it; pick a probe spot (the first candidate
the runner's own guard accepts with the margin); wait for the bed; run `rescue_run.py --dry-run`; then ask for the phrase
`I AM AT THE PRINTER` and run it live.
With `--wait-request` it captures the evidence and brings Klippy back to ready first, then waits (30 min by default) for the
`RESCUE_REQUEST` button in Mainsail and only then builds and runs: the press is the trigger, and the typed phrase is still the gate.
With `--confirm-console` the gate is typed in the **Mainsail console** instead of the terminal:
`RESCUE_CONFIRM PHRASE="I AM AT THE PRINTER"`. The double quotes are not optional: Klipper parses every non-traditional macro as
`KEY=VALUE` pairs and rejects a bare phrase with `Malformed command` before the macro runs. The macro records a confirmation only when
the `PHRASE` value matches (case-insensitive, surrounding spaces ignored); a wrong phrase, a bare `RESCUE_CONFIRM` or a tap on a
button records nothing. Validated on the Ender 3 V3 SE on 2026-12-07 through the same Moonraker endpoint Mainsail uses.

### No terminal at all: the cron trigger

`rescue_trigger.py` runs from cron on the printer host (see [print-rescue-worker.md](print-rescue-worker.md)) and starts
`rescue_now.py --local --confirm-console` when the button was pressed. `--local` reads the logs and the kernel journal on that
host instead of over ssh. With stdin closed (cron) an interactive yes/no cannot be asked: the run stops and repeats the question in
the Mainsail console, so nothing moves without the person. A **mains cut** writes no exit line, and neither does an **emergency stop**
(`M112` or the webhook stop behind Mainsail's emergency button): in both cases the run stops asking for `--exit-pos` in the ticket (one
terminal command). An **MCU-lost shutdown** does write the exit line, so the console alone is enough for the stop this feature is built for.
Everything goes to a run directory (`~/print-rescue-runs/<date-time>`), including `ticket.md`, ready to paste into an issue: review it
before posting, because the repository is public and the evidence is not.

Both macros start their counter at 0 and a Klipper restart sets it back. The trigger treats a counter at 0 as "nobody pressed" and the
confirmation gate treats a counter that went backwards as a reset, never as a typed phrase: after a Firmware Restart you press
`RESCUE_REQUEST` (or type the phrase) again. Do not run a rescue from a terminal while the cron trigger is installed: the press would start
both. Remove the cron line (or wait for the run to finish) before using the terminal path.

Exit codes: 0 the print was started (or the dry run passed with `--dry-run-only`), 2 stopped or refused before or instead of the live run,
130 interrupted. `--rate-bps` overrides the file rate (the default is this job's average from the history, which is good enough for the
overlap: the live test took 351 B/s and resumed on the expected bead). It needs `python3` and ssh access to the printer host; nothing else.

### Damaged Docker log after a power cut

A mains cut can leave NUL bytes in Docker's json log of the `klipper` container. `docker logs` then stops there without an error, for
`--since` and for large `--tail` values, even though Klipper keeps writing. `rescue_now.py` only trusts a read whose last line is recent
and otherwise reads from the end with a smaller `--tail`. By hand, check the timestamp of the last line before you trust an exit position.

### Cold bed (why the order matters)

A part sticks to a hot bed. A rescue after a long stop finds it cold, and a cold bed plus a nozzle that has been sitting on the part is the
combination that detaches it (the 2026-11-07 vase; a cable clip let go on its own on 2026-12-08 while the bed cooled). `rescue_now.py`
keeps the order: no motion until the bed is back at the file's temperature, and the slow release lift below. A stop older than 15 min with
the bed under 40 C at capture is written to the run log and the ticket as a note, not a question: **pressing `RESCUE_REQUEST` is taken as
"I looked at the part and it is still attached"** (owner, 2026-12-08), which is the same statement the terminal phrase makes. The stop age
comes from the Klippy exit line, or from the history's `end_time` when a power cut wrote no line.

### Release lift (first motion after the stop)

The nozzle may be stuck to the part. Before the full lift the runner warms the nozzle to **150 C**, waits 8 s, lifts **1 mm at 1 mm/s**
in relative mode, then switches the nozzle off again (`--release-heat 0` disables it). This phase is exempt from the 30 s hot-dwell rule
by design (the interface has to soften while the nozzle touches the part), but it is bounded: the heat-up gives up after 60 s and the
lift happens at whatever temperature was reached, and the dwell is 8 s. After the full lift the runner homes X/Y, moves to the bare-bed
probe spot and waits there until the nozzle is down to max(60 C, bed + 5 C), or 5 min at most, before the probe stroke: the stroke is
never made with a hot oozing nozzle. Validated live on 2026-12-07: the cube stayed on the bed.

### Low level: `rescue_run.py`

```bash
python3 print-rescue/rescue_run.py --host <host> \
  --profile print-rescue/profiles/creality-ender3-v3-se.json \
  --job <dir>/job/job.json --probe-spot 134,215 [--allow-unverified] [--dry-run]
```

Do a `--dry-run` first: it reads the printer and prints every command without sending any. What the live run does, in order:

1. **Preflight (stops on any failure):** profile motion-ready or `--allow-unverified`; Klippy `ready`; no print active; live `z_offset` equals
   the profile (R14); bed within 5 C of the job's bed temperature; job queue empty; probe spot clear of the part; park point inside the part
   box; resume file present on the printer.
2. `SET_IDLE_TIMEOUT 14400`, `M140`.
3. **Z reference.** Declare Z = the job's layer Z as a LOWER bound (`SET_KINEMATIC_POSITION Z=<z> SET_HOMED=z`, before any `G28`; the
   fork's `safe_z_home` would otherwise fake Z=0). A hand-lifted head makes the true Z higher, and the lower bound is the safe side in both
   directions. Lift in 10 mm relative steps to 120 (never past the Z maximum minus 5), `G28 X`, `G28 Y` (the bed moves, so the head is high),
   move to the probe spot.
4. **One `PROBE` stroke.** The stroke is bounded by declared Z minus -3. **If it ends without a trigger the run stops** (heater off,
   10 mm lift, manual intervention): a silent probe must never be driven further down. Check the probe pin. **The head is now low: do not rerun yet.** A rerun assumes the real head is at or above
   the layer Z (it homes X/Y after a lift counted from there), so first raise it back by hand to between the layer Z and about 5 mm above
   it. Higher than about 5.9 mm above the layer Z the stroke cannot reach the bed and the run stops again (on 2026-11-08 the head was
   about 11 mm up and the earlier repeating version needed a second stroke). On a trigger:
   `SET_KINEMATIC_POSITION Z=2.96`. If `PROBE` answers `Probe triggered prior to movement` or `Failed to verify BLTouch probe is raised`, the
   script powers the printer off >= 25 s, on, restarts Klippy as needed, then rebuilds the Z reference: it declares `z_offset` (2.96) as
   the lower bound, lifts by relative moves to the clearance height (part top + 5 mm, 86.6 for this part), homes X/Y and probes again.
   It refuses before cutting power if even the worst case (the head at `lift_z`, 120, plus the 10 mm abort lift) would reach
   within 5 mm of the Z maximum (250). **Precondition, not checked by the code:** the head was not lifted by hand more than
   about 30 mm before the run; Z is never read back, so a higher head can be driven into the top of the axis.
   **Untested on hardware:** see "Power-cycle lift" below; do not use it live before the owner's physical test.
   (2026-11-08: the first stroke of 123 mm had no trigger, the second triggered 5.14 mm later: the head had been lifted about 11 mm by hand.)
   **Release lift (2026-12-07):** after declaring the lower bound and before the lift, the runner warms the nozzle to 150 C, waits 8 s and
   lifts 1 mm at 1 mm/s, then switches it off (see "Release lift"). A part stuck to the nozzle comes away with that millimetre instead of
   with the first 10 mm step.
5. **Heat and purge at the probe spot** (bare bed, 10 mm up): `M104`, wait, 12 s soak, `M83`, extrude 10 mm, retract 2.5 mm.
6. Lift to Z 100 (the hot dwell clock starts at the next line), load the bed mesh (profile `bed_mesh_profile`), travel to the park point at
   Z 100: the guard allows it only because the lowest point of the head (Z 100) is above the part top plus 5 mm.
7. **Descent** to the layer Z: Z top+8.4 at 10 mm/s, top+3.0 at 5 mm/s, top at 1 mm/s; each Z is read back (tolerance 0.12 mm: the mesh shifts
   Z by about 0.04). Prime +2.5 mm (nominal filament, since the first resumed line is a bead).
8. Abort if the hot dwell exceeded the limit, else `POST /printer/print/start` of the resume file.

On any failure after the run has begun (the first command has been sent): `M104 S0` first, then a 10 mm lift (also when `M104`
fails: check the heater), with relative mode restored in a `finally`. Ctrl-C and SIGTERM do the same and then exit 130 or 143; a second Ctrl-C during the cleanup does not skip `M104 S0`. A
refusal in preflight sends nothing. The head-vs-part guard checks every XY move along its path (every
2 mm) against the head box (+ margin when unverified) whenever the lowest point of the head is below part top + 5 mm; the probe spot is
refused if the probe point or the head box touches the part (the front spot nozzle Y30 is refused because the crossbar would sweep over the
part).

## 5. Watch the print

```bash
python3 print-rescue/rescue_watch.py --host <host> --out <dir>/run --ssh <alias> --kernel-stream <dir>/kernel-stream.log
```

Polls every 10 s into `poll.csv`; on the first failure it writes `FAILURE.txt` plus the last 15 min of kernel log and the Klippy log.
Exit codes: 0 complete, 2 Klippy not ready / paused / error / position frozen 600 s, 3 cancelled, 4 Moonraker unreachable x4, **5 the Pi
rebooted** (a mains power cut looks like this: the log of the previous boot is gone unless the journal is persistent). New `urb stopped`
lines in the kernel stream are counted in `events.txt` without stopping.

## 6. After it starts

* Look at the join (the overlap deposits about 3 s of extra material over printed beads) and at the first beads: a bead that is too thin or
  squashed means the Z is off. Stop (Mainsail cancel or emergency stop) rather than let it run.
* The final Z has no paper test in the one-pass run. The probe reference was confirmed once against the part by paper (agreement 0.0 mm,
  2026-11-07); the join quality of the one-pass run was not inspected when this was written, and the gantry tilt between the probe spot and
  the part is not measured.
* Remove the purge blob left at the probe spot.

## Live test 2026-12-07 (end-to-end, `rescue_now.py`)

Owner asked for a real test on an empty printer with a camera on it. What was done, in order, on the Ender 3 V3 SE:

1. Printed `Cube_PLA_9m33s.gcode` (X/Y 96.4-123.6, 50 layers) and stopped it at 35 %, Z 5.39, with `POST /printer/emergency_stop`
   (`M112`): Klippy `shutdown`, Moonraker history `klippy_shutdown`, and the Klippy log held the exit line (`position 121827`).
2. `rescue_now.py` captured the evidence, built the job (rate 351 B/s from the history, resume line 4148, layer Z 5.4, part box as above),
   powered the printer off through Moonraker's power device and back on (70 s to `ready`), heated the bed, uploaded the resume file,
   found probe spot X134 Y215 with the 25 mm box, passed the dry run and ran live.
3. Result: `STARTED` 2 min after the phrase, nozzle hot over the part 24 s (limit 30 s), the cube printed to the end from the resumed
   line. The 1 mm release lift did not pull the part off; the camera showed it still on the bed afterwards.

Two real defects came out of it and are fixed: `ssh` inherited stdin and consumed the answers typed for the script (a pipe or a cron would
have lost them: it now runs with `stdin=DEVNULL`), and after a power cycle `wait_ready` accepted the transient `shutdown` of the booting
Klippy and asked for a second power cycle (it now waits through it for up to 300 s). The cold-bed question and the release lift came out of
the same session (the owner's point that a part on a cold bed may already be detached).

## CR Touch (read before touching the probe)

* It works. Do not conclude "broken" from anything except a real `PROBE`.
* The only valid test is `PROBE PROBE_SPEED=5` from a high point over bare bed. `Probe triggered prior to movement` means latched: cut the
  printer power for 20-25 s and probe again. `BLTOUCH_DEBUG COMMAND=reset` did not clear it.
* Do not judge it with `pin_down` + `QUERY_PROBE` (it reads TRIGGERED on a healthy probe). Do not run `PROBE_ZOFFSET` /
  `PRTOUCH_PROBE_ZOFFSET` (broken with this Klipper, see [klipper-mmu-upgrade.md](klipper-mmu-upgrade.md)).
* Hypothesis, unproven: the alarm follows a power cut, an emergency stop or a power-on with the pin deploying against or next to the part.
  Power-cycle with the head high over the bare bed, never a few mm above the part.

## Power-cycle lift (untested on hardware)

The rebuild after a latched probe declares `z_offset` as a lower bound and lifts before any `G28`. Nothing here has run on a printer.
Before any live use the owner must run it as a physical test, with the head low over bare bed well away from the part and a finger on the
emergency stop. Every assumption below is unverified:

1. The real Z is not below `z_offset` (2.96). If it is, the lift ends lower than the clearance height (86.6) and `G28 X`/`G28 Y` can move the
   head over the part. Homing is not guarded: the runner sends `G28` directly.
2. The real Z is not above `lift_z` (120), or the lower bound if that is higher, which is the highest height the run commands. A hand move
   or a sag during the power cut would break this. The refusal check uses this worst case, so the top of the axis is only checked against it.
3. Klipper's believed Z is not corrected by the lift. After the lift the belief is 86.6. If the head was actually at 120 (the case after
   `Probe triggered prior to movement`, where the probe did not move), the real head ends at 203.6, 117 mm above the belief, until a
   successful probe re-declares Z. How the probe loop behaves across that gap has not been measured. A possible fix, for the owner to
   decide: after `prior to movement`, declare `lift_z` and skip the lift, since the head did not move.
4. The head is at the probe spot when the lift starts. The probe spot is outside the part footprint, so the vertical lift is clear of the part.
5. `Z` is not read back after the lift (Klipper has no position sensor here), so the lift is trusted, not measured.

## Validation record (what was actually run)

| Date | Part | Stop | Resume line / method | Result |
|---|---|---|---|---|
| 2026-11-07 | Japandi vase, layer 265, Z 53.0 | `-32`, MCU lost | original line 390865, hand-driven through Moonraker one command at a time, Z by paper on the part | printed 71 min more, then stopped again |
| 2026-11-08 | same vase, layer 203, Z 40.6 | mains power cut | original line 261792 (a hop after a wipe), hand-driven | printed 2 h, then stopped (`-32`) at layer ~410 |
| 2026-11-08 | same vase, layer 408, Z 81.6 | `-32`, MCU lost | original line 810522, `--rate-bps 1543`, **`rescue_run.py` one pass in 2 min 27 s, 10 s hot over the part** | resumed on layer 408; the outcome of the print is in the vault log |

## Known gaps (what is NOT done)

* Head dimensions are owner-stated, not calipers (see above). All `safety_critical` profile leaves read from `printer.cfg` or the user stay
  "unverified" by design (27 listed by R13).
* The resume line for a power cut with no exit line is chosen from the last poll; the planner (`plan.py`) still refuses that case.
* The final descent has no gap confirmation or paper test; the gantry tilt is not measured.
* `rescue_run.py` has no Mainsail macro that starts it. A request-only macro plus a worker that prepares the plan and waits for a typed
  confirmation exist (not deployed, stub-tested): see [print-rescue-worker.md](print-rescue-worker.md). The run itself stays manual.
* The `-32` stalls stopped after the 2026-11-23 changes (new USB cables, `dwc_otg.fiq_fsm_enable=0`). The probable cause is the old cables, not
  proven: see [the incident's Resolution](print-rescue-incident-2026-11-07.md#resolution-issue-124). `cadvisor` and `klipper-connect` are not involved.
* The Pi journal is volatile by default (Raspberry Pi OS): a reboot loses the previous boot's kernel log. Either make it persistent (`Storage=persistent`
  in a journald drop-in) or keep the kernel stream running on another machine.

## Reproduce the checks

```bash
python3 -m unittest discover -s print-rescue -v     # includes test_rescue_job.py, test_rescue_run.py (simulated Moonraker) and test_rescue_worker.py
```

`test_rescue_run.py` checks: R13 refusal sends no motion; command order (lower bound declared before `G28`, probe after homing, print start last);
every XY move happens above the clearance or with the head clear of the part; a latched probe power-cycles and recovers; cold bed, wrong
`z_offset`, missing file and queued job are refused; the hot-dwell limit cools and lifts instead of starting; `--dry-run` sends nothing;
the power-cycle rebuild declares `z_offset`, lifts to the clearance height before any `G28`, and refuses with no power cut when no safe lift
exists; Ctrl-C and SIGTERM cool and lift, a second interrupt does not skip `M104 S0`, a refused preflight sends nothing; the park point
follows `G0` travel.
Disabling the geometry guard, the dwell check or the R13 check makes these tests fail (checked by hand).
