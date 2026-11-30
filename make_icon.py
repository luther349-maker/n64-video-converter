#!/usr/bin/env python3
"""Generate the AppImage icon without any external image libraries."""
from __future__ import annotations

import struct
import zlib
from pathlib import Path

SIZE = 256


def blank() -> list[list[tuple[int, int, int, int]]]:
    return [[(0, 0, 0, 0) for _ in range(SIZE)] for _ in range(SIZE)]


def px(buf, x: int, y: int, color: tuple[int, int, int, int]) -> None:
    if 0 <= x < SIZE and 0 <= y < SIZE:
        buf[y][x] = color


def rect(buf, x0, y0, x1, y1, color) -> None:
    for y in range(y0, y1 + 1):
        for x in range(x0, x1 + 1):
            px(buf, x, y, color)


def round_rect(buf, x0, y0, x1, y1, radius, color) -> None:
    for y in range(y0, y1 + 1):
        for x in range(x0, x1 + 1):
            dx = max(x0 + radius - x, 0, x - (x1 - radius))
            dy = max(y0 + radius - y, 0, y - (y1 - radius))
            if dx * dx + dy * dy <= radius * radius:
                px(buf, x, y, color)


FONT = {
    "N": ["10001", "11001", "10101", "10101", "10011", "10001", "10001"],
    "6": ["01110", "10000", "10000", "11110", "10001", "10001", "01110"],
    "4": ["10010", "10010", "10010", "11111", "00010", "00010", "00010"],
}


def text(buf, value: str, x: int, y: int, scale: int, color) -> None:
    cursor = x
    for char in value:
        glyph = FONT[char]
        for row, bits in enumerate(glyph):
            for col, bit in enumerate(bits):
                if bit == "1":
                    rect(
                        buf,
                        cursor + col * scale,
                        y + row * scale,
                        cursor + col * scale + scale - 1,
                        y + row * scale + scale - 1,
                        color,
                    )
        cursor += (len(glyph[0]) + 1) * scale


def write_png(path: Path, buf) -> None:
    raw = bytearray()
    for row in buf:
        raw.append(0)  # filter: none
        for r, g, b, a in row:
            raw += bytes((r, g, b, a))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
        )

    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", SIZE, SIZE, 8, 6, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(bytes(raw), 9))
    png += chunk(b"IEND", b"")
    path.write_bytes(png)


def main() -> None:
    buf = blank()
    round_rect(buf, 6, 6, 249, 249, 34, (44, 26, 66, 255))
    round_rect(buf, 12, 12, 243, 243, 30, (61, 37, 87, 255))
    round_rect(buf, 62, 52, 194, 204, 16, (24, 24, 33, 255))
    rect(buf, 78, 62, 178, 72, (245, 150, 42, 255))
    rect(buf, 74, 84, 182, 156, (238, 238, 226, 255))
    rect(buf, 74, 84, 182, 88, (42, 196, 196, 255))
    text(buf, "64", 74, 90, 9, (44, 26, 66, 255))
    rect(buf, 92, 174, 164, 182, (245, 150, 42, 255))
    out = Path(__file__).resolve().parent / "dist" / "icon.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    write_png(out, buf)
    print(out)


if __name__ == "__main__":
    main()
