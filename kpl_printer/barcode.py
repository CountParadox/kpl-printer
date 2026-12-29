"""1D barcode encoders. Each returns a list of module widths, bar first."""
from __future__ import annotations

C128 = ("212222 222122 222221 121223 121322 131222 122213 122312 132212 221213 221312 231212 112232 "
        "122132 122231 113222 123122 123221 223211 221132 221231 213212 223112 312131 311222 321122 "
        "321221 312212 322112 322211 212123 212321 232121 111323 131123 131321 112313 132113 132311 "
        "211313 231113 231311 112133 112331 132131 113123 113321 133121 313121 211331 231131 213113 "
        "213311 213131 311123 311321 331121 312113 312311 332111 314111 221411 431111 111224 111422 "
        "121124 121421 141122 141221 112214 112412 122114 122411 142112 142211 241211 221114 413111 "
        "241112 134111 111242 121142 121241 114212 124112 124211 411212 421112 421211 212141 214121 "
        "412121 111143 111341 131141 114113 114311 411113 411311 113141 114131 311141 411131 211412 "
        "211214 211232 2331112").split()
EAN_L = "3211 2221 2122 1411 1132 1231 1114 1312 1213 3112".split()
EAN_PARITY = "LLLLLL LLGLGG LLGGLG LLGGGL LGLLGG LGGLLG LGGGLL LGLGLG LGLGGL LGGLGL".split()
C39_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ-. $/+%*"
C39 = [0x034, 0x121, 0x061, 0x160, 0x031, 0x130, 0x070, 0x025, 0x124, 0x064, 0x109, 0x049, 0x148,
       0x019, 0x118, 0x058, 0x00D, 0x10C, 0x04C, 0x01C, 0x103, 0x043, 0x142, 0x013, 0x112, 0x052,
       0x007, 0x106, 0x046, 0x016, 0x181, 0x0C1, 0x1C0, 0x091, 0x190, 0x0D0, 0x085, 0x184, 0x0C4,
       0x0A8, 0x0A2, 0x08A, 0x02A, 0x094]
C93_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ-. $/+%"
C93 = ("131112 111213 111312 111411 121113 121212 121311 111114 131211 141111 211113 211212 211311 "
       "221112 221211 231111 112113 112212 112311 122112 132111 111123 111222 111321 121122 131121 "
       "212112 212211 211122 211221 221121 222111 112122 112221 122121 123111 121131 311112 311211 "
       "321111 112131 113121 211131 121221 312111 311121 122211").split()
ITF = "00110 10001 01001 11000 00101 10100 01100 00011 10010 01010".split()
CODABAR = dict(zip("0123456789-$:/.+ABCD", "0000011 0000110 0001001 1100000 0010010 1000010 0100001 "
                   "0100100 0110000 1001000 0001100 0011000 1000101 1010001 1010100 0010101 0011010 "
                   "0101001 0001011 0001110".split()))


def _w(s) -> list[int]:
    return [int(c) for c in s]


def check_digit(d: str) -> str:
    return str(-sum(int(c) * (3 if i % 2 == 0 else 1) for i, c in enumerate(reversed(d))) % 10)


def _digits(d: str, n: int) -> str:
    if not d.isdigit() or len(d) not in (n - 1, n):
        raise ValueError(f"need {n - 1} or {n} digits, got {d!r}")
    if len(d) == n and check_digit(d[:-1]) != d[-1]:
        raise ValueError(f"wrong check digit in {d!r}")
    return d[:n - 1] + check_digit(d[:n - 1])


def ean13(d: str):
    d = _digits(d, 13)
    out = [1, 1, 1]
    for c, p in zip(d[1:7], EAN_PARITY[int(d[0])]):
        out += _w(EAN_L[int(c)] if p == "L" else EAN_L[int(c)][::-1])
    out += [1] * 5
    for c in d[7:]:
        out += _w(EAN_L[int(c)])
    return out + [1, 1, 1], d


def upca(d: str):
    d = _digits(d, 12)
    return ean13("0" + d)[0], d


def ean8(d: str):
    d = _digits(d, 8)
    out = [1, 1, 1]
    for c in d[:4]:
        out += _w(EAN_L[int(c)])
    out += [1] * 5
    for c in d[4:]:
        out += _w(EAN_L[int(c)])
    return out + [1, 1, 1], d


