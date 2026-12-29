"""An ESC/POS receipt printer in software: bytes in, rendered pages out.

The interpreter is a generator that asks for bytes as it needs them, so input
may arrive split at any point (including in the middle of an image).
"""
from __future__ import annotations

import glob
import logging
import os
from dataclasses import dataclass
from functools import lru_cache

from PIL import Image, ImageChops, ImageDraw, ImageFont

from . import barcode

log = logging.getLogger("kpl.escpos")

CODEPAGES = {0: "cp437", 2: "cp850", 3: "cp860", 4: "cp863", 5: "cp865", 13: "cp857", 14: "cp737",
             15: "iso8859_7", 16: "cp1252", 17: "cp866", 18: "cp852", 19: "cp858", 33: "cp775",
             34: "cp855", 35: "cp861", 36: "cp862", 37: "cp864", 38: "cp869", 39: "iso8859_2",
             40: "iso8859_15", 45: "cp1250", 46: "cp1251", 47: "cp1253", 48: "cp1254",
             49: "cp1255", 50: "cp1256", 51: "cp1257", 52: "cp1258"}
FONT_DIRS = ("/usr/share/fonts/truetype/dejavu", "/usr/share/fonts/dejavu-sans-mono-fonts",
             "/usr/share/fonts/TTF", "/usr/share/fonts/dejavu")
MAX_PAGE = 24000                     # dots; 3 m of paper


def find_font(bold=False, override: str | None = None) -> str | None:
    if override:
        return override
    name = "DejaVuSansMono-Bold.ttf" if bold else "DejaVuSansMono.ttf"
    for d in filter(None, (os.environ.get("KPL_FONT_DIR"), *FONT_DIRS)):
        if os.path.exists(os.path.join(d, name)):
            return os.path.join(d, name)
    return next(iter(glob.glob("/usr/share/fonts/**/*Mono*.ttf", recursive=True)), None)


@lru_cache(maxsize=64)
def _font(path: str | None, size: int):
    if path:
        return ImageFont.truetype(path, size)
    log.warning("no monospace font found; install fonts-dejavu-core")
    return ImageFont.load_default(size)


@lru_cache(maxsize=4096)
def _glyph(ch: str, path: str | None, w: int, h: int) -> Image.Image:
    """One character drawn into a w x h cell. DejaVu Sans Mono advances 0.602 em."""
    size = max(6, round(h * 0.80))
    font = _font(path, size)
    natural = max(1, round(size * 0.602))
    cell = Image.new("L", (max(natural, round(font.getlength(ch))), h), 0)
    ImageDraw.Draw(cell).text((0, round(h * 0.79)), ch, font=font, fill=255, anchor="ls")
    if cell.width != w:
        cell = cell.resize((w, h), Image.Resampling.LANCZOS)
    return cell.point(lambda v: 255 if v > 110 else 0).convert("1", dither=Image.Dither.NONE)


@dataclass
class Page:
    image: Image.Image
    partial: bool = False


@dataclass
class Options:
    width: int = 576
    encoding: str = "auto"           # "auto" accepts UTF-8 and falls back to the code page
    font: str | None = None
    font_bold: str | None = None
    trim: bool = True                # drop blank feed before a cut; the driver feeds to the cutter


