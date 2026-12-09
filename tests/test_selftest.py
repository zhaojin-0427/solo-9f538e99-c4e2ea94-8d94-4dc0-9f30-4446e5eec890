#!/usr/bin/env python3
"""Stdlib-only self tests for the FITS channel-crop service.

Run:
    python3 -m unittest discover -s tests -v
or:
    python3 -I tests/test_selftest.py
"""

from __future__ import annotations

import json
import struct
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "app"))

import fitscrop  # noqa: E402
import server as webserver  # noqa: E402


def write_fits(path: Path, rows: list[tuple[int, int, int]], heap: bytes,
               tforms: tuple[str, str] = ("1K", "1PI"),
               ttypes: tuple[str, str] = ("TIMESTAMP", "SPECTRUM"),
               pcount: int | None = None) -> None:
    """Write a contracted FITS file.

    ``rows`` are ``(timestamp, nelem, heap_offset)`` standard P descriptors.
    Column order follows ``tforms``/``ttypes`` (default K then PI).
    """
    primary = fitscrop.build_header_block([
        fitscrop.make_card("SIMPLE", True),
        fitscrop.make_card("BITPIX", 8),
        fitscrop.make_card("NAXIS", 0),
        fitscrop.make_card("EXTEND", True),
    ])
    # Canonical row layout is always 16 bytes: 8-byte K + 8-byte P desc.
    header = fitscrop.build_header_block([
        fitscrop.make_card("XTENSION", "BINTABLE"),
        fitscrop.make_card("BITPIX", 8),
        fitscrop.make_card("NAXIS", 2),
        fitscrop.make_card("NAXIS1", 16),
        fitscrop.make_card("NAXIS2", len(rows)),
        fitscrop.make_card("PCOUNT", len(heap) if pcount is None else pcount),
        fitscrop.make_card("GCOUNT", 1),
        fitscrop.make_card("TFIELDS", 2),
        fitscrop.make_card("TTYPE1", ttypes[0]),
        fitscrop.make_card("TFORM1", tforms[0]),
        fitscrop.make_card("TTYPE2", ttypes[1]),
        fitscrop.make_card("TFORM2", tforms[1]),
    ])
    table = b"".join(struct.pack(">qii", ts, nelem, off) for ts, nelem, off in rows)
    data = table + heap
    if len(data) % 2880:
        data += b"\x00" * (2880 - len(data) % 2880)
    path.write_bytes(primary + header + data)


def read_output_spectra(path: Path):
    """Read our own product back with the stdlib parser (no astropy)."""
    raw = path.read_bytes()
    with open(path, "rb") as f:
        primary = fitscrop.read_header(f, 0)
        ext = fitscrop.read_header(f, primary.data_start)
    nrows = fitscrop.card_int(ext.cards, "NAXIS2")
    pcount = fitscrop.card_int(ext.cards, "PCOUNT", 0)
    table_start = ext.data_start
    heap_start = table_start + 16 * nrows
    out = []
    for r in range(nrows):
        row = raw[table_start + r * 16: table_start + (r + 1) * 16]
        ts, nelem, off = struct.unpack(">qii", row)
        vals = struct.unpack(f">{nelem}h",
                             raw[heap_start + off: heap_start + off + 2 * nelem]) \
            if nelem else ()
        out.append((ts, list(vals), nelem, off))
    header_cards = ext.cards
    return out, header_cards, pcount


class CropLogicTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_overlapping_alias_dedup_and_slices(self):
        # Master 8 channels values 1..8 at heap 0..16; alias row shares it;
        # overlapping slice starts at byte 4 (channel 3).
        master = struct.pack(">8h", *range(1, 9))
        heap = master  # 16 bytes
        rows = [
            (100, 8, 0),    # full master
            (200, 8, 0),    # identical alias
            (300, 6, 4),    # channels 3..8 of master (overlap)
            (400, 2, 0),    # crops to empty for range below? no: range 5..6
        ]
        src = self.dir / "ov.fits"
        write_fits(src, rows, heap)

        plan = fitscrop.build_plan(src, 5, 6)
        # row1/row2 crop ch5..6 -> source bytes [8,12) values [5,6]; the two
        # identical aliases share one output descriptor offset.
        # row3 descriptor starts at master element index 2 (byte 4); its local
        # ch5..6 map to master values [7,8] -> source interval [12,16), which
        # is adjacent to [8,12), so union packing merges [8,16) = 8 bytes.
        # row4 n=2 -> ch5 has no intersection -> empty.
        self.assertEqual(plan.heap_total, 8)
        out = self.dir / "out.fits"
        with open(out, "wb") as f:
            fitscrop.stream_crop(plan, f)
        spectra, hdr, pcount = read_output_spectra(out)
        self.assertEqual(hdr["ORIGCH1"], 5)
        self.assertEqual(hdr["ORIGCH2"], 6)
        self.assertEqual(pcount, 8)
        self.assertEqual([s[0] for s in spectra], [100, 200, 300, 400])
        self.assertEqual(spectra[0][1], [5, 6])
        self.assertEqual(spectra[1][1], [5, 6])
        # identical source bytes stored once: rows 1 and 2 share out offset
        self.assertEqual(spectra[0][3], spectra[1][3])
        self.assertEqual(spectra[2][1], [7, 8])
        self.assertEqual(spectra[3][1], [])
        # file independently block aligned and starts with SIMPLE
        raw = out.read_bytes()
        self.assertEqual(len(raw) % 2880, 0)
        self.assertTrue(raw[:8].startswith(b"SIMPLE"))

    def test_no_intersection_keeps_timestamps_empty_spectra(self):
        heap = struct.pack(">4h", 1, 2, 3, 4)
        src = self.dir / "short.fits"
        write_fits(src, [(1, 4, 0), (2, 4, 0)], heap)
        plan = fitscrop.build_plan(src, 10, 20)
        self.assertEqual(plan.heap_total, 0)
        out = self.dir / "empty.fits"
        with open(out, "wb") as f:
            fitscrop.stream_crop(plan, f)
        spectra, hdr, pcount = read_output_spectra(out)
        self.assertEqual(pcount, 0)
        self.assertEqual([s[1] for s in spectra], [[], []])
        self.assertEqual([s[0] for s in spectra], [1, 2])

    def test_out_of_bounds_reports_row(self):
        heap = struct.pack(">2h", 1, 2)  # 4 bytes
        src = self.dir / "bad.fits"
        write_fits(src, [(1, 2, 0), (2, 99, 0), (3, 1, 0)], heap)
        with self.assertRaises(fitscrop.CropError) as cm:
            fitscrop.build_plan(src, 1, 10)
        self.assertEqual(cm.exception.rows, [2])
        self.assertEqual(cm.exception.status, 422)
        self.assertIn("第 2 行", str(cm.exception))

    def test_truncated_file_reports_rows(self):
        good = self.dir / "good.fits"
        heap = struct.pack(">8h", *range(1, 9))
        write_fits(good, [(1, 8, 0)], heap)
        truncated = self.dir / "trunc.fits"
        # Keep both header blocks (ends at 5760) and the 16-byte table row
        # (ends 5776) but cut the 16-byte heap short (heap ends 5792).
        truncated.write_bytes(good.read_bytes()[:5780])
        with self.assertRaises(fitscrop.CropError) as cm:
            fitscrop.build_plan(truncated, 1, 8)
        self.assertEqual(cm.exception.rows, [1])
        self.assertIn("截断", str(cm.exception))

    def test_bad_parameters(self):
        src = self.dir / "x.fits"
        write_fits(src, [(1, 1, 0)], b"\x00\x00")
        for c1, c2 in ((0, 1), (1, 0), (5, 2), (-1, 3)):
            with self.assertRaises(fitscrop.CropError) as cm:
                fitscrop.build_plan(src, c1, c2)
            self.assertEqual(cm.exception.status, 400)

    def test_reversed_column_order(self):
        heap = struct.pack(">4h", 7, 8, 9, 10)
        src = self.dir / "rev.fits"
        # TFORM1=1PI at offset 0, TFORM2=1K at offset 8; row pack >iiq
        primary = fitscrop.build_header_block([
            fitscrop.make_card("SIMPLE", True), fitscrop.make_card("BITPIX", 8),
            fitscrop.make_card("NAXIS", 0)])
        header = fitscrop.build_header_block([
            fitscrop.make_card("XTENSION", "BINTABLE"),
            fitscrop.make_card("BITPIX", 8), fitscrop.make_card("NAXIS", 2),
            fitscrop.make_card("NAXIS1", 16), fitscrop.make_card("NAXIS2", 1),
            fitscrop.make_card("PCOUNT", 8), fitscrop.make_card("GCOUNT", 1),
            fitscrop.make_card("TFIELDS", 2),
            fitscrop.make_card("TTYPE1", "SPECTRUM"),
            fitscrop.make_card("TFORM1", "1PI"),
            fitscrop.make_card("TTYPE2", "TIMESTAMP"),
            fitscrop.make_card("TFORM2", "1K"),
        ])
        table = struct.pack(">iiq", 4, 0, 999)
        data = (table + heap).ljust(2880, b"\x00")
        src.write_bytes(primary + header + data)
        plan = fitscrop.build_plan(src, 1, 4)
        out = self.dir / "rev_out.fits"
        with open(out, "wb") as f:
            fitscrop.stream_crop(plan, f)
        spectra, _, _ = read_output_spectra(out)
        self.assertEqual(spectra[0][0], 999)
        self.assertEqual(spectra[0][1], [7, 8, 9, 10])


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        # 9 int16 values = 18 heap bytes; row1 uses bytes [0,12) (vals 1..6),
        # row2 descriptor points at byte 12 -> vals 7..9 (valid, non-overlap).
        heap = struct.pack(">9h", *range(1, 10))
        write_fits(self.dir / "demo.fits",
                   [(1000, 6, 0), (2000, 3, 12)], heap)
        self.old_data_dir = webserver.DATA_DIR
        webserver.DATA_DIR = self.dir
        self.server = ThreadingHTTPServer(("127.0.0.1", 0),
                                           webserver.CropHandler)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        webserver.DATA_DIR = self.old_data_dir
        self.tmp.cleanup()

    def get(self, path):
        return urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}",
                                      timeout=10)

    def test_page_lists_file(self):
        body = self.get("/").read().decode("utf-8")
        self.assertIn("巡天光谱通道裁切工作台", body)
        self.assertIn("demo.fits", body)

    def test_crop_download_headers_and_body(self):
        resp = self.get("/crop?file=demo.fits&ch1=2&ch2=4")
        self.assertEqual(resp.headers.get("Content-Type"), "application/fits")
        self.assertIn("demo_ch2-4.fits",
                      resp.headers.get("Content-Disposition", ""))
        self.assertEqual(resp.headers.get("X-Original-Channel-Start"), "2")
        data = resp.read()
        self.assertTrue(data.startswith(b"SIMPLE"))
        # Product must be block aligned and carry the annotation keyword.
        self.assertEqual(len(data) % 2880, 0)
        self.assertIn(b"ORIGCH1", data[2880:5760])

    def test_crop_bad_file_returns_row_json(self):
        bad = self.dir / "bad.fits"
        write_fits(bad, [(1, 50, 0)], b"\x00\x00")
        import urllib.error
        try:
            self.get("/crop?file=bad.fits&ch1=1&ch2=2")
            self.fail("expected 422")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 422)
            payload = json.loads(e.read().decode("utf-8"))
            self.assertEqual(payload["rows"], [1])
            self.assertIn("第 1 行", payload["error"])

    def test_traversal_rejected(self):
        import urllib.error
        try:
            self.get("/crop?file=../../etc/passwd&ch1=1&ch2=2")
            self.fail("expected 400")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 400)


class BundledSampleTests(unittest.TestCase):
    def test_bundled_sample_has_overlapping_references(self):
        sample = REPO / "data" / "overlap_heap_sample.fits"
        self.assertTrue(sample.is_file(), "data/overlap_heap_sample.fits missing")
        with open(sample, "rb") as f:
            primary = fitscrop.read_header(f, 0)
            ext = fitscrop.read_header(f, primary.data_start)
        nrows = fitscrop.card_int(ext.cards, "NAXIS2")
        table_start = ext.data_start
        spans = []
        raw = sample.read_bytes()
        for r in range(nrows):
            row = raw[table_start + r * 16: table_start + (r + 1) * 16]
            _ts, nelem, off = struct.unpack(">qii", row)
            spans.append((off, off + 2 * nelem))
        overlapping = any(
            a < d and c < b
            for i, (a, b) in enumerate(spans)
            for j, (c, d) in enumerate(spans) if i != j)
        self.assertTrue(overlapping, "bundled sample must contain overlapping "
                        "heap references")
        # The service must crop the sample successfully.
        plan = fitscrop.build_plan(sample, 10, 120)
        self.assertEqual(plan.heap_total, 356)


if __name__ == "__main__":
    unittest.main(verbosity=2)
