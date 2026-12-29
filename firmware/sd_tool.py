"""Talk to the main board's SD slot over its serial link, inside the klipper image.

Usage (with Klipper's virtualenv, and nothing else holding the port):
  sd_tool.py list <device> [<out-dir>]       read-only: mount the card, list its root; save the
                                             running dictionary and the card's .bin files
  sd_tool.py upload <device> <klipper.bin>   write the firmware under a new name, verify it
  sd_tool.py clean <device>                  delete every .bin in the card's root
  sd_tool.py version <device> <mcu>          firmware version the board runs now

Uses the MCUConnection class of Klipper's own scripts/spi_flash. The last line on
stdout is one JSON object. "upload" verifies the copy by SHA-1. The board's
bootloader reads the card at power-on, so switch the printer off and on to flash.
"upload" deletes every .bin in the card's root (Klipper's uploader does that): run
"list" with an <out-dir> first. The bootloader flashes any .bin whose name differs
from the last one it flashed at EVERY power-on, so never leave a stray one there.
"""
import json
import os
import sys
import zlib

KLIPPER = os.environ.get("KLIPPER_DIR", "/home/klipper/klipper")
sys.path[:0] = [os.path.join(KLIPPER, "scripts/spi_flash"), os.path.join(KLIPPER, "klippy")]

import board_defs  # noqa: E402
import fatfs_lib  # noqa: E402
import reactor  # noqa: E402
import spi_flash  # noqa: E402

BOARD = "creality-v4.2.2"  # same chip and SD wiring; proven on this board by "list"
BAUD = 250000


def session(device, task, mcu=None):
    """Run task(conn) on a fresh connection and return its result."""
    config = dict(board_defs.lookup_board(BOARD), fast_spi=False)
    if mcu:
        config["mcu"] = mcu
    result = {}
    k_reactor = reactor.Reactor()
    conn = spi_flash.MCUConnection(k_reactor, spi_flash.translate_serial_to_tty(device)[1], BAUD, config)

    def run(_eventtime):
        try:
            conn.connect()
            result["value"] = task(conn)
        except Exception as e:  # reported by the caller, after the port is released
            result["error"] = e
        k_reactor.end()

    k_reactor.register_callback(run)
    try:
        k_reactor.run()
    finally:
        conn.disconnect()
        k_reactor.finalize()
    if "error" in result:
        raise result["error"]
    return result["value"]


def reset_if_configured(conn):
    if conn.check_need_restart():
        conn.reset()
    return True


def list_card(conn, out_dir=None):
    conn.configure_mcu(printfunc=lambda line: print("  ", line))
    files = [
        {"name": f["name"].decode("utf-8", "replace"), "size": f["size"], "dir": f["is_dir"]}
        for f in conn.fatfs.list_sd_directory("")
    ]
    info = {k: v.decode("ascii", "replace") if isinstance(v, bytes) else v
            for k, v in conn.fatfs.get_disk_info().items()}
    if out_dir:
        raw = conn.raw_dictionary
        with open(os.path.join(out_dir, "running.dict"), "wb") as f:
            f.write(raw if raw[:1] == b"{" else zlib.decompress(raw))
        for entry in files:
            name = os.path.basename(entry["name"])
            if not entry["dir"] and name.lower().endswith(".bin"):
                saved = os.path.join(out_dir, name)
                if os.path.exists(saved):  # keep the copy from an earlier run
                    os.replace(saved, f"{saved}.{int(os.path.getmtime(saved))}")
                with conn.fatfs.open_file(name, "r") as src, open(saved, "wb") as dst:
                    while chunk := src.read(4096):
                        dst.write(chunk)
                if os.path.getsize(os.path.join(out_dir, name)) != entry["size"]:
                    raise OSError(f"short read of {name}")
    version = conn._serial.get_msgparser().get_version_info()[0]
    conn.reset()
    return {"files": files, "disk": info, "version": version}


def clean(conn, mount=True):
    if mount:
        conn.configure_mcu(printfunc=lambda line: print("  ", line))
    for f in conn.fatfs.list_sd_directory(""):
        name = f["name"].decode("utf-8", "replace")
        if not f["is_dir"] and name.lower().endswith(".bin"):
            conn.fatfs.remove_item(name)
    left = [f["name"].decode("utf-8", "replace") for f in conn.fatfs.list_sd_directory("")]
    if mount:
        conn.reset()
    return {"files": left}


def upload(conn, path):
    conn.board_config["klipper_bin_path"] = path
    conn.configure_mcu(printfunc=lambda line: print("  ", line))
    clean(conn, mount=False)
    checksum = conn.sdcard_upload()
    files = [f["name"].decode("utf-8", "replace") for f in conn.fatfs.list_sd_directory("")]
    conn.reset()
    return {"sha1": checksum, "files": files}


def main(argv):
    if len(argv) < 3 or argv[1] not in ("list", "upload", "clean", "version"):
        print(__doc__, file=sys.stderr)
        return 2
    action, device = argv[1:3]
    fatfs_lib.check_fatfs_build(spi_flash.output)
    if action == "version":
        out = {"version": session(device, lambda c: c._serial.get_msgparser().get_version_info()[0], argv[3])}
    else:
        session(device, reset_if_configured)
        spi_flash.time.sleep(3)
        if action == "list":
            out = session(device, lambda c: list_card(c, argv[3] if len(argv) > 3 else None))
        elif action == "clean":
            out = session(device, clean)
        else:
            out = session(device, lambda c: upload(c, argv[3]))
    print()
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
