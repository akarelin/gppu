"""Source-agnostic, zero-extraction archive listing and scanning for LD 0.4.1 `fs` (`0x10`).

Lists directory trees and member metadata inside `.zip`, `.rar` (RAR4 & RAR5), `.tar`, `.tar.gz`,
`.tgz`, `.tar.bz2`, and `.tar.xz` archives without extracting files to disk.

Key capabilities:
- **Local archives**: reads only central directories / headers directly on disk (handles Windows
  long paths `>260 chars`, square-bracket folder names like `[RELOG]`, and never hydrates OneDrive
  Files On-Demand offline placeholders).
- **Remote SharePoint / HTTP archives**: `HttpRangeFile` fetches only tiny `Range: bytes=...`
  chunks for `.zip`, `.rar` (RAR4 & RAR5), and uncompressed `.tar` archives — zero full download
  and zero extraction. Compressed sequential tar streams (`.tar.gz`, `.tgz`, `.tar.bz2`, `.tar.xz`)
  stream headers in memory under a configurable `max_stream_bytes` guard.
- **Nested archives**: bounded in-memory / cache-dir recursive listing (e.g. `outer.zip/inner.zip`)
  without writing into user folders.
- **Read-only legacy sidecar reader**: `read_gppufs_sidecar` reads existing `.<folder>.gppufs.sqlite`
  snapshots without ever creating or modifying colocated sidecars.
"""

from __future__ import annotations

import io
import os
import posixpath
import sqlite3
import struct
import tarfile
import zipfile
from collections import OrderedDict
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

from ..core import Flags, Span
from . import handlers
from .archive_recognition import ArchiveRecognition, RecognizedDataset, recognize_archive_listing
from .identify import IGNORED_DIR_NAMES_FOLD, WINDOWS_OFFLINE_ATTRS

# Supported archive extensions (longest multi-suffix extensions first for deterministic matching).
ARCHIVE_EXTENSIONS: tuple[tuple[str, str], ...] = (
    (".tar.gz", "tar_gz"),
    (".tar.bz2", "tar_bz2"),
    (".tar.xz", "tar_xz"),
    (".tgz", "tar_gz"),
    (".tbz2", "tar_bz2"),
    (".txz", "tar_xz"),
    (".zip", "zip"),
    (".rar", "rar"),
    (".tar", "tar"),
)

SEEKABLE_FORMATS: frozenset[str] = frozenset({"zip", "rar", "tar"})
STREAM_TAR_FORMATS: frozenset[str] = frozenset({"tar_gz", "tar_bz2", "tar_xz"})

# Disclosed operational limits (all overridable via function parameters; 0 disables byte/member caps).
DEFAULT_MAX_NESTED_DEPTH: int = 3
DEFAULT_MAX_NESTED_BYTES: int = 64 * 1024 * 1024       # 64 MiB cap for reading nested archives in memory
DEFAULT_MAX_STREAM_BYTES: int = 256 * 1024 * 1024      # 256 MiB cap for sequential compressed tar streams
DEFAULT_MAX_MEMBERS: int = 100_000                     # 100k members per archive safety guard
DEFAULT_RANGE_CHUNK_SIZE: int = 65_536                 # 64 KiB HTTP Range fetch chunk
DEFAULT_RANGE_CACHE_CHUNKS: int = 64                   # 4 MiB LRU chunk cache per remote archive

RAR4_MAGIC = b"Rar!\x1a\x07\x00"
RAR5_MAGIC = b"Rar!\x1a\x07\x01\x00"
_WIN_FILETIME_EPOCH_DIFF = 116_444_736_000_000_000


class ArchiveError(Exception):
    """Base error raised when an archive cannot be listed."""


class EncryptedArchiveError(ArchiveError):
    """Raised when an archive has encrypted headers and cannot be listed without a password."""


class ArchiveRangeNotSupportedError(ArchiveError):
    """Raised when a remote HTTP server does not honor `Range` requests with HTTP 206."""


class ArchiveLimitExceededError(ArchiveError):
    """Raised when a safety bound (stream bytes or member count) is exceeded."""


class ArchiveCancelledError(ArchiveError):
    """Raised when an archive listing is cancelled cooperatively by the caller."""


_PROGRESS_STRIDE: int = 250
_CANCEL_CHECK_BYTES: int = 262_144


class _CancellableStream:
    """Thin binary stream wrapper that checks `cancel_check` during sequential reads (e.g. compressed tar)."""

    def __init__(self, stream: BinaryIO, cancel_check: Callable[[], bool]) -> None:
        self._stream = stream
        self._cancel_check = cancel_check
        self._since_check = _CANCEL_CHECK_BYTES

    def _maybe_check(self, n: int) -> None:
        self._since_check += n
        if self._since_check >= _CANCEL_CHECK_BYTES:
            self._since_check = 0
            if self._cancel_check():
                raise ArchiveCancelledError("Archive listing cancelled")

    def read(self, size: int = -1) -> bytes:
        self._maybe_check(0)
        data = self._stream.read(size)
        if data:
            self._maybe_check(len(data))
        return data

    def read1(self, size: int = -1) -> bytes:
        self._maybe_check(0)
        read1 = getattr(self._stream, "read1", self._stream.read)
        data = read1(size)
        if data:
            self._maybe_check(len(data))
        return data

    def readinto(self, b: bytearray | memoryview) -> int:
        self._maybe_check(0)
        n = self._stream.readinto(b)
        if n:
            self._maybe_check(n)
        return n

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        return self._stream.seek(offset, whence)

    def tell(self) -> int:
        return self._stream.tell()

    def readable(self) -> bool:
        return self._stream.readable()

    def seekable(self) -> bool:
        return self._stream.seekable()

    def writable(self) -> bool:
        return False

    def close(self) -> None:
        self._stream.close()

    @property
    def closed(self) -> bool:
        return self._stream.closed

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


@dataclass(frozen=True)
class ArchiveMember:
    """One normalized file or directory entry inside an archive (or nested archive)."""

    member_path: str
    parent_path: str
    name: str
    is_dir: bool
    size: int = 0
    compressed_size: int | None = None
    modified_at: datetime | None = None
    crc: str | None = None
    encrypted: bool = False
    archive_format: str = ""
    depth: int = 0
    enclosing_archive_path: str = ""
    is_nested_archive: bool = False
    flags: Flags = Flags.RO
    raw_name: str = ""

    def to_data(self, archive_uri: str) -> dict[str, Any]:
        """Serialize operational fields for LD 0.4.1 `fs.files.data`."""
        payload: dict[str, Any] = {
            "is_folder": self.is_dir,
            "is_container": self.is_dir or self.is_nested_archive,
            "is_archive": self.is_nested_archive,
            "in_archive": True,
            "is_archive_member": True,
            "archive_uri": archive_uri.rstrip("/"),
            "member_path": self.member_path,
            "archive_format": self.archive_format,
            "size": self.size,
            "depth": self.depth,
            "encrypted": self.encrypted,
        }
        if self.compressed_size is not None:
            payload["compressed_size"] = self.compressed_size
        if self.crc is not None:
            payload["crc"] = self.crc
        if self.modified_at is not None:
            payload["modified_at"] = self.modified_at.astimezone(UTC).isoformat()
        if self.enclosing_archive_path:
            payload["enclosing_archive_path"] = self.enclosing_archive_path
        if not self.is_dir:
            ext = Path(self.name).suffix.casefold()
            if ext:
                payload["extension"] = ext
        return payload


