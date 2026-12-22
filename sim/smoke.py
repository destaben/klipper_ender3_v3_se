#!/usr/bin/env python3
# Run state-machine macros that do not move or heat anything, through the Klippy
# API, after the printer reports ready. Every script must return without error.
#
# Usage: smoke.py <api-socket>
# Exit status 0 when every macro runs cleanly, 1 otherwise.
#
# check_ready.py must sit next to this file: call() comes from it.

import sys

from check_ready import call

# Each entry runs in order. The shutdown pair checks that the delayed power-off
# can be scheduled and cancelled; the countdown itself is far longer than a run.
# The run ends within a few seconds of ready, well inside the 30 s window before
# _PRINTER_SHUTDOWN_RESUME fires, so the resume body never runs in the sim.
SCRIPTS = [
    "CUT_COUNT_STATUS",
    "PRINTER_SHUTDOWN",
    "CANCEL_PRINTER_SHUTDOWN",
    "MMU_MODE",
    "_MMU_REQUIRE_REAL LANE=0",
]

# Pending save-and-power-off flag (see config/macros/PRINTER_SHUTDOWN.cfg). It is
# set by hand here, never through SAVE_CONFIG, which would restart Klippy.
SHUTDOWN_FLAG = "shutdown_after_save"


def shutdown_flag(path):
    objects = call(path, "objects/query", {"objects": {"save_variables": None}})
    return objects["status"]["save_variables"]["variables"].get(SHUTDOWN_FLAG, 0)


def check_shutdown_flag(path):
    # Disarm the resume timer first so a slow start cannot clear the flag between
    # the write and the read below.
    call(path, "gcode/script",
         {"script": "UPDATE_DELAYED_GCODE ID=_PRINTER_SHUTDOWN_RESUME DURATION=0"})
    call(path, "gcode/script",
         {"script": "SAVE_VARIABLE VARIABLE=%s VALUE=1" % SHUTDOWN_FLAG})
    if shutdown_flag(path) != 1:
        raise ValueError("SAVE_VARIABLE did not set %s" % SHUTDOWN_FLAG)
    call(path, "gcode/script", {"script": "CANCEL_PRINTER_SHUTDOWN"})
    if shutdown_flag(path) != 0:
        raise ValueError("CANCEL_PRINTER_SHUTDOWN did not clear %s" % SHUTDOWN_FLAG)


# Entry points that need the real MMU. Each must be refused on the sim's virtual
# MMU before anything moves. T1 is not run: if its guard were missing it would
# start a real tool change; these are cheaper to get wrong.
GUARDED = [
    "_MMU_REQUIRE_REAL LANE=1",
    "_SP_CHANGE T=1",
    "SP_LOAD_LANE LANE=1",
    "SP_UNLOAD_LANE LANE=1",
    "SP_FORCE_MOVE_LANE LANE=1",
    "SP_LOAD_EXTRUDER LANE=1",
    "SP_UNLOAD_EXTRUDER LANE=1",
    "SP_LOAD_HOTEND LANE=1",
    "SP_UNLOAD_HOTEND LANE=1",
    "SP_LOAD_HUB LANE=1",
    "SP_UNLOAD_HUB LANE=1",
    "_SP_TOOL_CHANGE LANE=1",
    "_SP_LOAD_LANE LANE=1",
    "_SP_UNLOAD_LANE LANE=1",
    "SP_TEST_LOAD_UNLOAD_EXTRUDER LANE=1",
]


def check_virtual_mmu_guard(path):
    # The sim's Pico MMU is a virtual MCU, so tool changes that need the real
    # MMU must be refused.
    for script in GUARDED:
        try:
            call(path, "gcode/script", {"script": script})
        except ValueError as e:
            if "MMU is simulated" not in str(e):
                raise
            continue
        raise ValueError("%s did not refuse on a virtual MMU" % script)


def homed_axes(path):
    objects = call(path, "objects/query", {"objects": {"toolhead": ["homed_axes"]}})
    return objects["status"]["toolhead"]["homed_axes"]


def script(path, text):
    call(path, "gcode/script", {"script": text})


