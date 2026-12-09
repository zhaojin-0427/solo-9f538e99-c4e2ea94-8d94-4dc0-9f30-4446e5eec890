"""Streaming FITS binary-table cropping for the survey spectrum service.

The input contract (see task statement):

* one empty primary HDU followed by exactly one BINTABLE HDU;
* exactly two columns: a fixed ``1K`` 64-bit timestamp and a variable
  length ``1PI`` array of 16-bit signed spectra;
* no TSCALn/TZEROn scaling on either column;
* every row may have its own channel count.

FITS 4.0, section "Variable-length arrays", defines each ``P`` descriptor
in the main table as two big-endian signed 32-bit integers::

    (number_of_elements, byte_offset_from_start_of_heap)

The heap may contain gaps and pointer aliasing / overlapping references
are explicitly permitted.

The cropper never loads the heap into memory: it reads only the compact
descriptor table, validates every row (collecting all offending original
row numbers), plans a union packing of the cropped source byte ranges
(so every source byte is stored at most once in the output heap), and
then copies the needed source ranges in small chunks while streaming the
new FITS product to the caller.
"""

from __future__ import annotations

import array
import re
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Iterator

BLOCK = 2880
CARD = 80
COPY_CHUNK = 1 << 16  # 64 KiB, keeps the process RSS far below the 48 MiB quota

# TFORM base type sizes (bytes per element) for the fixed-width columns we
# may encounter while classifying the two contracted columns.
TYPE_SIZE = {"L": 1, "B": 1, "I": 2, "J": 4, "K": 8, "E": 4, "D": 8}

# Output row layout: canonical order timestamp(1K, 8 bytes) +
# spectrum descriptor(1PI, two int32 = 8 bytes) => NAXIS1 = 16.
OUT_ROW_WIDTH = 16
OUT_TS_STRUCT = struct.Struct(">qii")  # timestamp, nelem, heap offset

_INT_RE = re.compile(r"[+-]?\d+")
_P_VLA_RE = re.compile(
    r"^\s*(?P<repeat>\d*)\s*(?P<desc>[PQ])(?P<dtype>[LXBIJKAEDCM])"
    r"(?:\s*\((?P<max>[^)]*)\))?\s*$"
)
_K_FIXED_RE = re.compile(r"^\s*(?P<repeat>\d*)\s*K\s*$")


class CropError(Exception):
    """A source file cannot be cropped.

    ``rows`` holds the 1-based original table row numbers that violated the
    contract (out-of-bounds / truncated spectra).  The product must not be
    sent when this is raised.
    """

    def __init__(self, message: str, rows: list[int] | None = None,
                 status: int = 422):
        super().__init__(message)
        self.rows = rows or []
        self.status = status


# ---------------------------------------------------------------------------
# FITS card / header primitives
# ---------------------------------------------------------------------------

def make_card(key: str, value=None, comment: str | None = None) -> bytes:
    """Build one exactly-80-byte FITS card."""
    if value is None:
        text = key
    elif isinstance(value, bool):
        text = f"{key:<8}= {('T' if value else 'F'):>20}"
    elif isinstance(value, str):
        # Double any embedded single quotes per the FITS string convention.
        escaped = value.replace("'", "''")
        text = f"{key:<8}= '{escaped}'"
    else:
        text = f"{key:<8}= {str(value):>20}"
    if comment:
        text = f"{text} / {comment}"
    if len(text) > CARD:
        raise ValueError(f"FITS card too long ({len(text)}): {text!r}")
    return text.ljust(CARD).encode("ascii", errors="replace")


def make_text_card(key: str, text: str) -> bytes:
    """Build one free-text card (COMMENT/HISTORY), ASCII only."""
    body = f"{key:<8}{text}"
    body = body.encode("ascii", errors="replace").decode("ascii")
    if len(body) > CARD:
        body = body[:CARD]
    return body.ljust(CARD).encode("ascii")


def text_cards(key: str, text: str) -> list[bytes]:
    """Split a long free-text note into 80-byte COMMENT/HISTORY cards.

    The keyword field occupies the first 8 columns, leaving 72 columns for
    text on each card.
    """
    ascii_text = text.encode("ascii", errors="replace").decode("ascii")
    width = CARD - 8
    if not ascii_text:
        return [make_text_card(key, "")]
    return [make_text_card(key, ascii_text[i:i + width])
            for i in range(0, len(ascii_text), width)]


