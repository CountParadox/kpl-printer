"""KPL (Kiosk Printer Language) encoding and per-model differences.

Sources: KR203 KPL Programming Manual P1066584-001, TTP 2100 Technical Manual
P1003640-004, TTP 7030 Technical Manual P1003636-003.  TTP 2000 and TTP 8200
facts come only from Zebra's 2016 CUPS package, so they are less certain.
"""
from __future__ import annotations

from dataclasses import dataclass, field

ESC = b"\x1b"
DOTS_PER_MM = 8
# Shorter blank runs are sent as blank dot lines: the manual warns that rapid
# changes between feed speed and print speed hurt quality.
MIN_FEED_RUN = 24


@dataclass(frozen=True)
class Model:
    key: str
    title: str
    dialect: str                     # "kr" or "ttp"
    width: int                       # default printable width in dots
    max_width: int                   # most dots a line can carry
    media_mm: int                    # paper width that goes with `width`
    speeds: tuple[int, ...] = ()     # mm/s for TTP speed levels 1..n
    max_level: int = 17
    mark_param: tuple[int, int] = (36, 2)
    partial_cut: bool = False
    present_steps: tuple[tuple[int, int], ...] = ()  # (mm, n) if n is not in mm


MODELS = {m.key: m for m in (
    Model("kr203", "KR203", "kr", 576, 640, 80, partial_cut=True),
    Model("ttp2000", "TTP 2000", "ttp", 576, 640, 80, max_level=19, partial_cut=True),
    Model("ttp2100", "TTP 2100", "ttp", 576, 640, 80, mark_param=(35, 1), partial_cut=True,
          speeds=(47, 48, 49, 50, 51, 52, 53, 55, 57, 61, 65, 70, 77, 86, 96, 107, 123)),
    Model("ttp7030", "TTP 7030", "ttp", 832, 832, 112,
          speeds=(21, 27, 32, 37, 41, 45, 48, 52, 55, 57, 60, 63, 66, 68, 71, 73, 75),
          present_steps=((0, 0), (10, 6), (20, 15), (30, 21), (40, 27), (50, 33), (60, 36),
                         (100, 52), (150, 67), (200, 79), (250, 95))),
    Model("ttp8200", "TTP 8200", "ttp", 1728, 1728, 216),
)}

# KR203 parameter sizes in bytes. A wrong size desynchronises the command stream.
KR_PARAM_SIZE = {
    6: 2, 7: 2, 8: 1, 9: 2, 31: 2, 34: 1, 35: 1, 37: 2, 39: 1, 40: 1, 41: 1, 45: 2, 46: 1,
    47: 2, 48: 1, 49: 1, 51: 1, 53: 1, 57: 1, 58: 1, 65: 1, 66: 1, 67: 1, 68: 1, 70: 1,
    71: 1, 75: 2, 80: 1, 81: 2, 82: 2, 83: 2, 84: 2,
}


def model_from_device_id(text: str) -> str | None:
    """Guess the model key from an IEEE 1284 device ID string."""
    t = text.upper().replace(" ", "").replace("-", "")
    if "KR203" in t:
        return "kr203"
    if "TTP" not in t:
        return None
    n = t.split("TTP", 1)[1][:4]
    if n[:2] == "20":
        return "ttp2000"
    if n[:2] == "21":
        return "ttp2100"
    if n[:2] == "70":
        return "ttp7030"
    if n[:2] == "82":
        return "ttp8200"
    return None


@dataclass
class Settings:
    media: str = "roll"              # "roll", or "mark" for black mark / label stock
    page_length_mm: int | None = None
    darkness: int | None = None      # KR203: percent 5-150. TTP: level 1-15
    speed: int | None = None         # mm/s, or a raw level where Zebra gives no table
    present_mm: int = 50
    eject: bool = False              # push the receipt right out after cutting
    allow_partial_cut: bool = False
    params: dict[int, int] = field(default_factory=dict)