class EscPos:
    """feed() bytes in. on_page(Page) is called at each cut, reply(bytes) answers
    host queries, status() returns the current printer status codes and sync()
    blocks until everything sent so far has printed."""

    def __init__(self, on_page, reply=lambda b: None, status=lambda: set(),
                 sync=lambda: None, options: Options | None = None):
        self.o = options or Options()
        self.on_page, self.reply, self.status, self.sync = on_page, reply, status, sync
        self.regular = find_font(False, self.o.font)
        self.bold_font = find_font(True, self.o.font_bold)
        self.buf, self.pos = bytearray(), 0
        self.strips: list[tuple[int, Image.Image]] = []
        self.y = 0
        self.graphics = None
        self.qr = b""
        self.reset()
        self.gen = self._run()
        next(self.gen)

    def reset(self):
        self.align, self.bold, self.underline, self.invert = 0, False, 0, False
        self.font_b, self.sx, self.sy, self.upside, self.rot = False, 1, 1, False, False
        self.spacing, self.char_gap, self.left, self.area = 30, 0, 0, self.o.width
        self.codepage, self.utf8 = "cp437", False
        self.tabs = None
        self.bc_h, self.bc_w, self.hri, self.hri_b = 162, 3, 0, False
        self.qr_size, self.qr_ec = 3, "l"
        self.x, self.items = 0, []

    # ---- input ---------------------------------------------------------
    def feed(self, data: bytes):
        self.buf += data
        self.gen.send(None)
        if self.pos:
            del self.buf[:self.pos]
            self.pos = 0

    def close(self, cut=True):
        """Flush at end of stream; leftover content becomes a page."""
        if self.items:
            self.newline()
        if cut:
            self.cut()

    def take(self, n):
        while len(self.buf) - self.pos < n:
            if self.pos > 1 << 16:
                del self.buf[:self.pos]
                self.pos = 0
            yield
        out = bytes(self.buf[self.pos:self.pos + n])
        self.pos += n
        return out

    def byte(self):
        return (yield from self.take(1))[0]

    def word(self):
        lo, hi = yield from self.take(2)
        return lo | hi << 8

    def until_nul(self):
        out = bytearray()
        while (c := (yield from self.byte())):
            out.append(c)
        return bytes(out)

    # ---- layout --------------------------------------------------------
    @property
    def cell(self):
        return (9, 17) if self.font_b else (12, 24)

    def put(self, img):
        if self.x and self.x + img.width > self.area:
            self.newline()
        self.items.append((self.x, img))
        self.x += img.width

    def char(self, ch):
        w, h = self.cell
        w, h = w * self.sx, h * self.sy
        path = self.bold_font if self.bold else self.regular
        g = _glyph(ch, path, w, h)
        if self.rot:
            g = g.rotate(-90, expand=True)
        if self.underline or self.invert or self.char_gap:
            c = Image.new("1", (g.width + self.char_gap * self.sx, g.height))
            c.paste(g, (0, 0))
            if self.underline and not self.invert:
                ImageDraw.Draw(c).rectangle((0, h - self.underline, c.width, h), fill=255)
            g = ImageChops.invert(c) if self.invert else c
        self.put(g)

    def newline(self, feed=None):
        """Print the current line, then advance by the line spacing."""
        feed = self.spacing if feed is None else feed
        if not self.items:
            self.advance(feed)
            return
        h = max(i.height for _, i in self.items)
        w = max(x + i.width for x, i in self.items)
        line = Image.new("1", (min(self.area, w), h))
        for x, i in self.items:
            line.paste(i, (x, h - i.height))
        self.items, self.x = [], 0
        if self.upside:
            line = line.rotate(180)
        self.block(line)
        self.advance(max(0, feed - h))

    def block(self, img):
        """Add a full-height strip at the current alignment."""
        x = self.left + max(0, self.area - img.width) * self.align // 2
        self.strips.append((self.y, img.copy() if x == 0 else self._offset(img, x)))
        self.advance(img.height)

    def _offset(self, img, x):
        out = Image.new("1", (min(self.o.width, x + img.width), img.height))
        out.paste(img, (x, 0))
        return out

    def advance(self, dots):
        self.y += dots
        if self.y >= MAX_PAGE:
            log.warning("page exceeds %d mm without a cut; splitting", MAX_PAGE // 8)
            self.cut()

    def cut(self, partial=False):
        if self.items:
            self.newline()
        strips, height = self.strips, self.y
        self.strips, self.y = [], 0
        if not any(i.getbbox() for _, i in strips):
            return                   # never cut blank slips
        page = Image.new("1", (self.o.width, max(height, max(y + i.height for y, i in strips))))
        for y, i in strips:
            page.paste(i, (0, y))
        if self.o.trim:
            page = page.crop((0, 0, page.width, page.getbbox()[3]))
        self.on_page(Page(page, partial))

    def picture(self, img, sx=1, sy=1):
        if self.items:
            self.newline()
        if sx > 1 or sy > 1:
            img = img.resize((img.width * sx, img.height * sy), Image.Resampling.NEAREST)
        if img.width > self.area:
            img = img.crop((0, 0, self.area, img.height))
        self.block(img)

    # ---- main loop -----------------------------------------------------
    def _run(self):
        while True:
            if self.pos >= len(self.buf):
                yield
                continue
            c = yield from self.byte()
            if c >= 0x20:
                yield from self.text(c)
            elif c == 0x0A:
                self.newline()
            elif c == 0x09:
                self.tab()
            elif c == 0x1B:
                yield from self.esc()
            elif c == 0x1D:
                yield from self.gs()
            elif c == 0x1C:
                yield from self.fs()
            elif c == 0x10:
                yield from self.dle()
            elif c == 0x0C and self.items:
                self.newline()
            elif c == 0x18:
                self.items, self.x = [], 0

    def text(self, c):
        if c < 0x80:
            if c != 0x7F:
                self.char(chr(c))
            return
        want = 2 if 0xC2 <= c < 0xE0 else 3 if 0xE0 <= c < 0xF0 else 4 if 0xF0 <= c < 0xF5 else 0
        if want and (self.utf8 or self.o.encoding in ("auto", "utf-8")):
            raw = bytes([c])
            while len(raw) < want:
                if self.pos >= len(self.buf):
                    yield
                    continue
                if self.buf[self.pos] & 0xC0 != 0x80:
                    break            # not UTF-8 after all
                raw += yield from self.take(1)
            try:
                self.char(raw.decode("utf-8"))
                return
            except UnicodeDecodeError:
                for ch in raw.decode(self.charset(), "replace"):
                    self.char(ch)
                return
        self.char(bytes([c]).decode(self.charset(), "replace"))

    def charset(self):
        return self.codepage if self.o.encoding in ("auto", "utf-8") else self.o.encoding

    def tab(self):
        unit = self.cell[0] * self.sx + self.char_gap
        stops = [t * unit for t in self.tabs] if self.tabs is not None else \
            range(8 * unit, self.area, 8 * unit)
        self.x = next((s for s in stops if s > self.x), self.x)

    # ---- ESC -----------------------------------------------------------
    def esc(self):
        c = chr((yield from self.byte()))
        if c == "@":
            if self.items:
                self.newline()
            self.reset()
        elif c == "!":
            n = yield from self.byte()
            self.font_b, self.bold = bool(n & 1), bool(n & 8)
            self.sy, self.sx = 2 if n & 16 else 1, 2 if n & 32 else 1
            self.underline = 1 if n & 128 else 0
        elif c in "EG":
            self.bold = bool((yield from self.byte()) & 1)
        elif c == "-":
            self.underline = (yield from self.byte()) % 48 % 3
        elif c == "a":
            self.align = (yield from self.byte()) % 48 % 3
        elif c == "M":
            self.font_b = (yield from self.byte()) % 48 == 1
        elif c == "d":
            n = yield from self.byte()
            if self.items:
                self.newline()
                n -= 1
            self.advance(max(0, n) * self.spacing)
        elif c == "J":
            self.newline((yield from self.byte()))
        elif c == "2":
            self.spacing = 30
        elif c == "3":
            self.spacing = yield from self.byte()
        elif c == " ":
            self.char_gap = yield from self.byte()
        elif c == "{":
            self.upside = bool((yield from self.byte()) & 1)
        elif c == "V":
            self.rot = (yield from self.byte()) % 48 != 0
        elif c == "t":
            n = yield from self.byte()
            if n not in CODEPAGES:
                log.warning("code page %d is not supported; using cp437", n)
            self.codepage = CODEPAGES.get(n, "cp437")
        elif c == "$":
            self.x = min(self.area, (yield from self.word()))
        elif c == "\\":
            n = yield from self.word()
            self.x = max(0, min(self.area, self.x + (n - 65536 if n > 32767 else n)))
        elif c == "D":
            self.tabs = list((yield from self.until_nul()))
        elif c == "*":
            yield from self.bit_image()
        elif c in "im":
            self.cut(True)
        elif c == "p":
            yield from self.take(3)  # cash drawer pulse: there is no drawer port
        elif c == "&":
            rows, a, b = yield from self.take(3)
            for _ in range(a, b + 1):
                yield from self.take((yield from self.byte()) * rows)
        elif c == "c":
            yield from self.take(2)
        elif c == "W":
            yield from self.take(8)
        elif c == "(":
            yield from self.byte()
            yield from self.take((yield from self.word()))
        elif c == "v":
            self.reply(bytes([self.paper_bits()]))
        elif c == "u":
            yield from self.byte()
            self.reply(b"\0")
        elif c in "%=?RTreK":
            yield from self.byte()
        elif c == "L":
            log.warning("page mode is not supported; printing in order received")
        elif c not in "S<\x0c":
            log.debug("ignored ESC %r", c)

    def bit_image(self):
        mode = yield from self.byte()
        n = yield from self.word()
        tall = mode in (32, 33)
        col = 3 if tall else 1
        data = yield from self.take(n * col)
        # Columns arrive top to bottom, MSB first: a transposed 1-bit raster.
        img = Image.frombytes("1", (col * 8, n), data).transpose(Image.Transpose.TRANSPOSE) if n else None
        if img:
            img = img.resize((n * (1 if mode in (1, 33) else 2), 24), Image.Resampling.NEAREST)
            self.put(img)

    # ---- GS ------------------------------------------------------------
    def gs(self):
        c = chr((yield from self.byte()))
        if c == "!":
            n = yield from self.byte()
            self.sx, self.sy = (n >> 4 & 7) + 1, (n & 7) + 1
        elif c == "B":
            self.invert = bool((yield from self.byte()) & 1)
        elif c == "V":
            m = yield from self.byte()
            if m not in (0, 1, 48, 49):
                self.newline((yield from self.byte()))
            self.cut(m in (1, 49, 66, 98, 104))
        elif c == "v":
            yield from self.byte()
            m = yield from self.byte()
            wb, h = (yield from self.word()), (yield from self.word())
            data = yield from self.take(wb * h)
            if wb and h:
                self.picture(Image.frombytes("1", (wb * 8, h), data), 2 if m & 1 else 1, 2 if m & 2 else 1)
        elif c == "k":
            yield from self.barcode()
        elif c == "h":
            self.bc_h = (yield from self.byte()) or 1
        elif c == "w":
            self.bc_w = max(1, min(6, (yield from self.byte())))
        elif c == "H":
            self.hri = (yield from self.byte()) % 48 & 3
        elif c == "f":
            self.hri_b = (yield from self.byte()) % 48 == 1
        elif c == "L":
            self.left = min(self.o.width - 8, (yield from self.word()))
            self.area = min(self.area, self.o.width - self.left)
        elif c == "W":
            self.area = max(8, min(self.o.width - self.left, (yield from self.word())))
        elif c == "(":
            fn = chr((yield from self.byte()))
            data = yield from self.take((yield from self.word()))
            self.gs_paren(fn, data)
        elif c == "8":
            yield from self.byte()
            n = int.from_bytes((yield from self.take(4)), "little")
            self.gs_paren("L", (yield from self.take(n)))
        elif c == "r":
            n = (yield from self.byte()) % 48
            self.reply(bytes([self.paper_bits() if n == 1 else 0]))
        elif c == "a":
            if (yield from self.byte()):
                self.reply(self.asb())
        elif c == "I":
            n = yield from self.byte()
            info = {65: b"0.1", 66: b"ZEBRA", 67: b"KPL", 68: b"0"}.get(n)
            self.reply(b"_" + info + b"\0" if info else b"\x02")
        elif c == "*":
            x, y = yield from self.take(2)
            data = yield from self.take(x * y * 8)
            self.graphics = (Image.frombytes("1", (y * 8, x * 8), data).transpose(
                Image.Transpose.TRANSPOSE), 1, 1) if x and y else None
        elif c == "/":
            m = (yield from self.byte()) % 48
            if self.graphics:
                self.picture(self.graphics[0], 2 if m & 1 else 1, 2 if m & 2 else 1)
        elif c in "$\\P":
            yield from self.take(2)
        elif c in "bTEj":
            yield from self.byte()
        elif c == "^":
            yield from self.take(3)
        elif c == "C":
            sub = yield from self.byte()
            yield from self.take({0x30: 2, 0x31: 6, 0x32: 2}.get(sub, 0))
        elif c not in ":c":
            log.debug("ignored GS %r", c)

    def gs_paren(self, fn, d):
        if fn == "L" and len(d) >= 2:
            f = d[1]
            if f in (112, 113) and len(d) >= 10:
                w, h = d[6] | d[7] << 8, d[8] | d[9] << 8
                body = d[10:]
                a, b = (w, h) if f == 112 else (h, w)
                size = (a + 7) // 8 * b
                if w and h and len(body) >= size:
                    img = Image.frombytes("1", (a, b), body[:size])
                    self.graphics = (img if f == 112 else img.transpose(Image.Transpose.TRANSPOSE),
                                     max(1, d[3]), max(1, d[4]))
            elif f in (2, 50) and self.graphics:
                self.picture(*self.graphics)
                self.graphics = None
        elif fn == "k" and len(d) >= 2:
            if d[0] != 49:
                log.warning("2D code type %d is not supported", d[0])
                return
            f, v = d[1], d[2:]
            if f == 67 and v:
                self.qr_size = max(1, min(16, v[0]))
            elif f == 69 and v:
                self.qr_ec = "lmqh"[v[0] % 48 & 3]
            elif f == 80:
                self.qr = v[1:]
            elif f == 81 and self.qr:
                self.print_qr()
        elif fn == "H" and len(d) >= 6 and d[0] == 48:
            self.sync()              # answer only when everything before this has printed
            self.reply(b"7\x22" + d[2:6] + b"\0")
        elif fn == "V" and d:
            self.cut(len(d) > 1 and d[-1] in (1, 49))

    def print_qr(self):
        import segno
        try:
            code = segno.make_qr(self.qr, error=self.qr_ec, boost_error=False)
        except (ValueError, segno.DataOverflowError) as e:
            log.warning("QR code skipped: %s", e)
            return
        rows = [bytes(255 if v else 0 for v in r) for r in code.matrix]
        img = Image.frombytes("L", (len(rows[0]), len(rows)), b"".join(rows)).convert(
            "1", dither=Image.Dither.NONE)
        size = self.qr_size
        while size > 1 and img.width * size > self.area:
            size -= 1
        self.picture(img, size, size)

    def barcode(self):
        m = yield from self.byte()
        if m < 65:
            data = yield from self.until_nul()
        else:
            data = yield from self.take((yield from self.byte()))
        kinds = ("upca", "upce", "ean13", "ean8", "code39", "itf", "codabar", "code93", "code128")
        k = m if m < 65 else m - 65
        if k >= len(kinds):
            log.warning("barcode type %d is not supported", m)
            return
        try:
            widths, text = barcode.encode(kinds[k], data)
        except (ValueError, IndexError) as e:
            log.warning("barcode skipped: %s", e)
            return
        unit = self.bc_w
        while unit > 1 and sum(widths) * unit > self.area:
            unit -= 1
        if sum(widths) * unit > self.area:
            log.warning("barcode %r is too wide for the paper", text)
            return
        img = Image.new("1", (sum(widths) * unit, self.bc_h))
        draw, x = ImageDraw.Draw(img), 0
        for i, w in enumerate(widths):
            if i % 2 == 0:
                draw.rectangle((x, 0, x + w * unit - 1, self.bc_h), fill=255)
            x += w * unit
        cw, ch = (9, 17) if self.hri_b else (12, 24)
        label = Image.new("1", (cw * len(text), ch))
        for i, t in enumerate(text):
            label.paste(_glyph(t, self.regular, cw, ch), (i * cw, 0))
        if self.items:
            self.newline()
        both = Image.new("1", (min(self.area, max(img.width, label.width)),
                               self.bc_h + (ch + 4) * bin(self.hri).count("1")))
        y = 0
        if self.hri & 1:
            both.paste(label, ((both.width - label.width) // 2, 0))
            y = ch + 4
        both.paste(img, ((both.width - img.width) // 2, y))
        if self.hri & 2:
            both.paste(label, ((both.width - label.width) // 2, y + self.bc_h + 4))
        self.block(both)

    # ---- FS, DLE and status --------------------------------------------
    def fs(self):
        c = chr((yield from self.byte()))
        if c == "(":
            fn = chr((yield from self.byte()))
            d = yield from self.take((yield from self.word()))
            if fn == "C" and len(d) >= 2 and d[0] == 48:
                self.utf8 = d[1] in (2, 50)
        elif c in "!-CW":
            yield from self.byte()
        elif c in "Sp":
            yield from self.take(2)
            if c == "p":
                log.warning("stored (NV) images are not supported")
        elif c == "2":
            yield from self.take(74)
        elif c == "q":
            for _ in range((yield from self.byte())):
                x, y = (yield from self.word()), (yield from self.word())
                yield from self.take(x * y * 8)

    def dle(self):
        c = yield from self.byte()
        if c == 0x04:
            n = yield from self.byte()
            s = self.status()
            hard = s & {1, 2, 3, 4, 5, 6, 7}
            self.reply(bytes([0x12 | {
                1: 0x08 if hard else 0,
                2: (0x04 if 4 in s else 0) | (0x20 if 3 in s else 0) | (0x40 if hard - {3, 4} else 0),
                3: (0x08 if 2 in s else 0) | (0x20 if s & {1, 5, 7} else 0) | (0x40 if 6 in s else 0),
                4: (0x0C if s & {3, 19} else 0) | (0x60 if 3 in s else 0),
            }.get(n, 0)]))
        elif c == 0x05:
            yield from self.byte()
        elif c == 0x14:
            fn = yield from self.byte()
            yield from self.take({1: 2, 2: 2, 8: 7}.get(fn, 0))

    def paper_bits(self):
        s = self.status()
        return (0x03 if s & {3, 19} else 0) | (0x0C if 3 in s else 0)

    def asb(self):
        s = self.status()
        return bytes([0x10 | (0x08 if s & {1, 2, 3, 4, 5, 6, 7} else 0) | (0x20 if 4 in s else 0),
                      (0x08 if 2 in s else 0) | (0x20 if s & {1, 5, 7} else 0) | (0x40 if 6 in s else 0),
                      self.paper_bits(), 0])


def render(data: bytes, options: Options | None = None) -> list[Page]:
    pages: list[Page] = []
    e = EscPos(pages.append, options=options)
    e.feed(data)
    e.close()
    return pages
