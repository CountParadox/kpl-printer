"""Command line interface."""
from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import time
import tomllib

from . import __version__, escpos, raster
from .device import DeviceError, discover
from .driver import ModelUnknown, PrintError, Printer
from .escpos import Options, Page
from .kpl import ESC, KR_PARAM_SIZE, MODELS, Settings
from .status import BLOCKING, describe

CONFIG = "/etc/kpl-printer.toml"
KEYS = {"media", "page_length_mm", "darkness", "speed", "present_mm", "eject", "allow_partial_cut"}


def load_config(path):
    if path is None and not os.path.exists(CONFIG):
        return {}
    with open(path or CONFIG, "rb") as f:
        return tomllib.load(f)


def make_printer(args, cfg):
    p = dict(cfg.get("printer", {}))
    for k in ("device", "model", "darkness", "speed", "present_mm"):
        if getattr(args, k, None) is not None:
            p[k] = getattr(args, k)
    if getattr(args, "eject", False):
        p["eject"] = True
    unknown = set(p) - KEYS - {"device", "model", "width_mm", "hold_timeout", "reprint", "params"}
    if unknown:
        raise ValueError(f"unknown [printer] settings: {', '.join(sorted(unknown))}")
    s = Settings(**{k: v for k, v in p.items() if k in KEYS},
                 params={int(k): v for k, v in p.get("params", {}).items()})
    width = args.width_mm or p.get("width_mm")
    return Printer(p.get("device", "auto"), p.get("model", "auto"), s, width * 8 if width else None,
                   p.get("hold_timeout", 600), p.get("reprint", 1))


def read_input(name):
    if name in (None, "-"):
        return sys.stdin.buffer.read()
    with open(name, "rb") as f:
        return f.read()


def send(printer, pages, args):
    if not pages:
        print("nothing to print", file=sys.stderr)
        return 1
    if args.preview:
        for i, p in enumerate(pages):
            root, ext = os.path.splitext(args.preview)
            path = args.preview if len(pages) == 1 else f"{root}-{i + 1}{ext or '.png'}"
            p.image.convert("L").point(lambda v: 255 - v).save(path)
            print(path)
        return 0
    for p in pages * args.copies:
        print("printed" if printer.print_page(p) else "sent (printer gave no confirmation)")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="kplprint", description="Driver for Zebra KPL kiosk printers")
    ap.add_argument("--version", action="version", version=__version__)
    ap.add_argument("-c", "--config", help=f"config file (default {CONFIG})")
    ap.add_argument("-d", "--device", help="auto, /dev/usb/lp0, tcp://host:port or emulate:DIR")
    ap.add_argument("-m", "--model", choices=["auto", *MODELS])
    ap.add_argument("--width-mm", type=int, help="printable width")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def printing(name, help):
        s = sub.add_parser(name, help=help)
        s.add_argument("file", nargs="?", help="file, or - for standard input")
        s.add_argument("-n", "--copies", type=int, default=1)
        s.add_argument("-o", "--preview", metavar="PNG", help="write a PNG instead of printing")
        s.add_argument("--darkness", type=int)
        s.add_argument("--speed", type=int)
        s.add_argument("--present-mm", type=int, dest="present_mm")
        s.add_argument("--eject", action="store_true", help="push the receipt right out")
        return s
    s = printing("image", "print a picture")
    s.add_argument("--dither", choices=["auto", "floyd", "ordered", "threshold"], default="auto")
    s.add_argument("--threshold", type=int, default=128)
    s.add_argument("--rotate", choices=["0", "90", "180", "270", "auto"], default="0")
    s.add_argument("--no-scale", action="store_true", help="only shrink, never enlarge")
    s.add_argument("--gamma", type=float, default=1.0, help="above 1 lightens")
    printing("text", "print plain text")
    printing("escpos", "print an ESC/POS file")
    s = sub.add_parser("raw", help="send KPL bytes unchanged")
    s.add_argument("file", nargs="?")
    s.add_argument("--reply", type=float, default=0, metavar="SECONDS", help="print the reply")
    sub.add_parser("status", help="show printer status")
    sub.add_parser("devices", help="list attached printers")
    s = sub.add_parser("param", help="read or set a printer parameter")
    s.add_argument("number", type=int)
    s.add_argument("value", type=int, nargs="?")
    s.add_argument("--store", action="store_true",
                   help="save ALL current parameters to flash as power-on defaults")
    sub.add_parser("selftest", help="print the built-in test page")
    sub.add_parser("calibrate", help="calibrate the media sensor (feeds paper)")
    s = sub.add_parser("decode", help="render a KPL file to PNG")
    s.add_argument("file")
    s.add_argument("outdir")
    sub.add_parser("serve", help="run the ESC/POS, raw and IPP services")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("PIL").setLevel(logging.INFO)
    try:
        return run(args)
    except (DeviceError, PrintError, OSError, ValueError, tomllib.TOMLDecodeError) as e:
        print(f"kplprint: {e}", file=sys.stderr)
        return 1


