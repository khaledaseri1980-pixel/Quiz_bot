"""Dependency-free PNG bar chart for channel statistics.

Draws simple bars with numeric labels using only zlib/struct, so no
extra package is needed on Render. Arabic captions live in the
Telegram message text; the image carries numbers only.
"""
from __future__ import annotations

import struct
import zlib

# 3x5 digit font, rows top to bottom, bits left to right.
DIGITS = {
    "0": (0b111, 0b101, 0b101, 0b101, 0b111),
    "1": (0b010, 0b110, 0b010, 0b010, 0b111),
    "2": (0b111, 0b001, 0b111, 0b100, 0b111),
    "3": (0b111, 0b001, 0b111, 0b001, 0b111),
    "4": (0b101, 0b101, 0b111, 0b001, 0b001),
    "5": (0b111, 0b100, 0b111, 0b001, 0b111),
    "6": (0b111, 0b100, 0b111, 0b101, 0b111),
    "7": (0b111, 0b001, 0b010, 0b010, 0b010),
    "8": (0b111, 0b101, 0b111, 0b101, 0b111),
    "9": (0b111, 0b101, 0b111, 0b001, 0b111),
    "-": (0, 0, 0b111, 0, 0),
    "/": (0b001, 0b001, 0b010, 0b100, 0b100),
    ":": (0, 0b010, 0, 0b010, 0),
    " ": (0, 0, 0, 0, 0),
}

BG = (255, 255, 255)
BAR = (37, 99, 235)
BAR2 = (16, 185, 129)
AXIS = (100, 116, 139)
TEXT = (30, 41, 59)


class Canvas:
    def __init__(self, width: int, height: int):
        self.width, self.height = width, height
        self.pixels = bytearray(BG * width * height)

    def rect(self, x, y, w, h, color):
        for yy in range(max(0, y), min(self.height, y + h)):
            base = yy * self.width
            for xx in range(max(0, x), min(self.width, x + w)):
                i = (base + xx) * 3
                self.pixels[i:i + 3] = bytes(color)

    def text(self, x, y, s, scale=2, color=TEXT):
        cx = x
        for ch in str(s):
            glyph = DIGITS.get(ch, DIGITS[" "])
            for row, bits in enumerate(glyph):
                for col in range(3):
                    if bits & (0b100 >> col):
                        self.rect(cx + col * scale, y + row * scale,
                                  scale, scale, color)
            cx += 4 * scale

    def png(self) -> bytes:
        raw = b"".join(
            b"\x00" + bytes(self.pixels[y * self.width * 3:
                                         (y + 1) * self.width * 3])
            for y in range(self.height))

        def chunk(kind, data):
            return (struct.pack(">I", len(data)) + kind + data
                    + struct.pack(">I", zlib.crc32(kind + data)
                                  & 0xFFFFFFFF))

        ihdr = struct.pack(">IIBBBBB", self.width, self.height,
                           8, 2, 0, 0, 0)
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
                + chunk(b"IDAT", zlib.compress(raw, 6))
                + chunk(b"IEND", b""))


def bar_section(canvas, x, y, width, height, values, labels, color):
    """One bar chart section; value labels above bars, axis labels
    below. Returns the y just below the section."""
    if not values:
        return y
    peak = max(values) or 1
    slot = max(8, width // len(values))
    bar_w = max(4, slot - 4)
    baseline = y + height
    canvas.rect(x, baseline, width, 2, AXIS)
    for i, (value, label) in enumerate(zip(values, labels)):
        bar_h = int((height - 24) * value / peak) if value else 0
        bx = x + i * slot + 2
        if bar_h:
            canvas.rect(bx, baseline - bar_h, bar_w, bar_h, color)
        canvas.text(bx, baseline - bar_h - 14, str(value), scale=2)
        canvas.text(bx, baseline + 6, str(label), scale=2)
    return baseline + 26


def channel_chart(posts_per_day, day_labels, posts_per_hour,
                  subscribers_history=None) -> bytes:
    """posts_per_day: last 14 days counts; posts_per_hour: 24 counts;
    subscribers_history: optional list of counts over days."""
    sections = 2 + (1 if subscribers_history
                    and len(subscribers_history) >= 2 else 0)
    width, section_h = 900, 190
    canvas = Canvas(width, sections * (section_h + 40) + 20)
    y = 30
    if sections == 3:
        labels = [str(i + 1) for i in range(len(subscribers_history))]
        y = bar_section(canvas, 30, y, width - 60, section_h,
                        list(subscribers_history), labels, BAR2) + 20
    y = bar_section(canvas, 30, y, width - 60, section_h,
                    list(posts_per_day), list(day_labels), BAR) + 20
    hours = [posts_per_hour[h] if h < len(posts_per_hour) else 0
             for h in range(24)]
    bar_section(canvas, 30, y, width - 60, section_h, hours,
                [str(h) for h in range(24)], BAR2)
    return canvas.png()
