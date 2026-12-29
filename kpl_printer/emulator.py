"""A software KPL printer. Strict on purpose: unknown commands raise an error,
so it doubles as a check on everything the driver sends."""
from __future__ import annotations

from PIL import Image

from .kpl import KR_PARAM_SIZE, MODELS


class ProtocolError(Exception):
    pass


class Emulator:
    def __init__(self, model="kr203", on_page=None, xml: bool | None = None):
        self.model = MODELS[model]
        self.kr = self.model.dialect == "kr"
        self.xml = self.kr if xml is None else xml
        self.on_page = on_page or (lambda img: None)
        self.buf, self.rows, self.params = bytearray(), [], {}
        self.codes: set[int] = set()  # active status codes, set by tests
        self.log: list[str] = []
        self.pages = 0

    def feed(self, data: bytes) -> bytes:
        self.buf += data
        out = b""
        while self.buf:
            step = self._one()
            if step is None:
                break
            n, reply = step
            del self.buf[:n]
            out += reply
        return out

    def _wrap(self, inner: str) -> bytes:
        return ('<?xml version="1.0" encoding="UTF-8" standalone="yes" ?>\n<zebra-eltron-personality>'
                '<model module="Application">KR203</model><uptime>1</uptime>'
                f"{inner}</zebra-eltron-personality>").encode()

    def _status(self) -> bytes:
        if self.xml:
            codes = "".join(f'<code value="{c}" group="1" />' for c in sorted(self.codes or {0}))
            return self._wrap(f"<status>{codes}</status>")
        return b"\x15" + bytes([min(self.codes)]) if self.codes else b"\x06"

    def _one(self):
        b, kr = self.buf, self.kr
        need = lambda n: len(b) >= n
        c = b[0]
        if c == 0:
            return 1, b""
        if c == 0x05:
            self.log.append("eject")
            return 1, b""
        if c in (0x1E, 0x1F):
            size = 2 if kr else 1
            if not need(size):
                return None
            self._cut("partial cut" if c == 0x1F else f"cut, present {b[1] if kr else 50}")
            return size, b""
        if c != 0x1B:
            raise ProtocolError(f"unexpected byte 0x{c:02x} after {self.log[-1:] or 'start'}")
        if not need(2):
            return None
        c = b[1]
        if c == 0x1E:
            self._cut("cut")
            return 2, b""
        if c == 0x73:                # s
            if not need(3) or not need(3 + b[2]):
                return None
            if not b[2]:
                raise ProtocolError("graphics line of length 0")
            if not self._stopped():
                self.rows.append(bytes(b[3:3 + b[2]]))
            return 3 + b[2], b""
        if c in (0x4A, 0x6A, 0x06, 0x0C, 0x50) or (c == 0x26 and need(3) and b[2] in (0x04, 0x46)):
            size = 4 if c == 0x26 and kr else 3
            if not need(size):
                return None
            n, reply = b[2], b""
            if c == 0x4A:
                if not n:
                    raise ProtocolError("feed of 0")
                self.rows += [b""] * n if not self._stopped() else []
            elif c == 0x06:
                if self.xml:
                    tag = "nak_marker" if self._stopped() else "ack_marker"
                    reply = self._wrap(f'<status><{tag} value = "{n}" /></status>')
                elif not self._stopped():
                    reply = bytes([n])
            elif c == 0x0C and kr:
                raise ProtocolError("ESC FF is not a KR203 command")
            else:
                self.log.append(f"{chr(c) if c > 31 else 'present'} {n}")
            return size, reply
        if c == 0x05:
            if not need(3):
                return None
            if b[2] == 1:
                return 3, self._status()
            if b[2] in (0x50, 0x51):
                if not need(4):
                    return None
                v = self.params.get(b[3], 0)
                size = KR_PARAM_SIZE.get(b[3], 1) if kr else 1
                if self.xml:
                    return 4, self._wrap(f'<parameters tray="0"><parameter id="{b[3]}" current="{v}" />'
                                         "</parameters>")
                return 4, v.to_bytes(size, "big")
            return 3, b""
        if c == 0x26:
            if not need(4):
                return None
            if b[2] != (0x70 if kr else 0x50):
                raise ProtocolError(f"wrong parameter opcode {chr(b[2])!r} for {self.model.title}")
            size = KR_PARAM_SIZE.get(b[3]) if kr else 1
            if size is None:
                raise ProtocolError(f"unknown parameter {b[3]}")
            if not need(4 + size):
                return None
            self.params[b[3]] = int.from_bytes(b[4:4 + size], "big")
            return 4 + size, b""
        if c in (0x3F, 0x40, 0x23, 0x67, 0x70):
            self.log.append(f"ESC {chr(c)}")
            return 2, b""
        raise ProtocolError(f"unknown command ESC 0x{c:02x}")

    def _stopped(self):
        return bool(self.codes & {1, 2, 3, 4, 5, 6})

    def _cut(self, how):
        self.log.append(how)
        if not self.rows or self._stopped():
            return
        width = self.model.width
        stride = (width + 7) // 8
        if max(map(len, self.rows)) > stride:
            width = self.model.max_width
            stride = (width + 7) // 8
        img = Image.frombytes("1", (width, len(self.rows)),
                              b"".join(r[:stride].ljust(stride, b"\0") for r in self.rows))
        self.rows = []
        self.pages += 1
        self.on_page(img)
