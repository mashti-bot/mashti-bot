#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Copyright (C) 2026 Taha Khosravi
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License v3.0. See LICENSE.
"""
Pure-Python QR code generator (standard library only).

Byte mode, error-correction level M, versions 1-10 with automatic
version selection.  Implemented from the QR specification (ISO/IEC
18004) from first principles: GF(256) Reed-Solomon error correction,
block interleaving, function patterns, format/version BCH information
and mask selection by the four penalty rules.  No third-party code.

Capacity is 213 bytes of UTF-8 (version 10-M), which comfortably
covers subscription URLs.  The subscription link therefore never has
to leave our own process to an external QR/image service.

Public API:
    qr_matrix(text) -> list[list[bool]]      True = dark module
    qr_png_bytes(text, scale=8, border=4) -> bytes   (PNG image)

Both raise ValueError when the UTF-8 payload does not fit.
"""

from __future__ import annotations

import struct
import zlib

__all__ = ["qr_matrix", "qr_png_bytes", "MAX_PAYLOAD_BYTES"]

MAX_PAYLOAD_BYTES = 213  # version 10, EC level M, byte mode

# version -> (ec_codewords_per_block,
#             ((block_count, data_codewords_per_block), ...),
#             alignment_centres, remainder_bits)
# EC level M block table, versions 1-10.
_VERSIONS = {
    1: (10, ((1, 16),), (), 0),
    2: (16, ((1, 28),), (6, 18), 7),
    3: (26, ((1, 44),), (6, 22), 7),
    4: (18, ((2, 32),), (6, 26), 7),
    5: (24, ((2, 43),), (6, 30), 7),
    6: (16, ((4, 27),), (6, 34), 7),
    7: (18, ((4, 31),), (6, 22, 38), 0),
    8: (22, ((2, 38), (2, 39)), (6, 24, 42), 0),
    9: (22, ((3, 36), (2, 37)), (6, 26, 46), 0),
    10: (26, ((4, 43), (1, 44)), (6, 28, 50), 0),
}

_EC_LEVEL_M_BITS = 0b00  # format-information indicator for level M


# ---------------------------------------------------------------------------
# GF(256) arithmetic, primitive polynomial x^8+x^4+x^3+x^2+1 (0x11D)
# ---------------------------------------------------------------------------

_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]
del _x, _i


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator(degree: int) -> list[int]:
    """Generator polynomial prod_{i=0}^{degree-1} (x - alpha^i),
    coefficients highest-degree first, leading 1 omitted."""
    poly = [1]
    for i in range(degree):
        root = _GF_EXP[i]
        nxt = [0] * (len(poly) + 1)
        for j, coef in enumerate(poly):
            nxt[j] ^= _gf_mul(coef, root)   # coef * root
            nxt[j + 1] ^= coef              # coef * x
        poly = nxt
    # poly is now lowest-degree first; drop the leading (x^degree) term
    # and present highest-degree first for the division below.
    return list(reversed(poly[:-1]))


def _rs_remainder(data: bytes, generator: list[int]) -> bytes:
    """Reed-Solomon check codewords for one block."""
    result = [0] * len(generator)
    for byte in data:
        factor = byte ^ result.pop(0)
        result.append(0)
        if factor:
            for i, coef in enumerate(generator):
                result[i] ^= _gf_mul(coef, factor)
    return bytes(result)


# ---------------------------------------------------------------------------
# Bit stream / data codewords
# ---------------------------------------------------------------------------

class _BitBuffer:
    def __init__(self):
        self.bits: list[int] = []

    def append(self, value: int, length: int) -> None:
        for i in range(length - 1, -1, -1):
            self.bits.append((value >> i) & 1)

    def __len__(self) -> int:
        return len(self.bits)


def _data_capacity_bits(version: int) -> int:
    _ec, groups, _align, _rem = _VERSIONS[version]
    return sum(count * size for count, size in groups) * 8


