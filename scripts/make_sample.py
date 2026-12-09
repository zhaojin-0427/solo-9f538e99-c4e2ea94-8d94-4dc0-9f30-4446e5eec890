#!/usr/bin/env python3
"""Generate data/overlap_heap_sample.fits — a small FITS binary table whose
``1PI`` spectrum heap descriptors contain overlapping / aliased references.

Layout (FITS 4.0 P descriptor order: (number_of_elements, byte_offset from
heap start), big-endian):

    master pool M: 256 int16 channels, values 1..256,            heap[0:512]
    private pool P: 32 int16 channels, values 2001..2032,        heap[512:576]

    row 1 (t0): (256, 0)   -> M[0:512]        full master
    row 2 (t1): (128, 8)   -> M[8:264]        overlaps row 1
    row 3 (t2): (256, 0)   -> identical alias of row 1
    row 4 (t3): (64, 200)  -> M[200:328]      overlaps rows 1-2
    row 5 (t4): (32, 512)  -> P[512:576]      private pool
    row 6 (t5): (16, 520)  -> P[520:552]      contained in row 5

Usage:
    python3 scripts/make_sample.py [output_path]
"""

from __future__ import annotations

import struct
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "app"))

import fitscrop  # noqa: E402

SAMPLE_NAME = "overlap_heap_sample.fits"


def build_sample() -> bytes:
    # --- heap pools -------------------------------------------------------
    master = struct.pack(">256h", *range(1, 257))
    private = struct.pack(">32h", *(2000 + c for c in range(1, 33)))
    assert len(master) == 512 and len(private) == 64
    heap = master + private
    assert len(heap) == 576

    # (timestamp, nelem, heap byte offset) — standard P descriptors
    rows = [
        (1_700_000_000, 256, 0),
        (1_700_000_300, 128, 8),
        (1_700_000_600, 256, 0),
        (1_700_000_900, 64, 200),
        (1_700_001_200, 32, 512),
        (1_700_001_500, 16, 520),
    ]

    primary = fitscrop.build_header_block([
        fitscrop.make_card("SIMPLE", True, "conforms to FITS standard"),
        fitscrop.make_card("BITPIX", 8, "array data type"),
        fitscrop.make_card("NAXIS", 0, "empty primary HDU"),
        fitscrop.make_card("EXTEND", True, "extensions present"),
    ])

    header = fitscrop.build_header_block([
        fitscrop.make_card("XTENSION", "BINTABLE", "binary table extension"),
        fitscrop.make_card("BITPIX", 8),
        fitscrop.make_card("NAXIS", 2),
        fitscrop.make_card("NAXIS1", 16, "timestamp(8) + P descriptor(8)"),
        fitscrop.make_card("NAXIS2", len(rows), "six time points"),
        fitscrop.make_card("PCOUNT", len(heap), "heap length in bytes"),
        fitscrop.make_card("GCOUNT", 1),
        fitscrop.make_card("TFIELDS", 2),
        fitscrop.make_card("TTYPE1", "TIMESTAMP", "1K int64 timestamp"),
        fitscrop.make_card("TFORM1", "1K"),
        fitscrop.make_card("TTYPE2", "SPECTRUM", "1PI variable int16 spectrum"),
        fitscrop.make_card("TFORM2", "1PI"),
        fitscrop.make_text_card(
            "COMMENT",
            "Sample for the survey channel-crop service: spectrum heap "
            "references overlap and alias; descriptors are (nelem, offset)."),
        fitscrop.make_text_card(
            "COMMENT",
            "Master pool = 256 channels at heap offset 0; private pool = "
            "32 channels at offset 512."),
        fitscrop.make_card("SAMPLE", "OVERLAP-HEAP",
                           "marks the overlapping-reference sample table"),
    ])

    table = b"".join(struct.pack(">qii", ts, nelem, off)
                     for ts, nelem, off in rows)
    data = table + heap
    if len(data) % fitscrop.BLOCK:
        data += b"\x00" * (fitscrop.BLOCK - len(data) % fitscrop.BLOCK)

    return primary + header + data


def report() -> None:
    print("Overlapping heap references in the sample:")
    spans = [(0, 512, "row1"), (8, 264, "row2"), (0, 512, "row3"),
             (200, 328, "row4"), (512, 576, "row5"), (520, 552, "row6")]
    for i, (a, b, name) in enumerate(spans):
        overlaps = [oname for j, (c, d, oname) in enumerate(spans)
                    if j != i and a < d and c < b]
        print(f"  {name}: bytes [{a},{b}) overlaps -> {overlaps or 'none'}")


def main() -> int:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else REPO / "data" / SAMPLE_NAME
    out.parent.mkdir(parents=True, exist_ok=True)
    blob = build_sample()
    out.write_bytes(blob)
    print(f"wrote {out} ({len(blob)} bytes, {len(blob) // 2880} blocks)")
    report()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