@dataclass(frozen=True)
class ArchiveListing:
    """Result of listing an archive without extracting its contents."""

    archive_name: str
    archive_format: str
    archive_size: int | None
    index_source: str
    members: tuple[ArchiveMember, ...] = ()
    files_count: int = 0
    folders_count: int = 0
    uncompressed_bytes: int = 0
    nested_archives_count: int = 0
    span: Span | None = None
    truncated: bool = False
    skipped_reason: str | None = None
    error: str | None = None
    range_requests: int = 0
    range_bytes_fetched: int = 0
    ignored_members_skipped: int = 0
    content: ArchiveRecognition | None = None

    @property
    def indexed(self) -> bool:
        return self.error is None and self.skipped_reason is None

    def to_archive_data(self) -> dict[str, Any]:
        """Operational metadata stored on the archive's own `fs.files` record."""
        payload: dict[str, Any] = {
            "is_folder": False,
            "is_container": True,
            "is_archive": True,
            "archive_format": self.archive_format,
            "archive_indexed": self.indexed,
            "archive_index_source": self.index_source,
            "size": self.archive_size,
            "compressed_bytes": self.archive_size,
            "members_files": self.files_count,
            "members_folders": self.folders_count,
            "members_bytes": self.uncompressed_bytes,
            "nested_archives": self.nested_archives_count,
            "truncated": self.truncated,
        }
        if self.ignored_members_skipped:
            payload["ignored_members_skipped"] = self.ignored_members_skipped
        if self.skipped_reason:
            payload["archive_skipped_reason"] = self.skipped_reason
        if self.error:
            payload["archive_error"] = self.error
        if self.range_requests:
            payload["range_requests"] = self.range_requests
            payload["range_bytes_fetched"] = self.range_bytes_fetched
        if self.content is not None:
            payload["archive_content"] = self.content.to_dict()
            payload["recognized_datasets"] = [d.kind for d in self.content.datasets]
            payload["recognized_categories"] = list(self.content.categories)
            payload["recognized_summary"] = self.content.summary
        return payload


@dataclass(frozen=True)
class ScannedArchive:
    """One local archive file discovered on disk with its listing."""

    path: Path
    rel_path: str
    parent_rel_path: str | None
    name: str
    size: int
    created_at: datetime | None
    modified_at: datetime | None
    is_offline: bool
    listing: ArchiveListing


def detect_archive_format(name: str | None) -> str | None:
    """Return canonical archive format slug (`zip`, `rar`, `tar_gz`, `tar`, ...) or None."""
    if not name:
        return None
    low = str(name).strip().casefold()
    for ext, fmt in ARCHIVE_EXTENSIONS:
        if low.endswith(ext):
            return fmt
    return None


def is_archive_name(name: str | None) -> bool:
    """Return True if filename has a supported archive extension."""
    return detect_archive_format(name) is not None


def _win_long_path(path: Path) -> str:
    """Apply Windows extended-length path prefix (`\\\\?\\`) when needed for >240-char paths."""
    raw = os.path.abspath(str(path))
    if os.name != "nt":
        return raw
    if raw.startswith("\\\\?\\"):
        return raw
    if len(raw) < 240:
        return raw
    if raw.startswith("\\\\"):
        return "\\\\?\\UNC\\" + raw[2:]
    return "\\\\?\\" + raw


def is_offline_placeholder(path: Path) -> bool:
    """Return True if path is a Windows OneDrive/cloud offline placeholder (never opens the file)."""
    if os.name != "nt":
        return False
    try:
        st = os.lstat(_win_long_path(path))
    except OSError:
        return False
    attrs = int(getattr(st, "st_file_attributes", 0) or 0)
    return bool(attrs & WINDOWS_OFFLINE_ATTRS)


def _valid_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    aware = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    checked = handlers.Handler.valid_time(aware)
    return checked.astimezone(UTC) if checked is not None else None


def _dos_datetime(dos_time: int) -> datetime | None:
    """Decode a 32-bit MS-DOS packed timestamp (`(date << 16) | time`) into UTC datetime."""
    if not dos_time:
        return None
    sec = (dos_time & 0x1F) * 2
    minute = (dos_time >> 5) & 0x3F
    hour = (dos_time >> 11) & 0x1F
    day = (dos_time >> 16) & 0x1F
    month = (dos_time >> 21) & 0x0F
    year = ((dos_time >> 25) & 0x7F) + 1980
    try:
        return _valid_utc(datetime(year, month, day, hour, minute, min(sec, 59), tzinfo=UTC))
    except ValueError:
        return None


def _zip_datetime(date_time: tuple[int, int, int, int, int, int]) -> datetime | None:
    try:
        year, month, day, hour, minute, sec = date_time
        return _valid_utc(datetime(year, month, day, hour, minute, min(sec, 59), tzinfo=UTC))
    except (TypeError, ValueError):
        return None


def _unix_datetime(ts: float | int | None) -> datetime | None:
    if ts is None or ts <= 0:
        return None
    try:
        return _valid_utc(datetime.fromtimestamp(float(ts), tz=UTC))
    except (OSError, OverflowError, ValueError):
        return None


def _filetime_datetime(ft: int) -> datetime | None:
    if ft <= _WIN_FILETIME_EPOCH_DIFF:
        return None
    return _unix_datetime((ft - _WIN_FILETIME_EPOCH_DIFF) / 10_000_000.0)


def _normalize_member_path(raw_name: str) -> str | None:
    """Normalize an archive member path to safe relative POSIX form, rejecting traversal/drive paths."""
    text = raw_name.replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    text = text.lstrip("/").rstrip("/")
    if not text or text == ".":
        return None
    parts: list[str] = []
    for seg in text.split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            return None
        if not parts and len(seg) >= 2 and seg[1] == ":":
            return None
        parts.append(seg)
    if not parts:
        return None
    return "/".join(parts)


def _ignored_dir_prefix(norm_path: str, *, is_dir: bool) -> str | None:
    """Return the outermost ignored directory prefix in `norm_path` per `handlers.is_ignored_folder`, or None."""
    parts = norm_path.split("/")
    limit = len(parts) if is_dir else len(parts) - 1
    for idx in range(limit):
        if handlers.is_ignored_folder(parts[idx], include_dot_dirs=False):
            return "/".join(parts[: idx + 1])
    return None


def _prune_member(
    norm: str,
    *,
    is_dir: bool,
    enclosing_archive_path: str,
    archive_format: str,
    depth: int,
    seen_ignored: dict[str, bool],
    members: list[ArchiveMember],
    stats: dict[str, int] | None,
) -> tuple[bool, Flags]:
    """Prune descendants inside ignored folders during header walking, recording each boundary once."""
    ign = _ignored_dir_prefix(norm, is_dir=is_dir)
    if ign is None:
        return False, Flags.RO
    if ign == norm and is_dir:
        if seen_ignored.get(ign) is True:
            return True, Flags.RO | Flags.HIDDEN
        seen_ignored[ign] = True
        return False, Flags.RO | Flags.HIDDEN
    if stats is not None:
        stats["ignored_members_skipped"] = stats.get("ignored_members_skipped", 0) + 1
    if ign not in seen_ignored:
        seen_ignored[ign] = False
        full_ign = f"{enclosing_archive_path}/{ign}" if enclosing_archive_path else ign
        parent, _, name = full_ign.rpartition("/")
        members.append(
            ArchiveMember(
                member_path=full_ign,
                parent_path=parent,
                name=name,
                is_dir=True,
                size=0,
                compressed_size=0,
                modified_at=None,
                crc=None,
                encrypted=False,
                archive_format=archive_format,
                depth=depth,
                enclosing_archive_path=enclosing_archive_path,
                is_nested_archive=False,
                flags=Flags.RO | Flags.HIDDEN,
            )
        )
    return True, Flags.RO


