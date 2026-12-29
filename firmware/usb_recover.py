#!/usr/bin/env python3
"""Bring back a board that fell off the Pi's USB bus, only while the printer is idle (#136).

Usage: usb_recover.py [--dir DIR] [--image IMAGE] [--force]

Run it from cron every minute. It acts when the MMU or the main board is missing and
the kernel gave up enumerating it ("unable to enumerate USB device"): it stops Klipper and
mmu-fallback, switches the Pi's USB root port off for 30 s and on again, and starts them. It
never switches the printer on or off and never heats or moves. --force skips the detection,
not the safety checks or the hourly limit. DIR holds fw-bundle/ (for uhubctl), as for flash_mcus.py.
"""
import argparse
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import flash_mcus as fm  # noqa: E402

MAIN_USB = "1a86:7523"
ROOT_HUB = "/sys/bus/usb/devices/1-1"
SETTLE = 60  # seconds: let the kernel finish its own retries
PER_HOUR = 3
HOT = 50  # C
LINE = re.compile(r"^(\d+\.\d+) \S+ kernel: usb (\d+-[\d.]+?)(?:-port(\d+))?: (.*)$")
ON = "/fw/fw-bundle/tools/uhubctl -l 1 -p 1 -a on"
CYCLE = f"/fw/fw-bundle/tools/uhubctl -l 1 -p 1 -a off; sleep 30; {ON}"


def stuck_ports(lines):
    """{device path: time} of the ports the kernel last gave up on."""
    stuck = {}
    for line in lines:
        match = LINE.match(line)
        if not match:
            continue
        stamp, path, port, text = match.groups()
        if port and text.startswith("unable to enumerate"):
            stuck[f"{path}.{port}"] = float(stamp)
        elif not port and text.startswith("New USB device found"):
            stuck.pop(path, None)
    return stuck


def due(stuck, attempts, now):
    """True for a failure not handled yet, old enough, within the hourly limit."""
    if not stuck:
        return False
    newest = max(stuck.values())
    return newest > max(attempts, default=0) and now - newest >= SETTLE and within_limit(attempts, now)


def within_limit(attempts, now):
    return len([t for t in attempts if now - t < 3600]) < PER_HOUR


def blocked_reason(plug_on, print_state, queued, targets, hotend):
    """Why Klipper must not be restarted now, or None. print_state is None if Klippy is down."""
    if queued:
        return f"{queued} job(s) queued: they would start when Klippy is ready"
    if any(targets):
        return f"a heater has a target: {targets}"
    if print_state in ("printing", "paused"):
        return f"print state is {print_state!r}"
    # A finished or failed print with the printer on still has its automatic power-off pending.
    if plug_on and print_state not in (None, "standby"):
        return f"print state is {print_state!r} and the printer is on"
    if plug_on and hotend is not None and hotend > HOT:
        return f"the hotend is at {hotend:.0f} C"
    return None


def printer_blocked(m):
    plug_on = m.api("/machine/device_power/device?device=printer")["printer"] != "off"
    queued = len(m.api("/server/job_queue/status")["queued_jobs"])
    try:
        s = m.objects("print_stats=state&extruder=target,temperature&heater_bed=target")
        return blocked_reason(plug_on, s["print_stats"]["state"], queued,
                              [s["extruder"]["target"], s["heater_bed"]["target"]], s["extruder"]["temperature"])
    except (fm.urllib.error.HTTPError, KeyError):
        klippy = m.api("/server/info")["klippy_state"]
        if klippy not in ("startup", "error", "shutdown", "disconnected"):
            return f"Klippy state is {klippy!r} and the print state cannot be read"
        return blocked_reason(plug_on, None, queued, [], None)


def network_on_usb(routes="/proc/net/route", net="/sys/class/net"):
    """True if the default route uses a USB interface (the Pi 3B+ Ethernet is one)."""
    with open(routes, encoding="ascii") as f:
        names = [x.split()[0] for x in f.read().splitlines()[1:] if x.split()[1] == "00000000"]
    return any("/usb" in os.path.realpath(os.path.join(net, n, "device")) for n in names)


