"""Byte transports: usblp character device, TCP, or the built-in emulator."""
from __future__ import annotations

import errno
import glob
import os
import select
import socket
import time
from urllib.parse import urlparse

from .kpl import model_from_device_id


class DeviceError(Exception):
    sent = False                     # True if print data had already gone out


def discover() -> list[tuple[str, str]]:
    """(path, IEEE 1284 id) of each attached Zebra kiosk printer."""
    found = []
    for path in sorted(glob.glob("/sys/class/usbmisc/lp*")):
        try:
            with open(f"{path}/device/ieee1284_id") as f:
                ident = f.read().strip()
        except OSError:
            continue
        if "CMD:KPL" in ident.replace(" ", "").upper() or model_from_device_id(ident):
            found.append((f"/dev/usb/{os.path.basename(path)}", ident))
    return found


class FdDevice:
    """Non-blocking file descriptor I/O with timeouts."""

    def __init__(self, fd: int, name: str, sock=None):
        self.fd, self.name, self.sock = fd, name, sock

    def write(self, data: bytes, stall: float = 30.0):
        view, last = memoryview(data), time.monotonic()
        while view:
            if time.monotonic() - last > stall:
                raise DeviceError(f"{self.name}: printer accepted no data for {stall:.0f} s")
            if not select.select([], [self.fd], [], 1.0)[1]:
                continue
            try:
                n = os.write(self.fd, view[:4096])
            except BlockingIOError:
                time.sleep(0.02)
                continue
            except OSError as e:
                if e.errno == errno.ENOSPC:      # usblp: printer signals paper out
                    time.sleep(0.5)
                    continue
                raise DeviceError(f"{self.name}: {e.strerror}") from e
            if n:
                view, last = view[n:], time.monotonic()

    def read(self, timeout: float) -> bytes:
        """Whatever arrives within timeout, or b""."""
        end = time.monotonic() + timeout
        while (left := end - time.monotonic()) > 0:
            if not select.select([self.fd], [], [], left)[0]:
                return b""
            try:
                data = os.read(self.fd, 4096)
            except BlockingIOError:
                data = b""
            except OSError as e:
                raise DeviceError(f"{self.name}: {e.strerror}") from e
            if data:
                return data
            if self.sock:
                raise DeviceError(f"{self.name}: connection closed")
            time.sleep(0.02)         # usblp completes empty reads
        return b""

    def close(self):
        self.sock.close() if self.sock else os.close(self.fd)


class EmulatedDevice:
    name = "emulator"

    def __init__(self, model: str, outdir: str | None):
        from .emulator import Emulator
        self.outdir, self.out = outdir, b""
        if outdir:
            os.makedirs(outdir, exist_ok=True)
        self.emu = Emulator(model, self._save)

    def _save(self, img):
        if self.outdir:
            path = f"{self.outdir}/{time.time_ns()}.png"
            img.convert("L").point(lambda v: 255 - v).save(path)

    def write(self, data, stall=0):
        self.out += self.emu.feed(bytes(data))

    def read(self, timeout):
        out, self.out = self.out, b""
        if not out:
            time.sleep(min(timeout, 0.05))
        return out

    def close(self):
        pass


def open_device(spec: str, model: str = "kr203"):
    if spec == "emulate" or spec.startswith("emulate:"):
        return EmulatedDevice(model, spec.partition(":")[2] or None)
    if spec.startswith("tcp://"):
        u = urlparse(spec)
        try:
            s = socket.create_connection((u.hostname, u.port or 9100), timeout=10)
        except OSError as e:
            raise DeviceError(f"{spec}: {e}") from e
        s.setblocking(False)
        return FdDevice(s.fileno(), spec, s)
    if spec == "auto":
        found = discover()
        if not found:
            raise DeviceError("no KPL printer found on USB (is it on, and is the usblp module loaded?)")
        spec = found[0][0]
    try:
        return FdDevice(os.open(spec, os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC), spec)
    except OSError as e:
        hint = {errno.EBUSY: " (in use; if the daemon is running, use --device tcp://127.0.0.1:9101)",
                errno.EACCES: " (install the udev rule, or join the lp group)"}.get(e.errno, "")
        raise DeviceError(f"{spec}: {e.strerror}{hint}") from e