class Encoder:
    def __init__(self, model: Model, settings: Settings | None = None):
        self.model = model
        self.s = settings or Settings()

    def param(self, number: int, value: int) -> bytes:
        if self.model.dialect == "kr":
            size = KR_PARAM_SIZE.get(number)
            if size is None:
                raise ValueError(f"KR203 has no writable parameter {number}")
            return ESC + b"&p" + bytes([number]) + value.to_bytes(size, "big", signed=value < 0)
        if not 1 <= number <= 255:
            raise ValueError(f"bad parameter number {number}")
        return ESC + b"&P" + bytes([number]) + value.to_bytes(1, "big", signed=value < 0)

    def setup(self, width: int) -> bytes:
        """Per-job settings. These are temporary; nothing is written to flash."""
        m, s, kr = self.model, self.s, self.model.dialect == "kr"
        out = [self.param(49, 1)]    # feed the last lines past the cutter before cutting
        if width != m.width and m.max_width == 640:
            out.append(self.param(48, -(-width // DOTS_PER_MM)))
        mark = s.media == "mark"
        number, on = m.mark_param if not kr else (35, 1)
        out.append(self.param(number, on if mark else (1 if number == 36 else 0)))
        if s.page_length_mm:
            if kr:
                out.append(self.param(37, max(11, min(600, s.page_length_mm))))
            else:
                hi, lo = divmod(min(65535, s.page_length_mm * DOTS_PER_MM), 256)
                out += [self.param(37, hi), self.param(38, lo)]
        if s.darkness is not None:
            if kr:
                # Linear fit of the manual's burn time table (100% = 120/546 us).
                pct = max(5, min(150, s.darkness))
                out += [self.param(6, max(10, round(pct * 1.2))), self.param(7, round(pct * 5.467))]
            else:
                out.append(self.param(7, max(1, min(15, s.darkness))))
        if s.speed is not None:
            if kr:
                out.append(self.param(8, max(50, min(175, s.speed))))
            elif m.speeds:
                level = min(range(len(m.speeds)), key=lambda i: abs(m.speeds[i] - s.speed)) + 1
                out.append(self.param(8, level))
            else:
                out.append(self.param(8, max(1, min(m.max_level, s.speed))))
        out += [self.param(int(n), v) for n, v in s.params.items()]
        return b"".join(out)

    @staticmethod
    def feed(lines: int) -> bytes:
        full, rest = divmod(lines, 255)
        return (ESC + b"J\xff") * full + (ESC + b"J" + bytes([rest]) if rest else b"")

    def raster(self, img) -> bytes:
        """Encode a mode "1" image in which set pixels are ink."""
        if img.width > self.model.max_width:
            raise ValueError(f"image is {img.width} dots wide, limit is {self.model.max_width}")
        stride, data = (img.width + 7) // 8, img.tobytes()
        out, blank = [], 0

        def flush():
            if blank >= MIN_FEED_RUN:
                out.append(self.feed(blank))
            else:
                out.append((ESC + b"s\x01\x00") * blank)

        for y in range(img.height):
            row = data[y * stride:(y + 1) * stride].rstrip(b"\0")
            if not row:
                blank += 1
                continue
            flush()
            blank = 0
            out.append(ESC + b"s" + bytes([len(row)]) + row)
        flush()
        return b"".join(out)

    def finish(self, partial: bool = False) -> bytes:
        """Cut and hand over the receipt."""
        m, s, kr = self.model, self.s, self.model.dialect == "kr"
        if partial and s.allow_partial_cut and m.partial_cut:
            return b"\x1f\x14" if kr else b"\x1f"      # KR203 leaves 20 mm uncut
        if s.eject:
            return ESC + b"\x1e\x05"
        if kr:                       # RS takes a length on the KR203 only
            return b"\x1e" + bytes([max(1, min(254, s.present_mm))])
        n = max(1, min(127, s.present_mm))
        if m.present_steps:
            pts, mm = m.present_steps, min(s.present_mm, m.present_steps[-1][0])
            for (a, na), (b, nb) in zip(pts, pts[1:]):
                if a <= mm <= b:
                    n = max(1, round(na + (nb - na) * (mm - a) / (b - a)))
                    break
        return ESC + b"\x1e" + ESC + b"\x0c" + bytes([n])

    @staticmethod
    def ack(marker: int) -> bytes:
        return ESC + b"\x06" + bytes([marker])


STATUS_ENQUIRY = ESC + b"\x05\x01"
