"""Minimal zero-dependency QR code SVG generator (Byte mode, ECC Level L, Versions 1-8)."""

from __future__ import annotations

import html
from typing import List, Tuple

# GF(256) with primitive polynomial x^8 + x^4 + x^3 + x^2 + 1 (0x11d)
_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]

# (version, total_data_codewords, ec_codewords_per_block, num_blocks, alignment_centers)
# ECC Level L capacities for Versions 1..8
_VERSIONS: List[Tuple[int, int, int, int, List[int]]] = [
    (1, 19, 7, 1, []),
    (2, 34, 10, 1, [6, 18]),
    (3, 55, 15, 1, [6, 22]),
    (4, 80, 20, 1, [6, 26]),
    (5, 108, 26, 1, [6, 30]),
    (6, 136, 18, 2, [6, 34]),
    (7, 156, 20, 2, [6, 22, 38]),
    (8, 194, 24, 2, [6, 24, 42]),
]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _EXP[_LOG[a] + _LOG[b]]


def _rs_generator_poly(degree: int) -> List[int]:
    poly = [1]
    for i in range(degree):
        next_poly = [0] * (len(poly) + 1)
        root = _EXP[i]
        for j, coeff in enumerate(poly):
            next_poly[j] ^= coeff
            next_poly[j + 1] ^= _gf_mul(coeff, root)
        poly = next_poly
    return poly


def _rs_encode(data: List[int], ec_count: int) -> List[int]:
    gen = _rs_generator_poly(ec_count)
    res = list(data) + [0] * ec_count
    for i in range(len(data)):
        factor = res[i]
        if factor != 0:
            for j in range(len(gen)):
                res[i + j] ^= _gf_mul(gen[j], factor)
    return res[len(data):]


def _choose_version(byte_len: int) -> Tuple[int, int, int, int, List[int]]:
    for ver, data_cw, ec_cw, blocks, align in _VERSIONS:
        # 4-bit mode + 8-bit length (versions 1..9) + data + 4-bit terminator
        cap_bits = data_cw * 8
        needed_bits = 4 + 8 + byte_len * 8
        if needed_bits <= cap_bits:
            return ver, data_cw, ec_cw, blocks, align
    raise ValueError(f"URL too long for QR Versions 1-8 ({byte_len} bytes)")


def _encode_data(payload: bytes, data_cw: int) -> List[int]:
    bits: List[int] = []

    def push_bits(val: int, width: int) -> None:
        for shift in range(width - 1, -1, -1):
            bits.append((val >> shift) & 1)

    push_bits(0b0100, 4)  # Byte mode
    push_bits(len(payload), 8)
    for b in payload:
        push_bits(b, 8)

    max_bits = data_cw * 8
    term = min(4, max_bits - len(bits))
    push_bits(0, term)
    while len(bits) % 8 != 0:
        bits.append(0)

    out: List[int] = []
    for i in range(0, len(bits), 8):
        byte = 0
        for b in bits[i:i + 8]:
            byte = (byte << 1) | b
        out.append(byte)

    pad_bytes = [0xEC, 0x11]
    idx = 0
    while len(out) < data_cw:
        out.append(pad_bytes[idx % 2])
        idx += 1
    return out


def _interleave(data: List[int], ec_cw: int, num_blocks: int) -> List[int]:
    base_len = len(data) // num_blocks
    extra = len(data) % num_blocks
    data_blocks: List[List[int]] = []
    ec_blocks: List[List[int]] = []
    pos = 0
    for b in range(num_blocks):
        blen = base_len + (1 if b >= num_blocks - extra else 0)
        block = data[pos:pos + blen]
        pos += blen
        data_blocks.append(block)
        ec_blocks.append(_rs_encode(block, ec_cw))

    result: List[int] = []
    max_data = max(len(b) for b in data_blocks)
    for i in range(max_data):
        for b in data_blocks:
            if i < len(b):
                result.append(b[i])
    for i in range(ec_cw):
        for eb in ec_blocks:
            result.append(eb[i])
    return result


def _format_bits(mask: int) -> int:
    # ECC Level L = 01 -> 5-bit data = (01 << 3) | mask
    data = (0b01 << 3) | mask
    rem = data << 10
    poly = 0b10100110111
    for shift in range(14, 9, -1):
        if rem & (1 << shift):
            rem ^= poly << (shift - 10)
    return ((data << 10) | rem) ^ 0b101010000010010


def _version_bits(version: int) -> int:
    if version < 7:
        return 0
    rem = version << 12
    poly = 0b1111100100101
    for shift in range(17, 11, -1):
        if rem & (1 << shift):
            rem ^= poly << (shift - 12)
    return (version << 12) | rem