def build_header_block(cards: list[bytes]) -> bytes:
    """Concatenate cards plus END and pad to a whole 2880-byte block."""
    buf = b"".join(cards) + make_card("END")
    if len(buf) % BLOCK:
        buf += b" " * (BLOCK - len(buf) % BLOCK)
    if len(buf) % BLOCK != 0:
        raise AssertionError("header block is not block aligned")
    return buf


def parse_card(card: bytes) -> tuple[str, object]:
    """Parse one 80-byte card into ``(keyword, value)``.

    Values are returned as ``bool``/``int``/``str``/``None``.  This parser
    is intentionally small and only understands the cards used here.
    """
    key = card[0:8].decode("ascii", "replace").strip()
    if len(card) < CARD:
        card = card + b" " * (CARD - len(card))
    body = card[8:CARD].decode("ascii", "replace")
    if "=" not in body:
        return key, None
    raw = body.split("=", 1)[1]
    # Quoted string?
    q1 = raw.find("'")
    if q1 >= 0:
        q2 = raw.find("'", q1 + 1)
        if q2 >= 0:
            s = raw[q1 + 1:q2]
            return key, s.replace("''", "'")
    # Strip an inline comment.
    if "/" in raw:
        raw = raw.split("/", 1)[0]
    token = raw.strip()
    if token in ("T", "F"):
        return key, token == "T"
    m = _INT_RE.match(token)
    if m and (token.replace("+", "").replace("-", "").isdigit()):
        try:
            return key, int(token)
        except ValueError:
            pass
    return key, token


@dataclass
class Header:
    cards: dict[str, object]
    data_start: int  # absolute file offset of the first data byte


def read_header(f: BinaryIO, offset: int) -> Header:
    """Read one HDU header starting at ``offset``.

    Headers are a sequence of 2880-byte blocks; the block containing the
    ``END`` card is the last header block.
    """
    f.seek(offset)
    cards: dict[str, object] = {}
    block_index = 0
    while True:
        block = f.read(BLOCK)
        if not block:
            raise CropError(f"FITS header at offset {offset} is truncated "
                            "(empty read)", status=400)
        if len(block) < BLOCK:
            raise CropError(
                f"FITS header at offset {offset} is truncated: expected a "
                f"{BLOCK}-byte block but got {len(block)} bytes", status=400)
        end_found = False
        for i in range(0, BLOCK, CARD):
            card = block[i:i + CARD]
            key, value = parse_card(card)
            if key:
                # First occurrence wins for safety; indexed keywords are
                # unique anyway.
                cards.setdefault(key, value)
            if key == "END":
                end_found = True
        block_index += 1
        if end_found:
            return Header(cards=cards, data_start=offset + block_index * BLOCK)


def card_int(cards: dict[str, object], key: str, default: int | None = None
             ) -> int | None:
    value = cards.get(key)
    if value is None:
        return default
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    m = _INT_RE.search(str(value))
    return int(m.group(0)) if m else default


# ---------------------------------------------------------------------------
# Source inspection and crop planning
# ---------------------------------------------------------------------------

@dataclass
class ColumnLayout:
    index: int          # 1-based FITS column number
    name: str
    tform: str
    offset: int         # byte offset inside a row
    width: int          # bytes occupied in the row
    role: str           # "timestamp" | "spectrum"


@dataclass
class Plan:
    source_path: str
    source_name: str
    ch1: int
    ch2: int
    nrows: int
    file_size: int
    table_start: int
    heap_abs: int           # absolute file offset of heap byte 0
    heap_len_decl: int | None  # declared heap length in bytes (None => to EOF)
    ts_name: str
    sp_name: str
    ts: array.array         # int64 timestamps, length nrows
    nelem: array.array     # int32 channel counts per source row
    out_count: array.array  # int32 output channel count per row
    out_offset: array.array  # int64 output-heap byte offset per row
    components: list[tuple[int, int, int]]  # (src_heap_start, src_heap_end,
    #                                        out_heap_start), union-packed
    heap_total: int

    @property
    def padding(self) -> int:
        data_len = OUT_ROW_WIDTH * self.nrows + self.heap_total
        return (-data_len) % BLOCK

    def total_bytes(self) -> int:
        return 2 * BLOCK + OUT_ROW_WIDTH * self.nrows + self.heap_total \
            + self.padding


