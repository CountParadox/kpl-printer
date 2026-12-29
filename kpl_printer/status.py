"""Parse printer replies: the KR203 XML protocol and the older TTP byte protocol."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

CODES = {
    0: "OK", 1: "Paper jam in presenter", 2: "Cutter jam", 3: "Out of paper",
    4: "Printhead lifted", 5: "Paper feed error", 6: "Printhead too hot",
    7: "Presenter not running", 10: "Black mark not found", 11: "Black mark calibration error",
    12: "Index error", 13: "Checksum error", 14: "Wrong firmware type", 15: "No valid firmware",
    16: "Receipt not taken (timed out)", 18: "Value out of range", 19: "Paper low",
    20: "Receipt in presenter", 40: "Connected to USB", 41: "Media guide detection error",
    42: "Media guide detected",
}
BLOCKING = {1, 2, 3, 4, 5, 6, 7, 13, 14, 15}
END = b"</zebra-eltron-personality>"


@dataclass
class Reply:
    status: set[int] | None = None   # None if this reply carried no status
    acks: list[int] = field(default_factory=list)
    naks: list[int] = field(default_factory=list)
    xml: str = ""


def describe(codes) -> str:
    return ", ".join(CODES.get(c, f"Unknown code {c}") for c in sorted(codes)) or "OK"


def _parse_xml(doc: bytes) -> Reply:
    text = doc.decode("utf-8", "replace")
    r = Reply(xml=text)
    try:
        root = ET.fromstring(re.sub(r"<\?xml.*?\?>", "", text, flags=re.S).strip())
    except ET.ParseError:
        return r
    for block in root.iter("status"):
        for e in block:
            # The manual shows the number as value= at level 10 and id= above it.
            raw = e.get("value") or e.get("id") or ""
            if not raw.strip().isdigit():
                continue
            n = int(raw)
            if e.tag == "code":
                r.status = (r.status or set()) | ({n} if n else set())
            elif e.tag == "ack_marker":
                r.acks.append(n)
            elif e.tag == "nak_marker":
                r.naks.append(n)
    return r


class ReplyParser:
    """Incremental parser. Ack markers must be 0x80 or higher so that TTP
    marker bytes cannot be mistaken for ACK (0x06) or NAK (0x15)."""

    def __init__(self):
        self.buf = bytearray()

    def feed(self, data: bytes) -> list[Reply]:
        self.buf += data
        out: list[Reply] = []
        while self.buf:
            b = self.buf[0]
            if b == 0x3C:
                end = self.buf.find(END)
                if end < 0:
                    if len(self.buf) > 1 << 20:
                        self.buf.clear()
                    break
                end += len(END)
                out.append(_parse_xml(bytes(self.buf[:end])))
                del self.buf[:end]
            elif b == 0x06:
                out.append(Reply(status=set()))
                del self.buf[0]
            elif b == 0x15:
                if len(self.buf) < 2:
                    break
                out.append(Reply(status={self.buf[1]}))
                del self.buf[:2]
            else:
                if b >= 0x80:
                    out.append(Reply(acks=[b]))
                del self.buf[0]      # whitespace, or noise from before we connected
        return out
