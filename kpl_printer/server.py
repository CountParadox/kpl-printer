"""The daemon: ESC/POS on TCP 9100, raw KPL on 9101 and IPP Everywhere on 8631."""
from __future__ import annotations

import logging
import queue
import select
import socket
import socketserver
import threading
import time
from concurrent.futures import Future

from . import ipp as ipp_mod
from .device import DeviceError
from .driver import Printer
from .escpos import EscPos, Options

log = logging.getLogger("kpl.server")


class JobQueue:
    """One worker owns printing order; put() returns a Future per page."""

    def __init__(self, printer: Printer, idle_poll: float = 15):
        self.printer, self.idle_poll = printer, idle_poll
        self.q: queue.Queue = queue.Queue()
        threading.Thread(target=self._work, daemon=True).start()

    def put(self, page, cancelled=lambda: False) -> Future:
        f: Future = Future()
        self.q.put((page, cancelled, f))
        return f

    def sync(self):
        """Wait until everything queued before now has been handled."""
        f: Future = Future()
        self.q.put((None, lambda: False, f))
        f.result()

    def _work(self):
        down = False
        while True:
            try:
                page, cancelled, f = self.q.get(timeout=self.idle_poll)
            except queue.Empty:
                try:                 # keeps status fresh and picks up a replugged printer
                    self.printer.status()
                    down = False
                except DeviceError as e:
                    if not down:
                        log.warning("%s", e)
                    down = True
                continue
            if page is None or cancelled():
                f.set_result(None)
                continue
            end = time.monotonic() + self.printer.hold_timeout
            while True:
                try:
                    f.set_result(self.printer.print_page(page))
                except DeviceError as e:
                    # Not connected yet: nothing was sent, so keep trying for a while.
                    if not e.sent and time.monotonic() < end and not cancelled():
                        log.warning("%s; retrying", e)
                        time.sleep(5)
                        continue
                    f.set_exception(e)
                except Exception as e:
                    f.set_exception(e)
                break


class _TCP(socketserver.ThreadingTCPServer):
    allow_reuse_address = daemon_threads = True


def escpos_server(addr, printer: Printer, jobs: JobQueue, options: Options, idle=30.0):
    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            sock, peer = self.request, self.client_address[0]
            sock.settimeout(idle)

            def page_done(f):
                if e := f.exception():
                    log.error("receipt from %s failed: %s", peer, e)

            def reply(data):
                try:
                    sock.sendall(data)
                except OSError:
                    pass
            e = EscPos(lambda p: jobs.put(p).add_done_callback(page_done), reply,
                       lambda: printer.codes, jobs.sync, options)
            while True:
                try:
                    data = sock.recv(65536)
                except TimeoutError:
                    e.close()        # print an uncut receipt from a client that stays connected
                    continue
                except OSError:
                    break
                if not data:
                    break
                e.feed(data)
            e.close()
    return _TCP(addr, Handler)


def raw_server(addr, printer: Printer, idle=30.0):
    """Unmodified KPL both ways. A client has the printer to itself while connected."""
    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            sock = self.request
            data = b""
            sock.settimeout(idle)
            try:
                data = sock.recv(65536)
                if not data:
                    return
                with printer.lock:
                    dev, last, open_ = printer._open(), time.monotonic(), True
                    while time.monotonic() - last < (idle if open_ else 1.0):
                        if data:
                            dev.write(data)
                            data, last = b"", time.monotonic()
                        if back := dev.read(0.05):
                            sock.sendall(back)
                            last = time.monotonic()
                        if open_ and select.select([sock], [], [], 0)[0]:
                            data = sock.recv(65536)
                            open_ = bool(data)
                            last = time.monotonic()
            except DeviceError as e:
                printer.close()
                log.error("raw job failed: %s", e)
            except OSError as e:
                log.info("raw client went away: %s", e)
    return _TCP(addr, Handler)


def address(text: str, port: int) -> tuple[str, int]:
    host, _, p = str(text).rpartition(":")
    return (host or "127.0.0.1", int(p)) if p else (str(text), port)


def start(printer: Printer, cfg: dict) -> tuple[JobQueue, list]:
    jobs, servers = JobQueue(printer), []
    e = cfg.get("escpos", {})
    options = Options(printer.width, e.get("encoding", "auto"), e.get("font"), e.get("font_bold"),
                      e.get("trim", True))
    if e.get("enabled", True):
        servers.append(("ESC/POS", escpos_server(address(e.get("listen", "127.0.0.1:9100"), 9100),
                                                 printer, jobs, options)))
    r = cfg.get("raw", {})
    if r.get("enabled", True):
        servers.append(("raw KPL", raw_server(address(r.get("listen", "127.0.0.1:9101"), 9101), printer)))
    i = cfg.get("ipp", {})
    if i.get("enabled", True):
        addr = address(i.get("listen", "127.0.0.1:8631"), 8631)
        p = ipp_mod.IppPrinter(i.get("name", f"Zebra {printer.model.title}"), printer, jobs, options, addr[1])
        servers.append(("IPP", ipp_mod.make_server(p, addr)))
    for name, s in servers:
        threading.Thread(target=s.serve_forever, daemon=True).start()
        log.info("%s listening on %s:%d", name, *s.server_address[:2])
    return jobs, [s for _, s in servers]