def _classify_columns(hdr: dict[str, object], nfields: int,
                      naxis1: int) -> list[ColumnLayout]:
    cols: list[ColumnLayout] = []
    row_offset = 0
    seen_ts = False
    seen_sp = False
    for idx in range(1, nfields + 1):
        tform = str(hdr.get(f"TFORM{idx}", "")).strip()
        name = str(hdr.get(f"TTYPE{idx}", f"COL{idx}")).strip() or f"COL{idx}"
        m_k = _K_FIXED_RE.match(tform)
        m_p = _P_VLA_RE.match(tform)
        if m_k:
            repeat = int(m_k.group("repeat") or "1")
            width = repeat * TYPE_SIZE["K"]
            role = "timestamp"
            if seen_ts:
                raise CropError(
                    f"输入不符合约定：出现多个 1K 时间戳列（TFORM{idx}={tform!r}）",
                    status=400)
            seen_ts = True
        elif m_p and m_p.group("desc") == "P" and m_p.group("dtype") == "I":
            # A P cell stores one 2xint32 descriptor (8 bytes) in the row.
            width = 8
            role = "spectrum"
            if seen_sp:
                raise CropError(
                    f"输入不符合约定：出现多个 1PI 光谱列（TFORM{idx}={tform!r}）",
                    status=400)
            seen_sp = True
        else:
            raise CropError(
                f"输入不符合约定：第 {idx} 列 TFORM={tform!r} 不是约定的 "
                f"1K 时间戳或 1PI 光谱（仅允许这两列）", status=400)
        cols.append(ColumnLayout(index=idx, name=name, tform=tform,
                                 offset=row_offset, width=width, role=role))
        row_offset += width

    if not (seen_ts and seen_sp):
        raise CropError(
            "输入不符合约定：二进制表必须恰好包含一个 1K 时间戳列和一个 "
            "1PI 光谱列", status=400)
    if row_offset != naxis1:
        raise CropError(
            f"输入不符合约定：NAXIS1={naxis1} 与 TFORM 列宽合计 {row_offset} "
            f"不一致", status=400)
    return cols


def _iter_rows(f: BinaryIO, start: int, row_width: int, nrows: int
               ) -> Iterator[tuple[int, bytes]]:
    """Yield ``(1-based original row number, row bytes)`` in order.

    Uses a small rolling buffer so the whole table is never resident.
    """
    f.seek(start)
    buf = b""
    produced = 0
    read_chunk = 1 << 20
    while produced < nrows:
        chunk = f.read(read_chunk)
        if not chunk:
            raise CropError(
                f"源表截断：读取第 {produced + 1} 行（原行号 {produced + 1}）"
                f"时已到达文件末尾，缺少 {row_width - len(buf)} 字节",
                rows=[produced + 1])
        buf += chunk
        while len(buf) >= row_width and produced < nrows:
            row = buf[:row_width]
            buf = buf[row_width:]
            produced += 1
            yield produced, row
    # Any leftover bytes belong to the heap / later segments and are ignored.


