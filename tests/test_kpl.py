import random
import socket
import threading
import time

import pytest
from PIL import Image, ImageChops, ImageDraw

from kpl_printer import driver, escpos, ipp, raster, server
from kpl_printer.emulator import Emulator, ProtocolError
from kpl_printer.kpl import MODELS, Encoder, Settings, model_from_device_id
from kpl_printer.status import ReplyParser

zxing = pytest.importorskip("zxingcpp")


def noise(w=576, h=700, seed=1):
    r = random.Random(seed)
    img = Image.new("1", (w, h))
    d = ImageDraw.Draw(img)
    for _ in range(40):
        x, y = r.randrange(w), r.choice((r.randrange(100), 400 + r.randrange(h - 400)))
        d.rectangle((x, y, x + r.randrange(90), y + r.randrange(9)), fill=255)
    d.point((0, 0), fill=255)
    d.point((w - 1, h - 1), fill=255)
    return img


def same(a, b):
    return a.size == b.size and ImageChops.logical_xor(a, b).getbbox() is None


@pytest.mark.parametrize("key", MODELS)
def test_raster_roundtrip(key):
    m, pages = MODELS[key], []
    enc = Encoder(m, Settings(media="mark", page_length_mm=100, darkness=9, speed=100))
    img = noise(m.width)
    emu = Emulator(key, pages.append)
    emu.feed(enc.setup(m.width) + enc.raster(img) + enc.finish() + enc.finish(True))
    assert not emu.buf and len(pages) == 1 and same(pages[0], img)


@pytest.mark.parametrize("n", [1, 23, 24, 254, 255, 256, 257, 510, 512, 1000])
def test_blank_runs_keep_exact_length(n):
    """Zebra's old filter lost a line for every 256 blank ones."""
    img = Image.new("1", (576, n + 2))
    img.putpixel((0, 0), 255)
    img.putpixel((0, n + 1), 255)
    pages = []
    enc = Encoder(MODELS["kr203"])
    Emulator("kr203", pages.append).feed(enc.raster(img) + enc.finish())
    assert same(pages[0], img)


def test_exact_bytes_from_manuals():
    kr, ttp = Encoder(MODELS["kr203"]), Encoder(MODELS["ttp2100"])
    assert kr.param(37, 0x5C) == b"\x1b&p\x25\x00\x5c"
    assert kr.param(8, 152) == b"\x1b&p\x08\x98"
    assert ttp.param(8, 17) == b"\x1b&P\x08\x11"
    assert kr.finish() == b"\x1e\x32"
    assert ttp.finish() == b"\x1b\x1e\x1b\x0c\x32"
    assert Encoder(MODELS["kr203"], Settings(darkness=100)).setup(576).count(b"\x1b&p\x06\x00\x78")
    with pytest.raises(ValueError):
        kr.param(38, 1)
    with pytest.raises(OverflowError):
        kr.param(49, 256)


def test_emulator_rejects_wrong_dialect():
    with pytest.raises(ProtocolError):
        Emulator("ttp2100").feed(Encoder(MODELS["kr203"]).setup(576))


def test_device_ids():
    assert model_from_device_id("MFG:Zebra Technologies ;MDL:ZTC KR203;CMD:KPL;") == "kr203"
    assert model_from_device_id("MDL:TTP 2130;") == "ttp2100"
    assert model_from_device_id("MDL:LP2844;") is None


XML = (b'<?xml version="1.0" encoding="UTF-8" standalone="yes" ?><zebra-eltron-personality><status>%s'
       b"</status></zebra-eltron-personality>")


def test_status_parser_split_anywhere():
    data = (XML % b'<code value="3" group="1" /><code value="4" group="1" />'
            + XML % b'<code id="0" group="100"><name>Ok</name></code><ack_marker value = "130" />'
            + XML % b'<nak_marker value="131"/>' + b"\x06\x15\x03\x85")
    for cut in range(len(data)):
        p = ReplyParser()
        r = p.feed(data[:cut]) + p.feed(data[cut:])
        assert [x.status for x in r] == [{3, 4}, set(), None, set(), {3}, None]
        assert r[1].acks == [130] and r[2].naks == [131] and r[5].acks == [0x85]


CODES = [
    (65, b"01234567890", "012345678905"), (67, b"400638133393", "4006381333931"),
    (68, b"9638507", "96385074"), (69, b"VK2SWR-73", "VK2SWR-73"), (70, b"12345678", "12345678"),
    (71, b"A40156B", "40156"), (72, b"VK2SWR 93", "VK2SWR 93"), (73, b"{BHello-123", "Hello-123"),
    (73, b"{C" + bytes([12, 34, 56]), "123456"), (73, b"{BAb{C" + bytes([12, 34]), "Ab1234"),
    (73, b"123456", "123456"), (73, b"{AHI{SlO", "HIlO"), (66, b"0425261", "042100005264"),
    (66, b"01234500005", "012345000058"),
]