def _finalize_members(
    raw_members: list[ArchiveMember],
    *,
    archive_name: str,
    archive_format: str,
    archive_size: int | None,
    index_source: str,
    truncated: bool = False,
    range_requests: int = 0,
    range_bytes_fetched: int = 0,
    ignored_members_skipped: int = 0,
) -> ArchiveListing:
    """Synthesize implicit parent directories, deduplicate paths, and compute counts & span."""
    by_path: dict[str, ArchiveMember] = {}

    for m in raw_members:
        key = m.member_path
        # Ensure every intermediate ancestor folder exists so parent_id trees stay unbroken.
        # Walk upward using fast str.rfind("/") and break as soon as an already-seen ancestor is hit.
        enclosing = m.enclosing_archive_path
        pos = key.rfind("/")
        while pos > 0:
            anc_str = key[:pos]
            if anc_str in by_path:
                break
            if enclosing and (anc_str == enclosing or enclosing.startswith(anc_str + "/")):
                break
            ppos = anc_str.rfind("/")
            anc_parent = anc_str[:ppos] if ppos > 0 else ""
            anc_name = anc_str[ppos + 1 :] if ppos >= 0 else anc_str
            by_path[anc_str] = ArchiveMember(
                member_path=anc_str,
                parent_path=anc_parent,
                name=anc_name,
                is_dir=True,
                size=0,
                compressed_size=0,
                modified_at=None,
                crc=None,
                encrypted=False,
                archive_format=m.archive_format,
                depth=m.depth,
                enclosing_archive_path=enclosing,
                is_nested_archive=False,
                flags=Flags.RO,
            )
            pos = ppos

        prev = by_path.get(key)
        if prev is None:
            by_path[key] = m
        else:
            # Prefer non-synthesized / explicit metadata (or keep nested archive marker)
            if (prev.is_dir and prev.modified_at is None and m.is_dir) or (not prev.is_nested_archive and m.is_nested_archive):
                by_path[key] = m
            elif not prev.is_dir and not m.is_dir:
                by_path[key] = m

    ordered = sorted(
        by_path.values(),
        key=lambda item: (item.member_path.count("/"), not item.is_dir, item.member_path.casefold()),
    )
    files_count = sum(1 for item in ordered if not item.is_dir)
    folders_count = sum(1 for item in ordered if item.is_dir)
    uncompressed_bytes = sum(item.size for item in ordered if not item.is_dir)
    nested_archives_count = sum(1 for item in ordered if item.is_nested_archive)
    times = [item.modified_at for item in ordered if item.modified_at is not None]
    span = Span(min(times), max(times)) if times else None
    content = recognize_archive_listing(
        (item.member_path for item in ordered if not item.is_dir),
        archive_name=archive_name,
        dir_paths=(item.member_path for item in ordered if item.is_dir),
    )

    return ArchiveListing(
        archive_name=archive_name,
        archive_format=archive_format,
        archive_size=archive_size,
        index_source=index_source,
        members=tuple(ordered),
        files_count=files_count,
        folders_count=folders_count,
        uncompressed_bytes=uncompressed_bytes,
        nested_archives_count=nested_archives_count,
        span=span,
        truncated=truncated,
        range_requests=range_requests,
        range_bytes_fetched=range_bytes_fetched,
        ignored_members_skipped=ignored_members_skipped,
        content=content,
    )


# ---------------------------------------------------------------------------
# HTTP Range seekable file-like object (zero full download for ZIP/RAR/TAR)
# ---------------------------------------------------------------------------


class HttpRangeFile(io.RawIOBase):
    """Read-only, seekable binary stream backed by HTTP `Range: bytes=start-end` requests.

    Designed for listing remote SharePoint / OneDrive / S3 archives (`.zip`, `.rar`, `.tar`)
    without downloading the full archive body. Requires HTTP 206 Partial Content; raises
    `ArchiveRangeNotSupportedError` if the server ignores `Range` and returns HTTP 200.
    """

    def __init__(
        self,
        url: str,
        *,
        size: int | None = None,
        headers: Mapping[str, str] | None = None,
        client: Any = None,
        chunk_size: int = DEFAULT_RANGE_CHUNK_SIZE,
        max_cached_chunks: int = DEFAULT_RANGE_CACHE_CHUNKS,
        timeout: float = 60.0,
    ) -> None:
        super().__init__()
        self._url = str(url)
        self._headers = dict(headers or {})
        self._chunk_size = max(4096, int(chunk_size))
        self._max_cached_chunks = max(4, int(max_cached_chunks))
        self._timeout = float(timeout)
        self._owns_client = client is None
        if client is None:
            import httpx

            self._client = httpx.Client(follow_redirects=True, timeout=self._timeout)
        else:
            self._client = client
        self._pos = 0
        self._cache: OrderedDict[int, bytes] = OrderedDict()
        self.requests_count = 0
        self.bytes_fetched = 0
        self._size = int(size) if size is not None and size >= 0 else self._probe_size()

    @property
    def size(self) -> int:
        return self._size

    def _probe_size(self) -> int:
        hdrs = {**self._headers, "Range": "bytes=0-0"}
        resp = self._client.get(self._url, headers=hdrs)
        self.requests_count += 1
        if resp.status_code == 206:
            content = resp.content
            self.bytes_fetched += len(content)
            cr = resp.headers.get("Content-Range") or resp.headers.get("content-range") or ""
            if "/" in cr:
                total = cr.rsplit("/", 1)[1].strip()
                if total.isdigit():
                    return int(total)
            raise ArchiveError(f"Missing total length in Content-Range header: {cr!r}")
        if resp.status_code == 200:
            raise ArchiveRangeNotSupportedError(
                f"Remote server returned HTTP 200 instead of 206 Partial Content for Range probe on {self._url}"
            )
        if resp.status_code == 416:
            # Empty file (0 bytes)
            cr = resp.headers.get("Content-Range") or resp.headers.get("content-range") or ""
            if cr.strip().endswith("/0"):
                return 0
        raise ArchiveError(f"HTTP {resp.status_code} probing remote archive {self._url}")

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            target = offset
        elif whence == io.SEEK_CUR:
            target = self._pos + offset
        elif whence == io.SEEK_END:
            target = self._size + offset
        else:
            raise ValueError(f"Unsupported whence: {whence}")
        if target < 0:
            raise ValueError(f"Negative seek position: {target}")
        self._pos = target
        return self._pos

    def _fetch_chunk(self, chunk_idx: int) -> bytes:
        cached = self._cache.get(chunk_idx)
        if cached is not None:
            self._cache.move_to_end(chunk_idx)
            return cached
        start = chunk_idx * self._chunk_size
        if start >= self._size:
            return b""
        end = min(self._size - 1, start + self._chunk_size - 1)
        hdrs = {**self._headers, "Range": f"bytes={start}-{end}"}
        resp = self._client.get(self._url, headers=hdrs)
        self.requests_count += 1
        if resp.status_code == 200:
            raise ArchiveRangeNotSupportedError(
                f"Remote server returned HTTP 200 instead of 206 Partial Content for bytes={start}-{end}"
            )
        if resp.status_code != 206:
            raise ArchiveError(f"HTTP {resp.status_code} reading bytes={start}-{end} from remote archive")
        data = resp.content
        self.bytes_fetched += len(data)
        self._cache[chunk_idx] = data
        while len(self._cache) > self._max_cached_chunks:
            self._cache.popitem(last=False)
        return data

    def read(self, size: int = -1) -> bytes:
        if self._pos >= self._size:
            return b""
        if size is None or size < 0:
            remaining = self._size - self._pos
        else:
            remaining = min(int(size), self._size - self._pos)
        if remaining <= 0:
            return b""
        out = bytearray()
        while remaining > 0 and self._pos < self._size:
            chunk_idx = self._pos // self._chunk_size
            chunk_off = self._pos % self._chunk_size
            chunk = self._fetch_chunk(chunk_idx)
            if not chunk or chunk_off >= len(chunk):
                break
            take = min(remaining, len(chunk) - chunk_off)
            out.extend(chunk[chunk_off : chunk_off + take])
            self._pos += take
            remaining -= take
        return bytes(out)

    def readinto(self, b: bytearray | memoryview) -> int:
        data = self.read(len(b))
        n = len(data)
        b[:n] = data
        return n

    def close(self) -> None:
        if not self.closed:
            if self._owns_client:
                self._client.close()
            self._cache.clear()
        super().close()


# ---------------------------------------------------------------------------
# Pure-Python RAR4 & RAR5 header walkers (zero extraction, seek-over-payload)
# ---------------------------------------------------------------------------


def _read_exact(stream: BinaryIO, n: int) -> bytes:
    buf = stream.read(n)
    if len(buf) < n:
        raise EOFError(f"Unexpected EOF reading {n} bytes (got {len(buf)})")
    return buf


def _read_vint(buf: bytes, pos: int) -> tuple[int, int]:
    """Decode a RAR5 variable-length unsigned integer starting at `pos`."""
    val = 0
    shift = 0
    while True:
        if pos >= len(buf):
            raise ArchiveError("Truncated RAR5 vint")
        byte = buf[pos]
        pos += 1
        val |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return val, pos
        shift += 7
        if shift > 70:
            raise ArchiveError("Oversized RAR5 vint")


def _read_vint_stream(stream: BinaryIO) -> tuple[int, int]:
    """Decode a RAR5 vint directly from a binary stream; returns `(value, bytes_read)`."""
    val = 0
    shift = 0
    count = 0
    while True:
        raw = stream.read(1)
        if not raw:
            raise EOFError("EOF reading RAR5 vint")
        byte = raw[0]
        count += 1
        val |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return val, count
        shift += 7
        if shift > 70:
            raise ArchiveError("Oversized RAR5 vint")