def _build_matrix(version: int, align_centers: List[int], codewords: List[int]) -> List[List[int]]:
    size = 17 + 4 * version
    modules: List[List[int]] = [[0] * size for _ in range(size)]
    reserved: List[List[bool]] = [[False] * size for _ in range(size)]

    def set_mod(r: int, c: int, val: int) -> None:
        modules[r][c] = val
        reserved[r][c] = True

    # Finder patterns + separators
    for r0, c0 in [(0, 0), (0, size - 7), (size - 7, 0)]:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = r0 + dr, c0 + dc
                if 0 <= r < size and 0 <= c < size:
                    in_outer = 0 <= dr <= 6 and 0 <= dc <= 6
                    on_border = dr in (0, 6) or dc in (0, 6)
                    in_inner = 2 <= dr <= 4 and 2 <= dc <= 4
                    set_mod(r, c, 1 if (in_outer and (on_border or in_inner)) else 0)

    # Alignment patterns
    for r0 in align_centers:
        for c0 in align_centers:
            if reserved[r0][c0]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    val = 1 if (abs(dr) == 2 or abs(dc) == 2 or (dr == 0 and dc == 0)) else 0
                    set_mod(r0 + dr, c0 + dc, val)

    # Timing patterns
    for i in range(8, size - 8):
        val = 1 if i % 2 == 0 else 0
        if not reserved[6][i]:
            set_mod(6, i, val)
        if not reserved[i][6]:
            set_mod(i, 6, val)

    # Dark module
    set_mod(4 * version + 9, 8, 1)

    # Reserve format info
    for i in range(9):
        if i != 6:
            reserved[8][i] = True
            reserved[i][8] = True
    for i in range(8):
        reserved[8][size - 1 - i] = True
        reserved[size - 1 - i][8] = True

    # Version info (v >= 7)
    if version >= 7:
        vbits = _version_bits(version)
        for i in range(18):
            bit = (vbits >> i) & 1
            r = i // 3
            c = size - 11 + (i % 3)
            set_mod(r, c, bit)
            set_mod(c, r, bit)

    # Place data bits in zigzag
    bit_stream: List[int] = []
    for cw in codewords:
        for shift in range(7, -1, -1):
            bit_stream.append((cw >> shift) & 1)

    bit_idx = 0
    col = size - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for row in rows:
            for dc in (0, -1):
                c = col + dc
                if not reserved[row][c]:
                    modules[row][c] = bit_stream[bit_idx] if bit_idx < len(bit_stream) else 0
                    bit_idx += 1
        upward = not upward
        col -= 2

    # Try all 8 masks, pick lowest penalty
    best_mask = 0
    best_penalty = 10**9
    best_grid: List[List[int]] = []

    mask_fns = [
        lambda r, c: (r + c) % 2 == 0,
        lambda r, c: r % 2 == 0,
        lambda r, c: c % 3 == 0,
        lambda r, c: (r + c) % 3 == 0,
        lambda r, c: (r // 2 + c // 3) % 2 == 0,
        lambda r, c: (r * c) % 2 + (r * c) % 3 == 0,
        lambda r, c: ((r * c) % 2 + (r * c) % 3) % 2 == 0,
        lambda r, c: ((r + c) % 2 + (r * c) % 3) % 2 == 0,
    ]

    for m, fn in enumerate(mask_fns):
        grid = [row[:] for row in modules]
        for r in range(size):
            for c in range(size):
                if not reserved[r][c] and fn(r, c):
                    grid[r][c] ^= 1
        _apply_format(grid, m)
        pen = _penalty(grid)
        if pen < best_penalty:
            best_penalty = pen
            best_mask = m
            best_grid = grid

    _ = best_mask
    return best_grid


def _apply_format(grid: List[List[int]], mask: int) -> None:
    size = len(grid)
    fb = _format_bits(mask)
    # Bit 14 (MSB) down to Bit 0 (LSB) per ISO/IEC 18004
    copy1 = (
        [(8, c) for c in (0, 1, 2, 3, 4, 5, 7, 8)]
        + [(r, 8) for r in (7, 5, 4, 3, 2, 1, 0)]
    )
    copy2 = (
        [(size - 1 - k, 8) for k in range(7)]
        + [(8, size - 8 + k) for k in range(8)]
    )
    for idx, ((r1, c1), (r2, c2)) in enumerate(zip(copy1, copy2)):
        bit = (fb >> (14 - idx)) & 1
        grid[r1][c1] = bit
        grid[r2][c2] = bit


def _penalty(grid: List[List[int]]) -> int:
    size = len(grid)
    score = 0
    # Rule 1: 5+ consecutive same-color modules
    for r in range(size):
        run = 1
        for c in range(1, size):
            if grid[r][c] == grid[r][c - 1]:
                run += 1
                if run == 5:
                    score += 3
                elif run > 5:
                    score += 1
            else:
                run = 1
    for c in range(size):
        run = 1
        for r in range(1, size):
            if grid[r][c] == grid[r - 1][c]:
                run += 1
                if run == 5:
                    score += 3
                elif run > 5:
                    score += 1
            else:
                run = 1
    # Rule 2: 2x2 blocks
    for r in range(size - 1):
        for c in range(size - 1):
            v = grid[r][c]
            if grid[r][c + 1] == v and grid[r + 1][c] == v and grid[r + 1][c + 1] == v:
                score += 3
    return score


def make_qr_matrix(text: str) -> List[List[int]]:
    payload = text.encode("utf-8")
    ver, data_cw, ec_cw, blocks, align = _choose_version(len(payload))
    encoded = _encode_data(payload, data_cw)
    codewords = _interleave(encoded, ec_cw, blocks)
    return _build_matrix(ver, align, codewords)


def make_qr_svg(text: str, fg: str = "#14110f", bg: str = "#ffffff", quiet: int = 4) -> str:
    matrix = make_qr_matrix(text)
    size = len(matrix)
    total = size + quiet * 2
    rects: List[str] = []
    for r, row in enumerate(matrix):
        for c, val in enumerate(row):
            if val:
                rects.append(f'<rect x="{c + quiet}" y="{r + quiet}" width="1" height="1"/>')
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {total}" '
        f'shape-rendering="crispEdges" role="img" aria-label="QR code for {html.escape(text)}">'
        f'<rect width="{total}" height="{total}" fill="{html.escape(bg)}"/>'
        f'<g fill="{html.escape(fg)}">{"".join(rects)}</g>'
        f"</svg>"
    )