def _choose_version(payload_len: int) -> int:
    for version in range(1, 11):
        length_bits = 8 if version <= 9 else 16  # byte mode count field
        if 4 + length_bits + payload_len * 8 <= _data_capacity_bits(version):
            return version
    raise ValueError(
        f"payload of {payload_len} bytes exceeds QR version 10-M "
        f"byte-mode capacity ({MAX_PAYLOAD_BYTES} bytes)")


def _data_codewords(payload: bytes, version: int) -> bytes:
    capacity = _data_capacity_bits(version)
    buf = _BitBuffer()
    buf.append(0b0100, 4)  # byte mode indicator
    buf.append(len(payload), 8 if version <= 9 else 16)
    for byte in payload:
        buf.append(byte, 8)
    # Terminator, then pad to a codeword boundary.
    buf.append(0, min(4, capacity - len(buf)))
    buf.append(0, (-len(buf)) % 8)
    # Alternating pad bytes 11101100 / 00010001.
    pad = 0xEC
    while len(buf) < capacity:
        buf.append(pad, 8)
        pad ^= 0xEC ^ 0x11
    out = bytearray()
    for i in range(0, capacity, 8):
        byte = 0
        for bit in buf.bits[i:i + 8]:
            byte = (byte << 1) | bit
        out.append(byte)
    return bytes(out)


def _final_bits(payload: bytes, version: int) -> list[int]:
    """Interleaved data + EC codewords, plus remainder bits."""
    ec_len, groups, _align, remainder = _VERSIONS[version]
    data = _data_codewords(payload, version)
    blocks: list[bytes] = []
    pos = 0
    for count, size in groups:
        for _ in range(count):
            blocks.append(data[pos:pos + size])
            pos += size
    generator = _rs_generator(ec_len)
    ec_blocks = [_rs_remainder(block, generator) for block in blocks]

    codewords = bytearray()
    for i in range(max(len(b) for b in blocks)):
        for block in blocks:
            if i < len(block):
                codewords.append(block[i])
    for i in range(ec_len):
        for block in ec_blocks:
            codewords.append(block[i])

    bits: list[int] = []
    for byte in codewords:
        for i in range(7, -1, -1):
            bits.append((byte >> i) & 1)
    bits.extend([0] * remainder)
    return bits


# ---------------------------------------------------------------------------
# Matrix construction
# ---------------------------------------------------------------------------