def _parse_rar5_extra(extra: bytes) -> tuple[bool, datetime | None]:
    """Parse RAR5 file extra area for encryption flag (`0x01`) and high-precision mtime (`0x03`)."""
    encrypted = False
    mtime: datetime | None = None
    pos = 0
    end = len(extra)
    while pos < end:
        try:
            rec_size, pos = _read_vint(extra, pos)
            rec_end = pos + rec_size
            if rec_end > end:
                break
            rec_type, rpos = _read_vint(extra, pos)
        except ArchiveError:
            break
        if rec_type == 0x01:  # FHEXTRA_CRYPT
            encrypted = True
        elif rec_type == 0x03:  # FHEXTRA_TIME
            try:
                tflags, rpos = _read_vint(extra, rpos)
                if tflags & 0x0002:  # mtime present
                    if tflags & 0x0001:  # Unix seconds (4B)
                        if rpos + 4 <= rec_end:
                            sec = struct.unpack_from("<I", extra, rpos)[0]
                            mtime = _unix_datetime(sec)
                    else:  # Windows FILETIME (8B)
                        if rpos + 8 <= rec_end:
                            ft = struct.unpack_from("<Q", extra, rpos)[0]
                            mtime = _filetime_datetime(ft)
            except ArchiveError:
                pass
        pos = rec_end
    return encrypted, mtime


def _list_rar5_stream(
    stream: BinaryIO,
    *,
    max_members: int = DEFAULT_MAX_MEMBERS,
    depth: int = 0,
    enclosing_archive_path: str = "",
    start_offset: int = len(RAR5_MAGIC),
    prune_ignored_dirs: bool = True,
    stats: dict[str, int] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    on_progress: Callable[[int], None] | None = None,
) -> tuple[list[ArchiveMember], bool]:
    """Walk RAR5 block headers on any seekable binary stream without reading compressed payloads."""
    members: list[ArchiveMember] = []
    seen_ignored: dict[str, bool] = {}
    scanned = 0
    truncated = False
    stream.seek(start_offset)

    while True:
        if cancel_check is not None and cancel_check():
            raise ArchiveCancelledError("Archive listing cancelled")
        crc_raw = stream.read(4)
        if not crc_raw:
            break
        if len(crc_raw) < 4:
            break
        try:
            head_size, _ = _read_vint_stream(stream)
        except EOFError:
            break
        body_start = stream.tell()
        if head_size <= 0 or head_size > 16 * 1024 * 1024:
            raise ArchiveError(f"Invalid RAR5 header size: {head_size}")
        body = _read_exact(stream, head_size)
        pos = 0
        head_type, pos = _read_vint(body, pos)
        head_flags, pos = _read_vint(body, pos)
        extra_size = 0
        data_size = 0
        if head_flags & 0x0001:  # HFL_EXTRA
            extra_size, pos = _read_vint(body, pos)
        if head_flags & 0x0002:  # HFL_DATA
            data_size, pos = _read_vint(body, pos)

        if head_type == 4:  # HEAD_CRYPT (encrypted headers)
            raise EncryptedArchiveError("RAR5 archive has encrypted headers")
        if head_type == 5:  # HEAD_ENDARC
            break

        if head_type == 2 and not (head_flags & 0x0008):  # HEAD_FILE, skip split-before continuations
            file_flags, pos = _read_vint(body, pos)
            unp_size, pos = _read_vint(body, pos)
            _attrs, pos = _read_vint(body, pos)
            mtime: datetime | None = None
            if file_flags & 0x0002:  # FHFL_UTIME
                mtime = _unix_datetime(struct.unpack_from("<I", body, pos)[0])
                pos += 4
            crc_hex: str | None = None
            if file_flags & 0x0004:  # FHFL_CRC32
                crc_val = struct.unpack_from("<I", body, pos)[0]
                crc_hex = f"{crc_val:08x}"
                pos += 4
            _comp_info, pos = _read_vint(body, pos)
            _host_os, pos = _read_vint(body, pos)
            name_len, pos = _read_vint(body, pos)
            raw_name = body[pos : pos + name_len].decode("utf-8", errors="replace")
            pos += name_len

            encrypted = False
            if extra_size > 0 and extra_size <= len(body):
                extra_bytes = body[len(body) - extra_size :]
                ext_enc, ext_mtime = _parse_rar5_extra(extra_bytes)
                encrypted = ext_enc
                if mtime is None and ext_mtime is not None:
                    mtime = ext_mtime

            norm = _normalize_member_path(raw_name)
            if norm is not None:
                is_dir = bool(file_flags & 0x0001)
                scanned += 1
                skip_entry = False
                member_flags = Flags.RO
                if prune_ignored_dirs:
                    skip_entry, member_flags = _prune_member(
                        norm,
                        is_dir=is_dir,
                        enclosing_archive_path=enclosing_archive_path,
                        archive_format="rar",
                        depth=depth,
                        seen_ignored=seen_ignored,
                        members=members,
                        stats=stats,
                    )
                if not skip_entry:
                    full_path = f"{enclosing_archive_path}/{norm}" if enclosing_archive_path else norm
                    parent, _, name = full_path.rpartition("/")
                    members.append(
                        ArchiveMember(
                            member_path=full_path,
                            parent_path=parent,
                            name=name,
                            is_dir=is_dir,
                            size=0 if is_dir else int(unp_size),
                            compressed_size=0 if is_dir else int(data_size),
                            modified_at=mtime,
                            crc=crc_hex,
                            encrypted=encrypted,
                            archive_format="rar",
                            depth=depth,
                            enclosing_archive_path=enclosing_archive_path,
                            is_nested_archive=(not is_dir) and is_archive_name(name),
                            flags=member_flags,
                            raw_name=raw_name,
                        )
                    )
                if on_progress is not None and scanned % _PROGRESS_STRIDE == 0:
                    on_progress(len(members))
                if max_members > 0 and len(members) >= max_members:
                    truncated = True
                    break

        next_offset = body_start + head_size + data_size
        stream.seek(next_offset)

    if on_progress is not None and members:
        on_progress(len(members))
    return members, truncated


def _decode_rar4_unicode(std_name: bytes, enc_data: bytes) -> str:
    """Decode RAR4 delta-encoded Unicode filename (`LHD_UNICODE` flag `0x0200`)."""
    if not enc_data:
        return std_name.decode("utf-8", errors="replace")
    high_byte = enc_data[0]
    enc_pos = 1
    std_pos = 0
    flags = 0
    flag_bits = 0
    out: list[str] = []

    while enc_pos < len(enc_data):
        if flag_bits == 0:
            flags = enc_data[enc_pos]
            enc_pos += 1
            flag_bits = 8
        mode = (flags >> 6) & 0x03
        flags = (flags << 2) & 0xFF
        flag_bits -= 2
        if mode == 0:
            if enc_pos >= len(enc_data):
                break
            out.append(chr(enc_data[enc_pos]))
            enc_pos += 1
            std_pos += 1
        elif mode == 1:
            if enc_pos >= len(enc_data):
                break
            out.append(chr((high_byte << 8) | enc_data[enc_pos]))
            enc_pos += 1
            std_pos += 1
        elif mode == 2:
            if enc_pos + 1 >= len(enc_data):
                break
            out.append(chr((enc_data[enc_pos + 1] << 8) | enc_data[enc_pos]))
            enc_pos += 2
            std_pos += 1
        else:
            if enc_pos >= len(enc_data):
                break
            length = enc_data[enc_pos]
            enc_pos += 1
            if length & 0x80:
                if enc_pos >= len(enc_data):
                    break
                correction = enc_data[enc_pos]
                enc_pos += 1
                length = (length & 0x7F) + 2
                for _ in range(length):
                    if std_pos >= len(std_name):
                        break
                    ch = ((std_name[std_pos] + correction) & 0xFF) | (high_byte << 8)
                    out.append(chr(ch))
                    std_pos += 1
            else:
                length += 2
                for _ in range(length):
                    if std_pos >= len(std_name):
                        break
                    out.append(chr(std_name[std_pos]))
                    std_pos += 1
    return "".join(out)