def run(args):
    if args.cmd == "devices":
        for path, ident in discover():
            print(path, ident)
        return 0
    cfg = load_config(args.config)
    if args.cmd == "decode":
        from .device import EmulatedDevice
        dev = EmulatedDevice(args.model if args.model not in (None, "auto") else "kr203", args.outdir)
        dev.write(read_input(args.file))
        print(f"{dev.emu.pages} page(s); events: {', '.join(dev.emu.log) or 'none'}")
        return 0
    if args.cmd in ("image", "text", "escpos") and args.preview and args.model is None \
            and cfg.get("printer", {}).get("model", "auto") == "auto":
        args.model = "kr203"         # previews need no printer
    told = False
    while True:
        try:
            printer = make_printer(args, cfg)
            break
        except ModelUnknown as err:
            if args.cmd != "serve":
                raise
            if not told:
                logging.warning("%s. Waiting.", err)
                told = True
            time.sleep(5)
    e = cfg.get("escpos", {})
    opts = Options(printer.width, e.get("encoding", "auto"), e.get("font"), e.get("font_bold"))
    if args.cmd == "image":
        from io import BytesIO
        from PIL import Image
        img = raster.prepare(Image.open(BytesIO(read_input(args.file))), printer.width,
                             dither=args.dither, threshold=args.threshold, rotate=args.rotate,
                             scale="none" if args.no_scale else "fit", gamma=args.gamma)
        return send(printer, [Page(img)], args)
    if args.cmd in ("text", "escpos"):
        data = read_input(args.file)
        if args.cmd == "text":       # never let stray control codes act as commands
            data = bytes(b for b in data if b >= 32 or b in (9, 10))
        return send(printer, escpos.render(data, opts), args)
    if args.cmd == "raw":
        sys.stdout.buffer.write(printer.send_raw(read_input(args.file), args.reply))
        return 0
    if args.cmd == "status":
        codes = printer.status()
        if codes is None:
            print("no answer from printer")
            return 2
        print(describe(codes))
        return 1 if codes & BLOCKING else 0
    if args.cmd == "param":
        n, kr = args.number, printer.model.dialect == "kr"
        if args.value is not None:
            data = printer.encoder.param(n, args.value)
            if args.store:
                data += ESC + b"&\x04" + (b"\x01" if kr else b"")
            printer.send_raw(data)
        reply = printer.send_raw(ESC + b"\x05P" + bytes([n]), 3)
        if b"<" in reply:
            import re
            m = re.search(rb'<parameter\s+id="%d"\s+current="(-?\d+)"' % n, reply)
            print(m[1].decode() if m else reply.decode("utf-8", "replace"))
        else:
            size = KR_PARAM_SIZE.get(n, 4) if kr else 1
            print(int.from_bytes(reply[-size:], "big") if reply else "no answer from printer")
        return 0 if reply else 2
    if args.cmd == "selftest":
        printer.send_raw(ESC + b"P\0")
        return 0
    if args.cmd == "calibrate":
        printer.send_raw(ESC + b"#")
        return 0
    if args.cmd == "serve":
        from .server import start
        start(printer, cfg)
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        signal.pause()
    return 0


if __name__ == "__main__":
    sys.exit(main())