class _Canvas:
    """Module grid; None = not yet drawn (data area)."""

    def __init__(self, version: int):
        self.version = version
        self.size = version * 4 + 17
        self.modules: list[list[bool | None]] = [
            [None] * self.size for _ in range(self.size)]
        self.function: list[list[bool]] = [
            [False] * self.size for _ in range(self.size)]

    def set_function(self, x: int, y: int, dark: bool) -> None:
        if 0 <= x < self.size and 0 <= y < self.size:
            self.modules[y][x] = dark
            self.function[y][x] = True

    # -- function patterns -------------------------------------------------
    def draw_function_patterns(self) -> None:
        size = self.size
        # Timing patterns (drawn first; finders overwrite their ends).
        for i in range(size):
            dark = i % 2 == 0
            self.set_function(6, i, dark)
            self.set_function(i, 6, dark)
        # Finder patterns with separators at three corners.
        self._finder(3, 3)
        self._finder(size - 4, 3)
        self._finder(3, size - 4)
        # Alignment patterns (skip the three finder corners).
        centres = _VERSIONS[self.version][2]
        for cy in centres:
            for cx in centres:
                if ((cx, cy) in ((centres[0], centres[0]),
                                 (centres[0], centres[-1]),
                                 (centres[-1], centres[0]))):
                    continue
                self._alignment(cx, cy)
        # Reserve format-information cells (values drawn per mask) and
        # set the always-dark module.
        self._reserve_format()
        self.set_function(8, size - 8, True)
        if self.version >= 7:
            self._draw_version_info()

    def _finder(self, cx: int, cy: int) -> None:
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                dist = max(abs(dx), abs(dy))  # Chebyshev distance
                # dist 3 = outer ring, 0-1 = centre block, 2 = light
                # ring, 4 = separator.
                self.set_function(cx + dx, cy + dy, dist != 2 and dist != 4)

    def _alignment(self, cx: int, cy: int) -> None:
        for dy in range(-2, 3):
            for dx in range(-2, 3):
                self.set_function(cx + dx, cy + dy,
                                  max(abs(dx), abs(dy)) != 1)

    def _reserve_format(self) -> None:
        size = self.size
        for i in range(6):
            self.set_function(8, i, False)
            self.set_function(i, 8, False)
        self.set_function(8, 7, False)
        self.set_function(8, 8, False)
        self.set_function(7, 8, False)
        for i in range(8):
            self.set_function(size - 1 - i, 8, False)
        for i in range(7):
            self.set_function(8, size - 1 - i, False)

    def _draw_version_info(self) -> None:
        # 18-bit version information: 6 data bits + 12 BCH bits,
        # generator polynomial 0x1F25.
        rem = self.version
        for _ in range(12):
            rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
        bits = self.version << 12 | rem
        size = self.size
        for i in range(18):
            dark = ((bits >> i) & 1) == 1
            self.set_function(size - 11 + i % 3, i // 3, dark)
            self.set_function(i // 3, size - 11 + i % 3, dark)

    def draw_format_bits(self, mask: int) -> None:
        # 5 data bits (EC level + mask), 10 BCH bits (generator
        # 0x537), XOR-masked with 0x5412.
        data = _EC_LEVEL_M_BITS << 3 | mask
        rem = data
        for _ in range(10):
            rem = (rem << 1) ^ ((rem >> 9) * 0x537)
        bits = (data << 10 | rem) ^ 0x5412
        size = self.size

        def bit(i: int) -> bool:
            return ((bits >> i) & 1) == 1

        # First copy, around the top-left finder.
        for i in range(6):
            self.set_function(8, i, bit(i))
        self.set_function(8, 7, bit(6))
        self.set_function(8, 8, bit(7))
        self.set_function(7, 8, bit(8))
        for i in range(9, 15):
            self.set_function(14 - i, 8, bit(i))
        # Second copy, split along the other two finders.
        for i in range(8):
            self.set_function(size - 1 - i, 8, bit(i))
        for i in range(8, 15):
            self.set_function(8, size - 15 + i, bit(i))
        self.set_function(8, size - 8, True)  # dark module

    # -- data placement ------------------------------------------------------
    def place_data(self, bits: list[int], mask: int) -> None:
        size = self.size
        i = 0
        # Zigzag in two-column strips from the bottom right, skipping
        # the vertical timing column (x == 6).
        right = size - 1
        while right >= 1:
            if right == 6:
                right = 5
            for vertical in range(size):
                for j in range(2):
                    x = right - j
                    upward = ((right + 1) & 2) == 0
                    y = size - 1 - vertical if upward else vertical
                    if not self.function[y][x]:
                        dark = bits[i] == 1 if i < len(bits) else False
                        if _mask_bit(mask, x, y):
                            dark = not dark
                        self.modules[y][x] = dark
                        i += 1
            right -= 2


def _mask_bit(mask: int, x: int, y: int) -> bool:
    """True when mask pattern `mask` flips module (x, y)."""
    if mask == 0:
        return (x + y) % 2 == 0
    if mask == 1:
        return y % 2 == 0
    if mask == 2:
        return x % 3 == 0
    if mask == 3:
        return (x + y) % 3 == 0
    if mask == 4:
        return (y // 2 + x // 3) % 2 == 0
    if mask == 5:
        return (x * y) % 2 + (x * y) % 3 == 0
    if mask == 6:
        return ((x * y) % 2 + (x * y) % 3) % 2 == 0
    if mask == 7:
        return ((x + y) % 2 + (x * y) % 3) % 2 == 0
    raise ValueError(f"mask out of range: {mask}")


# ---------------------------------------------------------------------------
# Mask penalty scoring (the four evaluation rules)
# ---------------------------------------------------------------------------

def _penalty(modules: list[list[bool]]) -> int:
    size = len(modules)
    score = 0
    lines = list(modules) + [[modules[y][x] for y in range(size)]
                             for x in range(size)]
    for line in lines:
        # Rule 1: runs of >= 5 same-colour modules.
        run_colour, run_len = line[0], 1
        for cell in line[1:]:
            if cell == run_colour:
                run_len += 1
            else:
                if run_len >= 5:
                    score += 3 + (run_len - 5)
                run_colour, run_len = cell, 1
        if run_len >= 5:
            score += 3 + (run_len - 5)
        # Rule 3: finder-like pattern with a 4-module light guard.
        bits = "".join("1" if c else "0" for c in line)
        for pattern in ("00001011101", "10111010000"):
            start = 0
            while True:
                idx = bits.find(pattern, start)
                if idx < 0:
                    break
                score += 40
                start = idx + 1
    # Rule 2: 2x2 blocks of one colour.
    for y in range(size - 1):
        for x in range(size - 1):
            if (modules[y][x] == modules[y][x + 1]
                    == modules[y + 1][x] == modules[y + 1][x + 1]):
                score += 3
    # Rule 4: deviation of the dark-module ratio from 50%.
    dark = sum(sum(1 for c in row if c) for row in modules)
    total = size * size
    k = (abs(dark * 20 - total * 10) + total - 1) // total - 1
    score += max(k, 0) * 10
    return score


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def qr_matrix(text: str) -> list[list[bool]]:
    """QR module matrix for `text` (UTF-8, byte mode, EC level M).

    Returns rows of booleans (True = dark), without quiet-zone border.
    Raises ValueError if the payload exceeds 213 UTF-8 bytes.
    """
    if not isinstance(text, str):
        raise TypeError("qr_matrix expects str")
    payload = text.encode("utf-8")
    version = _choose_version(len(payload))
    bits = _final_bits(payload, version)

    best: list[list[bool]] | None = None
    best_score: int | None = None
    for mask in range(8):
        canvas = _Canvas(version)
        canvas.draw_function_patterns()
        canvas.place_data(bits, mask)
        canvas.draw_format_bits(mask)
        matrix = [[bool(cell) for cell in row] for row in canvas.modules]
        score = _penalty(matrix)
        if best_score is None or score < best_score:
            best, best_score = matrix, score
    assert best is not None
    return best


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    return (struct.pack(">I", len(data)) + kind + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))


def qr_png_bytes(text: str, scale: int = 8, border: int = 4) -> bytes:
    """PNG image bytes of the QR code for `text`.

    `scale` is pixels per module, `border` the quiet-zone width in
    modules (4 is the spec value).  8-bit greyscale, black on white.
    """
    if scale < 1:
        raise ValueError("scale must be >= 1")
    if border < 0:
        raise ValueError("border must be >= 0")
    matrix = qr_matrix(text)
    size = len(matrix)
    dim = (size + 2 * border) * scale
    raw = bytearray()
    for py in range(dim):
        raw.append(0)  # filter type: none
        my = py // scale - border
        for px in range(dim):
            mx = px // scale - border
            dark = (0 <= mx < size and 0 <= my < size
                    and matrix[my][mx])
            raw.append(0 if dark else 255)
    ihdr = struct.pack(">IIBBBBB", dim, dim, 8, 0, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n"
            + _png_chunk(b"IHDR", ihdr)
            + _png_chunk(b"IDAT", zlib.compress(bytes(raw), 9))
            + _png_chunk(b"IEND", b""))