def _list_rar4_stream(
    stream: BinaryIO,
    *,
    max_members: int = DEFAULT_MAX_MEMBERS,
    depth: int = 0,
    enclosing_archive_path: str = "",
    start_offset: int = len(RAR4_MAGIC),
    prune_ignored_dirs: bool = True,
    stats: dict[str, int] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    on_progress: Callable[[int], None] | None = None,
) -> tuple[list[ArchiveMember], bool]:
    """Walk RAR4 block headers on any seekable binary stream without reading compressed payloads."""
    members: list[ArchiveMember] = []
    seen_ignored: dict[str, bool] = {}
    scanned = 0
    truncated = False
    stream.seek(start_offset)

    while True:
        if cancel_check is not None and cancel_check():
            raise ArchiveCancelledError("Archive listing cancelled")
        block_start = stream.tell()
        hdr = stream.read(7)
        if len(hdr) < 7:
            break
        _crc, head_type, head_flags, head_size = struct.unpack("<HBHH", hdr)
        if head_size < 7:
            raise ArchiveError(f"Invalid RAR4 header size: {head_size}")

        if head_type == 0x73:  # MAIN_HEAD
            if head_flags & 0x0080:  # MHD_PASSWORD (encrypted headers)
                raise EncryptedArchiveError("RAR4 archive has encrypted headers")
        if head_type == 0x7B:  # ENDARC
            break

        rest = _read_exact(stream, head_size - 7)
        add_size = 0
        if head_type == 0x74 or (head_flags & 0x8000):
            if len(rest) >= 4:
                add_size = struct.unpack_from("<I", rest, 0)[0]

        pack_size = add_size
        if head_type in (0x74, 0x7A) and (head_flags & 0x0100) and len(rest) >= 29:
            # LHD_LARGE (64-bit packed size) applies to FILE_HEAD (even LHD_SPLIT_BEFORE) and NEWSUB_HEAD
            pack_size |= struct.unpack_from("<I", rest, 25)[0] << 32
        if head_type == 0x74 and not (head_flags & 0x0001):  # FILE_HEAD, skip LHD_SPLIT_BEFORE
            if len(rest) < 25:
                raise ArchiveError("Truncated RAR4 FILE_HEAD")
            pack_low, unp_low, _host_os, file_crc, ftime, _unp_ver, _method, name_size, _attr = struct.unpack_from(
                "<IIBI IBBHI".replace(" ", ""), rest, 0
            )
            pos = 25
            pack_size = pack_low
            unp_size = unp_low
            if head_flags & 0x0100:  # LHD_LARGE (64-bit sizes)
                if len(rest) < pos + 8:
                    raise ArchiveError("Truncated RAR4 LHD_LARGE header")
                high_pack, high_unp = struct.unpack_from("<II", rest, pos)
                pack_size |= high_pack << 32
                unp_size |= high_unp << 32
                pos += 8
            raw_bytes = rest[pos : pos + name_size]
            if head_flags & 0x0200:  # LHD_UNICODE
                std_part, sep, enc_part = raw_bytes.partition(b"\x00")
                raw_name = _decode_rar4_unicode(std_part, enc_part) if sep else std_part.decode("utf-8", errors="replace")
            else:
                try:
                    raw_name = raw_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    raw_name = raw_bytes.decode("cp437", errors="replace")

            norm = _normalize_member_path(raw_name)
            if norm is not None:
                is_dir = (head_flags & 0x00E0) == 0x00E0
                scanned += 1
                skip_entry = False
                member_flags = Flags.RO
                if prune_ignored_dirs:
                    skip_entry, member_flags = _prune_member(
                        norm,
                        is_dir=is_dir,
                        enclosing_archive_path=enclosing_archive_path,
                        archive_format="rar",
                        depth=depth,
                        seen_ignored=seen_ignored,
                        members=members,
                        stats=stats,
                    )
                if not skip_entry:
                    full_path = f"{enclosing_archive_path}/{norm}" if enclosing_archive_path else norm
                    parent, _, name = full_path.rpartition("/")
                    members.append(
                        ArchiveMember(
                            member_path=full_path,
                            parent_path=parent,
                            name=name,
                            is_dir=is_dir,
                            size=0 if is_dir else int(unp_size),
                            compressed_size=0 if is_dir else int(pack_size),
                            modified_at=_dos_datetime(ftime),
                            crc=f"{file_crc:08x}",
                            encrypted=bool(head_flags & 0x0004),
                            archive_format="rar",
                            depth=depth,
                            enclosing_archive_path=enclosing_archive_path,
                            is_nested_archive=(not is_dir) and is_archive_name(name),
                            flags=member_flags,
                            raw_name=raw_name,
                        )
                    )
                if on_progress is not None and scanned % _PROGRESS_STRIDE == 0:
                    on_progress(len(members))
                if max_members > 0 and len(members) >= max_members:
                    truncated = True
                    break

        stream.seek(block_start + head_size + pack_size)

    if on_progress is not None and members:
        on_progress(len(members))
    return members, truncated


def list_rar_stream(
    stream: BinaryIO,
    *,
    max_members: int = DEFAULT_MAX_MEMBERS,
    depth: int = 0,
    enclosing_archive_path: str = "",
    prune_ignored_dirs: bool = True,
    stats: dict[str, int] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    on_progress: Callable[[int], None] | None = None,
) -> tuple[list[ArchiveMember], bool]:
    """Detect RAR5 vs RAR4 magic (including SFX preambles up to 1 MiB) and list member headers without extracting payloads."""
    if cancel_check is not None and cancel_check():
        raise ArchiveCancelledError("Archive listing cancelled")
    stream.seek(0)
    magic = stream.read(8)
    try:
        if magic.startswith(RAR5_MAGIC):
            return _list_rar5_stream(
                stream,
                max_members=max_members,
                depth=depth,
                enclosing_archive_path=enclosing_archive_path,
                start_offset=len(RAR5_MAGIC),
                prune_ignored_dirs=prune_ignored_dirs,
                stats=stats,
                cancel_check=cancel_check,
                on_progress=on_progress,
            )
        if magic.startswith(RAR4_MAGIC):
            return _list_rar4_stream(
                stream,
                max_members=max_members,
                depth=depth,
                enclosing_archive_path=enclosing_archive_path,
                start_offset=len(RAR4_MAGIC),
                prune_ignored_dirs=prune_ignored_dirs,
                stats=stats,
                cancel_check=cancel_check,
                on_progress=on_progress,
            )
        # Check for self-extracting (SFX) RAR stub preamble within the first 1 MiB.
        stream.seek(0)
        probe = stream.read(1024 * 1024)
        idx5 = probe.find(RAR5_MAGIC)
        idx4 = probe.find(RAR4_MAGIC)
        if idx5 != -1 and (idx4 == -1 or idx5 < idx4):
            return _list_rar5_stream(
                stream,
                max_members=max_members,
                depth=depth,
                enclosing_archive_path=enclosing_archive_path,
                start_offset=idx5 + len(RAR5_MAGIC),
                prune_ignored_dirs=prune_ignored_dirs,
                stats=stats,
                cancel_check=cancel_check,
                on_progress=on_progress,
            )
        if idx4 != -1:
            return _list_rar4_stream(
                stream,
                max_members=max_members,
                depth=depth,
                enclosing_archive_path=enclosing_archive_path,
                start_offset=idx4 + len(RAR4_MAGIC),
                prune_ignored_dirs=prune_ignored_dirs,
                stats=stats,
                cancel_check=cancel_check,
                on_progress=on_progress,
            )
    except EOFError as exc:
        raise ArchiveError(f"Truncated RAR archive: {exc}") from exc
    raise ArchiveError(f"Unrecognized RAR signature: {magic!r}")


# ---------------------------------------------------------------------------
# ZIP & TAR stream readers (zero extraction)
# ---------------------------------------------------------------------------


