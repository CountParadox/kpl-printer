"""A small IPP Everywhere printer: enough for driverless CUPS and AirPrint clients."""
from __future__ import annotations

import io
import logging
import struct
import threading
import time
import uuid
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from PIL import Image

from . import __version__, escpos, raster
from .escpos import Page

log = logging.getLogger("kpl.ipp")
FORMATS = ["image/pwg-raster", "image/urf", "image/jpeg", "image/png", "text/plain",
           "application/octet-stream"]
MAX_DOC = 64 << 20

INT, BOOL, ENUM, RES, RANGE, COL = 0x21, 0x22, 0x23, 0x32, 0x33, 0x34
TEXT, NAME, KW, URI, CHARSET, LANG, MIME = 0x41, 0x42, 0x44, 0x45, 0x47, 0x48, 0x49
DATE, UNKNOWN = 0x31, 0x12
OPS = {2: "print", 4: "validate", 5: "create", 6: "send", 8: "cancel", 9: "job", 10: "jobs",
       11: "printer", 0x3B: "close", 0x3C: "identify", 0x39: "cancel_my"}


# ---- wire format ---------------------------------------------------------
def _value(tag, v) -> bytes:
    if tag in (INT, ENUM):
        return struct.pack(">i", v)
    if tag == BOOL:
        return bytes([bool(v)])
    if tag == RES:
        return struct.pack(">iib", v, v, 3)
    if tag == RANGE:
        return struct.pack(">ii", *v)
    return v if isinstance(v, bytes) else str(v).encode()


def _attr(tag, name: str, value) -> bytes:
    out, first = b"", True
    for v in value if isinstance(value, list) else [value]:
        n = name.encode() if first else b""
        first = False
        t = RANGE if tag == INT and isinstance(v, tuple) else tag
        if t == COL:
            out += struct.pack(">BH", COL, len(n)) + n + b"\0\0"
            for mtag, mname, mval in v:
                m = mname.encode()
                out += b"\x4a\0\0" + struct.pack(">H", len(m)) + m
                out += _attr(mtag, "", mval)
            out += b"\x37\0\0\0\0"
        else:
            d = _value(t, v)
            out += struct.pack(">BH", t, len(n)) + n + struct.pack(">H", len(d)) + d
    return out


def parse(data: bytes):
    """Returns (version, operation, request id, {name: [values]}, document)."""
    ver, op, rid = data[:2], *struct.unpack(">HI", data[2:8])
    i, attrs, name, depth = 8, {}, "", 0
    while True:
        tag = data[i]
        i += 1
        if tag == 3:
            return ver, op, rid, attrs, data[i:]
        if tag < 0x10:
            continue
        n = struct.unpack(">H", data[i:i + 2])[0]
        key = data[i + 2:i + 2 + n].decode()
        i += 2 + n
        n = struct.unpack(">H", data[i:i + 2])[0]
        val = data[i + 2:i + 2 + n]
        if len(val) != n:
            raise ValueError("truncated IPP request")
        i += 2 + n
        if tag == COL:
            depth += 1
        elif tag == 0x37:
            depth -= 1
        elif depth == 0:
            name = key or name
            if tag in (INT, ENUM):
                val = struct.unpack(">i", val)[0]
            elif tag == BOOL:
                val = val != b"\0"
            elif tag >= 0x40:
                val = val.decode("utf-8", "replace")
            attrs.setdefault(name, []).append(val)


# ---- raster documents ----------------------------------------------------
def _unpack(src: io.BytesIO, stride: int, bpp: int, height: int) -> bytes:
    out = bytearray()
    while len(out) < stride * height:
        head = src.read(1)
        if not head:
            raise ValueError("raster data ends early")
        line = bytearray()
        while len(line) < stride:
            c = src.read(1)
            if not c:
                raise ValueError("raster data ends early")
            c = c[0]
            if c == 128:
                line += b"\xff" * (stride - len(line))
            elif c < 128:
                line += src.read(bpp) * (c + 1)
            else:
                line += src.read((257 - c) * bpp)
        out += bytes(line[:stride]) * (head[0] + 1)
    return bytes(out[:stride * height])


def _check(w, h):
    if not (0 < w <= 20000 and 0 < h <= 60000):
        raise ValueError(f"unreasonable page size {w}x{h}")


