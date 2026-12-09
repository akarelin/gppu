"""Tests for source-agnostic, zero-extraction archive listing (`gppu.fs.archives`)."""

from __future__ import annotations

import http.server
import io
import json
import os
import socketserver
import sqlite3
import struct
import tarfile
import threading
import zipfile
from pathlib import Path

import pytest

from gppu.fs.archives import (
    ArchiveError,
    ArchiveRangeNotSupportedError,
    EncryptedArchiveError,
    RAR4_MAGIC,
    RAR5_MAGIC,
    detect_archive_format,
    is_archive_name,
    list_archive,
    list_archive_bytes,
    list_remote_archive,
    read_gppufs_sidecar,
    scan_local_archives,
)


def _encode_vint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _build_synthetic_rar5(entries: list[tuple[str, bytes, bool]], *, encrypted_headers: bool = False) -> bytes:
    """Build a valid minimal RAR5 binary stream for unit and HTTP Range testing."""
    buf = bytearray(RAR5_MAGIC)

    def _block(head_type: int, head_flags: int, body_rest: bytes, data: bytes = b"") -> bytes:
        h = bytearray()
        h.extend(_encode_vint(head_type))
        h.extend(_encode_vint(head_flags | (0x0002 if data else 0)))
        if data:
            h.extend(_encode_vint(len(data)))
        h.extend(body_rest)
        return struct.pack("<I", 0) + _encode_vint(len(h)) + bytes(h) + data

    if encrypted_headers:
        buf.extend(_block(4, 0, b"\x00\x00"))
        return bytes(buf)

    # Main header (type 1)
    buf.extend(_block(1, 0, _encode_vint(0)))

    for name, payload, is_dir in entries:
        name_bytes = name.encode("utf-8")
        body = bytearray()
        file_flags = (0x0001 if is_dir else 0) | 0x0002 | 0x0004  # dir?, utime, crc32
        body.extend(_encode_vint(file_flags))
        body.extend(_encode_vint(0 if is_dir else len(payload)))
        body.extend(_encode_vint(0))  # attributes
        body.extend(struct.pack("<I", 1735689600))  # 2025-01-01T00:00:00Z
        body.extend(struct.pack("<I", 0xDEADBEEF))  # crc32
        body.extend(_encode_vint(0))  # comp info
        body.extend(_encode_vint(0))  # host os
        body.extend(_encode_vint(len(name_bytes)))
        body.extend(name_bytes)
        buf.extend(_block(2, 0, bytes(body), b"" if is_dir else payload))

    # End of archive (type 5)
    buf.extend(_block(5, 0, _encode_vint(0)))
    return bytes(buf)


def _build_synthetic_rar4(entries: list[tuple[str, bytes, bool]], *, encrypted_headers: bool = False) -> bytes:
    """Build a valid minimal RAR4 binary stream for testing RAR4 parsing & payload skipping."""
    buf = bytearray(RAR4_MAGIC)
    main_flags = 0x0080 if encrypted_headers else 0x0000
    buf.extend(struct.pack("<HBHH", 0, 0x73, main_flags, 13) + b"\x00" * 6)
    if encrypted_headers:
        return bytes(buf)

    dos_time = ((2025 - 1980) << 25) | (3 << 21) | (15 << 16) | (10 << 11) | (30 << 5)
    for name, payload, is_dir in entries:
        name_bytes = name.encode("utf-8")
        head_flags = 0x8000 | (0x00E0 if is_dir else 0x0000)
        head_size = 7 + 25 + len(name_bytes)
        pack_size = 0 if is_dir else len(payload)
        unp_size = pack_size
        body = struct.pack(
            "<IIBIIBBHI",
            pack_size,
            unp_size,
            2,  # Windows
            0x12345678,
            dos_time,
            29,
            0x30,
            len(name_bytes),
            0,
        )
        buf.extend(struct.pack("<HBHH", 0, 0x74, head_flags, head_size))
        buf.extend(body)
        buf.extend(name_bytes)
        if not is_dir:
            buf.extend(payload)

    buf.extend(struct.pack("<HBHH", 0, 0x7B, 0x4000, 7))
    return bytes(buf)