def _list_zip_stream(
    stream: BinaryIO,
    *,
    expand_nested: bool = False,
    max_nested_depth: int = DEFAULT_MAX_NESTED_DEPTH,
    max_nested_bytes: int = DEFAULT_MAX_NESTED_BYTES,
    max_stream_bytes: int = DEFAULT_MAX_STREAM_BYTES,
    max_members: int = DEFAULT_MAX_MEMBERS,
    depth: int = 0,
    enclosing_archive_path: str = "",
    prune_ignored_dirs: bool = True,
    stats: dict[str, int] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    on_progress: Callable[[int], None] | None = None,
) -> tuple[list[ArchiveMember], bool]:
    """List ZIP central directory from any seekable stream without extracting files."""
    members: list[ArchiveMember] = []
    seen_ignored: dict[str, bool] = {}
    scanned = 0
    truncated = False
    try:
        zf = zipfile.ZipFile(stream, mode="r")
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        raise ArchiveError(f"Invalid ZIP archive: {exc}") from exc

    with zf:
        for info in zf.infolist():
            if cancel_check is not None and cancel_check():
                raise ArchiveCancelledError("Archive listing cancelled")
            norm = _normalize_member_path(info.filename)
            if norm is None:
                continue
            is_dir = info.is_dir() or info.filename.endswith("/")
            scanned += 1
            skip_entry = False
            member_flags = Flags.RO
            if prune_ignored_dirs:
                skip_entry, member_flags = _prune_member(
                    norm,
                    is_dir=is_dir,
                    enclosing_archive_path=enclosing_archive_path,
                    archive_format="zip",
                    depth=depth,
                    seen_ignored=seen_ignored,
                    members=members,
                    stats=stats,
                )
            if skip_entry:
                if on_progress is not None and scanned % _PROGRESS_STRIDE == 0:
                    on_progress(len(members))
                continue
            full_path = f"{enclosing_archive_path}/{norm}" if enclosing_archive_path else norm
            parent, _, name = full_path.rpartition("/")
            encrypted = bool(info.flag_bits & 0x1)
            nested = (not is_dir) and is_archive_name(name)
            members.append(
                ArchiveMember(
                    member_path=full_path,
                    parent_path=parent,
                    name=name,
                    is_dir=is_dir,
                    size=0 if is_dir else int(info.file_size),
                    compressed_size=0 if is_dir else int(info.compress_size),
                    modified_at=_zip_datetime(info.date_time),
                    crc=f"{info.CRC:08x}" if not is_dir else None,
                    encrypted=encrypted,
                    archive_format="zip",
                    depth=depth,
                    enclosing_archive_path=enclosing_archive_path,
                    is_nested_archive=nested,
                    flags=member_flags,
                )
            )
            if on_progress is not None and scanned % _PROGRESS_STRIDE == 0:
                on_progress(len(members))
            if max_members > 0 and len(members) >= max_members:
                truncated = True
                break
            if (
                expand_nested
                and nested
                and not encrypted
                and depth < max_nested_depth
                and (max_nested_bytes <= 0 or info.file_size <= max_nested_bytes)
            ):
                try:
                    raw = zf.read(info)
                    sub_members, sub_trunc = _list_stream_by_format(
                        io.BytesIO(raw),
                        detect_archive_format(name) or "",
                        expand_nested=True,
                        max_nested_depth=max_nested_depth,
                        max_nested_bytes=max_nested_bytes,
                        max_stream_bytes=max_stream_bytes,
                        max_members=(max_members - len(members)) if max_members > 0 else 0,
                        depth=depth + 1,
                        enclosing_archive_path=full_path,
                        allow_streaming_tar=True,
                        prune_ignored_dirs=prune_ignored_dirs,
                        stats=stats,
                        cancel_check=cancel_check,
                    )
                    members.extend(sub_members)
                    if sub_trunc or (max_members > 0 and len(members) >= max_members):
                        truncated = True
                        break
                except ArchiveCancelledError:
                    raise
                except ArchiveError:
                    # Leave nested archive recorded as a member even if unreadable/encrypted
                    pass
    if on_progress is not None and members:
        on_progress(len(members))
    return members, truncated


def _list_tar_stream(
    stream: BinaryIO,
    archive_format: str,
    *,
    expand_nested: bool = False,
    max_nested_depth: int = DEFAULT_MAX_NESTED_DEPTH,
    max_nested_bytes: int = DEFAULT_MAX_NESTED_BYTES,
    max_stream_bytes: int = DEFAULT_MAX_STREAM_BYTES,
    max_members: int = DEFAULT_MAX_MEMBERS,
    depth: int = 0,
    enclosing_archive_path: str = "",
    streaming: bool = False,
    prune_ignored_dirs: bool = True,
    stats: dict[str, int] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    on_progress: Callable[[int], None] | None = None,
) -> tuple[list[ArchiveMember], bool]:
    """List TAR / TAR.GZ / TAR.BZ2 / TAR.XZ headers without extracting files to disk."""
    comp_map = {
        "tar": "*",
        "tar_gz": "gz",
        "tar_bz2": "bz2",
        "tar_xz": "xz",
    }
    comp = comp_map.get(archive_format, "*")
    is_seekable = False
    try:
        is_seekable = bool(stream.seekable())
    except Exception:
        is_seekable = False
    # Python stdlib tarfile streaming mode (`r|gz`) uses tarfile._Stream with O(N^2) byte-buffer
    # growth when skipping large members (e.g. 256 MiB WAL/tx files inside a 58 MiB .tar.gz).
    # Always prefer random-access `r:{comp}` on any seekable stream (local file, BytesIO, HttpRangeFile).
    use_streaming = streaming and (not is_seekable)
    mode = f"r|{comp}" if use_streaming else f"r:{comp}"
    members: list[ArchiveMember] = []
    seen_ignored: dict[str, bool] = {}
    scanned = 0
    truncated = False

    try:
        tf = tarfile.open(fileobj=stream, mode=mode, bufsize=1 << 20) if use_streaming else tarfile.open(fileobj=stream, mode=mode)
    except (tarfile.TarError, OSError, EOFError, ValueError) as exc:
        raise ArchiveError(f"Invalid {archive_format} archive: {exc}") from exc

    with tf:
        try:
            for ti in tf:
                if cancel_check is not None and cancel_check():
                    raise ArchiveCancelledError("Archive listing cancelled")
                norm = _normalize_member_path(ti.name)
                if norm is None:
                    continue
                is_dir = ti.isdir()
                scanned += 1
                skip_entry = False
                member_flags = Flags.RO
                if prune_ignored_dirs:
                    skip_entry, member_flags = _prune_member(
                        norm,
                        is_dir=is_dir,
                        enclosing_archive_path=enclosing_archive_path,
                        archive_format=archive_format,
                        depth=depth,
                        seen_ignored=seen_ignored,
                        members=members,
                        stats=stats,
                    )
                if skip_entry:
                    if on_progress is not None and scanned % _PROGRESS_STRIDE == 0:
                        on_progress(len(members))
                    continue
                full_path = f"{enclosing_archive_path}/{norm}" if enclosing_archive_path else norm
                parent, _, name = full_path.rpartition("/")
                nested = (not is_dir) and ti.isfile() and is_archive_name(name)
                members.append(
                    ArchiveMember(
                        member_path=full_path,
                        parent_path=parent,
                        name=name,
                        is_dir=is_dir,
                        size=0 if is_dir else int(ti.size or 0),
                        compressed_size=None,
                        modified_at=_unix_datetime(ti.mtime),
                        crc=None,
                        encrypted=False,
                        archive_format=archive_format,
                        depth=depth,
                        enclosing_archive_path=enclosing_archive_path,
                        is_nested_archive=nested,
                        flags=member_flags,
                    )
                )
                if on_progress is not None and scanned % _PROGRESS_STRIDE == 0:
                    on_progress(len(members))
                if max_members > 0 and len(members) >= max_members:
                    truncated = True
                    break
                if (
                    expand_nested
                    and nested
                    and depth < max_nested_depth
                    and (max_nested_bytes <= 0 or (ti.size or 0) <= max_nested_bytes)
                ):
                    try:
                        extracted = tf.extractfile(ti)
                        if extracted is not None:
                            raw = extracted.read()
                            sub_members, sub_trunc = _list_stream_by_format(
                                io.BytesIO(raw),
                                detect_archive_format(name) or "",
                                expand_nested=True,
                                max_nested_depth=max_nested_depth,
                                max_nested_bytes=max_nested_bytes,
                                max_stream_bytes=max_stream_bytes,
                                max_members=(max_members - len(members)) if max_members > 0 else 0,
                                depth=depth + 1,
                                enclosing_archive_path=full_path,
                                allow_streaming_tar=True,
                                prune_ignored_dirs=prune_ignored_dirs,
                                stats=stats,
                                cancel_check=cancel_check,
                            )
                            members.extend(sub_members)
                            if sub_trunc or (max_members > 0 and len(members) >= max_members):
                                truncated = True
                                break
                    except ArchiveCancelledError:
                        raise
                    except (ArchiveError, tarfile.TarError, OSError):
                        pass
        except ArchiveCancelledError:
            raise
        except (tarfile.TarError, OSError, EOFError) as exc:
            raise ArchiveError(f"Error reading {archive_format} archive: {exc}") from exc

    if on_progress is not None and members:
        on_progress(len(members))
    return members, truncated