def uhubctl(m, script):
    m.run("sh", "-c", 'cd "$1" && sha256sum -c --quiet SHA256SUMS', "sh", m.bundle("tools"))  # not corrupted
    m.tool("sh", "-c", script, timeout=90)


def klipper_running(m):
    return "true" in m.run("docker", "inspect", "-f", "{{.State.Running}}", "klipper")


def restore(m, state):
    """Undo what a run that died half way left: the port off, the containers stopped."""
    try:
        uhubctl(m, ON)  # switching on interrupts nothing
    finally:
        m.run("docker", "start", *fm.CONTAINERS)
    state.data.pop("stopped", None)
    state.save()


class State:
    def __init__(self, m):
        self.path = os.path.join(m.out, "usb_recover.json")
        try:
            with open(self.path, encoding="utf-8") as f:
                self.data = json.load(f)
        except (OSError, ValueError):
            self.data = {}

    def save(self):
        with open(self.path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(self.data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(self.path + ".tmp", self.path)  # a power cut must not lose "stopped"

    def note(self, m, text):
        """Log a reason for doing nothing once, not every minute."""
        if self.data.get("note") != text:
            m.say("usb-recover: " + text)
            self.data["note"] = text
            self.save()


def recover(m, force=False):
    state = State(m)
    if state.data.get("stopped"):
        m.say("usb-recover: an earlier run did not finish, restoring the port and the containers")
        restore(m, state)
        return 0
    if not os.path.exists(ROOT_HUB):
        state.note(m, "the USB hub is missing, switching the root port on")
        uhubctl(m, ON)  # never off here: nothing has been checked
        return 0
    present = fm.usb_ids()
    attempts = state.data.get("attempts", [])
    if not force:
        if MAIN_USB in present and {fm.MMU_USB, fm.DFU_USB} & set(present):
            return 0
        lines = m.run("journalctl", "-k", "-b", "--no-pager", "-o", "short-unix").splitlines()
        if not due(stuck_ports(lines), attempts, time.time()):
            return 0
    elif not within_limit(attempts, time.time()):
        state.note(m, f"already tried {PER_HOUR} times in the last hour")
        return 0
    if not klipper_running(m):
        state.note(m, "klipper is stopped on purpose: nothing done")
        return 0
    reason = "the network goes through USB" if network_on_usb() else printer_blocked(m)
    if reason:
        state.note(m, "a board is off the bus, not touching it: " + reason)
        return 0
    state.data = {"attempts": [t for t in attempts if time.time() - t < 3600] + [time.time()], "stopped": True}
    state.save()
    m.say("usb-recover: switching the USB root port off for 30 s")
    try:
        m.run("docker", "stop", "-t", "15", *fm.CONTAINERS)
        uhubctl(m, CYCLE)
    finally:
        for number in (signal.SIGTERM, signal.SIGINT):
            signal.signal(number, signal.SIG_IGN)  # nothing may cut the restore
        restore(m, state)
    back = m.wait_usb(fm.MMU_USB, 20)
    m.say(f"usb-recover: MMU on the bus: {back}, main board: {MAIN_USB in fm.usb_ids()}")
    return 0 if back else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dir", default=os.path.expanduser("~/fw-update"))
    parser.add_argument("--image", help="klipper image on the Pi (default: the one klipper runs)")
    parser.add_argument("--force", action="store_true", help="switch the port off even if nothing is missing")
    args = parser.parse_args(argv)
    m = fm.Machine(os.path.abspath(args.dir), args.image)
    lock = open(os.path.join(m.out, "lock"), "w", encoding="ascii")  # shared with flash_mcus.py
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 0
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, fm.on_signal)
    try:
        m.image = m.image or m.run("docker", "inspect", "-f", "{{.Config.Image}}", "klipper").strip()
        return recover(m, args.force)
    except (fm.Stop, OSError, KeyError, ValueError, subprocess.TimeoutExpired) as e:
        State(m).note(m, f"failed: {type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