class _RangeTestServer:
    """Local HTTP test server serving bytes with `Range` (206) or refusing Range (200)."""

    def __init__(self, payloads: dict[str, bytes], *, allow_range: bool = True) -> None:
        self.payloads = payloads
        self.allow_range = allow_range
        self.requests: list[tuple[str, str | None]] = []
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:  # noqa: A002
                pass

            def do_GET(self) -> None:
                rng = self.headers.get("Range")
                parent.requests.append((self.path, rng))
                data = parent.payloads.get(self.path)
                if data is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                if parent.allow_range and rng and rng.startswith("bytes="):
                    spec = rng[6:].split(",", 1)[0]
                    start_s, end_s = spec.split("-", 1)
                    start = int(start_s) if start_s else 0
                    end = min(len(data) - 1, int(end_s)) if end_s else len(data) - 1
                    chunk = data[start : end + 1]
                    self.send_response(206)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                    self.send_header("Content-Length", str(len(chunk)))
                    self.end_headers()
                    self.wfile.write(chunk)
                else:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

        self._httpd = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self) -> _RangeTestServer:
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"


def test_detect_archive_format_and_extensions():
    assert detect_archive_format("backup.TAR.GZ") == "tar_gz"
    assert detect_archive_format("bundle.tgz") == "tar_gz"
    assert detect_archive_format("bundle.zip") == "zip"
    assert detect_archive_format("bundle.rar") == "rar"
    assert detect_archive_format("bundle.tar.xz") == "tar_xz"
    assert detect_archive_format("bundle.tar") == "tar"
    assert detect_archive_format("readme.md") is None
    assert is_archive_name("foo.zip") is True
    assert is_archive_name("foo.txt") is False


def test_zip_listing_nested_archives_implicit_dirs_and_path_safety(tmp_path: Path):
    inner_buf = io.BytesIO()
    with zipfile.ZipFile(inner_buf, "w", compression=zipfile.ZIP_DEFLATED) as izf:
        izf.writestr("deep/inside.txt", b"hello nested")

    outer_path = tmp_path / "outer.zip"
    with zipfile.ZipFile(outer_path, "w", compression=zipfile.ZIP_DEFLATED) as ozf:
        ozf.writestr("docs/spec/note.md", b"# Spec\n")
        ozf.writestr("nested/inner.zip", inner_buf.getvalue())
        ozf.writestr("../escape.txt", b"unsafe")
        ozf.writestr("C:/windows/bad.txt", b"unsafe")

    listing = list_archive(outer_path, expand_nested=True)
    assert listing.indexed is True
    assert listing.archive_format == "zip"
    paths = {m.member_path: m for m in listing.members}

    # Unsafe paths rejected
    assert "../escape.txt" not in paths
    assert "escape.txt" not in paths
    assert "C:/windows/bad.txt" not in paths

    # Implicit ancestor directories synthesized
    assert paths["docs"].is_dir is True
    assert paths["docs/spec"].is_dir is True
    assert paths["docs/spec"].parent_path == "docs"
    assert paths["docs/spec/note.md"].parent_path == "docs/spec"
    assert paths["docs/spec/note.md"].size == 7

    # Nested ZIP expanded without leaving files on disk
    assert paths["nested/inner.zip"].is_nested_archive is True
    assert paths["nested/inner.zip"].is_dir is False
    assert paths["nested/inner.zip/deep"].is_dir is True
    assert paths["nested/inner.zip/deep"].parent_path == "nested/inner.zip"
    assert paths["nested/inner.zip/deep/inside.txt"].parent_path == "nested/inner.zip/deep"
    assert paths["nested/inner.zip/deep/inside.txt"].depth == 1
    assert paths["nested/inner.zip/deep/inside.txt"].size == 12