@pytest.mark.parametrize("m,data,want", CODES)
def test_barcodes_scan(m, data, want):
    out = escpos.render(b"\x1ba\x01\x1dw\x02\x1dh\x64\x1dk" + bytes([m, len(data)]) + data)
    pad = Image.new("L", (out[0].image.width + 80, 200), 255)
    pad.paste(out[0].image.convert("L").point(lambda v: 255 - v), (40, 20))
    got = [r.text for r in zxing.read_barcodes(pad)]
    assert got and got[0].strip("ABCD").lstrip("0") in (want.strip("ABCD").lstrip("0"), want)


def test_all_code128_symbols_scan():
    text = bytes(range(32, 127))
    for i in range(0, 95, 12):
        part = text[i:i + 12].replace(b"{", b"{{")
        img = escpos.render(b"\x1dw\x02\x1dkI" + bytes([len(part) + 2]) + b"{B" + part)[0].image
        pad = Image.new("L", (img.width + 80, 200), 255)
        pad.paste(img.convert("L").point(lambda v: 255 - v), (40, 20))
        assert zxing.read_barcodes(pad)[0].bytes == text[i:i + 12]


QR = b"\x1d(k\x03\x001C\x06\x1d(k\x0e\x001P0https://x.y\x1d(k\x03\x001Q0"


def test_qr_scans():
    img = escpos.render(QR)[0].image
    pad = Image.new("L", (img.width + 80, img.height + 80), 255)
    pad.paste(img.convert("L").point(lambda v: 255 - v), (40, 40))
    assert zxing.read_barcodes(pad)[0].text == "https://x.y"


def receipt():
    bits = bytes(range(256)) * 2
    return (b"\x1b@\x1b!\x30TITLE\x1b!\x00\n" + "Café €5\n".encode() + b"\x1bt\x02caf\x82\n"
            + b"\x1b*\x21\x40\x00" + bits[:192] + b"\n\x1dv0\x00\x10\x00\x20\x00" + bits
            + b"\x1d(L\x4a\x00\x30\x70\x30\x01\x01\x31\x40\x00\x08\x00" + bits[:64] + b"\x1d(L\x02\x000\x32"
            + b"\x1b{\x01up\n\x1b{\x00\x1bV\x01rot\n\x1bV\x00\x1b&\x03AB\x01abc\x01abc\x1bD\x04\x08\x00\ta\tb\n"
            + QR + b"\x1dV\x42\x20second\n\x1dV\x01")


def test_stream_split_anywhere():
    whole = escpos.render(receipt())
    assert len(whole) == 2 and whole[1].partial
    for seed in range(25):
        r, pages, data = random.Random(seed), [], receipt()
        e = escpos.EscPos(pages.append)
        while data:
            n = r.choice((1, 1, 2, 3, 50))
            e.feed(data[:n])
            data = data[n:]
        e.close()
        assert len(pages) == 2 and all(same(a.image, b.image) for a, b in zip(pages, whole))


def test_garbage_never_crashes():
    for seed in range(150):
        r = random.Random(seed)
        escpos.render(b"".join(r.choice((b"\x1b", b"\x1d", b"\x1c", b"\x10", b"(k\x05\x001Q", b"*"))
                               + r.randbytes(r.randrange(12)) for _ in range(60)))


def test_gs_v0_is_pixel_exact():
    img = noise(576, 500)
    data = b"\x1dv0\x00" + (72).to_bytes(2, "little") + (500).to_bytes(2, "little") + img.tobytes()
    assert same(escpos.render(data)[0].image, img)


def test_blank_receipts_are_not_cut():
    assert escpos.render(b"\x1b@\n\n\n\x1dV\x00") == []


def test_dither_modes():
    grad = Image.linear_gradient("L").resize((576, 300))
    for mode in ("floyd", "ordered"):
        ink = raster.to_ink(grad, mode).convert("L").resize((1, 1), Image.Resampling.BOX).getpixel((0, 0))
        assert abs(ink - 127) < 12, mode
    page = Image.new("L", (576, 1000), 255)
    page.paste(128, (0, 0, 80, 80))
    grey = raster.to_ink(page).crop((0, 0, 80, 80)).convert("L").resize((1, 1), Image.Resampling.BOX)
    assert 100 < grey.getpixel((0, 0)) < 155       # a small grey patch must not turn black
    clear = Image.new("RGBA", (50, 50), (0, 0, 0, 0))
    assert raster.prepare(clear, 576).getbbox() is None