def check_pause_keeps_position(path):
    # The idle timeout must not switch the motors off while a print is paused:
    # M84 clears the homing state and the pause position is lost. Outside a
    # pause it keeps Klipper's default (heaters off, motors off).
    # SET_KINEMATIC_POSITION marks the axes homed without moving anything.
    # Klipper only answers "Unknown command" to a missing macro, without an
    # error, so check first that the macro exists and [idle_timeout] calls it.
    objects = call(path, "objects/query", {"objects": {"configfile": ["settings"]}})
    settings = objects["status"]["configfile"]["settings"]
    if "gcode_macro _idle_timeout" not in settings:
        raise ValueError("macro _IDLE_TIMEOUT is not defined")
    if "_IDLE_TIMEOUT" not in settings.get("idle_timeout", {}).get("gcode", ""):
        raise ValueError("[idle_timeout] gcode does not call _IDLE_TIMEOUT")
    script(path, "SET_KINEMATIC_POSITION X=100 Y=100 Z=10")
    script(path, "PAUSE_BASE")
    try:
        script(path, "_IDLE_TIMEOUT")
        if homed_axes(path) != "xyz":
            raise ValueError("idle timeout during a pause cleared the homing state")
        # The hotend is off now. Loading filament afterwards moves the extruder
        # and puts idle_timeout back to Ready, so RESUME must learn from
        # idle_state that it has to reheat to the temperature saved at PAUSE.
        if not resume_vars(path)["idle_state"]:
            raise ValueError("idle timeout during a pause did not set idle_state for RESUME")
    finally:
        script(path, "CLEAR_PAUSE")
        script(path, "SET_GCODE_VARIABLE MACRO=_MAINSAIL_RESUME VARIABLE=idle_state VALUE=False")
    script(path, "_IDLE_TIMEOUT")
    if homed_axes(path) != "":
        raise ValueError("idle timeout outside a pause did not switch the motors off")


def resume_vars(path):
    objects = call(path, "objects/query", {"objects": {"gcode_macro _MAINSAIL_RESUME": None}})
    return objects["status"]["gcode_macro _MAINSAIL_RESUME"]


def check_second_pause_keeps_saved_temp(path):
    # A PAUSE (or M600) while already paused must not overwrite the hotend
    # temperature saved by the first PAUSE: after the idle timeout the target is
    # 0, and RESUME would then "restore" 0 degrees and resume with a cold nozzle.
    # M84 first: with the axes unhomed PAUSE cannot park, so nothing moves.
    script(path, "M84")
    script(path, "SET_GCODE_VARIABLE MACRO=_MAINSAIL_RESUME VARIABLE=last_extruder_temp "
                 "VALUE=\"{'restore': True, 'temp': 215.0}\"")
    script(path, "PAUSE_BASE")
    try:
        script(path, "PAUSE")
        saved = resume_vars(path)["last_extruder_temp"]
        if saved.get("temp") != 215.0:
            raise ValueError("PAUSE while paused overwrote the saved temperature: %r" % saved)
    finally:
        script(path, "CLEAR_PAUSE")


def check_cut_refused_when_paused(path):
    # With the motors off during a pause, the filament cut must refuse instead
    # of faking Z with SET_KINEMATIC_POSITION, which resumes at a wrong height.
    # The refusal comes from the template, before any line runs, so nothing moves.
    script(path, "M84")
    script(path, "PAUSE_BASE")
    try:
        script(path, "_SP_TIP_FORM")
    except ValueError as e:
        if "print position is lost" not in str(e):
            raise
    else:
        raise ValueError("_SP_TIP_FORM ran with Z unhomed during a pause")
    finally:
        script(path, "CLEAR_PAUSE")


def main():
    path = sys.argv[1]
    # save_variables backs the MMU state; a missing section means the
    # [save_variables] file path was not created or read.
    objects = call(path, "objects/query", {"objects": {"save_variables": None}})
    if "save_variables" not in objects.get("status", {}):
        print("save_variables object is not loaded", flush=True)
        return 1
    for script in SCRIPTS:
        try:
            call(path, "gcode/script", {"script": script})
        except (ValueError, OSError) as e:
            print("macro %s failed: %s" % (script, e), flush=True)
            return 1
        print("macro %s ok" % script, flush=True)
    try:
        check_shutdown_flag(path)
    except (ValueError, OSError) as e:
        print("shutdown flag check failed: %s" % e, flush=True)
        return 1
    print("shutdown flag check ok", flush=True)
    try:
        check_virtual_mmu_guard(path)
    except (ValueError, OSError) as e:
        print("virtual MMU guard check failed: %s" % e, flush=True)
        return 1
    print("virtual MMU guard check ok", flush=True)
    status = 0
    for check in (check_pause_keeps_position, check_second_pause_keeps_saved_temp,
                  check_cut_refused_when_paused):
        try:
            check(path)
        except (ValueError, OSError) as e:
            print("%s failed: %s" % (check.__name__, e), flush=True)
            status = 1
            continue
        print("%s ok" % check.__name__, flush=True)
    return status


if __name__ == "__main__":
    sys.exit(main())