def test_empty_and_corrupt_zip_handling(tmp_path: Path):
    empty_zip = tmp_path / "empty.zip"
    with zipfile.ZipFile(empty_zip, "w"):
        pass
    listing = list_archive(empty_zip)
    assert listing.indexed is True
    assert listing.files_count == 0
    assert listing.folders_count == 0
    assert listing.members == ()

    corrupt = tmp_path / "broken.zip"
    corrupt.write_bytes(b"not a zip file")
    with pytest.raises(ArchiveError):
        list_archive(corrupt)


def test_tar_gz_listing_and_max_stream_bytes_guard(tmp_path: Path):
    tgz = tmp_path / "sample.tar.gz"
    with tarfile.open(tgz, "w:gz") as tf:
        info = tarfile.TarInfo("a/b/report.csv")
        payload = b"col1,col2\n1,2\n" * 200
        info.size = len(payload)
        info.mtime = 1735689600
        tf.addfile(info, io.BytesIO(payload))

    listing = list_archive(tgz)
    assert listing.indexed is True
    assert listing.files_count == 1
    assert listing.folders_count == 2
    assert {m.member_path for m in listing.members} == {"a", "a/b", "a/b/report.csv"}

    # Size guard skips oversized compressed tar cleanly without error
    skipped = list_archive(tgz, max_stream_bytes=10)
    assert skipped.indexed is False
    assert skipped.skipped_reason is not None
    assert skipped.skipped_reason.startswith("compressed_tar_exceeds_max_stream_bytes:")


def test_rar5_and_rar4_pure_python_parsers_and_encryption():
    rar5 = _build_synthetic_rar5(
        [
            ("docs", b"", True),
            ("docs/readme.md", b"hello rar5", False),
            ("docs/привет.txt", b"cyrillic", False),
        ]
    )
    res5 = list_archive_bytes(rar5, "bundle.rar")
    assert res5.indexed is True
    assert res5.archive_format == "rar"
    assert res5.files_count == 2
    assert res5.folders_count == 1
    by_path = {m.member_path: m for m in res5.members}
    assert by_path["docs/привет.txt"].size == len(b"cyrillic")
    assert by_path["docs/readme.md"].crc == "deadbeef"

    enc5 = _build_synthetic_rar5([], encrypted_headers=True)
    with pytest.raises(EncryptedArchiveError):
        list_archive_bytes(enc5, "locked.rar")

    rar4 = _build_synthetic_rar4(
        [
            ("legacy", b"", True),
            ("legacy/info.txt", b"hello rar4", False),
        ]
    )
    res4 = list_archive_bytes(rar4, "old.rar")
    assert res4.indexed is True
    assert res4.files_count == 1
    assert res4.folders_count == 1
    assert {m.member_path for m in res4.members} == {"legacy", "legacy/info.txt"}

    enc4 = _build_synthetic_rar4([], encrypted_headers=True)
    with pytest.raises(EncryptedArchiveError):
        list_archive_bytes(enc4, "locked4.rar")


def test_remote_zip_and_rar5_use_http_range_without_full_download():
    pytest.importorskip("httpx")
    # Build a ~4 MiB ZIP (stored uncompressible bytes) and ~4 MiB RAR5 so we prove only headers are fetched
    big_blob = os.urandom(4 * 1024 * 1024)
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("media/large.bin", big_blob)
        zf.writestr("docs/summary.md", b"# Summary\n")
    zip_bytes = zbuf.getvalue()

    rar_bytes = _build_synthetic_rar5(
        [
            ("media/large.bin", big_blob, False),
            ("docs/summary.md", b"# Summary\n", False),
        ]
    )

    with _RangeTestServer({"/sharepoint/big.zip": zip_bytes, "/sharepoint/big.rar": rar_bytes}) as srv:
        z_res = list_remote_archive(srv.url("/sharepoint/big.zip"), "big.zip", size=len(zip_bytes))
        assert z_res.indexed is True
        assert z_res.index_source == "http_range"
        assert z_res.files_count == 2
        assert z_res.range_bytes_fetched < 256 * 1024  # < 256 KiB fetched out of 4+ MiB!

        r_res = list_remote_archive(srv.url("/sharepoint/big.rar"), "big.rar", size=len(rar_bytes))
        assert r_res.indexed is True
        assert r_res.index_source == "http_range"
        assert r_res.files_count == 2
        assert r_res.range_bytes_fetched < 256 * 1024  # Seeked straight past the 4 MiB payload!

    # Server refusing Range (returning 200) must raise explicitly, never silently download
    with _RangeTestServer({"/sharepoint/big.zip": zip_bytes}, allow_range=False) as no_range_srv:
        with pytest.raises(ArchiveRangeNotSupportedError):
            list_remote_archive(no_range_srv.url("/sharepoint/big.zip"), "big.zip", size=len(zip_bytes))


