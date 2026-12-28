"""Minimal 128x64 grayscale PNG, 1 bit, non-interlaced, filter zero."""

import struct
import zlib
from pathlib import Path

from kiln.panel.bitmap import Pages

SIGNATURE = b"\x89PNG\r\n\x1a\n"
HEADER = struct.pack(">IIBBBBB", 128, 64, 1, 0, 0, 0, 0)


def pixels(pages: Pages) -> bytes:
    rows = bytearray()
    for y in range(64):
        for x in range(0, 128, 8):
            rows.append(sum(((pages[y >> 3][x + i] >> (y & 7)) & 1) << (7 - i) for i in range(8)))
    return bytes(rows)


def chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def write(path: Path, rows: bytes) -> None:
    assert len(rows) == 1024
    raw = b"".join(b"\0" + rows[i : i + 16] for i in range(0, len(rows), 16))
    path.write_bytes(
        SIGNATURE
        + chunk(b"IHDR", HEADER)
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


def read(path: Path) -> bytes:
    buf = path.read_bytes()
    prefix = SIGNATURE + chunk(b"IHDR", HEADER)
    assert buf.startswith(prefix)
    offset = len(prefix)
    size = struct.unpack_from(">I", buf, offset)[0]
    data = buf[offset + 8 : offset + 8 + size]
    assert buf[offset:] == chunk(b"IDAT", data) + chunk(b"IEND", b"")
    raw = zlib.decompress(data)
    assert len(raw) == 1088 and raw[::17] == bytes(64)
    return bytes(v for i, v in enumerate(raw) if i % 17)