def build_plan(path: str | Path, ch1: int, ch2: int) -> Plan:
    """Validate the source and compute the deduplicated crop packing.

    Raises :class:`CropError` (with all offending row numbers) when any
    source spectrum is out of bounds or truncated, or the file does not
    match the contracted shape.
    """
    path = Path(path)
    ch1 = int(ch1)
    ch2 = int(ch2)
    if ch1 < 1 or ch2 < 1:
        raise CropError("通道号必须从 1 开始（含首尾）", status=400)
    if ch1 > ch2:
        raise CropError(f"首通道号 {ch1} 大于末通道号 {ch2}", status=400)

    with open(path, "rb") as f:
        file_size = f.seek(0, 2)
        primary = read_header(f, 0)
        if primary.cards.get("SIMPLE") is not True:
            raise CropError("输入不是标准的 SIMPLE FITS 文件", status=400)
        primary_naxis = card_int(primary.cards, "NAXIS", 0) or 0
        if primary_naxis != 0:
            raise CropError(
                "输入不符合约定：主 HDU 必须为空（NAXIS=0）", status=400)

        ext_offset = primary.data_start
        ext = read_header(f, ext_offset)
        xtension = str(ext.cards.get("XTENSION", "")).strip().upper()
        if xtension != "BINTABLE":
            raise CropError(
                f"输入不符合约定：主 HDU 之后应为一个 BINTABLE 二进制表"
                f"（实际 XTENSION={xtension or '缺失'!r}）", status=400)
        if card_int(ext.cards, "BITPIX", 0) != 8:
            raise CropError("输入不符合约定：BINTABLE 的 BITPIX 必须为 8",
                            status=400)
        if card_int(ext.cards, "NAXIS", 0) != 2:
            raise CropError("输入不符合约定：BINTABLE 的 NAXIS 必须为 2",
                            status=400)
        naxis1 = card_int(ext.cards, "NAXIS1")
        nrows = card_int(ext.cards, "NAXIS2", 0) or 0
        nfields = card_int(ext.cards, "TFIELDS", 0) or 0
        if naxis1 is None or naxis1 <= 0:
            raise CropError("输入不符合约定：缺少有效的 NAXIS1", status=400)
        if nfields != 2:
            raise CropError(
                f"输入不符合约定：TFIELDS={nfields}，约定只能有两列"
                "（1K 时间戳、1PI 光谱）", status=400)

        cols = _classify_columns(ext.cards, nfields, naxis1)
        ts_col = next(c for c in cols if c.role == "timestamp")
        sp_col = next(c for c in cols if c.role == "spectrum")

        # No scaling allowed on either contracted column.
        for c in cols:
            tscal = ext.cards.get(f"TSCAL{c.index}")
            tzero = ext.cards.get(f"TZERO{c.index}")
            if tscal is not None and float(tscal) != 1.0:
                raise CropError(
                    f"输入不符合约定：第 {c.index} 列带 TSCAL{c.index}="
                    f"{tscal} 缩放，约定两列均无缩放", status=400)
            if tzero is not None and float(tzero) != 0.0:
                raise CropError(
                    f"输入不符合约定：第 {c.index} 列带 TZERO{c.index}="
                    f"{tzero} 零点偏移，约定两列均无缩放", status=400)

        table_start = ext.data_start
        table_bytes = naxis1 * nrows
        if table_start + table_bytes > file_size:
            raise CropError(
                f"源表截断：表头声明 {nrows} 行 × {naxis1} 字节，但文件只有 "
                f"{file_size} 字节（表区结束于 {table_start + table_bytes}）",
                rows=list(range(1, nrows + 1)) if nrows <= 1000 else None)

        # Heap geometry per FITS 4.0: THEAP is the offset from the start of
        # the main table to the heap (default NAXIS1*NAXIS2); PCOUNT is the
        # total supplemental length after the main table (gap + heap).
        theap = card_int(ext.cards, "THEAP", table_bytes)
        if theap is None or theap < table_bytes:
            raise CropError(
                f"输入不符合约定：THEAP={theap} 小于表长 {table_bytes}",
                status=400)
        pcount = card_int(ext.cards, "PCOUNT", 0) or 0
        if pcount < 0:
            raise CropError("输入不符合约定：PCOUNT 为负数", status=400)
        gap = theap - table_bytes
        heap_abs = table_start + theap
        if pcount:
            heap_len_decl: int | None = pcount - gap
            if heap_len_decl < 0:
                raise CropError(
                    f"输入不符合约定：PCOUNT={pcount} 小于 THEAP 与表长之差"
                    f"（间隙 {gap}）", status=400)
        else:
            heap_len_decl = None  # no declared supplemental area; use EOF

        ts_arr = array.array("q")
        nelem_arr = array.array("i")
        out_count = array.array("i")
        crop_start = array.array("q")
        crop_end = array.array("q")
        errors: list[tuple[int, str]] = []

        for row_no, row in _iter_rows(f, table_start, naxis1, nrows):
            ts_value = struct.unpack(
                ">q", row[ts_col.offset:ts_col.offset + 8])[0]
            nelem, heap_off = struct.unpack(
                ">ii", row[sp_col.offset:sp_col.offset + 8])
            ts_arr.append(ts_value)
            nelem_arr.append(nelem)

            if nelem < 0 or heap_off < 0:
                errors.append((row_no,
                               f"描述符含未定义的负值（通道数={nelem}，"
                               f"堆偏移={heap_off}）"))
                out_count.append(0)
                crop_start.append(0)
                crop_end.append(0)
                continue

            span_bytes = nelem * 2  # 1PI -> signed 16-bit elements
            range_end = heap_off + span_bytes
            bad = None
            if heap_len_decl is not None and range_end > heap_len_decl:
                bad = (f"光谱引用越界：描述符 (通道数={nelem}, "
                       f"堆偏移={heap_off}) 的字节区间 [{heap_off},"
                       f"{range_end}) 超出堆区长度 {heap_len_decl}")
            elif heap_abs + range_end > file_size:
                bad = (f"光谱数据截断：该行引用的堆字节将到达文件偏移 "
                       f"{heap_abs + range_end}，而文件总长仅 {file_size}")
            if bad is not None:
                errors.append((row_no, bad))
                out_count.append(0)
                crop_start.append(0)
                crop_end.append(0)
                continue

            # Per-row channel cropping against that row's own channel count.
            if ch1 > nelem:
                # No intersection: empty spectrum, timestamp/row kept.
                out_count.append(0)
                crop_start.append(0)
                crop_end.append(0)
            else:
                last = min(ch2, nelem)          # 1-based inclusive
                count = last - ch1 + 1
                s = heap_off + 2 * (ch1 - 1)
                e = heap_off + 2 * last
                out_count.append(count)
                crop_start.append(s)
                crop_end.append(e)

    if errors:
        lines = [f"第 {rn} 行：{msg}" for rn, msg in errors]
        row_numbers = [rn for rn, _ in errors]
        raise CropError(
            "源光谱校验失败，本次不生成成品。发现 "
            f"{len(errors)} 个问题行（原行号）：\n" + "\n".join(lines),
            rows=row_numbers, status=422)

    # Union-pack the cropped source byte intervals.  Sorting by source start
    # and merging overlapping/adjacent ranges means every distinct source
    # byte is copied into the output heap exactly once; rows whose crops
    # alias the same source bytes share the same output heap storage via
    # adjusted descriptors.
    intervals = sorted(
        (crop_start[i], crop_end[i], i)
        for i in range(nrows) if out_count[i] > 0)
    out_offset = array.array("q", [0]) * nrows
    # Components are mutable [src_start, src_end, out_start]; the same list
    # object is kept in ``components`` so merging extends its end in place.
    components: list[list[int]] = []
    cursor = 0
    cur: list[int] | None = None
    for s, e, i in intervals:
        if cur is None or s > cur[1]:
            if cur is not None:
                cursor += cur[1] - cur[0]
            cur = [s, e, cursor]
            components.append(cur)
        elif e > cur[1]:
            cur[1] = e
        out_offset[i] = cur[2] + (s - cur[0])
    if cur is not None:
        cursor += cur[1] - cur[0]
    heap_total = cursor
    component_tuples = [(c[0], c[1], c[2]) for c in components]

    if heap_total >= (1 << 31):
        raise CropError(
            f"裁切后堆数据 {heap_total} 字节超过 32 位 P 描述符的 2 GiB "
            "上限，请缩小通道区间", status=413)
    for i in range(nrows):
        if out_count[i] > 0 and out_offset[i] + out_count[i] * 2 > (1 << 31):
            raise CropError("输出描述符超出 32 位范围", status=413)

    source_name = path.name
    return Plan(
        source_path=str(path), source_name=source_name, ch1=ch1, ch2=ch2,
        nrows=nrows, file_size=file_size, table_start=table_start,
        heap_abs=heap_abs, heap_len_decl=heap_len_decl,
        ts_name=ts_col.name, sp_name=sp_col.name,
        ts=ts_arr, nelem=nelem_arr, out_count=out_count,
        out_offset=out_offset, components=component_tuples, heap_total=heap_total)


