"""Printing with confirmation: hold while blocked, print, wait for the ack marker."""
from __future__ import annotations

import logging
import threading
import time

from .device import DeviceError, discover, open_device
from .escpos import Page
from .kpl import MODELS, STATUS_ENQUIRY, Encoder, Settings, model_from_device_id
from .status import BLOCKING, ReplyParser, describe

log = logging.getLogger("kpl")


class PrintError(Exception):
    pass


class ModelUnknown(ValueError):
    pass


class Printer:
    def __init__(self, device="auto", model="auto", settings: Settings | None = None,
                 width: int | None = None, hold_timeout: float = 600, reprint: int = 1):
        if model == "auto":
            ident = next((i for p, i in discover() if device in ("auto", p)), "")
            model = model_from_device_id(ident)
            if model is None:
                if device == "auto" or device.startswith("/dev/"):
                    raise ModelUnknown("cannot tell which printer model is attached; is it on? "
                                       "Otherwise set the model yourself")
                model = "kr203"
        self.model = MODELS[model]
        self.width = width or self.model.width
        if not 8 <= self.width <= self.model.max_width:
            raise ValueError(f"{self.model.title} can print at most {self.model.max_width} dots")
        self.spec, self.dev = device, None
        self.encoder = Encoder(self.model, settings)
        self.hold_timeout, self.reprint = hold_timeout, reprint
        self.lock = threading.RLock()
        self.parser = ReplyParser()
        self.marker = 0x80
        self.codes: set[int] = set()
        self.acks: set[int] = set()
        self.naks: set[int] = set()
        self.answers: bool | None = None       # does this link return data?

    def _open(self):
        if self.dev is None:
            self.dev = open_device(self.spec, self.model.key)
            self.parser = ReplyParser()
        return self.dev

    def close(self):
        with self.lock:
            if self.dev:
                self.dev.close()
                self.dev = None

    def _collect(self, timeout):
        """Read replies until timeout, yielding each batch. Every reply is
        recorded before yielding, so callers may stop early without losing any."""
        end = time.monotonic() + timeout
        while (left := end - time.monotonic()) > 0:
            data = self._open().read(left)
            replies = self.parser.feed(data) if data else []
            for r in replies:
                if r.status is not None:
                    self.codes = r.status
                self.acks.update(r.acks)
                self.naks.update(r.naks)
                self.answers = True
            if replies:
                yield replies

    def status(self, timeout=2.0) -> set[int] | None:
        """Active status codes, or None if the printer does not answer."""
        with self.lock:
            try:
                self._open().write(STATUS_ENQUIRY, stall=timeout)
                for batch in self._collect(timeout):
                    if any(r.status is not None for r in batch):
                        return self.codes
            except DeviceError:
                self.close()
                raise
            return None

    def wait_ready(self):
        end, told = time.monotonic() + self.hold_timeout, None
        while True:
            codes = self.status()
            if codes is None:
                if self.answers is None:
                    log.warning("printer does not report status; printing unconfirmed")
                    self.answers = False
                return
            bad = codes & BLOCKING
            if not bad:
                return
            if bad != told:
                log.warning("waiting for printer: %s", describe(bad))
                told = bad
            if time.monotonic() > end:
                raise PrintError(describe(bad))
            time.sleep(1)

    def print_page(self, page: Page) -> bool:
        """Print and cut one page. True if the printer confirmed it, False if it
        cannot confirm. Raises PrintError or DeviceError on failure."""
        img = page.image
        body = self.encoder.setup(self.width) + self.encoder.raster(img) + self.encoder.finish(page.partial)
        with self.lock:
            for attempt in range(self.reprint + 1):
                self.wait_ready()
                self.marker = 0x80 + (self.marker - 0x7F) % 0x70
                self.acks.clear()
                self.naks.clear()
                try:
                    self._open().write(body + self.encoder.ack(self.marker))
                    ok = self._confirm(20 + img.height / DOTS_PER_SECOND)
                except DeviceError as e:
                    e.sent = True    # part of the page may be on paper: do not retry blindly
                    self.close()
                    raise
                if ok is not False:
                    return bool(ok)
                log.warning("page did not finish: %s", describe(self.codes))
            raise PrintError(describe(self.codes))

    def _confirm(self, timeout) -> bool | None:
        """True on ack, False on failure, None if nothing was heard."""
        if self.answers is False:
            return None
        end = time.monotonic() + timeout
        while self.marker not in self.acks and time.monotonic() < end:
            for _ in self._collect(1.0):
                if self.marker in self.acks | self.naks:
                    return self.marker in self.acks
            # Older models never send a negative marker, so ask about errors.
            codes = self.status()
            if self.marker not in self.acks and codes and codes & BLOCKING:
                return False
        if self.marker in self.acks:
            return True
        log.warning("no confirmation from printer after %.0f s", timeout)
        return None

    def send_raw(self, data: bytes, reply_timeout=0.0) -> bytes:
        with self.lock:
            try:
                self._open().write(data)
                out, end = b"", time.monotonic() + reply_timeout
                while (left := end - time.monotonic()) > 0:
                    chunk = self.dev.read(min(left, 0.5))
                    out += chunk
                    if out and not chunk:
                        break
                return out
            except DeviceError:
                self.close()
                raise


DOTS_PER_SECOND = 21 * 8             # slowest speed of any supported model
