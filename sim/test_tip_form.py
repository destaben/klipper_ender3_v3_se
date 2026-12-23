#!/usr/bin/env python3
# Render the _SP_TIP_FORM filament cut macro (config/macros/sp_mmu.cfg) the way
# Klipper does, and check where it moves the toolhead. The virtual printer does
# not simulate motion, so the moves are checked on the rendered G-code instead.
#
# Needs jinja2, so it runs with the Klippy virtualenv of the sim image:
#   docker run --rm --entrypoint /opt/klippy-env/bin/python -v "$PWD:/repo:ro" \
#     -w /repo klipper-sim -m unittest discover -s sim -p 'test_*.py' -v
# (on Fedora/SELinux add --security-opt label=disable to read the mount)

import ast
import collections
import configparser
import os
import re
import unittest

import jinja2

HERE = os.path.dirname(os.path.abspath(__file__))
SP_MMU_CFG = os.path.join(HERE, "..", "config", "macros", "sp_mmu.cfg")

Coord = collections.namedtuple("Coord", "x y z e")


class MacroError(Exception):
    pass


def raise_error(msg):
    raise MacroError(msg)


def load_config(path):
    # Like klippy/configfile.py: every line is cut at its first "#" before parsing,
    # then the same parser options strip inline comments.
    with open(path) as f:
        lines = [line[:line.find("#")] if "#" in line else line for line in f.read().split("\n")]
    config = configparser.RawConfigParser(strict=False, inline_comment_prefixes=(";", "#"))
    config.read_string("\n".join(lines), path)
    return config


def macro_variables(config, name):
    # Like klippy/extras/gcode_macro.py: variable_<name> values are Python literals
    section = "gcode_macro " + name
    return {
        key[len("variable_"):]: ast.literal_eval(value)
        for key, value in config.items(section)
        if key.startswith("variable_")
    }


# Z offset between Klipper's toolhead and G-code coordinates (a babystep), so the
# test notices if the macro mixes them: its moves are in G-code coordinates.
Z_OFFSET = 0.2


def render_tip_form(paused, homed, position):
    config = load_config(SP_MMU_CFG)
    # Klipper's template environment (klippy/extras/gcode_macro.py)
    env = jinja2.Environment("{%", "%}", "{", "}")
    template = env.from_string(config.get("gcode_macro _SP_TIP_FORM", "gcode"))
    x, y, z = position
    printer = {
        "gcode_macro _SP_TIP_FORM": macro_variables(config, "_SP_TIP_FORM"),
        # Stale coordinates as left by _SAVE_POS / the config defaults
        "gcode_macro _SP_VARS": macro_variables(config, "_SP_VARS"),
        "gcode_macro _SP_PAUSE": {},
        "pause_resume": {"is_paused": paused},
        "toolhead": {
            "homed_axes": homed,
            "position": [x, y, z + Z_OFFSET, 0.0],
            "axis_maximum": Coord(230.0, 230.0, 250.0, 0.0),
        },
        "gcode_move": {"gcode_position": Coord(x, y, z, 0.0)},
    }
    rendered = template.render(
        printer=printer, params={}, rawparams="", action_raise_error=raise_error,
        action_respond_info=lambda msg: "", action_emergency_stop=raise_error,
        action_call_remote_method=lambda *a, **k: "")
    return [line.strip() for line in rendered.splitlines() if line.strip()]


def move_target(line):
    return {axis: float(value) for axis, value in re.findall(r"\b([XYZ])(-?[\d.]+)", line)}


def return_move(lines):
    # The move back is the last XYZ move before the servo stop is released
    releases = [i for i, line in enumerate(lines)
                if line.startswith("SET_SERVO_ANGLE") and "ANGLE=90" in line]
    if not releases:
        raise AssertionError("no servo release found:\n" + "\n".join(lines))
    # Only the move back itself, so an axis it drops cannot be filled in by an
    # earlier move (the Z hop ends at the same height the paused case expects)
    moves = [move_target(line) for line in lines[:releases[-1]] if line.startswith(("G0 ", "G1 "))]
    moves = [m for m in moves if m]
    if not moves or set(moves[-1]) != {"X", "Y", "Z"}:
        raise AssertionError("the last move before the servo release is not an XYZ move back:\n"
                             + "\n".join(lines))
    return moves[-1]


class TipFormPausedTest(unittest.TestCase):
    # Toolhead parked by the Mainsail PAUSE macro: X-2 Y10, 2 mm above a 10.2 mm print
    PARK = (-2.0, 10.0, 12.2)

    def test_paused_returns_to_where_the_cut_started_above_the_part(self):
        lines = render_tip_form(paused=True, homed="xyz", position=self.PARK)
        target = return_move(lines)
        z_hop = macro_variables(load_config(SP_MMU_CFG), "_SP_TIP_FORM")["z_hop"]
        self.assertAlmostEqual(target["X"], self.PARK[0], places=3)
        self.assertAlmostEqual(target["Y"], self.PARK[1], places=3)
        self.assertAlmostEqual(target["Z"], self.PARK[2] + z_hop, places=3)
        # Never lower than where the cut started: RESUME's straight move back to the
        # print must come down from above the part.
        self.assertGreaterEqual(target["Z"], self.PARK[2])

    def test_paused_with_z_unhomed_refuses_before_any_move(self):
        with self.assertRaises(MacroError) as cm:
            render_tip_form(paused=True, homed="", position=self.PARK)
        self.assertIn("print position is lost", str(cm.exception))

    def test_not_paused_keeps_the_saved_position(self):
        # Outside a pause the vendored behavior is kept: back to _SAVE_POS
        config = load_config(SP_MMU_CFG)
        sp = macro_variables(config, "_SP_VARS")
        target = return_move(render_tip_form(paused=False, homed="xyz", position=(100.0, 100.0, 5.0)))
        self.assertAlmostEqual(target["X"], float(sp["x_cur"]), places=3)
        self.assertAlmostEqual(target["Y"], float(sp["y_cur"]), places=3)
        self.assertAlmostEqual(target["Z"], float(sp["z_cur"]), places=3)


if __name__ == "__main__":
    unittest.main()