# ---------------------------------------------------------------------------
# Output streaming
# ---------------------------------------------------------------------------

def primary_block() -> bytes:
    return build_header_block([
        make_card("SIMPLE", True, "conforms to FITS standard"),
        make_card("BITPIX", 8, "array data type"),
        make_card("NAXIS", 0, "empty primary HDU"),
        make_card("EXTEND", True, "extensions are present"),
    ])


_PRIMARY_BLOCK: bytes | None = None


def get_primary_block() -> bytes:
    global _PRIMARY_BLOCK
    if _PRIMARY_BLOCK is None:
        _PRIMARY_BLOCK = primary_block()
    return _PRIMARY_BLOCK


def output_header_block(plan: Plan) -> bytes:
    src = plan.source_name
    if len(src) > 32:
        src = src[:29] + "..."
    ts_name = (plan.ts_name or "TIMESTAMP")[:24]
    sp_name = (plan.sp_name or "SPECTRUM")[:24]
    comment = (f"Cropped from {plan.source_name}: source channels "
               f"{plan.ch1}-{plan.ch2} (1-based inclusive); output channel 1 "
               f"is source channel {plan.ch1}. Heap keeps only cropped bytes "
               f"with aliased source bytes stored once.")
    history = ("Produced by the survey FITS channel-crop service; row order "
               "and timestamps preserved; streaming union-packed heap.")
    cards = [
        make_card("XTENSION", "BINTABLE", "binary table extension"),
        make_card("BITPIX", 8, "array data type"),
        make_card("NAXIS", 2, "number of array dimensions"),
        make_card("NAXIS1", OUT_ROW_WIDTH, "row width bytes"),
        make_card("NAXIS2", plan.nrows, "time points kept"),
        make_card("PCOUNT", plan.heap_total, "output heap bytes"),
        make_card("GCOUNT", 1, "number of groups"),
        make_card("TFIELDS", 2, "table fields"),
        make_card("TTYPE1", ts_name),
        make_card("TFORM1", "1K", "int64 timestamp"),
        make_card("TTYPE2", sp_name),
        make_card("TFORM2", "1PI", "int16 spectrum VLA"),
        make_card("ORIGCH1", plan.ch1, "orig first channel (1-based)"),
        make_card("ORIGCH2", plan.ch2, "orig last channel (inclusive)"),
        make_card("ORIGSRC", src, "source file name"),
    ]
    cards.extend(text_cards("COMMENT", comment))
    cards.extend(text_cards("HISTORY", history))
    block = build_header_block(cards)
    if len(block) != BLOCK:
        raise AssertionError("output header must fit one 2880-byte block")
    return block