def read_raster(data: bytes):
    """Yield (grayscale image, dpi) for each page of PWG Raster or Apple URF."""
    src = io.BytesIO(data)
    if data[:4] == b"RaS2":
        src.read(4)
        while len(h := src.read(1796)) == 1796:
            u = lambda o: struct.unpack(">I", h[o:o + 4])[0]
            dpi, w, ht, bits, stride, space = u(276), u(372), u(376), u(388), u(392), u(400)
            _check(w, ht)
            if stride != (w * bits + 7) // 8 or bits not in (1, 8, 24):
                raise ValueError(f"unsupported raster: {bits} bits per pixel")
            px = _unpack(src, stride, max(1, bits // 8), ht)
            if bits == 24:
                img = Image.frombytes("RGB", (w, ht), px).convert("L")
            else:
                img = Image.frombytes("1" if bits == 1 else "L", (w, ht), px).convert("L")
                if space == 3:       # black: a set bit means ink
                    img = img.point(lambda v: 255 - v)
            yield img, dpi
    elif data[:8] == b"UNIRAST\0":
        src.read(12)
        while len(h := src.read(32)) == 32:
            bits, (w, ht, dpi) = h[0], struct.unpack(">III", h[12:24])
            _check(w, ht)
            if bits not in (8, 24):
                raise ValueError(f"unsupported URF: {bits} bits per pixel")
            px = _unpack(src, w * bits // 8, bits // 8, ht)
            yield Image.frombytes("L" if bits == 8 else "RGB", (w, ht), px).convert("L"), dpi
    else:
        raise ValueError("not a raster document")


def sniff(data: bytes) -> str:
    for magic, kind in ((b"RaS2", "image/pwg-raster"), (b"UNIRAST", "image/urf"),
                        (b"\xff\xd8\xff", "image/jpeg"), (b"\x89PNG", "image/png")):
        if data.startswith(magic):
            return kind
    return "text/plain"


def to_pages(data: bytes, fmt: str, width: int, options: escpos.Options) -> list[Page]:
    if fmt in ("application/octet-stream", ""):
        fmt = sniff(data)
    if fmt in ("image/pwg-raster", "image/urf"):
        imgs = [raster.fit_page(g, width, dpi) for g, dpi in read_raster(data)]
    elif fmt in ("image/jpeg", "image/png"):
        imgs = [raster.prepare(Image.open(io.BytesIO(data)), width, rotate="auto")]
    elif fmt == "text/plain":
        return escpos.render(data, options)
    else:
        raise ValueError(f"unsupported format {fmt}")
    # A roll has no fixed length, so paper stops where the ink stops.
    return [Page(i) for i in (raster.trim_bottom(i) for i in imgs) if i.height]


# ---- printer object ------------------------------------------------------
class Job:
    def __init__(self, jid, name, user):
        self.id, self.name, self.user = jid, name, user
        self.state, self.reason, self.message = 3, "none", ""
        self.created, self.started, self.done = time.time(), None, None
        self.copies, self.sheets = 1, 0


class IppPrinter:
    def __init__(self, name, printer, queue, options, port):
        self.name, self.printer, self.queue, self.options, self.port = name, printer, queue, options, port
        self.jobs: dict[int, Job] = {}
        self.lock, self.next_id, self.started = threading.Lock(), 1, time.time()
        m = printer.model
        # Paper width with side margins, so clients keep ink inside the print area.
        self.paper = m.media_mm * 100
        if printer.width != m.width:
            self.paper = min(self.paper, printer.width * 100 // 8 + 600)
        self.margin = max(0, self.paper - printer.width * 100 // 8) // 2
        self.lengths = [297, 200, 150, 100, 50]
        self.uuid = uuid.uuid5(uuid.NAMESPACE_URL, f"kpl:{uuid.getnode()}:{name}").urn

    def media_name(self, mm):
        w = f"{self.paper / 100:g}"
        return f"om_kpl-{w}x{mm}mm_{w}x{mm}mm"

    def media_col(self, mm):
        size = [(INT, "x-dimension", self.paper), (INT, "y-dimension", mm * 100)]
        m = self.margin
        return [(COL, "media-size", [size]), (INT, "media-bottom-margin", 0),
                (INT, "media-left-margin", m), (INT, "media-right-margin", m),
                (INT, "media-top-margin", 0), (KW, "media-source", "main-roll"),
                (KW, "media-type", "continuous")]

    def state(self):
        from .status import BLOCKING
        codes = self.printer.codes
        reasons = [r for c, r in ((3, "media-empty-error"), (4, "cover-open-error"),
                                  (1, "media-jam-error"), (5, "media-jam-error"),
                                  (19, "media-low-warning")) if c in codes]
        if codes & BLOCKING and not reasons:
            reasons = ["other-error"]
        busy = any(j.state == 5 for j in list(self.jobs.values()))
        return (5 if codes & BLOCKING else 4 if busy else 3), sorted(set(reasons)) or ["none"]

    def attributes(self, host):
        uri, m = f"ipp://{host}/ipp/print", self.printer.model
        state, reasons = self.state()
        names = [self.media_name(n) for n in self.lengths]
        now = time.gmtime()
        date = struct.pack(">HBBBBBBcBB", now.tm_year, now.tm_mon, now.tm_mday, now.tm_hour,
                           now.tm_min, min(59, now.tm_sec), 0, b"+", 0, 0)
        default = self.media_col(200)
        widest = (self.paper, self.paper)
        return [
            (CHARSET, "charset-configured", "utf-8"), (CHARSET, "charset-supported", "utf-8"),
            (KW, "compression-supported", ["none", "gzip", "deflate"]),
            (BOOL, "color-supported", False), (INT, "copies-default", 1), (RANGE, "copies-supported", (1, 99)),
            (MIME, "document-format-default", "application/octet-stream"),
            (MIME, "document-format-supported", FORMATS),
            (KW, "document-creation-attributes-supported", ["document-name"]),
            (ENUM, "finishings-default", 3), (ENUM, "finishings-supported", [3]),
            (LANG, "generated-natural-language-supported", "en"),
            (KW, "identify-actions-default", "display"), (KW, "identify-actions-supported", ["display"]),
            (KW, "ipp-features-supported", ["ipp-everywhere"]),
            (KW, "ipp-versions-supported", ["1.1", "2.0"]),
            (KW, "job-creation-attributes-supported",
             ["copies", "finishings", "media", "media-col", "orientation-requested",
              "output-bin", "print-color-mode", "print-content-optimize", "print-quality",
              "printer-resolution", "sides"]),
            (BOOL, "job-ids-supported", True),
            (INT, "job-k-octets-supported", (0, MAX_DOC >> 10)),
            (INT, "job-priority-default", 50), (INT, "job-priority-supported", 100),
            (KW, "job-sheets-default", "none"), (KW, "job-sheets-supported", ["none"]),
            (COL, "media-col-default", [default]), (COL, "media-col-ready", [default]),
            (KW, "media-col-supported", ["media-size", "media-bottom-margin", "media-left-margin",
                                         "media-right-margin", "media-top-margin", "media-source",
                                         "media-type"]),
            (COL, "media-col-database", [self.media_col(n) for n in self.lengths]),
            (INT, "media-bottom-margin-supported", 0), (INT, "media-top-margin-supported", 0),
            (INT, "media-left-margin-supported", self.margin),
            (INT, "media-right-margin-supported", self.margin),
            (KW, "media-default", self.media_name(200)), (KW, "media-ready", self.media_name(200)),
            (KW, "media-supported", names + [
                f"custom_min_{self.paper / 100:g}x25mm",
                f"custom_max_{self.paper / 100:g}x3000mm"]),
            (COL, "media-size-supported",
             [[(INT, "x-dimension", self.paper), (INT, "y-dimension", n * 100)] for n in self.lengths]
             + [[(RANGE, "x-dimension", widest), (RANGE, "y-dimension", (2500, 300000))]]),
            (KW, "media-source-supported", "main-roll"), (KW, "media-type-supported", "continuous"),
            (BOOL, "multiple-document-jobs-supported", False),
            (INT, "multiple-operation-time-out", 60),
            (KW, "multiple-operation-time-out-action", "abort-job"),
            (LANG, "natural-language-configured", "en"), (INT, "number-up-default", 1),
            (INT, "number-up-supported", 1), (ENUM, "operations-supported", sorted(OPS)),
            (ENUM, "orientation-requested-default", 3), (ENUM, "orientation-requested-supported", [3]),
            (KW, "output-bin-default", "face-up"), (KW, "output-bin-supported", ["face-up"]),
            (KW, "overrides-supported", ["document-number", "pages"]),
            (BOOL, "page-ranges-supported", False),
            (INT, "pages-per-minute", 30), (KW, "pdl-override-supported", "attempted"),
            (KW, "print-color-mode-default", "monochrome"),
            (KW, "print-color-mode-supported", ["auto", "monochrome"]),
            (KW, "print-content-optimize-default", "auto"),
            (KW, "print-content-optimize-supported", ["auto"]),
            (ENUM, "print-quality-default", 4), (ENUM, "print-quality-supported", [4]),
            (KW, "print-rendering-intent-default", "auto"),
            (KW, "print-rendering-intent-supported", ["auto"]),
            (INT, "printer-config-change-time", 1), (DATE, "printer-config-change-date-time", date),
            (DATE, "printer-current-time", date),
            (TEXT, "printer-device-id", f"MFG:Zebra Technologies;MDL:{m.title};CMD:PWGRaster,URF,KPL;"),
            (TEXT, "printer-firmware-name", "kpl-printer"),
            (TEXT, "printer-firmware-string-version", __version__),
            (0x30, "printer-firmware-version", b"\0\1"),
            (TEXT, "printer-location", ""),
            (UNKNOWN, "printer-geo-location", b""),
            (KW, "printer-get-attributes-supported", ["document-format"]),
            (0x30, "printer-supply", "type=other;maxcapacity=100;level=%d;colorantname=none;"
             % (0 if 3 in self.printer.codes else 10 if 19 in self.printer.codes else 100)),
            (TEXT, "printer-supply-description", "Paper roll"),
            (BOOL, "preferred-attributes-supported", False),
            (URI, "printer-icons", f"http://{host}/icon.png"), (TEXT, "printer-info", self.name),
            (BOOL, "printer-is-accepting-jobs", True),
            (TEXT, "printer-make-and-model", f"Zebra {m.title} (kpl-printer)"),
            (URI, "printer-more-info", f"http://{host}/"), (NAME, "printer-name", self.name),
            (TEXT, "printer-organization", ""), (TEXT, "printer-organizational-unit", ""),
            (RES, "printer-resolution-default", 203), (RES, "printer-resolution-supported", 203),
            (ENUM, "printer-state", state), (INT, "printer-state-change-time", 1),
            (DATE, "printer-state-change-date-time", date),
            (TEXT, "printer-state-message", ""), (KW, "printer-state-reasons", reasons),
            (URI, "printer-supply-info-uri", f"http://{host}/"),
            (INT, "printer-up-time", int(time.time() - self.started) + 1),
            (URI, "printer-uri-supported", uri), (URI, "printer-uuid", self.uuid),
            (RES, "pwg-raster-document-resolution-supported", 203),
            (KW, "pwg-raster-document-sheet-back", "normal"),
            (KW, "pwg-raster-document-type-supported", ["black_1", "sgray_8"]),
            (INT, "queued-job-count", sum(j.state < 7 for j in list(self.jobs.values()))),
            (KW, "sides-default", "one-sided"), (KW, "sides-supported", ["one-sided"]),
            (KW, "urf-supported", ["V1.4", "W8", "CP1", "RS203", "MT1"]),
            (KW, "uri-authentication-supported", "none"), (KW, "uri-security-supported", "none"),
            (KW, "which-jobs-supported", ["completed", "not-completed"]),
        ]

    def job_attributes(self, job, host):
        up = lambda t: (INT, max(1, int(t - self.started) + 1)) if t else (0x13, b"")
        out = [(INT, "job-id", job.id), (URI, "job-uri", f"ipp://{host}/ipp/print/{job.id}"),
               (URI, "job-printer-uri", f"ipp://{host}/ipp/print"), (URI, "job-uuid", uuid.uuid5(
                   uuid.UUID(self.uuid), str(job.id)).urn), (NAME, "job-name", job.name),
               (NAME, "job-originating-user-name", job.user), (ENUM, "job-state", job.state),
               (KW, "job-state-reasons", job.reason), (TEXT, "job-state-message", job.message),
               (INT, "job-impressions-completed", job.sheets),
               (INT, "job-media-sheets-completed", job.sheets),
               (INT, "job-printer-up-time", int(time.time() - self.started) + 1)]
        for n, t in (("creation", job.created), ("processing", job.started), ("completed", job.done)):
            tag, v = up(t)
            out.append((tag, f"time-at-{n}", v))
        return out

    # ---- operations ----
    def handle(self, body: bytes, host: str) -> bytes:
        try:
            ver, op, rid, a, doc = parse(body)
        except (IndexError, struct.error, ValueError, UnicodeDecodeError):
            return self.answer(b"\x02\0", 0x0400, 1)
        if ver[0] not in (1, 2):
            return self.answer(b"\x02\0", 0x0503, rid)
        names = list(a)
        if rid == 0 or names[:2] != ["attributes-charset", "attributes-natural-language"] or not (
                "printer-uri" in a or "job-uri" in a):
            return self.answer(ver, 0x0400, rid)
        if op not in OPS:
            return self.answer(ver, 0x0501, rid)
        try:
            return self.answer(ver, *getattr(self, "op_" + OPS[op])(a, doc, host), rid=rid)
        except KeyError:
            return self.answer(ver, 0x0406, rid)

    @staticmethod
    def answer(ver, code, groups=None, rid=1):
        if isinstance(groups, int):
            groups, rid = None, groups
        out = ver + struct.pack(">HI", code, rid) + b"\x01" + _attr(CHARSET, "attributes-charset", "utf-8") \
            + _attr(LANG, "attributes-natural-language", "en")
        for tag, attrs in groups or []:
            out += bytes([tag]) + b"".join(_attr(*x) for x in attrs)
        return out + b"\x03"

    @staticmethod
    def pick(attrs, a, default=None):
        want = a.get("requested-attributes") or default or ["all"]
        jobt = ("copies", "finishings", "media", "orientation-", "output-bin", "print-color-mode",
                "print-content", "print-quality", "print-rendering", "printer-resolution", "sides",
                "number-up", "job-priority", "job-sheets", "overrides", "page-ranges")
        def keep(n):
            if n in want:
                return True
            if n == "media-col-database":
                return False         # large, so only on explicit request
            t = n.startswith(jobt)
            return "all" in want or (t and "job-template" in want) or (not t and (
                "printer-description" in want or "job-description" in want))
        return [x for x in attrs if keep(x[1])]

    def op_printer(self, a, doc, host):
        return 0, [(4, self.pick(self.attributes(host), a))]

    def check(self, a):
        fmt = a.get("document-format", ["application/octet-stream"])[0]
        comp = a.get("compression", ["none"])[0]
        return 0x040A if fmt not in FORMATS else 0x040F if comp not in ("none", "gzip", "deflate") else 0

    def op_validate(self, a, doc, host):
        return self.check(a), None

    def op_identify(self, a, doc, host):
        log.info("identify requested")
        return 0, None

    def new_job(self, a):
        with self.lock:
            job = Job(self.next_id, a.get("job-name", a.get("document-name", ["Untitled"]))[0],
                      a.get("requesting-user-name", ["anonymous"])[0])
            c = a.get("copies", [1])[0]
            job.copies = max(1, min(99, c if isinstance(c, int) else 1))
            self.jobs[job.id] = job
            self.next_id += 1
            for old in [i for i, j in self.jobs.items() if j.state >= 7][:-50]:
                del self.jobs[old]
        return job

    def find(self, a):
        if "job-id" in a:
            return self.jobs[a["job-id"][0]]
        try:
            return self.jobs[int(a["job-uri"][0].rsplit("/", 1)[1])]
        except (ValueError, IndexError):
            raise KeyError from None

    def brief(self, job, host):
        return [(2, self.pick(self.job_attributes(job, host), {
            "requested-attributes": ["job-id", "job-uri", "job-state", "job-state-reasons",
                                     "job-state-message"]}))]

    def op_print(self, a, doc, host):
        if err := self.check(a):
            return err, None
        job = self.new_job(a)
        self.start(job, a, doc)
        return 0, self.brief(job, host)

    def op_create(self, a, doc, host):
        job = self.new_job(a)
        job.reason = "job-incoming"
        return 0, self.brief(job, host)

    def op_send(self, a, doc, host):
        job = self.find(a)
        if job.state != 3 or job.reason != "job-incoming":
            return 0x0404, None
        if "last-document" not in a:
            return 0x0400, None
        if err := self.check(a):
            return err, None
        if doc:
            self.start(job, a, doc)
        elif a["last-document"][0]:
            self.finish(job, 9)
        return 0, self.brief(job, host)

    def op_close(self, a, doc, host):
        self.find(a)
        return 0, None

    def op_job(self, a, doc, host):
        return 0, [(2, self.pick(self.job_attributes(self.find(a), host), a))]

    def op_jobs(self, a, doc, host):
        which = a.get("which-jobs", ["not-completed"])[0]
        if which not in ("completed", "not-completed"):
            return 0x040B, None
        jobs = [j for j in list(self.jobs.values()) if (j.state >= 7) == (which == "completed")]
        if a.get("my-jobs", [False])[0]:
            jobs = [j for j in jobs if j.user == a.get("requesting-user-name", ["anonymous"])[0]]
        jobs = sorted(jobs, key=lambda j: j.id, reverse=which == "completed")[:a.get("limit", [1000])[0]]
        return 0, [(2, self.pick(self.job_attributes(j, host), a, ["job-id", "job-uri"])) for j in jobs]

    def op_cancel(self, a, doc, host):
        job = self.find(a)
        if job.state >= 7:
            return 0x0404, None
        self.finish(job, 7, "job-canceled-by-user")
        return 0, None

    def op_cancel_my(self, a, doc, host):
        user = a.get("requesting-user-name", ["anonymous"])[0]
        for j in list(self.jobs.values()):
            if j.state < 7 and j.user == user:
                self.finish(j, 7, "job-canceled-by-user")
        return 0, None

    @staticmethod
    def finish(job, state, reason=None, message=""):
        job.state, job.done, job.message = state, time.time(), message
        job.reason = reason or "job-completed-successfully"

    def start(self, job, a, doc):
        job.state, job.reason, job.started = 5, "job-printing", time.time()
        fmt = a.get("document-format", [""])[0]
        comp = a.get("compression", ["none"])[0]

        def run():
            try:
                data = doc
                if comp != "none":
                    d = zlib.decompressobj(31 if comp == "gzip" else 15)
                    data = d.decompress(doc, MAX_DOC)
                    if d.unconsumed_tail:
                        raise ValueError("document too large")
                pages = to_pages(data, fmt, self.printer.width, self.options)
                for page in pages * job.copies:
                    if job.state >= 7:
                        return
                    self.queue.put(page, cancelled=lambda: job.state >= 7).result()
                    job.sheets += 1
                if job.state < 7:
                    self.finish(job, 9)
            except Exception as e:
                log.error("job %d failed: %s", job.id, e)
                if job.state < 7:
                    self.finish(job, 8, "aborted-by-system", str(e)[:255])
        threading.Thread(target=run, daemon=True).start()


def make_server(ipp: IppPrinter, addr) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 120

        def log_message(self, fmt, *args):
            log.debug(fmt, *args)

        def body(self):
            if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
                out = bytearray()
                while size := int(self.rfile.readline(64).split(b";")[0], 16):
                    if len(out) + size > MAX_DOC:
                        raise ValueError("too large")
                    out += self.rfile.read(size)
                    self.rfile.readline(8)
                while self.rfile.readline(1024).strip():
                    pass
                return bytes(out)
            n = int(self.headers.get("Content-Length", 0))
            if not 0 <= n <= MAX_DOC:
                raise ValueError("too large")
            return self.rfile.read(n)

        def send(self, code, kind, data):
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def do_POST(self):
            try:
                body = self.body()
            except ValueError:
                self.close_connection = True
                return self.send(413, "text/plain", b"bad or oversized request\n")
            if self.headers.get("Content-Type") != "application/ipp":
                return self.send(415, "text/plain", b"expected application/ipp\n")
            host = self.headers.get("Host") or f"localhost:{ipp.port}"
            self.send(200, "application/ipp", ipp.handle(body, host))

        def do_GET(self):
            if self.path == "/icon.png":
                buf = io.BytesIO()
                Image.new("L", (128, 128), 40).save(buf, "PNG")
                return self.send(200, "image/png", buf.getvalue())
            from .status import describe
            text = f"{ipp.name}: {ipp.printer.model.title}\nStatus: {describe(ipp.printer.codes)}\n"
            self.send(200 if self.path in ("/", "/ipp/print") else 404, "text/plain", text.encode())

        do_HEAD = do_GET

    ThreadingHTTPServer.daemon_threads = True
    return ThreadingHTTPServer(addr, Handler)
