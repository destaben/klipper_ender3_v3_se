#!/usr/bin/env python3
"""Refuse a firmware built for the wrong chip or the wrong host interface.

Usage: check_dict.py main|mmu <klipper.dict>

A main board firmware that talks over USB, or an MMU one without the crystal,
still compiles; flashing it would leave the board unreachable from the host.
"""
import json
import sys

EXPECTED = {
    "main": {
        "MCU": "stm32f103xe",
        "RESERVE_PINS_serial": "PA10,PA9",
        "SERIAL_BAUD": 250000,
        "RESERVE_PINS_USB": None,
    },
    "mmu": {
        "MCU": "stm32g0b1xx",
        "RESERVE_PINS_USB": "PA11,PA12",
        "RESERVE_PINS_crystal": "PF0,PF1",
        "RESERVE_PINS_serial": None,
    },
}


def problems(board, dictionary):
    """List what differs from the interface this board needs (empty = good)."""
    config = dictionary.get("config", {})
    return [
        f"{key} is {config.get(key)!r}, expected {want!r}"
        for key, want in EXPECTED[board].items()
        if config.get(key) != want
    ]


def main(argv):
    if len(argv) != 3 or argv[1] not in EXPECTED:
        print(__doc__, file=sys.stderr)
        return 2
    with open(argv[2], encoding="utf-8") as f:
        dictionary = json.load(f)
    bad = problems(argv[1], dictionary)
    for line in bad:
        print(f"REFUSED ({argv[1]}): {line}", file=sys.stderr)
    if not bad:
        print(f"{argv[1]}: interface OK, version {dictionary.get('version')}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