def _list_stream_by_format(
    stream: BinaryIO,
    archive_format: str,
    *,
    expand_nested: bool,
    max_nested_depth: int,
    max_nested_bytes: int,
    max_stream_bytes: int,
    max_members: int,
    depth: int,
    enclosing_archive_path: str,
    allow_streaming_tar: bool,
    prune_ignored_dirs: bool = True,
    stats: dict[str, int] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    on_progress: Callable[[int], None] | None = None,
) -> tuple[list[ArchiveMember], bool]:
    if archive_format == "zip":
        return _list_zip_stream(
            stream,
            expand_nested=expand_nested,
            max_nested_depth=max_nested_depth,
            max_nested_bytes=max_nested_bytes,
            max_stream_bytes=max_stream_bytes,
            max_members=max_members,
            depth=depth,
            enclosing_archive_path=enclosing_archive_path,
            prune_ignored_dirs=prune_ignored_dirs,
            stats=stats,
            cancel_check=cancel_check,
            on_progress=on_progress,
        )
    if archive_format == "rar":
        return list_rar_stream(
            stream,
            max_members=max_members,
            depth=depth,
            enclosing_archive_path=enclosing_archive_path,
            prune_ignored_dirs=prune_ignored_dirs,
            stats=stats,
            cancel_check=cancel_check,
            on_progress=on_progress,
        )
    if archive_format in ("tar", "tar_gz", "tar_bz2", "tar_xz"):
        return _list_tar_stream(
            stream,
            archive_format,
            expand_nested=expand_nested,
            max_nested_depth=max_nested_depth,
            max_nested_bytes=max_nested_bytes,
            max_stream_bytes=max_stream_bytes,
            max_members=max_members,
            depth=depth,
            enclosing_archive_path=enclosing_archive_path,
            streaming=allow_streaming_tar and archive_format in STREAM_TAR_FORMATS,
            prune_ignored_dirs=prune_ignored_dirs,
            stats=stats,
            cancel_check=cancel_check,
            on_progress=on_progress,
        )
    raise ArchiveError(f"Unsupported archive format: {archive_format!r}")


# ---------------------------------------------------------------------------
# Public listing & scanning APIs
# ---------------------------------------------------------------------------


def list_archive(
    path: str | Path,
    *,
    expand_nested: bool = True,
    max_nested_depth: int = DEFAULT_MAX_NESTED_DEPTH,
    max_nested_bytes: int = DEFAULT_MAX_NESTED_BYTES,
    max_stream_bytes: int = 0,
    max_members: int = 0,
    prune_ignored_dirs: bool = True,
    cancel_check: Callable[[], bool] | None = None,
    on_progress: Callable[[int], None] | None = None,
) -> ArchiveListing:
    """List a local archive file's members without extracting any files to disk.

    Never hydrates Windows OneDrive offline placeholders. Local archive listing imposes no
    archive size or member count ceiling by default (`max_stream_bytes=0`, `max_members=0`),
    indexing any archive regardless of size unless explicit positive bounds are passed.
    When `prune_ignored_dirs=True`, ignored directories (`.git`, `node_modules`, `.venv`,
    `site-packages`, `__pycache__`, `.bun`, `Cache`, etc. per `handlers.is_ignored_folder`)
    are recorded once as directory boundaries and their descendants are skipped.
    """
    p = Path(path)
    fmt = detect_archive_format(p.name)
    if fmt is None:
        raise ArchiveError(f"{p.name}: unsupported archive format")
    if is_offline_placeholder(p):
        try:
            sz = os.lstat(_win_long_path(p)).st_size
        except OSError:
            sz = None
        return ArchiveListing(
            archive_name=p.name,
            archive_format=fmt,
            archive_size=sz,
            index_source="local",
            skipped_reason="offline_cloud_placeholder",
        )
    long_p = _win_long_path(p)
    st = os.stat(long_p)
    archive_size = int(st.st_size)

    if fmt in STREAM_TAR_FORMATS and max_stream_bytes > 0 and archive_size > max_stream_bytes:
        return ArchiveListing(
            archive_name=p.name,
            archive_format=fmt,
            archive_size=archive_size,
            index_source="local",
            skipped_reason=f"compressed_tar_exceeds_max_stream_bytes:{archive_size}>{max_stream_bytes}",
        )

    stats: dict[str, int] = {}
    with open(long_p, "rb") as fp:
        reader: Any = _CancellableStream(fp, cancel_check) if cancel_check is not None else fp
        raw_members, truncated = _list_stream_by_format(
            reader,
            fmt,
            expand_nested=expand_nested,
            max_nested_depth=max_nested_depth,
            max_nested_bytes=max_nested_bytes,
            max_stream_bytes=max_stream_bytes,
            max_members=max_members,
            depth=0,
            enclosing_archive_path="",
            allow_streaming_tar=True,
            prune_ignored_dirs=prune_ignored_dirs,
            stats=stats,
            cancel_check=cancel_check,
            on_progress=on_progress,
        )
    return _finalize_members(
        raw_members,
        archive_name=p.name,
        archive_format=fmt,
        archive_size=archive_size,
        index_source="local",
        truncated=truncated,
        ignored_members_skipped=stats.get("ignored_members_skipped", 0),
    )


def list_archive_bytes(
    data: bytes,
    name: str,
    *,
    expand_nested: bool = True,
    max_nested_depth: int = DEFAULT_MAX_NESTED_DEPTH,
    max_nested_bytes: int = DEFAULT_MAX_NESTED_BYTES,
    max_stream_bytes: int = DEFAULT_MAX_STREAM_BYTES,
    max_members: int = DEFAULT_MAX_MEMBERS,
    prune_ignored_dirs: bool = True,
) -> ArchiveListing:
    """List an in-memory archive buffer without touching disk."""
    fmt = detect_archive_format(name)
    if fmt is None:
        raise ArchiveError(f"{name}: unsupported archive format")
    stats: dict[str, int] = {}
    raw_members, truncated = _list_stream_by_format(
        io.BytesIO(data),
        fmt,
        expand_nested=expand_nested,
        max_nested_depth=max_nested_depth,
        max_nested_bytes=max_nested_bytes,
        max_stream_bytes=max_stream_bytes,
        max_members=max_members,
        depth=0,
        enclosing_archive_path="",
        allow_streaming_tar=True,
        prune_ignored_dirs=prune_ignored_dirs,
        stats=stats,
    )
    return _finalize_members(
        raw_members,
        archive_name=name,
        archive_format=fmt,
        archive_size=len(data),
        index_source="memory",
        truncated=truncated,
        ignored_members_skipped=stats.get("ignored_members_skipped", 0),
    )