def upce(d: str):
    if not d.isdigit() or len(d) not in (6, 7, 8, 11, 12):
        raise ValueError(f"bad UPC-E data {d!r}")
    if len(d) >= 11:
        a = _digits(d, 12)
        man, prod = a[1:6], a[6:11]
        if man[2:] in ("000", "100", "200") and prod[:2] == "00":
            six = man[:2] + prod[2:] + man[2]
        elif man[3:] == "00" and prod[:3] == "000":
            six = man[:3] + prod[3:] + "3"
        elif man[4] == "0" and prod[:4] == "0000":
            six = man[:4] + prod[4] + "4"
        elif prod[:4] == "0000" and prod[4] >= "5":
            six = man + prod[4]
        else:
            raise ValueError(f"{d!r} cannot be compressed to UPC-E")
        system = a[0]
    else:
        system, six = ("0", d) if len(d) == 6 else (d[0], d[1:7])
        k = six[5]
        if k in "012":
            body = six[:2] + k + "0000" + six[2:5]
        elif k == "3":
            body = six[:3] + "00000" + six[3:5]
        elif k == "4":
            body = six[:4] + "00000" + six[4]
        else:
            body = six[:5] + "0000" + k
        a = _digits(system + body + (d[7] if len(d) == 8 else ""), 12)
    if system not in "01":
        raise ValueError("UPC-E number system must be 0 or 1")
    parity = "GGGLLL GGLGLL GGLLGL GGLLLG GLGGLL GLLGGL GLLLGG GLGLGL GLGLLG GLLGLG".split()[int(a[11])]
    if system == "1":
        parity = parity.translate(str.maketrans("LG", "GL"))
    out = [1, 1, 1]
    for c, p in zip(six, parity):
        out += _w(EAN_L[int(c)] if p == "L" else EAN_L[int(c)][::-1])
    return out + [1] * 6, system + six + a[11]


def code39(d: str, wide=3):
    d = d.strip("*").upper()
    out = []
    for c in f"*{d}*":
        if c not in C39_CHARS:
            raise ValueError(f"Code 39 cannot encode {c!r}")
        v = C39[C39_CHARS.index(c)]
        out += [wide if v >> (8 - i) & 1 else 1 for i in range(9)] + [1]
    return out[:-1], d


def code93(d: str):
    if any(c not in C93_CHARS for c in d):
        raise ValueError("Code 93 data has unsupported characters")
    v = [C93_CHARS.index(c) for c in d]
    for limit in (20, 15):
        v.append(sum(x * (i % limit + 1) for i, x in enumerate(reversed(v))) % 47)
    stop = _w("111141")
    return stop + [w for x in v for w in _w(C93[x])] + stop + [1], d


def itf(d: str, wide=3):
    if not d.isdigit() or len(d) % 2:
        raise ValueError("ITF needs an even number of digits")
    out = [1, 1, 1, 1]
    for a, b in zip(d[::2], d[1::2]):
        for x, y in zip(ITF[int(a)], ITF[int(b)]):
            out += [wide if x == "1" else 1, wide if y == "1" else 1]
    return out + [wide, 1, 1], d


def codabar(d: str, wide=3):
    d = d.upper()
    if len(d) < 2 or d[0] not in "ABCD" or d[-1] not in "ABCD" or any(c not in CODABAR for c in d):
        raise ValueError(f"bad Codabar data {d!r}")
    out = []
    for c in d:
        out += [wide if b == "1" else 1 for b in CODABAR[c]] + [1]
    return out[:-1], d


def code128(data: bytes):
    """Data with ESC/POS code set selectors ({A {B {C {1 {S {{), or plain text."""
    if data[:2] in (b"{A", b"{B", b"{C"):
        cs, i = chr(data[1]), 2
    else:
        cs, i = "C" if data.isdigit() and len(data) % 2 == 0 and len(data) >= 4 else "B", 0
        if cs == "C":                # plain digits: pack them into pairs
            data = bytes(int(data[j:j + 2]) for j in range(0, len(data), 2))
        else:
            data = data.replace(b"{", b"{{") if b"{" in data else data
    codes, text, shift = [{"A": 103, "B": 104, "C": 105}[cs]], "", False
    while i < len(data):
        c = data[i]
        i += 1
        use = {"A": "B", "B": "A"}[cs] if shift and cs != "C" else cs
        shift = False
        if c == 0x7B and i < len(data) and cs + chr(data[i]) != "C{":
            n = chr(data[i])
            i += 1
            if n in "ABC":
                codes.append({"A": 101, "B": 100, "C": 99}[n])
                cs = n
                continue
            if n == "S":
                codes.append(98)
                shift = True
                continue
            if n in "1234":
                if n == "4":
                    codes.append(101 if use == "A" else 100)
                else:
                    codes.append({"1": 102, "2": 97, "3": 96}[n])
                continue
            if n != "{":
                raise ValueError(f"bad Code 128 escape {{{n}")
        if use == "C":
            if c > 99:
                raise ValueError("Code 128 set C values must be 0-99")
            codes.append(c)
            text += f"{c:02d}"
        elif use == "A" and c < 96:
            codes.append(c - 32 if c >= 32 else c + 64)
            text += chr(c) if c >= 32 else " "
        elif use == "B" and 32 <= c < 128:
            codes.append(c - 32)
            text += chr(c)
        else:
            raise ValueError(f"Code 128 set {use} cannot encode byte {c}")
    codes.append((codes[0] + sum(k * v for k, v in enumerate(codes))) % 103)
    return [w for v in codes + [106] for w in _w(C128[v])], text


def encode(kind: str, data: bytes):
    if kind == "code128":
        return code128(data)
    return globals()[kind](data.decode("ascii"))
