#!/usr/bin/env python3
"""Flash both physical MCUs from the Pi with nobody at the printer (issue #140).

Usage: flash_mcus.py <phase>... [--dir DIR] [--image IMAGE] [--cycles N]
Phases, in order: preflight mmu stability mainboard final
On its own: restore-mmu writes the MMU backup back.

Runs on the Pi's host as a user in the docker, dialout and adm groups; standard
library only. It never heats, homes or moves. Every phase is a gate: a failure
raises Stop, the printer is switched off and the containers are started again.
DIR holds fw-bundle/ (from Dockerfile-firmware) and firmware/; backups, the log
and state.json go to DIR/out. See docs/firmware-update.md for recovery.
"""
import argparse
import fcntl
import glob
import json
import os
import re
import signal
import struct
import subprocess
import sys
import termios
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import check_dict  # noqa: E402

PHASES = ("preflight", "mmu", "stability", "mainboard", "final", "restore-mmu")
POWER_ON_PHASES = {"stability", "mainboard", "final"}
TOOL = f"fw-tool-{os.getpid()}"
MOONRAKER = "http://127.0.0.1"
CONTAINERS = ("mmu-fallback", "klipper")
IDLE = ("standby", "complete", "cancelled")
MAIN_GLOB = "/dev/serial/by-id/usb-1a86_USB_Serial*"
MMU_GLOB = "/dev/serial/by-id/usb-Klipper_stm32g0b1xx_*"
MMU_USB, DFU_USB = "1d50:614e", "0483:df11"
FLASH_BASE, FLASH_SIZE, PAGE = 0x08000000, 128 * 1024, 2048
USB_ERRORS = re.compile(r"error -71|unable to enumerate|not accepting address")


class Stop(Exception):
    """A gate failed: end the run."""


# --- Decisions (no side effects) --------------------------------------------

def refuse_reason(print_state, queued, targets):
    """Why the printer must not be touched now, or None."""
    if print_state not in IDLE:
        return f"print state is {print_state!r}"
    if queued:
        return f"{queued} job(s) queued: they would start when Klippy is ready"
    if any(targets):
        return f"a heater has a target: {targets}"
    return None


def write_plan(image):
    """(address, data) writes that leave page 0 blank until the rest is verified.

    An interrupted write stays in DFU while the MMU has power. If it loses it, an
    STM32G0 with a blank first word starts in DFU again, so no half-written firmware runs.
    """
    if not PAGE < len(image) <= FLASH_SIZE:
        raise Stop(f"image of {len(image)} bytes does not fit the MMU flash")
    if image[:4] == b"\xff" * 4:
        raise Stop("the image starts blank: not a firmware")
    return [(FLASH_BASE, b"\xff" * PAGE), (FLASH_BASE + PAGE, image[PAGE:]), (FLASH_BASE, image[:PAGE])]


def mainboard_action(version, target, attempt):
    """After a flash: "done", "retry" or "stop"."""
    if version == target:
        return "done"
    return "retry" if version and attempt == 1 else "stop"


def last_json(text):
    for line in reversed(text.splitlines()):
        if line.startswith("{"):
            return json.loads(line)
    raise Stop("the SD tool gave no result:\n" + text[-800:])


def usb_ids(root="/sys/bus/usb/devices"):
    """{"vendor:product": [device number, ...]} of what is on the bus."""
    found = {}
    for path in glob.glob(os.path.join(root, "*", "idVendor")):
        base = os.path.dirname(path)
        try:
            values = []
            for name in ("idVendor", "idProduct", "devnum"):
                with open(os.path.join(base, name), encoding="ascii") as f:
                    values.append(f.read().strip())
        except OSError:
            continue  # unplugged while reading
        found.setdefault(f"{values[0]}:{values[1]}", []).append(int(values[2]))
    return found


# --- The machine -------------------------------------------------------------