def list_remote_archive(
    url: str,
    name: str,
    *,
    size: int | None = None,
    headers: Mapping[str, str] | None = None,
    client: Any = None,
    chunk_size: int = DEFAULT_RANGE_CHUNK_SIZE,
    max_stream_bytes: int = DEFAULT_MAX_STREAM_BYTES,
    max_members: int = DEFAULT_MAX_MEMBERS,
    expand_nested: bool = False,
    prune_ignored_dirs: bool = True,
) -> ArchiveListing:
    """List a remote HTTP / SharePoint archive without extracting files or downloading payloads.

    - `.zip`, `.rar` (RAR4/RAR5), and uncompressed `.tar` use `HttpRangeFile` (`Range: bytes=...`)
      so only headers / central directory chunks are fetched.
    - Compressed `.tar.gz`/`.tgz`/`.tar.bz2`/`.tar.xz` stream headers in memory when
      `size <= max_stream_bytes`, or return `skipped_reason` cleanly without downloading if larger.
    """
    fmt = detect_archive_format(name)
    if fmt is None:
        raise ArchiveError(f"{name}: unsupported archive format")

    if fmt in SEEKABLE_FORMATS:
        stats: dict[str, int] = {}
        with HttpRangeFile(
            url,
            size=size,
            headers=headers,
            client=client,
            chunk_size=chunk_size,
        ) as rf:
            raw_members, truncated = _list_stream_by_format(
                rf,
                fmt,
                expand_nested=expand_nested,
                max_nested_depth=DEFAULT_MAX_NESTED_DEPTH,
                max_nested_bytes=DEFAULT_MAX_NESTED_BYTES,
                max_stream_bytes=max_stream_bytes,
                max_members=max_members,
                depth=0,
                enclosing_archive_path="",
                allow_streaming_tar=False,
                prune_ignored_dirs=prune_ignored_dirs,
                stats=stats,
            )
            return _finalize_members(
                raw_members,
                archive_name=name,
                archive_format=fmt,
                archive_size=rf.size,
                index_source="http_range",
                truncated=truncated,
                range_requests=rf.requests_count,
                range_bytes_fetched=rf.bytes_fetched,
                ignored_members_skipped=stats.get("ignored_members_skipped", 0),
            )

    if fmt in STREAM_TAR_FORMATS:
        if size is not None and max_stream_bytes > 0 and size > max_stream_bytes:
            return ArchiveListing(
                archive_name=name,
                archive_format=fmt,
                archive_size=size,
                index_source="http_stream",
                skipped_reason=f"compressed_tar_exceeds_max_stream_bytes:{size}>{max_stream_bytes}",
            )
        import httpx

        owns = client is None
        http_client = httpx.Client(follow_redirects=True, timeout=120.0) if owns else client
        try:
            with http_client.stream("GET", url, headers=dict(headers or {})) as resp:
                if resp.status_code >= 400:
                    raise ArchiveError(f"HTTP {resp.status_code} streaming remote archive {name}")
                cl = resp.headers.get("Content-Length") or resp.headers.get("content-length")
                total_size = int(cl) if (cl and cl.isdigit()) else size
                if total_size is not None and max_stream_bytes > 0 and total_size > max_stream_bytes:
                    return ArchiveListing(
                        archive_name=name,
                        archive_format=fmt,
                        archive_size=total_size,
                        index_source="http_stream",
                        skipped_reason=f"compressed_tar_exceeds_max_stream_bytes:{total_size}>{max_stream_bytes}",
                    )
                buf = io.BytesIO()
                downloaded = 0
                for chunk in resp.iter_bytes():
                    downloaded += len(chunk)
                    if max_stream_bytes > 0 and downloaded > max_stream_bytes:
                        return ArchiveListing(
                            archive_name=name,
                            archive_format=fmt,
                            archive_size=total_size,
                            index_source="http_stream",
                            skipped_reason=f"compressed_tar_exceeds_max_stream_bytes:>{max_stream_bytes}",
                        )
                    buf.write(chunk)
                buf.seek(0)
                stats = {}
                raw_members, truncated = _list_tar_stream(
                    buf,
                    fmt,
                    expand_nested=expand_nested,
                    max_members=max_members,
                    streaming=True,
                    prune_ignored_dirs=prune_ignored_dirs,
                    stats=stats,
                )
                return _finalize_members(
                    raw_members,
                    archive_name=name,
                    archive_format=fmt,
                    archive_size=total_size if total_size is not None else downloaded,
                    index_source="http_stream",
                    truncated=truncated,
                    range_requests=1,
                    range_bytes_fetched=downloaded,
                    ignored_members_skipped=stats.get("ignored_members_skipped", 0),
                )
        finally:
            if owns:
                http_client.close()

    raise ArchiveError(f"Unsupported remote archive format: {fmt!r}")


def scan_local_archives(
    root: str | Path,
    *,
    max_depth: int = 8,
    max_archives: int = 0,
    expand_nested: bool = True,
    max_nested_depth: int = DEFAULT_MAX_NESTED_DEPTH,
    max_stream_bytes: int = 0,
    max_members: int = 0,
    prune_ignored_dirs: bool = True,
    skip_unchanged: Mapping[str, tuple[int, str | None]] | None = None,
    on_archive: Callable[[ScannedArchive], None] | None = None,
) -> list[ScannedArchive]:
    """Walk a local root directory and list every archive file without extracting anything.

    - Never follows symlinks or Windows junctions.
    - Skips ignored build/VCS directories (`.git`, `node_modules`, `.venv`, `__pycache__`, ...).
    - Handles square-bracket paths (`[RELOG]`) and Windows paths longer than 260 characters.
    - Never hydrates OneDrive Files On-Demand offline placeholders (records them with
      `skipped_reason='offline_cloud_placeholder'`).
    - When `skip_unchanged` maps `rel_path -> (size, modified_iso)`, unchanged archives are skipped
      without reopening the file.
    """
    root_path = Path(root).resolve()
    if not root_path.is_dir():
        return []

    found: list[ScannedArchive] = []

    def _walk(dir_path: Path, rel_prefix: str, depth: int) -> None:
        if max_archives > 0 and len(found) >= max_archives:
            return
        try:
            with os.scandir(_win_long_path(dir_path)) as it:
                entries = list(it)
        except OSError:
            return

        entries.sort(key=lambda e: e.name.casefold())
        subdirs: list[tuple[Path, str]] = []

        for entry in entries:
            if max_archives > 0 and len(found) >= max_archives:
                return
            name = entry.name
            if name.endswith((".gppufs.sqlite", ".gppufs.sqlite-wal", ".gppufs.sqlite-shm", ".tmp", ".swp")):
                continue
            child_path = dir_path / name
            rel = f"{rel_prefix}/{name}" if rel_prefix else name

            try:
                is_link = entry.is_symlink() or (os.name == "nt" and child_path.is_junction())
            except OSError:
                continue
            if is_link:
                continue

            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                continue

            if is_dir:
                if depth < max_depth and name.casefold() not in IGNORED_DIR_NAMES_FOLD:
                    subdirs.append((child_path, rel))
                continue

            fmt = detect_archive_format(name)
            if fmt is None:
                continue

            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            size = int(st.st_size)
            attrs = int(getattr(st, "st_file_attributes", 0) or 0)
            offline = os.name == "nt" and bool(attrs & WINDOWS_OFFLINE_ATTRS)
            mtime = _unix_datetime(st.st_mtime)
            ctime = _unix_datetime(st.st_ctime)
            mtime_iso = mtime.isoformat() if mtime is not None else None

            if skip_unchanged and rel in skip_unchanged:
                prev_size, prev_mtime = skip_unchanged[rel]
                if prev_size == size and prev_mtime == mtime_iso:
                    continue

            if offline:
                listing = ArchiveListing(
                    archive_name=name,
                    archive_format=fmt,
                    archive_size=size,
                    index_source="local",
                    skipped_reason="offline_cloud_placeholder",
                )
            else:
                try:
                    listing = list_archive(
                        child_path,
                        expand_nested=expand_nested,
                        max_nested_depth=max_nested_depth,
                        max_stream_bytes=max_stream_bytes,
                        max_members=max_members,
                        prune_ignored_dirs=prune_ignored_dirs,
                    )
                except Exception as exc:
                    listing = ArchiveListing(
                        archive_name=name,
                        archive_format=fmt,
                        archive_size=size,
                        index_source="local",
                        error=f"{type(exc).__name__}: {exc}",
                    )

            parent_rel = rel_prefix if rel_prefix else None
            scanned = ScannedArchive(
                path=child_path,
                rel_path=rel,
                parent_rel_path=parent_rel,
                name=name,
                size=size,
                created_at=ctime,
                modified_at=mtime,
                is_offline=offline,
                listing=listing,
            )
            found.append(scanned)
            if on_archive is not None:
                on_archive(scanned)

        for sub_path, sub_rel in subdirs:
            if max_archives > 0 and len(found) >= max_archives:
                return
            _walk(sub_path, sub_rel, depth + 1)

    _walk(root_path, "", 0)
    return found


def read_gppufs_sidecar(sqlite_path: str | Path) -> list[dict[str, Any]]:
    """Read entries from an existing legacy `.<folder>.gppufs.sqlite` snapshot strictly read-only.

    Opens with `mode=ro&immutable=1` so SQLite never creates `-wal`/`-shm` companion files and never
    modifies the snapshot. Useful for one-time migration or inspecting historical snapshots inside
    archived folders without maintaining active colocated sidecars.
    """
    p = Path(sqlite_path).resolve()
    uri = p.as_uri()
    if p.anchor.startswith("\\\\"):
        uri = uri.replace("file://", "file:////", 1)
    rows: list[dict[str, Any]] = []
    with closing(sqlite3.connect(f"{uri}?mode=ro&immutable=1", uri=True)) as db:
        import json

        for rel_path, meta_raw in db.execute("SELECT path, metadata FROM gppufs_entries ORDER BY path"):
            meta = json.loads(meta_raw)
            gppu_meta = meta.get("gppu") or {}
            rows.append(
                {
                    "path": "" if rel_path == "." else str(rel_path),
                    "type": gppu_meta.get("type") or meta.get("type"),
                    "size": gppu_meta.get("size", meta.get("size")),
                    "modified_at": gppu_meta.get("modified_at"),
                    "handlers": gppu_meta.get("handlers") or [],
                    "id": gppu_meta.get("id"),
                    "is_container": bool(gppu_meta.get("is_container")),
                }
            )
    return rows