def stream_crop(plan: Plan, out: BinaryIO) -> None:
    """Write the complete cropped FITS product to ``out`` in bounded chunks.

    ``out`` only needs a ``write(bytes)`` method (the HTTP socket writer or
    a regular file).  No heap-sized buffer is ever allocated.
    """
    out.write(get_primary_block())
    out.write(output_header_block(plan))

    # Main table: one canonical 16-byte row per source row, in original order.
    row_buf = bytearray()
    for r in range(plan.nrows):
        row_buf.extend(OUT_TS_STRUCT.pack(
            plan.ts[r], plan.out_count[r], plan.out_offset[r]))
        if len(row_buf) >= 1 << 20:
            out.write(row_buf)
            row_buf.clear()
    if row_buf:
        out.write(row_buf)

    # Heap: copy each merged union component straight from the source.
    with open(plan.source_path, "rb") as src:
        for src_start, src_end, _out_start in plan.components:
            length = src_end - src_start
            src.seek(plan.heap_abs + src_start)
            remaining = length
            while remaining > 0:
                chunk = src.read(min(COPY_CHUNK, remaining))
                if not chunk:
                    raise CropError(
                        "源堆数据在写出过程中被截断，成品不完整", status=500)
                out.write(chunk)
                remaining -= len(chunk)

    # Block-align the HDU data with zero fill (FITS data blocks are 2880).
    pad = plan.padding
    if pad:
        zero_chunk = b"\x00" * min(COPY_CHUNK, pad)
        written = 0
        while written < pad:
            n = min(len(zero_chunk), pad - written)
            out.write(zero_chunk[:n])
            written += n


def safe_download_name(source_name: str, ch1: int, ch2: int) -> str:
    stem = Path(source_name).stem
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-") or "spectrum"
    return f"{cleaned}_ch{ch1}-{ch2}.fits"