class Fake:
    """Device wrapper that can break the emulator part way through a job."""
    def __init__(self, model="kr203", fail_after=None, mute=False):
        self.pages, self.out, self.mute, self.fail_after = [], b"", mute, fail_after
        self.emu = Emulator(model, self.pages.append)

    def write(self, data, stall=0):
        for i in range(0, len(data), 97):
            if self.fail_after is not None and i > self.fail_after:
                self.emu.codes, self.fail_after = {3}, None
                self.emu.rows = []
                threading.Timer(1.5, self.emu.codes.clear).start()
            self.out += self.emu.feed(data[i:i + 97])

    def read(self, timeout):
        out, self.out = self.out, b""
        if not out or self.mute:
            time.sleep(min(timeout, 0.02))
            return b""
        return out

    def close(self):
        pass


@pytest.mark.parametrize("model", MODELS)
def test_confirmed_print(model):
    p = driver.Printer("x", model)
    p.dev = Fake(model)
    img = noise(p.width)
    assert p.print_page(escpos.Page(img)) is True
    assert same(p.dev.pages[0], img)


@pytest.mark.parametrize("model", ["kr203", "ttp2100"])
def test_paper_out_midway_waits_and_reprints(model):
    p = driver.Printer("x", model)
    p.dev = Fake(model, fail_after=2000)
    img = noise(p.width)
    assert p.print_page(escpos.Page(img)) is True
    assert len(p.dev.pages) == 1 and same(p.dev.pages[0], img)


def test_blocked_printer_times_out():
    p = driver.Printer("x", "kr203", hold_timeout=0.5)
    p.dev = Fake()
    p.dev.emu.codes = {4}
    with pytest.raises(driver.PrintError, match="Printhead lifted"):
        p.print_page(escpos.Page(noise()))
    assert not p.dev.pages


def test_mute_printer_still_prints():
    p = driver.Printer("x", "kr203")
    p.dev = Fake(mute=True)
    assert p.print_page(escpos.Page(noise())) is False
    assert len(p.dev.pages) == 1


@pytest.fixture
def daemon():
    p = driver.Printer("x", "kr203")
    p.dev = Fake()
    zero = {"listen": "127.0.0.1:0"}
    _, servers = server.start(p, {"escpos": zero, "raw": zero, "ipp": zero})
    yield p, [s.server_address[1] for s in servers]
    for s in servers:
        s.shutdown()
        s.server_close()


def wait(cond, t=10):
    end = time.monotonic() + t
    while not cond():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.02)


def test_escpos_port(daemon):
    p, (port, _, _) = daemon
    with socket.create_connection(("127.0.0.1", port), 5) as s:
        s.sendall(b"\x10\x04\x01hello\n\x1dV\x00\x1d(H\x06\x00\x30\x30ABCD")
        got = b""
        while len(got) < 8:
            got += s.recv(99)
        assert got == b"\x127\x22ABCD\0" and len(p.dev.pages) == 1


def test_raw_port_is_transparent(daemon):
    p, (_, port, _) = daemon
    via = driver.Printer(f"tcp://127.0.0.1:{port}", "kr203")
    p.dev.emu.codes = {19}
    assert via.status() == {19}
    img = noise()
    assert via.print_page(escpos.Page(img)) and same(p.dev.pages[0], img)
    via.close()


def pwg(img, dpi=203):
    h = bytearray(1796)
    for o, v in ((276, dpi), (280, dpi), (372, img.width), (376, img.height), (384, 8), (388, 8),
                 (392, img.width), (400, 18), (420, 1)):
        h[o:o + 4] = v.to_bytes(4, "big")
    body, raw = b"", img.tobytes()
    for y in range(img.height):
        row, body = raw[y * img.width:(y + 1) * img.width], body + b"\0"
        for x in range(0, img.width, 128):
            part = row[x:x + 128]
            body += (bytes([257 - len(part)]) if len(part) > 1 else b"\0") + part
    return b"RaS2" + bytes(h) + body


def test_pwg_page_keeps_dots_and_trims():
    ink = noise(576, 500)
    sheet = Image.new("L", (639, 1600), 255)
    sheet.paste(ink.convert("L").point(lambda v: 255 - v), (31, 0))
    out = ipp.to_pages(pwg(sheet), "image/pwg-raster", 576, escpos.Options())
    assert len(out) == 1 and same(out[0].image, ink)


def test_bad_documents_are_rejected():
    for data in (b"RaS2" + bytes(1796), b"RaS2" + b"\xff" * 1796, pwg(Image.new("L", (99, 99)))[:-50]):
        with pytest.raises(ValueError):
            ipp.to_pages(data, "image/pwg-raster", 576, escpos.Options())
    p = ipp.IppPrinter("t", driver.Printer("x", "kr203"), None, escpos.Options(), 1)
    for seed in range(300):
        r = random.Random(seed)
        assert p.handle(b"\x02\0\0\x0b\0\0\0\1\1" + r.randbytes(r.randrange(60)), "h")[2:4] != b"\0\0"