def test_scan_local_archives_handles_square_brackets_skip_unchanged_and_sidecar_reader(tmp_path: Path):
    root = tmp_path / "[RELOG]"
    sub = root / "[Projects]" / "nested"
    sub.mkdir(parents=True)
    zp = sub / "pack.zip"
    with zipfile.ZipFile(zp, "w") as zf:
        zf.writestr("a/hello.txt", b"world")

    # Ignored dir should not be entered
    ignored = root / "node_modules"
    ignored.mkdir()
    with zipfile.ZipFile(ignored / "skip.zip", "w") as zf:
        zf.writestr("nope.txt", b"x")

    first = scan_local_archives(root, max_depth=5)
    assert len(first) == 1
    assert first[0].rel_path == "[Projects]/nested/pack.zip"
    assert first[0].listing.files_count == 1

    # Incremental skip when size + mtime unchanged
    unchanged_map = {
        first[0].rel_path: (first[0].size, first[0].modified_at.isoformat() if first[0].modified_at else None)
    }
    second = scan_local_archives(root, max_depth=5, skip_unchanged=unchanged_map)
    assert second == []

    # Legacy .gppufs.sqlite read-only sidecar reader
    sidecar = root / ".[RELOG].gppufs.sqlite"
    with sqlite3.connect(sidecar) as db:
        db.execute("CREATE TABLE gppufs_entries (path TEXT PRIMARY KEY, metadata TEXT NOT NULL, children TEXT)")
        db.execute(
            "INSERT INTO gppufs_entries VALUES (?, ?, NULL)",
            (
                "pack.zip/a/hello.txt",
                json.dumps({"type": "file", "size": 5, "gppu": {"id": "1003-test", "type": "file", "size": 5, "handlers": ["file"]}}),
            ),
        )
    entries = read_gppufs_sidecar(sidecar)
    assert len(entries) == 1
    assert entries[0]["path"] == "pack.zip/a/hello.txt"
    assert entries[0]["size"] == 5


def test_tar_gz_large_sparse_member_uses_seekable_mode_without_quadratic_stall(tmp_path: Path):
    """Regression test caught on D:\\[RELOG] (neo4j_alex.tar.gz 256 MiB WAL members).

    Python stdlib tarfile streaming mode (`r|gz`) hits O(N^2) buffer growth when skipping large
    compressible members; seekable local/BytesIO streams must use `r:gz` and finish in < 2s.
    """
    import time

    tgz = tmp_path / "wal_backup.tar.gz"
    big_zeros = b"\x00" * (24 * 1024 * 1024)
    with tarfile.open(tgz, "w:gz", compresslevel=1) as tf:
        ti = tarfile.TarInfo("db/neostore.transaction.db.0")
        ti.size = len(big_zeros)
        tf.addfile(ti, io.BytesIO(big_zeros))
        ti2 = tarfile.TarInfo("db/tail.txt")
        ti2.size = 4
        tf.addfile(ti2, io.BytesIO(b"done"))

    t0 = time.perf_counter()
    listing = list_archive(tgz)
    elapsed = time.perf_counter() - t0
    assert listing.indexed is True
    assert listing.files_count == 2
    assert {m.member_path for m in listing.members} == {
        "db",
        "db/neostore.transaction.db.0",
        "db/tail.txt",
    }
    assert elapsed < 3.0, f"Listing 24 MiB zero-filled tar.gz took too long ({elapsed:.2f}s)"
