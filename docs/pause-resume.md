# Pause, filament runout and resume

How a paused print keeps its position, and how to change filament through the
Pico MMU during a pause so the print resumes where it stopped.

## What happens on a pause

- A manual **Pause** in Mainsail, `M600`, or a filament runout (`_SP_SENSOR_OUT`
  with `infinite_spool: 0`) runs the Mainsail `PAUSE` macro (`config/mainsail.cfg`).
  It saves the print position (`PAUSE_BASE`), the hotend target, retracts 1 mm and
  parks at X-2 Y10, 2 mm above the print (`config/macros/CUSTOM_PAUSE.cfg`).
- **Resume** runs `RESUME` (`config/macros/sp_mmu/sp_mmu_code.cfg`), which calls
  `_MAINSAIL_RESUME`: it unretracts 1 mm and `RESUME_BASE` moves straight back to
  the saved position, then `_SP_RESUME_FINISH` re-enables the runout sensor.
- A `PAUSE` or `M600` while already paused keeps the temperature saved by the first one.

## Idle timeout while paused

`[idle_timeout]` (600 s) also fires during a pause. Klipper's default action switches
the motors off (`M84`), which clears the homing state: the saved position no longer
matches the toolhead, Home would probe Z on top of the part, and the print resumes at
a wrong height. `config/macros/IDLE_TIMEOUT.cfg` replaces that action:

- **While paused:** only the hotend is switched off. The motors and the bed stay on,
  so the position is kept and the part stays stuck. `idle_state` is set, so Resume
  first heats the hotend back to the temperature saved at the pause (`M109`), even if
  the MMU heated it to its own loading temperature in between.
- **Not paused:** Klipper's default, heaters off and motors off.

The bed stays hot for as long as the print is paused.

## Changing filament after a runout

1. The runout pauses the print. You can take your time: the position is kept.
2. Load the new filament with the MMU, for example `SP_LOAD_LANE LANE=0 PURGE=200`.
   The load heats the hotend, pushes the remaining piece of old filament out with the
   new one and purges at the park position. It does not home or move X/Y/Z.
   `SP_UNLOAD_LANE` first is only needed if filament is still at the sensor.
3. Press **Resume**.

Do not press **Home** while a print is paused: Z homing touches the part.

If you unload with the cutter during a pause (`_SP_TIP_FORM` in
`config/macros/sp_mmu.cfg`), the toolhead goes back to where the cut started, 10 mm
higher, instead of the position saved by the last MMU tool change. If the motors were
off and Z is no longer homed, the cut refuses with "the print position is lost": the
print cannot be resumed safely, cancel it.

## Tests

`sim/smoke.py` checks, in the virtual printer, that the idle timeout keeps the homing
state and sets `idle_state` while paused, that it switches the motors off when not
paused, that a second `PAUSE` keeps the saved temperature, and that the cut refuses
while paused with Z unhomed. Motion is not simulated, so `sim/test_tip_form.py`
renders `_SP_TIP_FORM` with Klipper's template setup and checks the move back after a
cut instead: while paused it returns to where the cut started, at the hop height, and
outside a pause to the position saved by `_SAVE_POS`.

The full flow (runout pause, `SP_LOAD_LANE PURGE=200`, Resume) was tested on the
printer on 2026-12-23 and resumed at the right place. That pause was shorter than the
idle timeout and had no cut, so those two branches are covered only by the tests above.
