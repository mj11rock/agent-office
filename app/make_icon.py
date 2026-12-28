"""Рисует пиксельную иконку 1024x1024 (PNG) без сторонних библиотек."""
import struct
import sys
import zlib

ART = """
................
................
...kkkkkkkkkk...
...kddddddddk...
...kdggggdddk...
...kdddcccddk...
...kdgggggddk...
...kddddddddk...
...kkkkkkkkkk...
.......kk.......
.wwwwwwwwwwwwww.
.eeeeeeeeeeeeee.
.....hhhhhh.....
.....hhhhhh.....
....tttttttt....
...tttttttttt...
""".split()
COLORS = {".": "23232e", "k": "0c0c10", "d": "0c2a21", "g": "5fe0a0", "c": "7ad7ff",
          "w": "d9a566", "e": "a8743c", "h": "3b2a1e", "t": "e9724c"}
CELL = 64


def pixel(x: int, y: int) -> bytes:
    if (x in (0, 15)) and (y in (0, 15)):
        return b"\0\0\0\0"                      # срезанные углы
    return bytes.fromhex(COLORS[ART[y][x]]) + b"\xff"


def chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


rows = b""
for y in range(16):
    row = b"\0" + b"".join(pixel(x, y) * CELL for x in range(16))
    rows += row * CELL
size = 16 * CELL
png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
       + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b""))
with open(sys.argv[1], "wb") as f:
    f.write(png)