class Machine:
    def __init__(self, directory, image):
        self.dir, self.image = directory, image
        self.out = os.path.join(directory, "out")
        os.makedirs(self.out, exist_ok=True)
        self.klipper_stopped = False
        self.keep_power = False

    def say(self, text):
        line = f"{time.strftime('%F %T')} {text}"
        print(line, flush=True)
        with open(os.path.join(self.out, "run.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def bundle(self, *parts):
        return os.path.join(self.dir, "fw-bundle", *parts)

    def run(self, *cmd, timeout=120, check=True):
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        if check and p.returncode:
            raise Stop(f"{' '.join(cmd[:4])}... exited {p.returncode}: {(p.stdout + p.stderr)[-800:]}")
        return p.stdout + p.stderr

    def tool(self, *cmd, timeout=180, check=True):
        """Run a command as root in a one-shot container with raw USB access."""
        fatfs = "/home/klipper/klipper/scripts/spi_flash/fatfs.so"
        command = (
            "docker", "run", "--rm", "--name", TOOL, "--pull", "never", "--privileged", "--user", "root", "--network", "none",
            "-v", "/dev:/dev", "-v", f"{self.dir}:/fw", "-v", f"{self.bundle('tools/fatfs.so')}:{fatfs}:ro",
            "-e", "LD_LIBRARY_PATH=/fw/fw-bundle/tools", self.image,
            "timeout", "-k", "5", str(timeout), *cmd)
        try:
            return self.run(*command, timeout=timeout + 30, check=check)
        except BaseException:
            # Killing the docker client leaves the container writing: end it before
            # anything else touches the power, the card or the serial port.
            subprocess.run(("docker", "rm", "-f", TOOL), capture_output=True, timeout=60, check=False)
            raise

    def sd(self, *args, timeout=240):
        python = "/home/klipper/klippy-env/bin/python"
        return last_json(self.tool(python, "/fw/firmware/sd_tool.py", *args, timeout=timeout))

    # Moonraker
    def api(self, path, method="GET", timeout=20):
        request = urllib.request.Request(MOONRAKER + path, method=method)
        with urllib.request.urlopen(request, timeout=timeout) as reply:
            return json.load(reply)["result"]

    def objects(self, query):
        return self.api("/printer/objects/query?" + query)["status"]

    def guard(self):
        queued = len(self.api("/server/job_queue/status")["queued_jobs"])
        if self.klipper_stopped:  # nothing can print without Klippy
            reason = refuse_reason("standby", queued, [])
        else:
            try:
                s = self.objects("print_stats=state&extruder=target&heater_bed=target")
                reason = refuse_reason(s["print_stats"]["state"], queued,
                                       [s["extruder"]["target"], s["heater_bed"]["target"]])
            except (urllib.error.HTTPError, KeyError):
                # Klippy not connected to its MCUs: nothing can be printing or heating
                klippy = self.api("/server/info")["klippy_state"]
                down = klippy in ("startup", "error", "shutdown", "disconnected")
                reason = refuse_reason("standby" if down else f"unknown (klippy {klippy})", queued, [])
        if reason:
            raise Stop("refusing to touch the printer: " + reason)

    def power(self, action):
        if action == "on" or not self.klipper_stopped:  # with Klipper stopped, off is always safe
            self.guard()
        path = f"/machine/device_power/device?device=printer&action={action}"
        if self.api(path, "POST")["printer"] != action:
            raise Stop(f"the plug did not switch {action}")

    def containers(self, action):
        if action == "stop":
            self.guard()
            self.klipper_stopped = True  # first: a partial stop must still be undone
            self.run("docker", "stop", "-t", "15", *CONTAINERS)
        else:
            self.run("docker", "start", *CONTAINERS)
            self.klipper_stopped = False

    # USB
    def wait_usb(self, usb_id, seconds, other_than=()):
        end = time.time() + seconds
        while time.time() < end:
            if [n for n in usb_ids().get(usb_id, []) if n not in other_than]:
                time.sleep(1)  # let udev create the links
                return True
            time.sleep(0.2)
        return False

    def reconnect_usb(self):
        """Switch the Pi's USB root port off for 30 s and on again (printer off first).

        After an "error -71" the MMU keeps running but cannot be enumerated. Its own port
        off did not clear that; the hub off did for the MMU, but then the main board got
        the same error, and only the root port cleared it (2026-12-29). None of them
        power-cycles the MMU, which keeps its uptime.
        """
        self.power("off")
        time.sleep(3)
        command = ("/fw/fw-bundle/tools/uhubctl", "-l", "1", "-p", "1", "-a")
        try:
            self.tool(*command, "off", check=False)
            time.sleep(30)
            gone = not {MMU_USB, DFU_USB} & set(usb_ids())
        finally:
            self.tool(*command, "on", check=False)
        self.say(f"USB root port switched off for 30 s; MMU left the bus: {gone}")

    def start_firmware(self):
        """Leave DFU and jump to the firmware. dfu-util reports an error when the device goes away."""
        path = os.path.join(self.out, "leave.bin")
        if os.path.exists(path):
            os.remove(path)
        output = self.tool("/fw/fw-bundle/tools/dfu-util", "-d", "," + DFU_USB, "-a", "0",
                           "-s", f"{FLASH_BASE:#x}:4:leave", "-U", "/fw/out/leave.bin", check=False)
        if self.wait_usb(MMU_USB, 15):
            return True
        self.say("the MMU did not start after leaving DFU: " + output[-300:])
        self.reconnect_usb()
        return self.wait_usb(MMU_USB, 15)

    def dfu(self, *args):
        return self.tool("/fw/fw-bundle/tools/dfu-util", "-d", "," + DFU_USB, "-a", "0", *args)

    def read_flash(self, name, address=FLASH_BASE, size=FLASH_SIZE):
        path = os.path.join(self.out, name)
        if os.path.exists(path):
            os.rename(path, path + f".{int(time.time())}")
        self.dfu("-s", f"{address:#x}:{size}", "-U", f"/fw/out/{name}")
        with open(path, "rb") as f:
            data = f.read()
        if len(data) != size:
            raise Stop(f"read {len(data)} of {size} bytes of the MMU flash")
        return data

    def write_flash(self, address, data):
        with open(os.path.join(self.out, "part.bin"), "wb") as f:
            f.write(data)
        self.dfu("-s", f"{address:#x}", "-D", "/fw/out/part.bin")


def enter_dfu(device):
    """Klipper's USB firmware reboots into the ROM bootloader at 1200 baud with DTR low."""
    try:
        fd = os.open(device, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError:
        return  # gone since it was listed: the caller sees that DFU did not appear
    try:
        fcntl.ioctl(fd, termios.TIOCMBIS, struct.pack("I", termios.TIOCM_DTR))
        attrs = termios.tcgetattr(fd)
        attrs[4] = attrs[5] = termios.B1200
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        fcntl.ioctl(fd, termios.TIOCMBIC, struct.pack("I", termios.TIOCM_DTR))
    except (OSError, termios.error):
        pass  # the device resets while we talk to it
    finally:
        os.close(fd)


def flash_mmu(m, image):
    """Write and verify an image, blank page first and page 0 last."""
    blank, body, first = write_plan(image)
    m.write_flash(*blank)
    m.write_flash(*body)
    if m.read_flash("verify-body.bin", body[0], len(body[1])) != body[1]:
        raise Stop("the MMU body does not match; page 0 is blank, so it still starts in DFU")
    m.write_flash(*first)
    if m.read_flash("verify-full.bin", FLASH_BASE, len(image)) != image:
        raise Stop("the MMU image does not match after writing page 0")


# --- Phases ------------------------------------------------------------------

def target(m, board):
    with open(m.bundle(board, "klipper.dict"), encoding="utf-8") as f:
        return json.load(f)["version"]


def check_bundle(m):
    m.run("sh", "-c", 'cd "$1" && sha256sum -c --quiet SHA256SUMS', "sh", m.bundle("tools"))  # they run as root
    for folder, board in (("main", "main"), ("mmu", "mmu"), ("main-rollback", "main")):
        m.run("sh", "-c", 'cd "$1" && sha256sum -c --quiet SHA256SUMS', "sh", m.bundle(folder))
        with open(m.bundle(folder, "klipper.dict"), encoding="utf-8") as f:
            bad = check_dict.problems(board, json.load(f))
        if bad:
            raise Stop(f"{folder}: wrong interface: {bad}")


def preflight(m):
    check_bundle(m)
    m.guard()
    saved = m.run("docker", "exec", "klipper", "cat", "/home/klipper/printer_data/sp_mmu_data.cfg")
    with open(os.path.join(m.out, "sp_mmu_data.cfg"), "w", encoding="utf-8") as f:
        f.write(saved)
    m.containers("stop")
    m.reconnect_usb()
    if not m.wait_usb(MMU_USB, 20):
        raise Stop("the MMU did not come back after a USB reconnection")
    m.say("preflight OK. The Pi cannot power-cycle the MMU: if it hangs, someone must press its RESET")


def mmu_version(m):
    """What the MMU reports, or None if it cannot be asked."""
    try:
        return m.sd("version", glob.glob(MMU_GLOB)[0], "stm32g0b1xx")["version"]
    except (Stop, IndexError, subprocess.TimeoutExpired) as e:
        m.say(f"no version from the MMU: {e}")
        return None


def mmu(m):
    check_bundle(m)
    m.containers("stop")
    m.power("off")
    want = target(m, "mmu")
    if DFU_USB not in usb_ids():
        for attempt in range(1, 4):
            ports = glob.glob(MMU_GLOB)
            if ports:
                enter_dfu(ports[0])
            if ports and m.wait_usb(DFU_USB, 10):
                break
            m.say(f"DFU attempt {attempt} failed; nothing has been erased")
            m.reconnect_usb()
            m.wait_usb(MMU_USB, 20)
        else:
            raise Stop("the MMU did not enter DFU; its firmware is unchanged")
    backup = os.path.join(m.out, "mmu-backup.bin")
    if not os.path.exists(backup):  # a repeated run must not replace the original
        one, two = m.read_flash("mmu-read1.bin"), m.read_flash("mmu-read2.bin")
        if one != two or one[:4] == b"\xff" * 4:
            raise Stop("the two reads of the MMU flash differ or are blank; nothing written")
        with open(backup, "wb") as f:
            f.write(one)
        m.say("MMU firmware backed up (two identical reads)")
    with open(m.bundle("mmu", "klipper.bin"), "rb") as f:
        flash_mmu(m, f.read())
    m.say("MMU written and verified")
    if m.start_firmware() and mmu_version(m) == want:
        m.say(f"MMU runs {want}")
        return
    m.say("the MMU does not run the new firmware: restoring the backup, once")
    raise Stop(f"new MMU firmware rejected; backup restored, on the bus: {write_backup(m)}")


def write_backup(m):
    """Put the original MMU firmware back. True if the MMU is on the bus afterwards."""
    if not m.wait_usb(DFU_USB, 5):
        for port in glob.glob(MMU_GLOB):
            enter_dfu(port)
        if not m.wait_usb(DFU_USB, 10):
            raise Stop("the MMU is not in DFU: recover it with its BOOT button")
    with open(os.path.join(m.out, "mmu-backup.bin"), "rb") as f:
        flash_mmu(m, f.read())
    return m.start_firmware()


def restore_mmu(m):
    m.containers("stop")
    m.power("off")
    if not write_backup(m):
        raise Stop("backup written and verified, but the MMU is not on the bus")
    m.say("MMU backup restored")


def klippy_ready(m, started, seconds=180):
    """Ready after Moonraker's own restart, which comes 12 s after power-on."""
    while time.time() - started < seconds:
        try:
            if time.time() - started > 20 and m.api("/server/info")["klippy_state"] == "ready":
                return True
        except (OSError, urllib.error.URLError, KeyError, ValueError):
            pass
        time.sleep(1)
    return False


def versions(m):
    s = m.objects("mcu&mcu%20PICO_MMU")
    return {"mcu": s["mcu"]["mcu_version"], "mmu": s["mcu PICO_MMU"]["mcu_version"],
            "mmu_chip": s["mcu PICO_MMU"]["mcu_constants"]["MCU"]}


def power_cycles(m, count):
    """Power-on series. Records every loss of the MMU instead of hiding it."""
    results = []
    for i in range(1, count + 1):
        started = time.time()
        m.power("on")
        ready = klippy_ready(m, started)
        errors = [x for x in m.run("journalctl", "-k", "--no-pager", "-o", "cat", "--since", f"@{int(started)}"
                                   ).splitlines() if USB_ERRORS.search(x)]
        chip = versions(m)["mmu_chip"] if ready else None
        good = ready and chip == "stm32g0b1xx" and not errors
        results.append(good)
        m.say(f"power-on {i}/{count}: {'ok' if good else 'FAILED'} ready={ready} mmu={chip} usb_errors={len(errors)}"
              + (f" first: {errors[0]}" if errors else ""))
        time.sleep(5)
        m.power("off")
        time.sleep(15)
        if not good:
            m.reconnect_usb()
            if not m.wait_usb(MMU_USB, 20):
                raise Stop("the MMU is off the bus and a USB reconnection does not bring it back")
            time.sleep(75)  # the fallback watcher waits up to 60 s between restarts
    m.say(f"series: {sum(results)}/{count} good")
    return results


def stability(m):
    """Measures; it only blocks if the MMU never works or cannot be recovered.

    A USB error here does not undo the update: the count is the result (#136).
    """
    m.containers("start")
    time.sleep(20)
    results = power_cycles(m, m.cycles)
    if not any(results):
        raise Stop("Klippy never reached ready with the real MMU")


def mainboard(m):
    check_bundle(m)
    m.containers("stop")
    want = target(m, "main")
    m.power("on")
    time.sleep(25)
    port = glob.glob(MAIN_GLOB)
    if not port:
        raise Stop("the main board is not on the bus")
    card = os.path.join(m.out, "card")
    os.makedirs(card, exist_ok=True)
    listing = m.sd("list", port[0], "/fw/out/card")
    m.say(f"card readable, board runs {listing['version']}, files: {[f['name'] for f in listing['files']]}")
    for attempt in (1, 2):
        try:
            sent = m.sd("upload", port[0], "/fw/fw-bundle/main/klipper.bin", timeout=600)
        except (Stop, subprocess.TimeoutExpired) as e:
            # A half-written .bin would be flashed at the next power-on.
            m.say(f"upload failed: {e}")
            try:
                m.sd("clean", port[0])
            except (Stop, subprocess.TimeoutExpired):
                m.keep_power = True
                raise Stop("a partial .bin may be on the card: DO NOT power-cycle the printer, "
                           "take the card out first") from e
            raise Stop("upload failed and the card was cleaned; the main board is unchanged") from e
        m.say(f"firmware on the card, SHA-1 verified: {sent['files']}")
        m.power("off")
        time.sleep(20)
        m.power("on")
        m.say("bootloader flashing: leaving the power alone for 60 s")
        time.sleep(60)
        try:
            version = m.sd("version", glob.glob(MAIN_GLOB)[0], "stm32f103xe")["version"]
        except (Stop, IndexError, subprocess.TimeoutExpired) as e:
            m.say(f"no answer from the main board: {e}")
            version = None
        action = mainboard_action(version, want, attempt)
        m.say(f"main board runs {version}, wanted {want}: {action}")
        if action == "done":
            m.say(f"card cleaned: {m.sd('clean', glob.glob(MAIN_GLOB)[0])['files']}")
            return
        if action == "stop":
            try:  # a .bin left on the card would be flashed at some later power-on
                m.say(f"card cleaned: {m.sd('clean', glob.glob(MAIN_GLOB)[0])['files']}")
            except (Stop, IndexError, subprocess.TimeoutExpired) as e:
                m.say(f"could not clean the card, take the .bin off it by hand: {e}")
            raise Stop("main board not updated: see 'Main board' under recovery in docs/firmware-update.md")


def final(m):
    m.containers("start")
    time.sleep(20)
    results = power_cycles(m, 5)
    started = time.time()
    m.power("on")
    if not klippy_ready(m, started):
        raise Stop("Klippy is not ready at the end")
    got = versions(m)
    s = m.objects("configfile=warnings&extruder=temperature&heater_bed=temperature")
    m.say(f"versions {got}")
    m.say(f"extruder {s['extruder']['temperature']} C, bed {s['heater_bed']['temperature']} C, "
          f"warnings {s['configfile'].get('warnings')}")
    if (got["mcu"], got["mmu"]) != (target(m, "main"), target(m, "mmu")):
        raise Stop("the versions do not match the bundle")
    if not all(results):
        raise Stop(f"both boards run the new firmware, but only {sum(results)}/5 power-ons were good")
    m.say("FINAL OK, 5/5 power-ons good")


def on_signal(number, _frame):
    for each in (signal.SIGTERM, signal.SIGINT):
        signal.signal(each, signal.SIG_IGN)  # a second one must not cut the cleanup
    raise Stop(f"signal {number}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("phases", nargs="+", choices=PHASES)
    parser.add_argument("--dir", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    parser.add_argument("--image", required=True, help="klipper image already on the Pi")
    parser.add_argument("--cycles", type=int, default=20)
    parser.add_argument("--card-checked", action="store_true",
                        help="you checked that the SD card has no .bin the board has not already flashed")
    args = parser.parse_args(argv)
    if POWER_ON_PHASES & set(args.phases) and not args.card_checked:
        parser.error("the bootloader flashes any new .bin on the card at every power-on: "
                     "check the card, then add --card-checked")
    m = Machine(os.path.abspath(args.dir), args.image)
    m.cycles = args.cycles
    lock = open(os.path.join(m.out, "lock"), "w", encoding="ascii")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another run holds the lock", file=sys.stderr)
        return 2
    state = os.path.join(m.out, "state.json")
    code, phase = 0, None
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, on_signal)
    try:
        for phase in args.phases:
            m.say(f"=== {phase}")
            globals()[phase.replace("-", "_")](m)
            with open(state, "w", encoding="utf-8") as f:
                json.dump({"last_ok": phase, "time": time.time()}, f)
    except Exception as e:  # whatever failed, leave the printer off and the stack up
        m.say(f"STOPPED in {phase}: {type(e).__name__}: {e}")
        code = 1
    try:
        if not m.keep_power:
            m.power("off")
    except Exception as e:
        m.say(f"could not switch the printer off: {e}")
        code = 1
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, signal.SIG_IGN)  # nothing may cut the container start
    if m.klipper_stopped:
        time.sleep(5)
        try:
            m.containers("start")
        except Exception as e:
            m.say(f"could not start the containers: {e}")
            code = 1
    m.say("printer off, containers started" if not code else "ended with errors")
    return code


if __name__ == "__main__":
    sys.exit(main())
