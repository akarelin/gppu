r"""gppufs: GppuFileSystem, the fsspec file system `gppu` that wraps another, `gppu::file://D:/TextLake`, with a SQLite index
beside the folders it lists, and the filesystems it indexes besides files: Postgres and SharePoint. It needs no database."""
import asyncio
import io
import json
import os
import posixpath
import re
import ctypes
import functools
import shutil
import socket
import sqlite3
import time
import tempfile
from collections.abc import AsyncIterator, Callable, Generator, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, BinaryIO
from urllib.parse import quote
from threading import RLock
from uuid import UUID
from fsspec import filesystem, register_implementation
from fsspec.archive import AbstractArchiveFileSystem
from fsspec.asyn import AsyncFileSystem
from fsspec.core import split_protocol, url_to_fs
from fsspec.implementations.chained import ChainedFileSystem
from fsspec.implementations.local import LocalFileSystem
from fsspec.spec import AbstractFileSystem
from fsspec.utils import stringify_path
from fsspec.utils import tokenize
from ..core import ShardUUID
from ..gppu import TimeSpan, full_path, Warn
from . import archives, handlers, CACHE, UNSAFE, _display_order, _metadata_text, _modified, _probe_name, _scratch
from .archive_recognition import recognize_archive_listing
from .takeout_sidecars import (
  TAKEOUT_MAX_JSON_BYTES,
  TAKEOUT_METADATA_ONLY_KIND,
  TakeoutDirResult,
  build_unmatched_takeout_file_fields,
  classify_takeout_media_type,
  dir_has_takeout_sidecar_candidates,
  merge_takeout_metadata_into_file_data,
  process_takeout_directory_sidecars,
  read_json_file_bounded,
)


def uuid_create(shard: int) -> ShardUUID:
  """A new RFC 9562 shard-aware UUIDv8 matching UUID.md v0.2.0 and generated/tables.sql shard_uuidv8()."""
  return ShardUUID.create(shard)


# region - ^^ index size
# ^^ The most an index holds before the folder below it holding the most of it gets an index of its own (Alex's proposal of
# ^^ 2026-10-21, D:\Work\10\21\gppufs-index-size): about 28,000 entries at the 2.3 KB each D:'s index measured (419,042 entries
# ^^ in 958 MB), well above every other index on alex-pc, the largest of which held 27 MB.
# endregion
INDEX_LIMIT = 64 * 2**20

# region - refresh batch
# .. The rows a refresh writes at a time: what it holds in memory beside the folder it is reading. At about 2.3 KB a row, as D:'s
# .. index measured, a batch is a few megabytes.
# endregion
BATCH = 1000

# .. The filesystems a Linux host mounts another host's folders with: such a folder is not this host's to write an index in.
NETWORK_FILESYSTEMS = ('cifs', 'smb3', 'smbfs', 'nfs', 'nfs4', 'afpfs', 'fuse.sshfs')


# region - indexes held
# .. A folder's address -> the index it holds, asked of its store once in this process: every gppufs here reads it, and
# .. records the index it makes, moves or removes.
# endregion
_INDEXES: dict[str, str | None] = {}

# .. What git leaves out of a repository an index is written in: gppufs's index files and SQLite's companions to them.
GIT_EXCLUDE = '*.gppufs.sqlite*'
_EXCLUDED: set[str] = set()   # .. the folders whose indexes this process has seen to, in a repository or in none


def _excluded_from_git(folder: str) -> None:
  """An index written inside a git work tree is left out of that repository: `GIT_EXCLUDE` in the repository's own
  info/exclude, which is the clone's and never committed, so the index stays beside its location and no .gitignore
  changes. A worktree's or a submodule's .git is a file naming its git folder, whose commondir names the shared one."""
  if folder in _EXCLUDED:
    return
  _EXCLUDED.add(folder)
  top = next((p for p in (Path(folder), *Path(folder).parents) if (p / '.git').exists()), None)
  if top is None:
    return
  git = top / '.git'
  if git.is_file():
    git = (top / git.read_text(encoding='utf-8').split(':', 1)[1].strip()).resolve()
  if (common := git / 'commondir').is_file():
    git = (git / common.read_text(encoding='utf-8').strip()).resolve()
  exclude = git / 'info' / 'exclude'
  if not exclude.is_file() or GIT_EXCLUDE not in exclude.read_text(encoding='utf-8').splitlines():
    exclude.parent.mkdir(exist_ok=True)
    with exclude.open('a', encoding='utf-8') as f:
      f.write(f'\n{GIT_EXCLUDE}\n')


@functools.lru_cache(maxsize=4096)
def _remote(root: str) -> bool:
  """Whether a local path is on another host: a UNC share, a Windows drive letter mapped to one, or a folder a Linux host
  mounts over the network, such as trix's /mnt/S1/Lake. A host without /proc, macOS, has its mounts taken as its own."""
  if root.startswith('//'):
    return True
  if os.name == 'nt':
    drive = PureWindowsPath(root).drive
    return bool(drive) and ctypes.windll.kernel32.GetDriveTypeW(drive + '\\') == 4   # .. DRIVE_REMOTE
  mounts = Path('/proc/self/mounts')
  if not mounts.exists():
    return False
  here = os.path.realpath(root)
  points = [line.split()[1:3] for line in mounts.read_text(encoding='utf-8').splitlines()]
  kind = max(((point.replace('\\040', ' '), kind) for point, kind in points
              if here == point or here.startswith(point.rstrip('/') + '/')), key=lambda found: len(found[0]), default=('', ''))[1]
  return kind in NETWORK_FILESYSTEMS


def _identified(metadata: str, id: str | None) -> str:
  """A row's metadata as JSON text with the id its file was given, when it had one."""
  if id is None:
    return metadata
  value = json.loads(metadata)
  value['gppu']['id'] = id
  return json.dumps(value)


def _signature(path: str | None) -> tuple[int, int, bytes] | None:
  """Which version of an index is there, by its modified time, its size and SQLite's file change counter (bytes 24-27 of
  its header), which every write changes; None when there is none."""
  if path is None or not os.path.isfile(path):
    return None
  status = os.stat(path)
  with open(path, 'rb') as index:   # .. Linux stamps a file's mtime from a clock tick of a few ms: a write of the same size within that tick leaves mtime and size as they were
    index.seek(24)
    return status.st_mtime_ns, status.st_size, index.read(4)


class GppuFileSystem(AsyncFileSystem, ChainedFileSystem):
  """fsspec listings enriched by handlers and stored beside the folders they list.

  gppufs wraps another fsspec filesystem, as fsspec's caching filesystems wrap
  theirs: ``fsspec.filesystem('gppu')`` wraps this host's files,
  ``gppu::smb://s1/Lake`` a share, and ``target_protocol`` with
  ``target_options``, or ``fs``, any other. One instance serves every path; a
  path is a full path in the wrapped filesystem, and an entry is named by it.
  A folder's index is ``<folder>/.<folder-name>.gppufs.sqlite``. The deepest
  index at or above an entry owns it; an entry with none above it is indexed
  beside the folder listed, a file beside its folder. Index rows use paths
  relative to their index's folder, so moving a folder with its index
  preserves its listings. Each row carries its file's id, ``gppu.id``, made
  as fs.files makes one and kept while the file is read again, changed or
  moved: inside gppufs a file is its id, and its path says where it is. ``cache`` names folders whose index is kept in the
  cache instead of beside them, as a folder another program watches needs.
  ``catalog`` is the address of the catalog's API; with it, what gppufs holds
  no index for, the catalog's own paths (``catalog://``) and the address of
  any store gppufs does not wrap, SharePoint and archives among them, is
  listed and opened through the catalog. By default there is no catalog.
  There is one gppufs for each filesystem it wraps; constructing it again
  gives the same one, and its options are fsspec's configuration for ``gppu``
  (``FSSPEC_GPPU_CATALOG`` among them).

  ``ls`` and ``info`` return the same metadata dictionaries from SQLite or
  live parsing. ``refresh=True`` requests live data. An absent cached row
  is populated by a live read; a failed read never substitutes stale data.
  Every time in the metadata is written in this host's local zone.
  Index files and SQLite journal companions are excluded from listings
  and aggregates. The example applications do no parsing or persistence.

  Archives use the same URI scheme and path format as their location.
  Appending ``/outer.zip/inner.zip/note.md`` addresses a nested member;
  its parent is ``/outer.zip/inner.zip``. An archive's file metadata and
  member listing share its ordinary URI. Archive drivers are internal.

  ``cat_file``, ``open``, ``head``, ``pipe_file`` and the rest of the fsspec
  surface read and write bytes: a physical file through the base filesystem,
  a member through its archive, and a write to a member is refused. A write
  does not touch the index, so what was identified stands until the folder is
  read again with ``refresh=True``.
  """

  protocol = 'gppu'
  cachable = False   # .. one gppufs for each filesystem it wraps, kept by __new__, whatever spelling asks for it
  _index_name = re.compile(r'^\..+\.gppufs\.sqlite(?:-(?:journal|wal|shm))?$')
  # .. The folders directly below an index's own, the one holding the most of it first: what a split moves (`_bound`).
  _largest = '''SELECT top FROM (SELECT substr(path, 1, instr(path, '/') - 1) AS top,
        sum(length(metadata) + coalesce(length(children), 0)) AS held FROM gppufs_entries WHERE instr(path, '/') > 0 GROUP BY top)
    WHERE top NOT IN (SELECT path FROM gppufs_entries WHERE metadata->>'$.type' <> 'directory') ORDER BY held DESC LIMIT 1'''
  # region - split
  # .. A folder's rows moved from the owner's index into the folder's own, their paths and the paths in their listings made
  # .. relative to the folder (`_split`).
  # endregion
  _moved = '''INSERT INTO gppufs_entries SELECT at, json_set(metadata, '$.name', at, '$.gppu.path', at),
      CASE WHEN children IS NULL THEN NULL ELSE (SELECT json_group_array(json(json_set(value, '$.path',
        CASE WHEN value->>'$.path' = :here THEN '.' ELSE substr(value->>'$.path', :cut) END)))
        FROM (SELECT value FROM json_each(children) ORDER BY key)) END
    FROM (SELECT CASE WHEN path = :here THEN '.' ELSE substr(path, :cut) END AS at, metadata, children
      FROM owner.gppufs_entries WHERE path = :here OR substr(path, 1, :cut - 1) = :prefix) WHERE true
    ON CONFLICT(path) DO UPDATE SET metadata=excluded.metadata, children=excluded.children'''
  # .. A row written again keeps the id its file was given when it was first written.
  _upsert = '''INSERT INTO gppufs_entries VALUES (?, ?, ?) ON CONFLICT(path) DO UPDATE SET metadata=json_set(excluded.metadata,
    '$.gppu.id', coalesce(gppufs_entries.metadata->>'$.gppu.id', excluded.metadata->>'$.gppu.id')), children=excluded.children'''
  # .. The folders below that hold an index of their own: a listing here names them, and their rows are in their own index.
  _nested = '''SELECT DISTINCT child.value->>'$.path' FROM gppufs_entries, json_each(gppufs_entries.children) AS child
    WHERE child.value->>'$.type' = 'directory' AND child.value->>'$.path' NOT IN (SELECT path FROM gppufs_entries)'''
  _aggregate = f'''SELECT count(*) FILTER (WHERE kind='folder'), count(*) FILTER (WHERE kind='file'),
      coalesce(sum(size) FILTER (WHERE kind='file'), 0), min(mtime) FILTER (WHERE kind='file'), max(mtime) FILTER (WHERE kind='file'),
      max(probed), count(*) FILTER (WHERE kind='file' AND path LIKE '%.md'), count(*) FILTER (WHERE session)
    FROM (SELECT path, metadata->>'$.gppu.type' AS kind, metadata->>'$.gppu.size' AS size,
        unixepoch(metadata->>'$.gppu.modified_at', 'subsec') AS mtime,
        metadata->>'$.gppu.probed_at' AS probed,
        EXISTS (SELECT 1 FROM json_each(metadata, '$.gppu.handlers') WHERE value='session') AS session
      FROM gppufs_entries WHERE path<>'.'
        AND coalesce(metadata->>'$.gppu.record.type', '') NOT IN ({", ".join(f"'{s}'" for s in handlers.IGNORED)}))'''

  def __new__(cls, target_protocol: str | None = None, target_options: Mapping[str, Any] | None = None,
              fs: AbstractFileSystem | None = None, **kwargs: Any) -> 'GppuFileSystem':
    """The one gppufs of the filesystem it wraps: `fsspec.filesystem('gppu')`, `gppu::D:/TextLake` and `GppuFileSystem()`
    are one object. `fo`, the path a chained url names, is the caller's to list and makes no other one."""
    key = (id(fs),) if fs is not None else (target_protocol or 'file', tokenize(target_options or {}))
    with cls._instantiation_lock:
      if key not in cls._cache:
        cls._cache[key] = super().__new__(cls)
      return cls._cache[key]

  def __init__(self, target_protocol: str | None = None, target_options: Mapping[str, Any] | None = None,
               fs: AbstractFileSystem | None = None, cache: Sequence[str] | None = None,
               catalog: str | AbstractFileSystem | None = None, **kwargs: Any) -> None:
    """cache: folders whose index is kept in the cache, not beside them. A folder is kept there whoever names it: the one gppufs
    keeps every folder any of its users names, its index found anew under the cache. catalog: the address of the catalog's API,
    set by whoever names it first; another address for the one gppufs raises."""
    if self._cached:   # .. the one gppufs, made already
      with self._lock:
        self._reach(catalog)
        for folder in [self._key(folder) for folder in cache or ()]:
          if folder not in self._cache:
            self._cache.append(folder)
            self._cache_held = {held: kept for held, kept in self._cache_held.items() if not self._within(held, folder)}
            self._forget_indexes(folder)
      return
    super().__init__(**kwargs)
    self.fs = fs if fs is not None else filesystem(target_protocol or 'file', **(target_options or {}))
    self._lock = RLock()
    # region - who writes an index
    # .. Only the host a folder belongs to writes its index: an index file is written only on this host's own disk. Another
    # .. host's share and every other store hold theirs in memory, read from the store and never written back.
    # endregion
    self._cache = [self._key(folder) for folder in cache or ()]
    self._cache_held: dict[str, bool] = {}   # .. whether the cache holds the index of a folder kept there, asked once
    self._memory: dict[str, sqlite3.Connection] = {}   # .. an index held in memory or in the cache, by its folder
    self._tabled: set[str] = set()   # .. the held indexes known to have their tables, asked of each once
    self._working: dict[str, list] = {}   # .. an index's path -> [its copy in the cache, the file it was copied from, changed]
    self._scratch: tempfile.TemporaryDirectory | None = None   # .. where the copies are, made at the first write
    self._copies = 0                 # .. how many copies were made there
    self._running = 0                # .. how many runs are open: their writes reach the folders when the last one ends
    self.catalog: AbstractFileSystem | None = None   # .. the catalog's file system, with its address
    self._reach(catalog)

  def _reach(self, catalog: str | AbstractFileSystem | None) -> None:
    if catalog is None:
      return
    if isinstance(catalog, AbstractFileSystem):
      target_url = getattr(catalog, 'url', '')
      if self.catalog is None:
        self.catalog = catalog
        self._catalog = target_url
      elif catalog is not self.catalog and target_url != self._catalog:
        raise ValueError(f'{target_url}: gppufs reaches the catalog at {self._catalog}')
      return
    if self.catalog is None:
      from .catalog import CatalogFileSystem   # .. the catalog's module imports gppufs
      self.catalog = CatalogFileSystem(catalog)
      self._catalog = catalog
    elif catalog != self._catalog:
      raise ValueError(f'{catalog}: gppufs reaches the catalog at {self._catalog}')

  def _enrich_local_row(self, row: dict) -> dict:
    """Enrich a local entry copy in memory from the catalog (never modifying .gppufs.sqlite)."""
    if self.catalog is not None and isinstance(self.fs, LocalFileSystem) and hasattr(self.catalog, 'enrich_local_row'):
      return self.catalog.enrich_local_row(row)
    return row

  def _enrich_local_rows(self, rows: list[dict]) -> list[dict]:
    """Batch-enrich local entry copies in memory from the catalog (never modifying .gppufs.sqlite)."""
    if self.catalog is not None and isinstance(self.fs, LocalFileSystem) and hasattr(self.catalog, 'enrich_local_rows'):
      return self.catalog.enrich_local_rows(rows)
    return rows

  def _catalogued(self, path: str | Path) -> str | None:
    """path, when it is the catalog's to answer: with a catalog, a path naming a store gppufs does not wrap."""
    if self.catalog is None:
      return None
    protocol, _ = split_protocol(stringify_path(path))
    wrapped = self.fs.protocol if isinstance(self.fs.protocol, (tuple, list)) else (self.fs.protocol,)
    return None if protocol is None or protocol in (*wrapped, self.protocol) else stringify_path(path)

  def _from_catalog(self, row: dict) -> dict:
    """A catalog entry named as gppufs gives it back to the catalog."""
    return row | {'name': self.catalog.unstrip_protocol(row['name'])}

  def _database_path(self, folder: str) -> str:
    name = folder.rstrip('/').rsplit('/', 1)[-1].rstrip(':')
    if not name:
      return f'{folder.rstrip("/")}/.gppufs.sqlite'
    return f'{folder.rstrip("/")}/.{name}.gppufs.sqlite'

  def _existing_index(self, folder: str) -> str | None:
    """Whether a folder holds an index of its own, asked of the store once per folder in this process.

    ``_owner`` asks this of every ancestor of every entry, and each ask is a round trip on a store that
    is not this host's and on a share this host mounts, where a folder without an index is also listed
    for one renamed with it: a listing of a share's folder would otherwise ask every folder above it
    again for each of its entries. gppufs is what makes, moves and removes that file, and records it in
    ``_INDEXES`` when it does, so the answer holds for every gppufs in this process.
    """
    address = self.fs.unstrip_protocol(folder)
    if address not in _INDEXES:
      _INDEXES[address] = self._index_at(folder)
    return _INDEXES[address]

  def _forget_indexes(self, folder: str) -> None:
    """What this process knows of the indexes in a folder and below it, dropped: the folder moved, or its index did."""
    address = self.fs.unstrip_protocol(folder).rstrip('/')
    for known in [known for known in _INDEXES if known == address or known.startswith(address + '/')]:
      del _INDEXES[known]

  def _index_at(self, folder: str) -> str | None:
    expected = self._database_path(folder)
    if self.fs.isfile(expected) and self.fs.size(expected):   # .. an empty file is what an open the store refused leaves
      if isinstance(self.fs, LocalFileSystem) and os.name == 'nt':
        actual_name = Path(expected).resolve(strict=True).name
        if actual_name != PurePosixPath(expected).name:
          self.fs.mv(str(PurePosixPath(folder) / actual_name), expected)
      return expected
    if not isinstance(self.fs, LocalFileSystem):
      # region - renamed index on a store gppufs cannot write
      # .. Recovering an index that was renamed means renaming it back, which a store gppufs cannot
      # .. write to will not do. There the index is the file named for the folder or nothing at all:
      # .. a synced OneDrive carries the index files of the host that syncs it, and those belong to
      # .. that host's Locations rather than to this one.
      # endregion
      return None
    if not self.fs.isdir(folder):
      return None
    try:
      entries = self.fs.ls(folder, detail=True)
    except PermissionError:
      return None  # .. A folder this account cannot list holds no index it could read.
    candidates = [item['name'] for item in entries
      if item['type'] == 'file' and item['size'] and item['name'].endswith('.gppufs.sqlite')
      and self._index_name.fullmatch(PurePosixPath(item['name']).name)]
    if not candidates:
      return None
    identity = self.fs.info(folder).get('ino')
    matches = []
    for path in candidates:
      local = isinstance(self.fs, LocalFileSystem)
      uri = Path(path).as_uri() if local else ':memory:'
      if local and Path(path).anchor.startswith('\\\\'):
        uri = uri.replace('file://', 'file:////', 1)  # .. SQLite requires an empty authority for a UNC path.
      with closing(sqlite3.connect(uri + '?mode=ro' if local else uri, uri=local)) as database:
        if not isinstance(self.fs, LocalFileSystem):
          database.deserialize(self.fs.cat_file(path))
        row = database.execute('SELECT ino FROM gppufs_index').fetchone()
      if row is not None and (identity is None or row[0] == identity):
        matches.append(path)
    if not matches:
      return None  # .. A copied index belongs to its original folder, not this folder's inode.
    if len(matches) != 1:
      raise ValueError(f'{folder}: cannot identify a unique index after rename')
    self.fs.mv(matches[0], expected)
    return expected

  def _key(self, path: str | Path) -> str:
    """A path as the wrapped filesystem names it, in full: its protocol taken off, a folder without its trailing slash and a
    drive with it."""
    if path is None:
      raise ValueError('a path is required: gppufs is given full paths')
    value = self.fs._strip_protocol(str(path).replace('\\', '/'))
    if '..' in PurePosixPath(value).parts:
      raise ValueError(f'{path}: parent traversal is not a path')
    if re.fullmatch(r'[A-Za-z]:/?', value):
      return value[:2] + '/'
    return value.rstrip('/') or '/'

  def _path(self, key: str) -> str:
    return key

  def _uri(self, key: str) -> str:
    return self.fs.unstrip_protocol(self._path(key))

  def _archive_parent(self, key: str) -> str | None:
    """The physical archive containing this path, if it crosses an archive boundary."""
    for parent in reversed(PurePosixPath(key).parents):
      path = self._path(parent.as_posix())
      if path.casefold().endswith(handlers.ARCHIVES) and self.fs.isfile(path):
        return parent.as_posix()
    return None

  @contextmanager
  def _filesystem(self, key: str, *, container: bool = False):
    """Resolve ordinary container paths; archive filesystem URLs stay inside this access operation."""
    fs, source = self.fs, ''
    archive_uri = None
    opened = []
    parts = PurePosixPath(key).parts
    try:
      for position, part in enumerate(('', *parts)):
        if part:
          source = posixpath.join(source, part)
        if position == len(parts) and not container:
          break
        if not source.casefold().endswith(handlers.ARCHIVES) or not fs.isfile(source):
          continue
        uri = (fs.unstrip_protocol(source) if archive_uri is None else
               archive_uri.replace('://', '://' + source, 1))
        archive_uri = self._archive_key(uri)
        fs, source = url_to_fs(archive_uri, skip_instance_cache=True)
        opened.append(fs)
      yield fs, source + '/' if re.fullmatch(r'[A-Za-z]:', source) else source
    finally:
      for archive in reversed(opened):
        archive.close()

  @staticmethod
  def _parent_key(key: str) -> str | None:
    """The folder an entry is in; None for the root of its store (including a UNC share root //host/share)."""
    if key.startswith('//'):
      rest = key[2:].strip('/')
      if not rest or rest.count('/') <= 1:
        return None
    parent = PurePosixPath(key).parent.as_posix()
    if re.fullmatch(r'[A-Za-z]:', parent):
      parent += '/'
    return None if parent in ('.', key) or key == parent.rstrip('/') else parent

  @staticmethod
  def _within(key: str, folder: str) -> bool:
    return key == folder or key.startswith(folder.rstrip('/') + '/')

  def _owner(self, key: str, anchor: str | None = None) -> str | None:
    """The folder whose index holds an entry: the deepest at or above it holding one, else anchor, the folder an index is
    made in for what has none above it; None when there is neither."""
    archive = self._archive_parent(key)
    folder: str | None = key if archive is None else archive
    while folder is not None:
      if self._indexed(folder):
        return folder
      folder = self._parent_key(folder)
    return anchor

  def _anchor(self, key: str, directory: bool) -> str:
    """Where an entry with no index above it is indexed: a folder beside itself, a file and an archive's member beside the
    folder they are in."""
    archive = self._archive_parent(key)
    if archive is not None:
      key, directory = archive, False
    return key if directory else self._parent_key(key) or key

  def _indexed(self, folder: str) -> bool:
    """Whether a folder holds an index: in memory, in the cache when this instance keeps its indexes there, else beside it."""
    if folder in self._memory:
      return True
    if self._kept_in_cache(folder):
      if folder not in self._cache_held:
        self._cache_held[folder] = self._cache_file(folder).exists()
      return self._cache_held[folder]
    return self._existing_index(folder) is not None

  def _kept_in_cache(self, folder: str) -> bool:
    """Whether a folder's index is kept in the cache: a folder at or below one the cache option names (including remote
    shares explicitly registered in cache so their index persists locally without ever writing onto the share)."""
    return isinstance(self.fs, LocalFileSystem) and any(self._within(folder, kept) for kept in self._cache)

  def cache_folder(self, folder: str | Path) -> Path:
    """Register folder so its gppufs index is persisted locally in CACHE (never written into folder itself)."""
    with self._lock:
      key = self._key(folder)
      if key not in self._cache:
        self._cache.append(key)
        self._cache_held = {held: kept for held, kept in self._cache_held.items() if not self._within(held, key)}
        self._forget_indexes(key)
      return self._cache_file(self._path(key))

  def cached_index_path(self, folder: str | Path) -> Path | None:
    """Local cache SQLite path for folder if kept in cache and present on disk (touches no remote store)."""
    with self._lock:
      key = self._key(folder)
      cached = self._cache_file(self._path(key))
      return cached if cached.is_file() and cached.stat().st_size > 0 else None

  def snapshot_index(self, folder: str | Path) -> tuple[bytes, float] | None:
    """Consistent read-only `(sqlite_bytes, mtime)` snapshot of a cached or in-memory index for folder."""
    with self._lock:
      key = self._key(folder)
      if key in self._memory:
        conn = self._memory[key]
        conn.commit()
        payload = conn.serialize()
        cached = self._cache_file(self._path(key))
        mtime = cached.stat().st_mtime if cached.is_file() else time.time()
        return payload, mtime
      cached = self.cached_index_path(key)
      if cached is None:
        return None
      return cached.read_bytes(), cached.stat().st_mtime

  def index_version(self, folder: str | Path) -> tuple[Any, ...] | None:
    """Cheap opaque version token for a cached/in-memory index (`total_changes` or file signature) to detect writes."""
    with self._lock:
      key = self._key(folder)
      if key in self._memory:
        return ('memory', self._memory[key].total_changes)
      cached = self.cached_index_path(key)
      if cached is not None:
        return ('cached', _signature(str(cached)))
      return None

  def _cache_file(self, folder: str) -> Path:
    """Where the cache keeps a folder's index."""
    return CACHE / 'gppufs' / re.sub(r'[:/\\]+', '_', self._database_path(folder)).strip('_')

  @staticmethod
  def _relative(key: str, owner: str) -> str:
    return posixpath.relpath(key, owner)

  @staticmethod
  def _absolute(key: str, owner: str) -> str:
    return posixpath.normpath(str(PurePosixPath(owner) / key))

  def _prepare(self, database: sqlite3.Connection, owner: str, exists: bool) -> None:
    """The two tables an index holds: which folder owns it, and one row per entry.

    Existing sidecar databases (including `user_version = 0` with NULL IDs and `user_version = 2`
    with legacy `0x1003` IDs) are never rewritten or migrated in place; newly created indexes stamp
    `user_version = 2` and mint `0x100A` instance IDs for newly added rows.
    """
    if not exists:
      database.execute('CREATE TABLE IF NOT EXISTS gppufs_index (ino INTEGER)')
      database.execute('INSERT INTO gppufs_index VALUES (?)', (self.fs.info(self._path(owner)).get('ino'),))
      database.execute('PRAGMA user_version = 2')
    database.execute('CREATE TABLE IF NOT EXISTS gppufs_entries ('
      'path TEXT PRIMARY KEY, metadata TEXT NOT NULL, children TEXT)')

  def _held(self, owner: str) -> sqlite3.Connection:
    """The index held in memory for this instance, read once from the store when the store has one.

    This is the index for a store that is not the local filesystem, and for a folder that will not
    hold the file. An existing index is still read: a folder can be readable and not writable. A folder
    on this host opened with `cache=False` keeps its index in the cache instead, so the next run reads
    only what changed.
    """
    if owner not in self._memory:
      if isinstance(self.fs, LocalFileSystem) and (not _remote(self._path(owner)) or self._kept_in_cache(owner)):
        cached = self._cache_file(self._path(owner))
        cached.parent.mkdir(parents=True, exist_ok=True)
        self._memory[owner] = sqlite3.connect(cached, check_same_thread=False)
        self._cache_held[owner] = True
        return self._memory[owner]
      database = sqlite3.connect(':memory:', check_same_thread=False)
      if self._existing_index(self._path(owner)) is not None:
        database.deserialize(self.fs.cat_file(self._database_path(self._path(owner))))
      self._memory[owner] = database
    return self._memory[owner]

  @contextmanager
  def _database(self, owner: str, *, write: bool = False):
    """The location's index: the file in its folder, read in place, until this instance writes it; from then on a copy in
    the cache, put into the folder whole (`_put`). In memory when the store is not this host's own disk, or the folder is
    one this account cannot write.

    Alex, 2026-09-17 03:49: "local databases are caches for runtime and original indexes (often only
    copy because original is a rar file now). / Local dbs are not synced in many cases. Don't count on
    these being present". So this is a cache and never the answer: the index a lookup asks is the one
    in Postgres. Alex's proposal of 2026-10-21 (D:\\Work\\10\\21\\gppufs-index-size): an index is replaced
    whole, never written in place, so a sync client, a share or another desktop only ever sees a complete
    file; and only the host a location belongs to writes its indexes, so a share, another host's or the
    Lake, is read and never written.
    """
    path = self._database_path(self._path(owner))
    if (not self._kept_in_cache(owner) and owner not in self._memory and isinstance(self.fs, LocalFileSystem)
        and not _remote(self._path(owner)) and os.path.isdir(self._path(owner)) and os.access(self._path(owner), os.W_OK)):
      working = self._working_copy(owner, path, write)
      if working is None:
        yield None
        return
      opened = sqlite3.connect(Path(path).as_uri() + '?mode=ro', uri=True) if working == path else sqlite3.connect(working)
      with closing(opened) as database:
        with database:
          if write:
            self._prepare(database, owner, self._columns_of(database))
          yield database
      if write:
        self._working[path][2] = True
        if not self._running:
          self._put(path)
      return
    database = self._held(owner)
    with database:
      if owner not in self._tabled:
        if write:
          self._prepare(database, owner, self._columns_of(database))
        elif not self._columns_of(database):
          yield None
          return
        self._tabled.add(owner)
      yield database

  def _working_copy(self, owner: str, path: str, write: bool) -> str | None:
    """The file owner's index is read in: its copy in the cache once this instance writes it, taken from the file in the
    folder at the first write; that file itself until then; None when there is neither and nothing is written. A copy whose
    file changed in the folder since it was taken, by another writer, is taken again, and refused if it holds writes this
    instance has not put yet."""
    held = self._existing_index(self._path(owner))
    seen = _signature(held)
    if path in self._working:
      copy, taken, changed, _ = self._working[path]
      if taken == seen:
        return copy
      if changed:
        raise RuntimeError(f'{path}: changed in its folder while this instance held writes to put into it')
      del self._working[path]
    if not write:
      return held if seen is not None else None
    copy = self._fresh()
    if seen is not None:
      shutil.copyfile(held, copy)
    self._working[path] = [copy, seen, False, owner]
    _INDEXES[self.fs.unstrip_protocol(self._path(owner))] = path   # .. gppufs holds it: known without asking the store
    return copy

  def _fresh(self) -> str:
    """A name in the cache no copy has had."""
    if self._scratch is None:
      self._scratch = _scratch('gppufs-')
    self._copies += 1
    return os.path.join(self._scratch.name, f'{self._copies}.sqlite')

  def _put(self, path: str) -> None:
    """An index this instance wrote, put into its folder whole: staged beside it and moved into place, as FileSystem.write
    puts a file, so the folder never holds part of one."""
    copy, taken, changed, owner = self._working[path]
    if not changed:
      return
    if os.path.lexists(path) and not os.path.isfile(path):
      return self._hold(path)   # .. something else is where the index would go
    if _signature(path) != taken:
      raise RuntimeError(f'{path}: changed in its folder while this instance held writes to put into it')
    folder = os.path.dirname(path)
    try:
      staged = tempfile.NamedTemporaryFile(dir=folder, prefix='.', suffix='.pending', delete=False)
    except PermissionError:
      return self._hold(path)   # .. a folder this account cannot write
    _excluded_from_git(folder)
    with staged:
      pending = Path(staged.name)
      try:
        with open(copy, 'rb') as source:
          shutil.copyfileobj(source, staged)
        staged.flush()
        os.fsync(staged.fileno())
      except BaseException:
        staged.close()
        pending.unlink()
        raise
    try:
      os.replace(pending, path)
    except PermissionError as error:
      raise PermissionError(f'{path}: not replaced; on Windows a process holding it open refuses it') from error
    finally:
      pending.unlink(missing_ok=True)
    self._working[path] = [copy, _signature(path), False, owner]

  def _hold(self, path: str) -> None:
    """A folder that will not take its index: what this instance wrote is held in memory, as a store that is not this
    host's disk holds it, and this instance writes no index file into that folder again. Alex, 2026-09-17: "Don't count
    on these being present"; only the cache is lost."""
    copy, _, _, owner = self._working.pop(path)
    database = sqlite3.connect(':memory:', check_same_thread=False)
    with closing(sqlite3.connect(copy)) as written:
      written.backup(database)
    self._memory[owner] = database
    _INDEXES[self.fs.unstrip_protocol(self._path(owner))] = None   # .. the folder holds none: no other instance takes it to own what is below

  def _put_all(self, key: str | None = None) -> None:
    """Every index this instance wrote at and below key, or every one, put into its folder, the deepest first: an index is
    in place before the listing above it that leads to it."""
    below = [path for path in self._working if key is None or self._within(os.path.dirname(path), key)]
    for path in sorted(below, key=lambda item: len(PurePosixPath(item).parts), reverse=True):
      self._put(path)

  def _let_go(self, key: str) -> None:
    """The indexes at and below key put into their folders and their copies dropped: the folder is about to move."""
    self._put_all(key)
    for path in [path for path in self._working if self._within(os.path.dirname(path), key)]:
      del self._working[path]

  def written(self, path: str | Path | None = None) -> list[str]:
    """The index files this gppufs wrote at and below path, or every one, where they are in their folders."""
    key = None if path is None else self._key(path)
    with self._lock:
      return [index for index in self._working if key is None or self._within(os.path.dirname(index), key)]

  def indexes(self, path: str | Path) -> list[str]:
    """The index files at and below path, where they are in their folders, whoever wrote them: the index holding path, the
    deepest at or above it, and every index nested below path, each found in the index above it, as stats() finds them. An
    index held in memory or kept in the cache has no file there and is none of them."""
    with self._lock:
      key = self._key(path)
      owner = self._owner(key)
      found, folders = [], [] if owner is None else [owner]
      while folders:
        folder = folders.pop()
        if (index := self._existing_index(folder)) is not None:
          found.append(index)
        with self._database(folder) as database:
          if database is None:
            continue
          nested = [self._absolute(path, folder) for (path,) in database.execute(self._nested).fetchall()]
        folders.extend(below for below in nested if self._within(below, key))
      return found

  @contextmanager
  def run(self):
    """Writes that reach their folders together: every index a run writes is built in the cache and put into its folder
    whole when the run ends, however it ends, the deepest first. A share, a sync client or another desktop sees only
    complete files, and a run that stops keeps what it wrote. FileIndexer's index of a selection is one run; a write
    outside a run is put as soon as it is made."""
    with self._lock:
      self._running += 1
    try:
      yield self
    finally:
      with self._lock:
        self._running -= 1
        if not self._running:
          self._put_all()

  def _bound(self, owner: str) -> None:
    """No index past INDEX_LIMIT: while owner's holds more, the folder directly below it holding the most of it gets an
    index of its own (`_split`), and the same holds again in that one, so however large a folder, an index is larger
    than the limit only by one folder's own entries. Only an index this host writes is bounded."""
    if self._database_path(self._path(owner)) not in self._working:
      return   # .. an index this instance holds in memory, or has not written
    while True:
      with self._database(owner) as database:
        if database is None:
          return
        pages, free, size = (database.execute(f'PRAGMA {name}').fetchone()[0]
                             for name in ('page_count', 'freelist_count', 'page_size'))
        if (pages - free) * size <= INDEX_LIMIT or not (top := database.execute(self._largest).fetchone()):
          return
      folder = self._absolute(top[0], owner)
      self._split(owner, folder)
      self._bound(folder)

  def _split(self, owner: str, folder: str) -> None:
    """folder, below owner, given an index of its own: its row and the rows below it move into the new index, their paths
    made its. The listing above it still names it, which is how `stats` finds the folders below that hold their own index.
    The new index is recorded in `_INDEXES` as gppufs makes it. A folder that holds an index already owns its rows there,
    so owner's copies of them, which nothing reads, are dropped and not moved again."""
    here = self._relative(folder, owner)
    with self._database(owner, write=True):
      pass   # .. owner's copy in the cache, which the rows move from inside SQLite, none of them read into memory
    if self._existing_index(self._path(folder)) is None:
      with self._database(folder, write=True) as database:
        database.commit()
        database.execute('ATTACH DATABASE ? AS owner', (self._working[self._database_path(self._path(owner))][0],))
        database.execute(self._moved, dict(here=here, cut=len(here) + 2, prefix=here + '/'))
        database.commit()
        database.execute('DETACH DATABASE owner')
    index = self._database_path(self._path(owner))
    compact = self._fresh()
    with self._database(owner, write=True) as database:
      database.execute('DELETE FROM gppufs_entries WHERE path=? OR substr(path,1,?)=?', (here, len(here) + 1, here + '/'))
      database.commit()
      database.execute('VACUUM INTO ?', (compact,))   # .. the file is then the size of what it holds, not of what it held
    os.remove(self._working[index][0])
    self._working[index][0] = compact

  def split(self, path: str | Path) -> None:
    """The folder at path given an index of its own, as one past INDEX_LIMIT is given one (`_split`): what the index above
    held of it moves into it. A folder an index this instance does not write holds, a share's, is given one in memory."""
    with self._lock:
      key = self._key(path)
      owner = self._owner(key)
      if owner == key:
        return
      if self._kept_in_cache(key):
        with self._database(key, write=True):
          pass
        return
      with self.run():
        if owner is not None:
          with self._database(owner, write=True):
            pass
          if self._database_path(self._path(owner)) in self._working:
            return self._split(owner, key)
        with self._database(key, write=True):
          pass

  @staticmethod
  def _columns_of(database: sqlite3.Connection) -> bool:
    """Whether this index has been given its tables yet."""
    return bool(database.execute(
      "SELECT 1 FROM sqlite_master WHERE type='table' AND name='gppufs_entries'").fetchone())

  def _stored(self, key: str) -> tuple[dict, list[dict] | None] | None:
    """One entry read back from its index: its metadata and its listing, or None.

    Not `_cached`: `AbstractFileSystem.__init__` returns early on a truthy `_cached`, so a method of
    that name leaves the instance without `_intrans`, `_transaction` and `dircache`, and every read
    through the fsspec surface raises AttributeError.
    """
    owner = self._owner(key)
    if owner is None:
      return None
    with self._database(owner) as database:
      if database is None:
        return None
      row = database.execute('SELECT metadata, children FROM gppufs_entries WHERE path=?',
        (self._relative(key, owner),)).fetchone()
    return None if row is None else self._read_row(key, owner, row)

  def _read_row(self, key: str, owner: str, row: tuple[str, str | None]) -> tuple[dict, list[dict] | None]:
    children = None if row[1] is None else [
      {**child, 'path': self._absolute(child['path'], owner)} for child in json.loads(row[1])]
    return self._addressed(key, json.loads(row[0])), children

  def _stored_many(self, keys: list[str]) -> dict[str, tuple[dict, list[dict] | None]]:
    """`_stored` of a folder's entries, each index asked once for all of them it holds."""
    owners: dict[str, dict[str, str]] = {}
    parent_archive: dict[str | None, str | None] = {}
    archive_owner: dict[str, str | None] = {}
    for key in keys:
      parent = self._parent_key(key)
      if parent not in parent_archive:
        parent_archive[parent] = (parent if parent and parent.casefold().endswith(handlers.ARCHIVES) and self.fs.isfile(self._path(parent))
                                  else (self._archive_parent(parent) if parent else None))
      arc = parent_archive[parent]
      if arc is not None:
        if arc not in archive_owner:
          archive_owner[arc] = self._owner(arc)
        owner = archive_owner[arc]
      else:
        owner = self._owner(key)
      if owner is not None:
        owners.setdefault(owner, {})[self._relative(key, owner)] = key
    found = {}
    for owner, relative in owners.items():
      with self._database(owner) as database:
        if database is None:
          continue
        paths = list(relative)
        for start in range(0, len(paths), 900):   # .. SQLite takes at most 999 parameters in one statement
          chunk = paths[start:start + 900]
          for path, *row in database.execute('SELECT path, metadata, children FROM gppufs_entries WHERE path IN '
                                             f'({",".join("?" * len(chunk))})', chunk):
            found[relative[path]] = self._read_row(relative[path], owner, row)
    return found

  def _addressed(self, key: str, metadata: dict) -> dict:
    """One stored row with its path, its name and its parent's path."""
    metadata['name'] = key
    metadata['gppu']['path'] = key
    metadata['gppu']['name'] = PurePosixPath(key).name or key
    metadata['gppu']['parent'] = self._parent_key(key)
    return metadata

  def _save(self, rows: dict[str, tuple[dict, list[str] | None]], scope: str, *, in_archive: bool = False) -> None:
    def metadata_for(key):
      if key in rows:
        return rows[key][0]
      cached = self._stored(key)
      if cached is None:
        raise FileNotFoundError(key)
      return cached[0]

    # region - totals
    # .. Keep ancestor totals consistent with the refreshed subtree and cached siblings.
    # .. Archive members do not change their physical archive's byte count, and an ignored file parses to nothing.
    # endregion
    if not in_archive and scope in rows:
      child = scope
      key = scope
      while (key := self._parent_key(key)) is not None:
        cached = self._stored(key)
        if cached is None or cached[1] is None:
          break
        metadata, members = cached
        children = list(dict.fromkeys([*(item['path'] for item in members), child]))
        children.sort(key=lambda item: (metadata_for(item)['type'] != 'directory', item.casefold()))
        metadata['gppu'].update(json.loads(json.dumps(
          self._totals(metadata['gppu'], [metadata_for(item) for item in children]), default=_metadata_text)))
        del metadata['gppu']['name'], metadata['gppu']['parent']
        rows[key] = metadata, children
        child = key

    grouped: dict[str, list[tuple]] = {}
    anchor = self._anchor(scope, scope not in rows or rows[scope][0]['type'] == 'directory')
    for key, (metadata, children) in rows.items():
      owner = self._owner(key, anchor)
      if owner not in grouped:
        grouped[owner] = []
      listing = None if children is None else [
        {'path': child, 'type': (item := metadata_for(child))['type'], 'ino': item.get('ino')}
        for child in children]
      value = json.loads(json.dumps(metadata, default=_metadata_text))
      value['name'] = self._relative(key, owner)
      value['gppu']['path'] = value['name']
      grouped[owner].append((self._relative(key, owner), json.dumps(value, default=_metadata_text),
        None if listing is None else json.dumps([
          {**child, 'path': self._relative(child['path'], owner)} for child in listing])))
    # .. Publish descendant databases before the listing which references them.
    with self.run():
      for owner in sorted(grouped, key=lambda item: len(PurePosixPath(item).parts), reverse=True):
        with self._database(owner, write=True) as database:
          relative = self._relative(scope, owner)
          inside, values = ('true', ()) if self._within(owner, scope) else (
            'path=? OR substr(path,1,?)=?', (relative, len(relative) + 1, relative + '/'))
          ids = dict(database.execute(f"SELECT path, metadata->>'$.gppu.id' FROM gppufs_entries WHERE {inside}", values))
          database.execute(f'DELETE FROM gppufs_entries WHERE {inside}', values)
          database.executemany(self._upsert, [(path, _identified(metadata, ids.get(path)), children)
                                              for path, metadata, children in grouped[owner]])
      for owner in grouped:
        self._bound(owner)

  @staticmethod
  def _renamed_key(key: str, old: str, new: str) -> str:
    return new + key[len(old):] if key == old or key.startswith(old + '/') else key

  def _folder_renames(self, key: str, children: list[dict]) -> bool:
    if self._archive_parent(key) is not None:
      return False
    folders = [child for child in children if child['type'] == 'directory' and child['ino'] is not None]
    if not folders:
      return False
    listed = [row for row in self.fs.ls(self._path(key), detail=True) if row['type'] == 'directory']
    # region - inode on Windows
    # .. A local directory scan reports no inode on Windows and rename recovery needs one, so each
    # .. folder is asked about; a store that lists enough already said it, and asking again is a round
    # .. trip per folder per listing.
    # endregion
    live = listed if not isinstance(self.fs, LocalFileSystem) else [self.fs.info(row['name']) for row in listed]
    changed = False
    owner = self._owner(key)
    for child in folders:
      if any(self._key(row['name']) == child['path'] for row in live):
        continue
      matches = [row for row in live if row['type'] == 'directory' and row.get('ino') == child['ino']]
      if len(matches) != 1:
        continue
      old, new = child['path'], self._key(matches[0]['name'])
      self._forget_indexes(self._path(old))
      self._existing_index(self._path(new))
      with self._database(owner, write=True) as database:
        stored = database.execute('SELECT path, metadata, children FROM gppufs_entries').fetchall()
        for path, metadata, members in stored:
          renamed = self._renamed_key(self._absolute(path, owner), old, new)
          renamed = self._relative(renamed, owner)
          if members is not None:
            values = json.loads(members)
            for value in values:
              renamed_child = self._renamed_key(self._absolute(value['path'], owner), old, new)
              value['path'] = self._relative(renamed_child, owner)
            members = json.dumps(values)
          value = json.loads(metadata)
          value['name'] = renamed
          value['gppu']['path'] = renamed
          database.execute('UPDATE gppufs_entries SET path=?, metadata=?, children=? WHERE path=?',
            (renamed, json.dumps(value), members, path))
      changed = True
    return changed

  def _inventory(self, fs: AbstractFileSystem, root: str) -> dict[str, dict]:
    # .. fsspec's archive info omits an empty archive root; it is still listable.
    native = {root: {'name': root, 'type': 'directory', 'size': 0}
      if isinstance(fs, AbstractArchiveFileSystem) and root in ('', '/') else fs.info(root)}
    local = isinstance(fs, LocalFileSystem)
    linked = lambda item: item.get('islink') or (local and os.path.isjunction(item['name']))   # .. a junction is a link fsspec does not see
    if native[root]['type'] != 'directory' or linked(native[root]):
      return native
    if _probe_name(PurePosixPath(root).name, True).type == 'ignored':
      return native
    for _, directories, files in fs.walk(root, detail=True, on_error='raise'):
      for item in (*directories.values(), *files.values()):
        if not self._index_name.fullmatch(PurePosixPath(item['name']).name):
          native[item['name'].rstrip('/')] = fs.info(item['name'])
      for name in tuple(directories):
        if _probe_name(PurePosixPath(name).name, True).type == 'ignored' or linked(directories[name]):
          del directories[name]   # .. listed, never entered: a link or a junction is not followed
    return native

  def _live(self, key: str, *, container: bool = False) -> None:
    """Parse what is at and below key, asked for with refresh=True: on this host in place; on any other store, or in
    an archive, each file a handler reads fetched alone into the cache, read and removed, nothing else fetched.
    RAR containers are never unpacked: refreshing one re-reads only its header index."""
    if container and key.casefold().endswith('.rar'):
      return self._identify_members(key, replace=True)
    archive_metadata = self._stored(key)[0] if container else None
    with self._filesystem(key, container=container) as (fs, source):
      fs.invalidate_cache()
      if isinstance(fs, LocalFileSystem):
        return self._parse(key, Path(source))
      native = self._inventory(fs, source)
      if container and archive_metadata is not None:
        base = PurePosixPath(source)
        file_paths, dir_paths = [], []
        for name, item in native.items():
          if name == source:
            continue
          rel = PurePosixPath(name).relative_to(base).as_posix() if source else name
          if rel and rel != '.':
            (dir_paths if item['type'] == 'directory' else file_paths).append(rel)
        recognition = recognize_archive_listing(file_paths, archive_name=PurePosixPath(key).name, dir_paths=dir_paths)
        archive_metadata = json.loads(json.dumps(archive_metadata, default=_metadata_text))
        archive_metadata['gppu'].setdefault('record', {}).setdefault('data', {})['archive_content'] = recognition.to_dict()
        archive_metadata['gppu']['archive_content'] = recognition.to_dict()
      self._parse_listed(key, fs, native, source, in_archive=fs is not self.fs, archive_metadata=archive_metadata)

  @staticmethod
  def _parse_takeout_dt(value: Any) -> datetime | None:
    """Parse an ISO timestamp from Google Takeout metadata into this host's local timezone."""
    if not value:
      return None
    try:
      dt = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
      return None
    if dt.tzinfo is None:
      dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone()

  @staticmethod
  def _read_takeout_json_from_fs(fs: AbstractFileSystem, path: str) -> dict[str, Any] | None:
    """Read a bounded UTF-8 JSON object from any fsspec filesystem without loading oversized blobs."""
    if isinstance(fs, LocalFileSystem):
      return read_json_file_bounded(path)
    with fs.open(path, 'rb') as fh:
      raw = fh.read(TAKEOUT_MAX_JSON_BYTES + 1)
    if not raw or len(raw) > TAKEOUT_MAX_JSON_BYTES:
      return None
    obj = json.loads(raw.decode('utf-8', errors='replace'))
    return obj if isinstance(obj, dict) else None

  def _scan_takeout_dir(
    self,
    dir_rel_path: str,
    member_names: Sequence[str],
    read_json: Callable[[str], Mapping[str, Any] | None],
    size_lookup: Callable[[str], int | None] | None = None,
  ) -> TakeoutDirResult | None:
    """Zero-I/O prefiltered Google Photos Takeout sidecar scan for one directory."""
    if not dir_has_takeout_sidecar_candidates(member_names, dir_rel_path=dir_rel_path):
      return None
    sizes: dict[str, int] | None = None
    if size_lookup is not None:
      sizes = {}
      for nm in member_names:
        if nm.casefold().endswith('.json'):
          try:
            sz = size_lookup(nm)
          except OSError:
            sz = None
          if sz is not None:
            sizes[nm] = int(sz)
    res = process_takeout_directory_sidecars(
      member_names,
      dir_rel_path=dir_rel_path,
      read_json=read_json,
      sidecar_sizes=sizes,
    )
    return res if res.has_any_takeout else None

  @classmethod
  def _apply_takeout_to_media_record(
    cls,
    record: handlers.Record,
    fname: str,
    takeout_entries: Sequence[Mapping[str, Any]],
  ) -> None:
    """Attach parsed Takeout sidecar metadata onto a target photo/video Record."""
    new_data, new_meta, best_ts = merge_takeout_metadata_into_file_data(record.data, record.meta, takeout_entries)
    record.data = new_data
    record.meta = new_meta
    if record.type in (None, '', 'file'):
      media_type = classify_takeout_media_type(fname)
      if media_type:
        record.type = media_type
    if record.span is None and best_ts:
      dt = cls._parse_takeout_dt(best_ts)
      if dt is not None:
        record.span = TimeSpan(dt, dt)

  @classmethod
  def _apply_takeout_to_unmatched_record(
    cls,
    record: handlers.Record,
    sidecar_name: str,
    sidecar_rel_path: str,
    takeout_meta: Mapping[str, Any],
    *,
    sidecar_size: int | None = None,
    modified_at: str | None = None,
    created_at: str | None = None,
  ) -> None:
    """Preserve an unmatched Takeout media sidecar as a `takeout_metadata_only` Record (never dropped)."""
    fields = build_unmatched_takeout_file_fields(
      takeout_meta,
      sidecar_name=sidecar_name,
      sidecar_rel_path=sidecar_rel_path,
      sidecar_size=sidecar_size,
      modified_at=modified_at,
      created_at=created_at,
    )
    record.type = fields['file_type']
    record.kind = fields['file_kind']
    record.data = {**record.data, **fields['data']}
    record.meta = {**record.meta, **fields['meta_extra']}
    if record.span is None and fields.get('span_iso'):
      dt = cls._parse_takeout_dt(fields['span_iso'])
      if dt is not None:
        record.span = TimeSpan(dt, dt)

  @staticmethod
  def _apply_takeout_to_folder_record(record: handlers.Record, takeout: TakeoutDirResult) -> None:
    """Attach folder-level Takeout album/collection metadata onto a folder Record."""
    if takeout.folder_album_metadata:
      record.data['google_takeout_album'] = takeout.folder_album_metadata
    if takeout.folder_collection_metadata:
      record.data['google_takeout_collection'] = dict(takeout.folder_collection_metadata)

  @staticmethod
  def _attach_takeout_to_folder_row(row: dict, takeout: TakeoutDirResult) -> tuple[dict, bool]:
    """Attach folder-level Takeout album/collection metadata onto a stored folder row; return `(row, changed)`."""
    updated = json.loads(json.dumps(row, default=_metadata_text))
    rec_data = updated['gppu'].setdefault('record', {}).setdefault('data', {})
    changed = False
    if takeout.folder_album_metadata and rec_data.get('google_takeout_album') != takeout.folder_album_metadata:
      rec_data['google_takeout_album'] = takeout.folder_album_metadata
      changed = True
    if takeout.folder_collection_metadata and rec_data.get('google_takeout_collection') != takeout.folder_collection_metadata:
      rec_data['google_takeout_collection'] = dict(takeout.folder_collection_metadata)
      changed = True
    return updated, changed

  @staticmethod
  def _row_needs_takeout_update(
    row: dict,
    *,
    fname: str,
    takeout_entries: Sequence[Mapping[str, Any]] | None = None,
    unmatched_meta: Mapping[str, Any] | None = None,
  ) -> bool:
    """Whether an already-stored row lacks or differs from the current Takeout sidecar metadata."""
    rec = row.get('gppu', {}).get('record') or {}
    rec_data = rec.get('data') or {}
    rec_meta = rec.get('meta') or {}
    if takeout_entries:
      if rec_data.get('google_takeout') != takeout_entries[0]:
        return True
      if len(takeout_entries) > 1 and rec_data.get('google_takeout_extra') != list(takeout_entries[1:]):
        return True
      if rec.get('type') in (None, '', 'file') and classify_takeout_media_type(fname):
        return True
      if takeout_entries[0].get('people') and not rec_meta.get('google_people'):
        return True
      if takeout_entries[0].get('album_name') and not rec_meta.get('collections'):
        return True
      return False
    if unmatched_meta is not None:
      if rec.get('kind') != TAKEOUT_METADATA_ONLY_KIND:
        return True
      if rec_data.get('missing_media') is not True:
        return True
      if rec_data.get('google_takeout') != unmatched_meta:
        return True
      return False
    return False

  @classmethod
  def _update_stored_media_row_with_takeout(
    cls,
    row: dict,
    fname: str,
    takeout_entries: Sequence[Mapping[str, Any]],
  ) -> dict:
    """Update a copy of an existing stored media row in place with fresh Takeout metadata, keeping `probed`/`id`."""
    updated = json.loads(json.dumps(row, default=_metadata_text))
    gppu = updated['gppu']
    rec = gppu.setdefault('record', {})
    base_data = dict(rec.get('data') or {})
    base_meta = dict(rec.get('meta') or {})
    # Clear previous Takeout-sourced copies so edited sidecars refresh cleanly while preserving EXIF fields.
    base_data.pop('google_takeout', None)
    base_data.pop('google_takeout_extra', None)
    if base_data.get('capture_time_source') == 'google_takeout':
      base_data.pop('capture_time', None)
      base_data.pop('capture_time_source', None)
    if base_data.get('gps_source') == 'google_takeout':
      for gkey in ('gps_lat', 'gps_lon', 'gps_alt', 'has_gps', 'gps_source'):
        base_data.pop(gkey, None)
    new_data, new_meta, best_ts = merge_takeout_metadata_into_file_data(base_data, base_meta, takeout_entries)
    rec['data'] = new_data
    rec['meta'] = new_meta
    if rec.get('type') in (None, '', 'file'):
      media_type = classify_takeout_media_type(fname)
      if media_type:
        rec['type'] = media_type
        handlers_list = list(gppu.get('handlers') or [])
        if 'file' in handlers_list:
          handlers_list = [media_type if h == 'file' else h for h in handlers_list]
        elif media_type not in handlers_list:
          handlers_list.insert(0, media_type)
        gppu['handlers'] = handlers_list
    if best_ts and (not rec.get('span') or new_data.get('capture_time_source') == 'google_takeout'):
      dt = cls._parse_takeout_dt(best_ts)
      if dt is not None:
        span_text = [str(dt), str(dt)]
        rec['span'] = span_text
        gppu['span'] = span_text
    return updated

  def _parse_listed(self, key: str, fs: AbstractFileSystem, native: dict[str, dict], source: str, *,
                    in_archive: bool = False, archive_metadata: dict | None = None) -> None:
    """Parse a store's entries from its inventory: each identified by probe of its name, a file a handler reads
    fetched alone into the cache, parsed and removed. A folder is not read; its totals are what is below it."""
    rows: dict[str, tuple[dict, list[str] | None]] = {}
    now = datetime.now().astimezone()
    base = PurePosixPath(source)
    below: dict[str, list[str]] = {}
    for name in native:
      if name != source:
        below.setdefault(str(PurePosixPath(name).parent) if str(PurePosixPath(name).parent) != '.' else '', []).append(name)

    def read(
      name: str,
      *,
      takeout_entries: Sequence[Mapping[str, Any]] | None = None,
      unmatched_meta: Mapping[str, Any] | None = None,
    ) -> tuple[str, dict] | None:
      item = native[name]
      relative = '.' if name == source else PurePosixPath(name).relative_to(base).as_posix()
      address = self._member_address(key, relative)
      directory = item['type'] == 'directory'
      entry_name = PurePosixPath(name).name or 'location'
      record = _probe_name(entry_name, directory, item.get('size'))
      if self._unindexed(record, directory):
        return None
      handler, unread = handlers.HANDLERS.get(record.type), None
      if not directory and handler not in (None, handlers.FileHandler):
        with _scratch('gppufs-file-') as scratch:
          copy = Path(scratch) / (''.join('_' if letter in UNSAFE else letter for letter in PurePosixPath(name).name) or 'entry')
          try:
            fs.get_file(name, str(copy))
            record = handler.parse(copy)
            record.meta['size'] = int(item.get('size') or 0)
          except Exception as error:   # .. the parse records what it could not read and goes on
            unread = f'{handler.__name__}: {type(error).__name__}: {error}'
            Warn(f'{address}: {unread}')
      if not directory:
        if takeout_entries:
          self._apply_takeout_to_media_record(record, entry_name, takeout_entries)
        elif unmatched_meta is not None:
          mod_dt = _modified(item)
          self._apply_takeout_to_unmatched_record(
            record,
            entry_name,
            relative,
            unmatched_meta,
            sidecar_size=item.get('size'),
            modified_at=mod_dt.isoformat() if mod_dt is not None else None,
          )
      dir_takeout: TakeoutDirResult | None = None
      children: list[tuple[str, dict]] = []
      if directory:
        child_paths = list(below.get(name, ()))
        file_child_by_name = {
          PurePosixPath(c).name: c for c in child_paths if native[c]['type'] != 'directory'
        }
        dir_takeout = self._scan_takeout_dir(
          address,
          list(file_child_by_name),
          lambda jn, _m=file_child_by_name: self._read_takeout_json_from_fs(fs, _m[jn]),
          lambda jn, _m=file_child_by_name: native[_m[jn]].get('size'),
        )
        if dir_takeout is not None:
          self._apply_takeout_to_folder_record(record, dir_takeout)
          child_paths = [
            c for c in child_paths
            if native[c]['type'] == 'directory' or PurePosixPath(c).name not in dir_takeout.matched_sidecar_names
          ]
        for child in sorted(child_paths, key=lambda child: (native[child]['type'] != 'directory', child.casefold())):
          cname = PurePosixPath(child).name
          is_cdir = native[child]['type'] == 'directory'
          c_entries = dir_takeout.media_metadata_by_name.get(cname) if (dir_takeout is not None and not is_cdir) else None
          c_unmatched = dir_takeout.unmatched_sidecars.get(cname) if (dir_takeout is not None and not is_cdir) else None
          if (found := read(child, takeout_entries=c_entries, unmatched_meta=c_unmatched)) is not None:
            children.append(found)
      row = self._row(address, item, record, Path(entry_name), probed_at=now, unread=unread,
                      children=[child for _, child in children] if directory else None)
      if name == source and archive_metadata is not None:
        row = archive_metadata
        if dir_takeout is not None and (dir_takeout.folder_album_metadata or dir_takeout.folder_collection_metadata):
          row, _ = self._attach_takeout_to_folder_row(row, dir_takeout)
      rows[address] = row, [child_address for child_address, _ in children] if directory else None
      return address, row

    read(source)
    self._save(rows, key, in_archive=in_archive)

  @staticmethod
  def _member_address(key: str, relative: str) -> str:
    """The address of ``relative`` below any container, including an archive."""
    if relative == '.':
      return key
    return str(PurePosixPath(key) / relative)

  def _identify_inside(self, key: str) -> None:
    """Identify the archives on the way to an entry inside one, outermost first, each from its listing; no member
    is read."""
    parts = PurePosixPath(key).parts
    for n in range(1, len(parts) + 1):
      archive = PurePosixPath(*parts[:n]).as_posix()
      if not archive.casefold().endswith(handlers.ARCHIVES):
        continue
      if self._stored(archive) is None and self._archive_parent(archive) is None:
        self._identify_entry(archive)   # .. the physical archive, on the store itself
      stored = self._stored(archive)
      if stored is None or 'archive' not in stored[0]['gppu']['handlers']:
        return   # .. a folder named like an archive, or nothing there; the lookup answers that
      if stored[1] is None:
        self._identify_members(archive)

  def _identify_members(self, key: str, *, replace: bool = False,
                        base_metadata: dict | None = None,
                        cancel_check: Callable[[], bool] | None = None,
                        on_progress: Callable[[int], None] | None = None) -> None:
    """Identify an archive's members strictly from its header listing without reading or unpacking any member bytes.
    Computes listing-only content recognition (`archive_content`) and stores it on the archive row."""
    source_meta = base_metadata if base_metadata is not None else self._stored(key)[0]
    metadata = json.loads(json.dumps(source_meta, default=_metadata_text))
    rows: dict[str, tuple[dict, list | None]] = {key: (metadata, [])}
    members: dict[str, list[dict]] = {key: []}

    if isinstance(self.fs, LocalFileSystem) and self._archive_parent(key) is None and os.path.isfile(self._path(key)):
      listing = archives.list_archive(
        self._path(key),
        expand_nested=False,
        max_stream_bytes=0,
        max_members=0,
        cancel_check=cancel_check,
        on_progress=on_progress,
      )
      if listing.error:
        raise ValueError(f'{key}: {listing.error}')
      if listing.skipped_reason:
        raise OSError(f'{key}: archive skipped ({listing.skipped_reason})')
      rec_data = metadata['gppu'].setdefault('record', {}).setdefault('data', {})
      rec_data['archive_format'] = listing.archive_format
      rec_data['archive_indexed'] = True
      rec_data['archive_index_source'] = 'gppufs'
      rec_data['members_files'] = listing.files_count
      rec_data['members_folders'] = listing.folders_count
      rec_data['members_bytes'] = listing.uncompressed_bytes
      rec_data['nested_archives'] = listing.nested_archives_count
      metadata['gppu']['archive_format'] = listing.archive_format
      metadata['gppu']['archive_indexed'] = True
      metadata['gppu']['archive_index_source'] = 'gppufs'
      metadata['gppu']['members_files'] = listing.files_count
      metadata['gppu']['members_folders'] = listing.folders_count
      metadata['gppu']['members_bytes'] = listing.uncompressed_bytes
      metadata['gppu']['nested_archives'] = listing.nested_archives_count
      if listing.ignored_members_skipped:
        rec_data['ignored_members_skipped'] = listing.ignored_members_skipped
        metadata['gppu']['ignored_members_skipped'] = listing.ignored_members_skipped
      if listing.content is not None:
        content_dict = listing.content.to_dict()
        rec_data['archive_content'] = content_dict
        metadata['gppu']['archive_content'] = content_dict
      ignored_dirs: set[str] = set()
      for member in listing.members:
        relative = member.member_path
        if not relative or relative == '.' or self._index_name.fullmatch(member.name):
          continue
        parent_rel = member.parent_path
        if ignored_dirs and parent_rel:
          anc = parent_rel
          skipped = False
          while anc:
            if anc in ignored_dirs:
              skipped = True
              break
            anc, _, _ = anc.rpartition('/')
          if skipped:
            continue
        record = _probe_name(member.name, member.is_dir, member.size, ignore_dot_dirs=False)
        if member.is_dir and record.type == 'ignored':
          ignored_dirs.add(relative)
        if self._unindexed(record, member.is_dir):
          continue
        item = {'name': relative, 'type': 'directory' if member.is_dir else 'file',
                'size': 0 if member.is_dir else int(member.size), 'mtime': member.modified_at}
        address = self._member_address(key, relative)
        rows[address] = self._row(address, item, record, Path(member.name)), [] if member.is_dir else None
        parent = self._member_address(key, parent_rel or '.')
        members.setdefault(parent, []).append({'path': address, 'type': item['type'], 'ino': None})
    else:
      with self._filesystem(key, container=True) as (fs, source):
        native = self._inventory(fs, source)
      file_paths: list[str] = []
      dir_paths: list[str] = []
      uncompressed_bytes = 0
      nested_archives = 0
      for name in sorted(native, key=lambda name: (native[name]['type'] != 'directory', name.casefold())):
        relative = PurePosixPath(name).relative_to(PurePosixPath(source)).as_posix() if source else name
        if relative in ('', '.') or self._index_name.fullmatch(PurePosixPath(name).name):
          continue
        item = native[name]
        is_dir = item['type'] == 'directory'
        if is_dir:
          dir_paths.append(relative)
        else:
          file_paths.append(relative)
          uncompressed_bytes += int(item.get('size') or 0)
          if archives.is_archive_name(PurePosixPath(name).name):
            nested_archives += 1
        address = self._member_address(key, relative)
        record = _probe_name(PurePosixPath(name).name, is_dir, item.get('size'))
        if self._unindexed(record, is_dir):
          continue
        rows[address] = self._row(address, item, record, Path(PurePosixPath(name).name)), \
          [] if is_dir else None
        parent = self._member_address(key, PurePosixPath(relative).parent.as_posix())
        members.setdefault(parent, []).append({'path': address, 'type': item['type'], 'ino': None})
      content_dict = recognize_archive_listing(
        file_paths, archive_name=PurePosixPath(key).name, dir_paths=dir_paths
      ).to_dict()
      fmt = archives.detect_archive_format(PurePosixPath(key).name)
      rec_data = metadata['gppu'].setdefault('record', {}).setdefault('data', {})
      if fmt:
        rec_data['archive_format'] = fmt
        metadata['gppu']['archive_format'] = fmt
      rec_data['archive_indexed'] = True
      rec_data['archive_index_source'] = 'gppufs'
      rec_data['members_files'] = len(file_paths)
      rec_data['members_folders'] = len(dir_paths)
      rec_data['members_bytes'] = uncompressed_bytes
      rec_data['nested_archives'] = nested_archives
      rec_data['archive_content'] = content_dict
      metadata['gppu']['archive_indexed'] = True
      metadata['gppu']['archive_index_source'] = 'gppufs'
      metadata['gppu']['members_files'] = len(file_paths)
      metadata['gppu']['members_folders'] = len(dir_paths)
      metadata['gppu']['members_bytes'] = uncompressed_bytes
      metadata['gppu']['nested_archives'] = nested_archives
      metadata['gppu']['archive_content'] = content_dict

    for address, listing_children in members.items():
      if address not in rows:
        continue
      listing_children.sort(key=lambda entry: (entry['type'] != 'directory', entry['path'].casefold()))
      rows[address] = rows[address][0], listing_children
    self._store(key, rows, members[key], replace_below=replace, update_root=True)

  def index_archive(self, path: str | Path, *, force: bool = False,
                    cancel_check: Callable[[], bool] | None = None,
                    on_progress: Callable[[int], None] | None = None) -> list[dict]:
    """Index an archive strictly from its header listing (zero extraction, no size or member cap) and return its
    immediate child rows. Re-reads headers when the archive has not been listed yet, changed on disk, lacks
    `archive_content` recognition, or `force=True`. Leaves existing index state untouched if cancelled or unreadable."""
    with self._lock:
      key = self._key(path)
      prev = self._stored(key)
      is_local_file = (
        isinstance(self.fs, LocalFileSystem)
        and self._archive_parent(key) is None
        and os.path.isfile(self._path(key))
      )
      needs_index = force or prev is None or prev[1] is None
      if not needs_index:
        row = prev[0]
        rec_data = (row.get('gppu', {}).get('record') or {}).get('data') or {}
        if 'archive_content' not in rec_data:
          needs_index = True
        elif is_local_file:
          stat = os.stat(self._path(key), follow_symlinks=False)
          if (row.get('mtime'), row.get('size')) != (stat.st_mtime, stat.st_size):
            needs_index = True
      base_metadata: dict | None = None
      if needs_index and is_local_file:
        item = self.fs.info(self._path(key))
        record = handlers.probe(Path(self._path(key)))
        base_metadata = self._row(
          key, item, record, Path(self._path(key)),
          id=prev[0]['gppu'].get('id') if prev is not None else None,
        )
      elif prev is None:
        self._entry(path, refresh=False, _enrich=False)
      if needs_index:
        self._identify_members(
          key,
          replace=True,
          base_metadata=base_metadata,
          cancel_check=cancel_check,
          on_progress=on_progress,
        )
      return self._listing(path, detail=True, recurse=False, refresh=False, live=False)

  def _parse(self, key: str, local: Path) -> None:
    """Parse every entry at and below key on this host's disk through gppu's handlers: each its handler's record, and a
    folder the totals of what is below it, read a folder at a time. A read that fails is the entry's `unread`, and the
    walk goes on. What is read is written BATCH rows at a time, never held whole: a folder holds only its own entries'
    rows while it is read, so a folder of millions does not swallow a run. A file its handler read as it is now is not
    read again; an entry gone from a folder is dropped with what is below it. A link or a junction is listed, never
    entered."""
    local = full_path(local)
    now = datetime.now().astimezone()
    batch: dict[str, tuple[dict, list[dict] | None]] = {}
    gone: list[str] = []
    top = self.fs.info(key)
    anchor = self._anchor(key, top['type'] == 'directory')

    def write() -> None:
      self._write(batch, gone, anchor)
      batch.clear()
      gone.clear()

    def read(
      path: Path,
      address: str,
      item: dict,
      stored: tuple[dict, list[dict] | None] | None,
      *,
      takeout_entries: Sequence[Mapping[str, Any]] | None = None,
      unmatched_meta: Mapping[str, Any] | None = None,
    ) -> dict | None:
      if item['type'] != 'directory' and stored is not None:
        row = stored[0]
        if (
          row['gppu']['probed']
          and (row.get('mtime'), row.get('size')) == (item.get('mtime'), item.get('size'))
          and not self._row_needs_takeout_update(
            row, fname=path.name, takeout_entries=takeout_entries, unmatched_meta=unmatched_meta
          )
        ):
          return row   # .. a file its handler read as it is now is not read again
      record, unread = handlers.probe(path), None
      if self._unindexed(record, item['type'] == 'directory'):
        return None
      handler = handlers.HANDLERS.get(record.type)
      if handler is not None and handler is not handlers.FolderHandler:
        try:
          record = handler.parse(path)
        except Exception as error:   # .. the walk records what it could not read and goes on
          unread = f'{handler.__name__}: {type(error).__name__}: {error}'
          Warn(f'{path}: {unread}')
      if item['type'] != 'directory':
        if takeout_entries:
          self._apply_takeout_to_media_record(record, path.name, takeout_entries)
        elif unmatched_meta is not None:
          owner_for_rel = self._owner(address, anchor)
          sidecar_rel = self._relative(address, owner_for_rel) if owner_for_rel else path.name
          mod_dt = _modified(item)
          self._apply_takeout_to_unmatched_record(
            record,
            path.name,
            sidecar_rel,
            unmatched_meta,
            sidecar_size=item.get('size'),
            modified_at=mod_dt.isoformat() if mod_dt is not None else None,
            created_at=record.created.isoformat() if record.created is not None else None,
          )
      children, listing = [], None
      if self._folder(record):
        try:
          members = [member for member in sorted(path.iterdir(), key=_display_order)
                     if not self._index_name.fullmatch(member.name)]
        except OSError as error:
          unread, members = f'listing: {type(error).__name__}: {error}', []
          Warn(f'{path}: {unread}')
        file_members = {m.name: m for m in members if not (m.is_dir() and not m.is_symlink())}
        takeout = self._scan_takeout_dir(
          address,
          list(file_members),
          lambda jn, _fm=file_members: read_json_file_bounded(_fm[jn]),
          lambda jn, _fm=file_members: _fm[jn].stat().st_size,
        )
        if takeout is not None:
          self._apply_takeout_to_folder_record(record, takeout)
          members = [
            m for m in members
            if (m.is_dir() and not m.is_symlink()) or m.name not in takeout.matched_sidecar_names
          ]
        held = self._stored_many([self._member_address(address, member.name) for member in members])
        listing = []
        for member in members:
          child = self._member_address(address, member.name)
          is_dir_member = member.is_dir() and not member.is_symlink()
          t_entries = takeout.media_metadata_by_name.get(member.name) if (takeout is not None and not is_dir_member) else None
          u_meta = takeout.unmatched_sidecars.get(member.name) if (takeout is not None and not is_dir_member) else None
          if (row := read(member, child, self.fs.info(child), held.get(child),
                          takeout_entries=t_entries, unmatched_meta=u_meta)) is not None:
            children.append(row)
            listing.append({'path': child, 'type': row['type'], 'ino': row.get('ino')})
        listed = {entry['path'] for entry in listing}
        gone.extend(path for path in self._held_in(address) if path not in listed)
      row = self._row(address, item, record, path, probed_at=now, unread=unread,
                      children=children if listing is not None else None, id=stored and stored[0]['gppu'].get('id'))
      batch[address] = row, listing
      if len(batch) >= BATCH:
        write()
      return row

    top_takeout_entries: Sequence[Mapping[str, Any]] | None = None
    top_unmatched_meta: Mapping[str, Any] | None = None
    if top['type'] != 'directory' and local.parent.is_dir():
      try:
        sib_files = {
          m.name: m for m in local.parent.iterdir()
          if not self._index_name.fullmatch(m.name) and not (m.is_dir() and not m.is_symlink())
        }
      except OSError:
        sib_files = {}
      parent_key = self._parent_key(key) or self._key(local.parent)
      parent_takeout = self._scan_takeout_dir(
        parent_key,
        list(sib_files),
        lambda jn, _sf=sib_files: read_json_file_bounded(_sf[jn]),
        lambda jn, _sf=sib_files: _sf[jn].stat().st_size,
      )
      if parent_takeout is not None:
        top_takeout_entries = parent_takeout.media_metadata_by_name.get(local.name)
        top_unmatched_meta = parent_takeout.unmatched_sidecars.get(local.name)

    with self.run():   # .. the indexes reach their folders whole when the refresh ends, however it ends
      read(local, key, top, self._stored(key),
           takeout_entries=top_takeout_entries, unmatched_meta=top_unmatched_meta)
      write()
      self._total_above(key)

  def _write(self, rows: dict[str, tuple[dict, list[dict] | None]], gone: list[str], anchor: str) -> None:
    """Rows as a refresh read them, each with its listing, put into the indexes that own them; what is gone dropped, with
    what is below it."""
    grouped: dict[str, list[tuple]] = {}
    for key, (metadata, listing) in rows.items():
      owner = self._owner(key, anchor)
      value = json.loads(json.dumps(metadata, default=_metadata_text))
      value['name'] = value['gppu']['path'] = self._relative(key, owner)
      grouped.setdefault(owner, []).append((value['name'], json.dumps(value, default=_metadata_text),
        None if listing is None else json.dumps([{**entry, 'path': self._relative(entry['path'], owner)} for entry in listing])))
    with self.run():
      for key in gone:
        self._forget_indexes(self._path(key))
        self._forget_below(key)
      for owner in sorted(grouped, key=lambda item: len(PurePosixPath(item).parts), reverse=True):
        with self._database(owner, write=True) as database:
          database.executemany(self._upsert, grouped[owner])
      for owner in grouped:
        self._bound(owner)

  def _held_in(self, key: str) -> list[str]:
    """What the index holding a folder holds directly in it, whatever the folder's listing says."""
    owner = self._owner(key)
    if owner is None:
      return []
    here = self._relative(key, owner)
    below = 'path' if here == '.' else f'substr(path, {len(here) + 2})'
    with self._database(owner) as database:
      if database is None:
        return []
      found = database.execute(f"SELECT path FROM gppufs_entries WHERE path <> '.' AND {'' if here == '.' else 'path > :low AND path < :high AND '}"
                               f"instr({below}, '/') = 0", {'low': f'{here}/', 'high': f'{here}0'}).fetchall()
    return [self._absolute(path, owner) for (path,) in found]

  def _total_above(self, scope: str) -> None:
    """The folders above a refreshed entry, as far up as an index lists them, given totals with what it holds now."""
    rows: dict[str, tuple[dict, list[dict] | None]] = {}
    child = key = scope
    while (key := self._parent_key(key)) is not None:
      cached = self._stored(key)
      if cached is None or cached[1] is None:
        break
      metadata, members = cached
      held = self._stored_many(list(dict.fromkeys([*(item['path'] for item in members), child])))
      if child in rows:
        held[child] = rows[child]   # .. the level below as this refresh totalled it, not yet written
      if child not in held:
        break   # .. an ignored file parses to nothing, and leaves the totals above it as they are
      paths = sorted(held, key=lambda item: (held[item][0]['type'] != 'directory', item.casefold()))
      metadata['gppu'].update(json.loads(json.dumps(
        self._totals(metadata['gppu'], [held[path][0] for path in paths]), default=_metadata_text)))
      rows[key] = metadata, [{'path': path, 'type': held[path][0]['type'], 'ino': held[path][0].get('ino')} for path in paths]
      child = key
    if rows:
      self._write(rows, [], scope)

  def _archive_key(self, key: str) -> str:
    name = key.split('::', 1)[0].casefold()
    if name.endswith('.zip'):
      return 'zip://::' + key
    if name.endswith(('.tar.gz', '.tgz', '.tar.bz2', '.tbz2', '.tar.xz', '.txz', '.tar')):
      return 'tar://::' + key
    if name.endswith('.rar'):
      return 'gppu-rar://::' + key
    raise ValueError(f'{key}: unsupported archive')

  def _identifiable(self, key: str) -> bool:
    """Every entry not inside an archive is identified from its listing, nothing fetched: on this host by probe, on
    any other store by probe of its name. An archive's members are identified from the archive's listing
    (`_identify_members`)."""
    return self._archive_parent(key) is None

  def _listed(self, key: str, item: dict) -> handlers.Record:
    """One entry of a store that is not this host's, identified by probe from its name, type and size as listed."""
    name = PurePosixPath(key).name or 'location'
    return _probe_name(name, item['type'] == 'directory', item.get('size'))

  @staticmethod
  def _folder(record: handlers.Record) -> bool:
    return record.type in handlers.FOLDERS

  @staticmethod
  def _span(value: Any) -> TimeSpan | None:
    """A span as a row holds it, [start, end], or as a record holds it."""
    if isinstance(value, TimeSpan) or value is None:
      return value
    return TimeSpan(datetime.fromisoformat(value[0]), datetime.fromisoformat(value[1]))

  def _own_span(self, gppu: dict) -> TimeSpan | None:
    """What a row's own record says of its time: its handler's span, else its name's."""
    return self._span(gppu['record'].get('span')) or handlers.Handler.named(gppu['record']['name'])

  def _totals(self, gppu: dict, children: list[dict] | None) -> dict:
    """A row's files, folders, bytes and span: a file is one file of its size; a folder the sum of what is below it,
    unknown while a child's is, its span its own and its children's together. Either spans its modified time when
    nothing says more."""
    modified = gppu['modified_at'] and datetime.fromisoformat(str(gppu['modified_at']))
    spans = [span for span in (self._own_span(gppu),) if span]
    if gppu['record']['type'] in handlers.IGNORED:
      return {'files': 0, 'folders': 0, 'bytes': 0, 'span': None}   # .. counted as ignored: never counted
    if children is None:
      totals = {'files': 1, 'folders': 0, 'bytes': gppu['size']}
    elif any(child['gppu']['files'] is None for child in children):
      return {'files': None, 'folders': None, 'bytes': None, 'span': None}
    else:
      totals = {'files': sum(child['gppu']['files'] for child in children),
                'folders': sum(child['gppu']['folders'] + (child['gppu']['type'] == 'folder') for child in children),
                'bytes': sum(child['gppu']['bytes'] for child in children)}
      spans += [span for child in children if (span := self._span(child['gppu']['span']))]
    span = TimeSpan(min(s.start for s in spans), max(s.end for s in spans)) if spans else (
      TimeSpan(modified, modified) if modified else None)
    return {**totals, 'span': span}

  def _row(self, key: str, item: dict, record: handlers.Record, path: Path, *, probed_at: datetime | None = None,
           unread: str | None = None, children: list[dict] | None = None, id: str | None = None) -> dict:
    """One entry as gppufs holds it: its native attributes, and under `gppu` its instance's id, the handlers that read it, its
    handler's record and its totals. The id is the one its row was given when first written, a new one for an entry the
    index never held, `uuid_create(0x100A)` as fs.instances makes it. An entry only identified, not parsed, is `probed`
    false, and a folder's totals are then unknown."""
    folder = self._folder(record)
    names = [record.type]
    if not folder and path.name.casefold().endswith(handlers.ARCHIVES):
      names.append('archive')
    gppu = {'id': id or str(uuid_create(0x100A)), 'path': str(path), 'type': 'folder' if folder else 'file',
            'size': 0 if folder else int(record.meta.get('size', 0)), 'modified_at': _modified(item),
            'handlers': names, 'record': vars(record)}
    if unread is not None:
      gppu['unread'] = unread
    gppu = json.loads(json.dumps(gppu, default=_metadata_text))
    if folder and probed_at is None:
      gppu.update(files=None, folders=None, bytes=None, span=None)
    else:
      gppu.update(json.loads(json.dumps(self._totals(gppu, children), default=_metadata_text)))
    gppu.update(is_container=folder or 'archive' in names, probed=probed_at is not None,
                probed_at=probed_at and str(probed_at))
    return {**item, 'name': key, 'gppu': gppu}

  def _store(self, key: str, rows: dict[str, tuple[dict, list | None]], listing: list[dict] | None, *,
             replace_below: bool = False, update_root: bool = False) -> None:
    """Add identified rows the index does not hold yet and record the folder's live child listing."""
    grouped: dict[str, list[tuple]] = {}
    anchor = self._anchor(key, rows[key][0]['type'] == 'directory' if key in rows else listing is not None)
    shared_owner = (
      self._owner(key, anchor)
      if (update_root and key in rows and 'archive' in rows[key][0]['gppu']['handlers'])
      else None
    )
    for child_key, (metadata, members) in rows.items():
      owner = shared_owner if shared_owner is not None else self._owner(child_key, anchor)
      rel = self._relative(child_key, owner)
      value = {**metadata, 'name': rel, 'gppu': {**metadata['gppu'], 'path': rel}}
      value['gppu'].pop('name', None)
      value['gppu'].pop('parent', None)
      grouped.setdefault(owner, []).append((rel, json.dumps(value, default=_metadata_text),
        None if members is None else json.dumps([
          {**entry, 'path': self._relative(entry['path'], owner)} for entry in members])))
    with self.run():
      if replace_below:
        owner = self._owner(key, anchor)
        relative = self._relative(key, owner)
        with self._database(owner, write=True) as database:
          prefix = relative + '/'
          database.execute('DELETE FROM gppufs_entries WHERE substr(path,1,?)=?', (len(prefix), prefix))
      for owner, values in grouped.items():
        with self._database(owner, write=True) as database:
          database.executemany('INSERT INTO gppufs_entries VALUES (?, ?, ?) ON CONFLICT(path) DO NOTHING', values)
      if listing is not None:
        owner = self._owner(key, anchor)
        relative = self._relative(key, owner)
        children_json = json.dumps([{**entry, 'path': self._relative(entry['path'], owner)} for entry in listing])
        with self._database(owner, write=True) as database:
          if update_root and key in rows:
            existing = database.execute("SELECT metadata->>'$.gppu.id' FROM gppufs_entries WHERE path=?", (relative,)).fetchone()
            root_meta = json.loads(json.dumps(rows[key][0], default=_metadata_text))
            root_meta['name'] = relative
            root_meta['gppu']['path'] = relative
            root_meta['gppu'].pop('name', None)
            root_meta['gppu'].pop('parent', None)
            meta_json = _identified(json.dumps(root_meta, default=_metadata_text), existing[0] if existing else None)
            database.execute('UPDATE gppufs_entries SET metadata=?, children=? WHERE path=?',
                             (meta_json, children_json, relative))
          else:
            database.execute('UPDATE gppufs_entries SET children=? WHERE path=?', (children_json, relative))
        grouped.setdefault(owner, [])
      for owner in grouped:
        self._bound(owner)

  @staticmethod
  def _unindexed(record: handlers.Record, directory: bool) -> bool:
    """Whether an entry is left out of the index and of listings: an ignored file. An ignored folder is listed, and a
    recursion does not enter it, as FileIndexer's walk does."""
    return record.type == 'ignored' and not directory

  def _identify_entry(self, key: str) -> tuple[dict, None] | None:
    """Index one entry from its native attributes and matching handlers, without probing, and give what the index holds
    of it; an ignored file is identified and not indexed."""
    path = self._path(key)
    item = self.fs.info(path)
    record = handlers.probe(Path(path)) if isinstance(self.fs, LocalFileSystem) else self._listed(key, item)
    row = self._row(key, item, record, Path(path))
    if self._unindexed(record, item['type'] == 'directory'):
      return self._addressed(key, json.loads(json.dumps(row, default=_metadata_text))), None
    self._store(key, {key: (row, None)}, None)
    return self._stored(key)

  def _misread(self, key: str, entry: dict, stored: tuple[dict, list[dict] | None] | None) -> bool:
    """Whether the index holds an entry on this host under an older handler than probe gives it now: folders are probed
    by path; files previously stored as plain 'file' are re-probed when a specific handler now matches their name."""
    if not isinstance(self.fs, LocalFileSystem) or stored is None:
      return False
    rec_type = (stored[0]['gppu'].get('record') or {}).get('type')
    if entry['type'] == 'directory':
      return rec_type != handlers.probe(Path(self._path(key))).type
    if rec_type in (None, '', 'file'):
      parts = PurePosixPath(key).parts
      return handlers.probe_name(parts[-1], False, entry.get('size'), parent_parts=parts[:-1]).type not in ('file', 'ignored')
    return False

  def _forget(self, key: str) -> None:
    """Drop one stored entry so it is identified again on this listing."""
    owner = self._owner(key)
    if owner is None:
      return
    with self._database(owner, write=True) as database:
      database.execute('DELETE FROM gppufs_entries WHERE path=?', (self._relative(key, owner),))

  def _reconcile(self, key: str, children: list[dict]) -> list[dict]:
    """List the folder live: identify entries the index has not seen, drop entries that are gone."""
    known = {child['path']: child for child in children}
    rows: dict[str, tuple[dict, list | None]] = {}
    listing: list[dict] = []
    local = isinstance(self.fs, LocalFileSystem)
    held = self._stored_many(list(known))
    raw_entries = [
      entry for entry in self.fs.ls(self._path(key), detail=True)
      if not self._index_name.fullmatch(PurePosixPath(entry['name'].rstrip('/')).name)
    ]
    file_entries_by_name: dict[str, dict] = {}
    for entry in raw_entries:
      if entry.get('type') != 'directory':
        ename = PurePosixPath(entry['name'].rstrip('/')).name
        file_entries_by_name[ename] = entry
    takeout = self._scan_takeout_dir(
      key,
      list(file_entries_by_name),
      lambda jn, _fe=file_entries_by_name: self._read_takeout_json_from_fs(self.fs, _fe[jn]['name'].rstrip('/')),
      lambda jn, _fe=file_entries_by_name: _fe[jn].get('size'),
    )
    folder_row: dict | None = None
    folder_changed = False
    if takeout is not None and (takeout.folder_album_metadata or takeout.folder_collection_metadata):
      folder_stored = self._stored(key)
      if folder_stored is not None:
        folder_row, folder_changed = self._attach_takeout_to_folder_row(folder_stored[0], takeout)
    owner_for_rel = self._owner(key) or self._anchor(key, True)
    for entry in raw_entries:
      name = entry['name'].rstrip('/')
      ename = PurePosixPath(name).name
      child_key = self._key(name)
      stored = held.get(child_key)
      is_dir_entry = entry.get('type') == 'directory'
      if not is_dir_entry and takeout is not None and ename in takeout.matched_sidecar_names:
        if stored is not None or child_key in known:
          self._forget(child_key)   # .. matched Takeout sidecar absorbed into target media/folder
        continue
      if stored is not None and stored[0]['type'] != 'directory' and (
        'ignored' in stored[0]['gppu']['handlers'] or handlers.is_ignored_file(ename)
      ):
        self._forget(child_key)   # .. an ignored file an earlier listing indexed
        continue
      t_entries = takeout.media_metadata_by_name.get(ename) if (takeout is not None and not is_dir_entry) else None
      u_meta = takeout.unmatched_sidecars.get(ename) if (takeout is not None and not is_dir_entry) else None
      if child_key in known and self._misread(child_key, entry, stored):
        self._forget(child_key)   # .. the stored row predates the folder's handler; an insert alone would keep it
      elif child_key in known:
        if stored is not None and self._row_needs_takeout_update(
          stored[0], fname=ename, takeout_entries=t_entries, unmatched_meta=u_meta
        ):
          self._forget(child_key)
          if t_entries and not is_dir_entry:
            updated_row = self._update_stored_media_row_with_takeout(stored[0], ename, t_entries)
            rows[child_key] = updated_row, None
            listing.append(known[child_key])
            continue
        else:
          listing.append(known[child_key])
          continue
      if local:
        item = self.fs.info(name)  # .. A directory scan reports no inode on Windows; rename recovery needs it.
        record = handlers.probe(Path(self._path(child_key)))
      else:
        item = entry            # .. a store that lists enough said it all once; asking again is a call per entry
        record = self._listed(child_key, item)
      if self._unindexed(record, item['type'] == 'directory'):
        continue
      if not is_dir_entry:
        if t_entries:
          self._apply_takeout_to_media_record(record, ename, t_entries)
        elif u_meta is not None:
          sidecar_rel = self._relative(child_key, owner_for_rel) if owner_for_rel else ename
          mod_dt = _modified(item)
          self._apply_takeout_to_unmatched_record(
            record,
            ename,
            sidecar_rel,
            u_meta,
            sidecar_size=item.get('size'),
            modified_at=mod_dt.isoformat() if mod_dt is not None else None,
            created_at=record.created.isoformat() if record.created is not None else None,
          )
      rows[child_key] = self._row(child_key, item, record, Path(self._path(child_key)),
                                  id=stored and stored[0]['gppu'].get('id')), None
      listing.append({'path': child_key, 'type': item['type'], 'ino': item.get('ino')})
    listing.sort(key=lambda entry: (entry['type'] != 'directory', entry['path'].casefold()))
    if rows or listing != children or folder_changed:
      if folder_changed and folder_row is not None:
        rows[key] = folder_row, None
      self._store(key, rows, listing, update_root=folder_changed)
    self._drop_gone(key, listing)
    return listing

  def _drop_gone(self, key: str, listing: list[dict]) -> None:
    """What the index holds directly in the folder at key and its live listing no longer finds, dropped with what is below
    it, as a walk drops it: a file deleted is gone from the index, and from the catalog it is loaded into. The index is
    written only when it holds something to drop."""
    owner = self._owner(key)
    if owner is None:
      return
    here = self._relative(key, owner)
    prefix = '' if here == '.' else here + '/'
    now = {self._relative(entry['path'], owner) for entry in listing}
    with self._database(owner) as database:
      if database is None:
        return
      held = [path for (path,) in database.execute(
        "SELECT DISTINCT CASE WHEN instr(substr(path, ?), '/') = 0 THEN path "
        "ELSE ? || substr(substr(path, ?), 1, instr(substr(path, ?), '/') - 1) END "
        "FROM gppufs_entries WHERE path != '.' AND substr(path, 1, ?) = ?",
        (len(prefix) + 1, prefix, len(prefix) + 1, len(prefix) + 1, len(prefix), prefix)).fetchall()]
    if gone := [path for path in held if path not in now]:
      with self._database(owner, write=True) as database:
        database.executemany('DELETE FROM gppufs_entries WHERE path=? OR substr(path, 1, ?)=?',
                             [(path, len(path) + 1, path + '/') for path in gone])

  async def _info(self, path: str | Path, refresh: bool = False, **kwargs) -> dict:
    """Return one native entry with its handler metadata.

    fsspec's ``info``; inside an event loop ``await fs._info(path)``. Either way it is read off the event loop.
    A physical entry the index has not seen is identified by probe, nothing read;
    ``refresh=True`` parses it. A folder's totals come from the last refresh of that folder.
    """
    return await asyncio.to_thread(self._entry, path, refresh)

  def stored(self, path: str | Path) -> tuple[dict, list[dict] | None] | None:
    """What the index holds of path, its metadata and the listing of what is in it, touching no filesystem; None when it holds
    nothing. The listing is None until the folder was listed."""
    with self._lock:
      return self._stored(self._key(path))

  def stats(self, path: str | Path, apart: Sequence[str] = ()) -> dict[str, Any]:
    """What is below path, aggregated in the indexes and touching no filesystem: its folders and files, the files' bytes, the
    first and the last modified time among them, when the latest entry was probed, its notes (.md) and its sessions (what the
    session handler read). An ignored entry is not counted, as a row's totals do not count it. The indexes below it count with
    it, but for the folders apart names, such as the locations below it the catalog knows, each holding its own; an index
    above it gives only what is below it."""
    with self._lock:
      key = self._key(path)
      owner = self._owner(key)
      folders, files, size, first, last, seen, notes, sessions = (
        [0, 0, 0, None, None, None, 0, 0] if owner is None else
        self._aggregated(owner, {self._key(f) for f in apart}, None if owner == key else key))
    return dict(folders=folders, files=files, bytes=size, notes=notes, sessions=sessions,
                first=None if first is None else datetime.fromtimestamp(first, timezone.utc).astimezone(),
                last=None if last is None else datetime.fromtimestamp(last, timezone.utc).astimezone(),
                seen=None if seen is None else datetime.fromisoformat(seen))

  def external_data(self, path: str | Path, *, kind: str | None = None,
                    apart: Sequence[str] = ()) -> list[dict[str, Any]]:
    """Every file below path whose handler flagged `record.data.external_data.candidate`, read from the SQLite
    indexes without touching the filesystem."""
    with self._lock:
      key = self._key(path)
      owner = self._owner(key)
      if owner is None:
        return []
      return self._external_data_below(owner, {self._key(f) for f in apart},
                                       None if owner == key else key, kind=kind)

  def _external_data_below(self, owner: str, apart: set[str], key: str | None = None,
                           *, kind: str | None = None) -> list[dict[str, Any]]:
    here = '.' if key is None else self._relative(key, owner)
    where = "path<>'.'" if here == '.' else 'path > :low AND path < :high'
    query = (f"SELECT path, metadata FROM gppufs_entries WHERE {where}"
             " AND json_extract(metadata, '$.gppu.record.data.external_data.candidate') = 1")
    params: dict[str, Any] = {'low': f'{here}/', 'high': f'{here}0'}
    if kind is not None:
      query += " AND json_extract(metadata, '$.gppu.record.data.external_data.kind') = :kind"
      params['kind'] = kind
    found: list[dict[str, Any]] = []
    with self._database(owner) as database:
      if database is None:
        return []
      for rel_path, raw in database.execute(query, params).fetchall():
        found.append(self._addressed(self._absolute(rel_path, owner), json.loads(raw)))
      nested = [self._absolute(path, owner) for (path,) in database.execute(self._nested).fetchall()]
    for folder in nested:
      if folder in apart or (key is not None and (folder == key or not self._within(folder, key))):
        continue
      found.extend(self._external_data_below(folder, apart, kind=kind))
    return found

  def spans(self, path: str | Path | None, depth: int) -> dict[str, TimeSpan]:
    """The span of the files below a folder, from the first to the last modified time, for each path below it that its first
    depth names give: aggregated in the folder's index, touching no filesystem, what the things of a partitioned folder span
    when depth is where its things are. The indexes split off below the folder are not asked."""
    with self._lock:
      key = self._key(path)
      owner = self._owner(key)
      if owner is None:
        return {}
      here = self._relative(key, owner)
      with self._database(owner) as database:
        if database is None:
          return {}
        rows = database.execute(self._spanned(here, depth), {'low': f'{here}/', 'high': f'{here}0'}).fetchall()
    return {prefix: TimeSpan(datetime.fromtimestamp(first).astimezone(), datetime.fromtimestamp(last).astimezone())
            for prefix, first, last in rows}

  @staticmethod
  def _spanned(here: str, depth: int) -> str:
    """The aggregate spans() asks: each file's path below here cut after its depth-th name, and the first and the last
    modified time of the files under each cut; a path range below here, so the index's key is used."""
    below = 'path' if here == '.' else f'substr(path, {len(here) + 2})'
    end = '0'
    for _ in range(depth):
      end = f"({end} + instr(substr({below} || '/', {end} + 1), '/'))"
    return f'''SELECT prefix, min(mtime), max(mtime) FROM (SELECT substr({below}, 1, {end} - 1) AS prefix,
        unixepoch(metadata->>'$.gppu.modified_at', 'subsec') AS mtime FROM gppufs_entries
        WHERE {'' if here == '.' else 'path > :low AND path < :high AND '}metadata->>'$.gppu.type' = 'file'
          AND coalesce(metadata->>'$.gppu.record.type', '') NOT IN ({", ".join(f"'{s}'" for s in handlers.IGNORED)}))
      WHERE mtime IS NOT NULL GROUP BY prefix'''

  def _aggregated(self, owner: str, apart: set[str], key: str | None = None) -> list:
    """What is below key, owner's own folder unless given, aggregated in owner's index, with what the indexes of the folders
    below it hold, but for those apart."""
    here = '.' if key is None else self._relative(key, owner)
    aggregate = self._aggregate if here == '.' else self._aggregate.replace(
      "FROM gppufs_entries WHERE path<>'.'", 'FROM gppufs_entries WHERE path > :low AND path < :high')
    with self._database(owner) as database:
      if database is None:
        return [0, 0, 0, None, None, None, 0, 0]
      held = list(database.execute(aggregate, {'low': f'{here}/', 'high': f'{here}0'}).fetchone())
      nested = [self._absolute(path, owner) for (path,) in database.execute(self._nested).fetchall()]
    for folder in nested:
      if folder in apart or (key is not None and (folder == key or not self._within(folder, key))):
        continue
      below = self._aggregated(folder, apart)
      below[0] += 1   # .. the folder itself, whose row is its own index's root
      for i, combined in ((0, sum), (1, sum), (2, sum), (3, min), (4, max), (5, max), (6, sum), (7, sum)):
        held[i] = combined(value for value in (held[i], below[i]) if value is not None) if any(
          value is not None for value in (held[i], below[i])) else None
    return held

  def _entry(self, path: str | Path, refresh: bool = False, *, _enrich: bool = True) -> dict:
    """``info`` on the calling thread: what ``_info`` runs off the event loop, and what gppufs calls inside itself, never
    ``info``, whose wrapper waits on fsspec's loop."""
    if (address := self._catalogued(path)) is not None:
      return self._from_catalog(self.catalog.info(address))
    with self._lock:
      key = self._key(path)
      cached = None if refresh else self._stored(key)
      if refresh and isinstance(self.fs, LocalFileSystem) and (held := self._stored(key)) is not None:
        row = held[0]
        if row['type'] != 'directory' and row['gppu']['probed'] and os.path.isfile(self._path(key)):
          stat = os.stat(self._path(key), follow_symlinks=False)
          if (row.get('mtime'), row.get('size')) == (stat.st_mtime, stat.st_size):
            return self._enrich_local_row(row) if _enrich else row   # .. its handler read it as it is now
      if cached is None and (owner := self._owner(key)) is not None:
        above, parent_key = [], key   # .. the folders from the index's own down to the entry's, where a rename is found
        while (parent_key := self._parent_key(parent_key)) is not None and self._within(parent_key, owner):
          above.append(parent_key)
        for parent_key in reversed(above):
          listing = self._stored(parent_key)
          if listing is not None and listing[1] is not None and self.fs.isdir(self._path(parent_key)):
            self._folder_renames(parent_key, listing[1])
        if not refresh:
          cached = self._stored(key)
      if cached is None and not refresh and self._identifiable(key):
        cached = self._identify_entry(key)
      elif cached is None and not refresh:
        self._identify_inside(key)   # .. a member is known from its archives' listings
        cached = self._stored(key)
      if cached is None and refresh:
        self._live(key)
        cached = self._stored(key)
        if cached is None and self._identifiable(key):
          cached = self._identify_entry(key)   # .. an ignored file: nothing is parsed or indexed of it, it is what probe says
      if cached is None:
        raise FileNotFoundError(key)
      return self._enrich_local_row(cached[0]) if _enrich else cached[0]

  async def _ls(self, path: str | Path, detail: bool = True,
                recurse: bool = False, refresh: bool = False, live: bool = True, **kwargs) -> list:
    """List entries, optionally descending, from the live folder and the colocated SQLite index.

    fsspec's ``ls``; inside an event loop ``await fs._ls(path)``. Either way it is read off the event loop.
    Every entry the listing finds is identified, nothing read. Entries already
    indexed keep their indexed metadata. ``refresh=True`` parses the folder and
    everything below it. An archive is opened only when it is listed itself;
    its members are identified from its listing, and refreshing the archive
    parses them one at a time. A recursion enters an archive whose listing the
    index holds, and opens none.
    """
    return await asyncio.to_thread(self._listing, path, detail, recurse, refresh, live)

  def _listing(self, path: str | Path, detail: bool = True,
               recurse: bool = False, refresh: bool = False, live: bool = True, *, _enrich: bool = True) -> list:
    """``ls`` on the calling thread: what ``_ls`` runs off the event loop, and what gppufs calls inside itself, never ``ls``.

    ``live`` reads the folder and reconciles the index with it. ``live=False`` answers from the
    index alone and touches no filesystem, so what was indexed is listed wherever this runs, and
    a folder the index has never seen lists nothing.
    """
    if (address := self._catalogued(path)) is not None:
      if recurse:
        found = list(self.catalog.find(address, withdirs=True, detail=True).values())
        if found and found[0]['type'] == 'directory':
          top_name = self._from_catalog(found[0])['name'].rstrip('/')
          if found[0]['name'] == '' or top_name.casefold() == address.rstrip('/').casefold():
            found = found[1:]
        rows = found
      else:
        rows = self.catalog.ls(address, detail=True)
      return [self._from_catalog(row) if detail else self._from_catalog(row)['name'] for row in rows]
    with self._lock:
      key = self._key(path)
      if recurse and live and not refresh and self._walkable(key):
        below = dict(self._walking(key))
        def flat(folder: str) -> Iterator[dict]:   # .. each entry, then what is in it
          for row in below[folder]:
            yield row
            if row['name'] in below:
              yield from flat(row['name'])
        rows = list(flat(key))
        if detail and _enrich:
          rows = self._enrich_local_rows(rows)
        return rows if detail else [row['name'] for row in rows]
      if live:
        metadata = self._entry(path, refresh=refresh, _enrich=False)
        if metadata['type'] != 'directory' and 'archive' in metadata['gppu']['handlers']:
          if key.casefold().endswith('.rar'):
            if refresh or self._stored(key)[1] is None:
              self._identify_members(key, replace=refresh)
          elif refresh:
            self._live(key, container=True)
          elif self._stored(key)[1] is None:
            self._identify_members(key)
      cached = self._stored(key)
      if cached is None:
        if not live:
          return []                                   # .. the index has never seen it
        raise FileNotFoundError(key)
      current, children = cached
      archive = 'archive' in current['gppu']['handlers']
      if current['type'] != 'directory' and not archive:
        if detail:
          return [self._enrich_local_row(current) if _enrich else current]
        return [current['name']]
      if not live:
        children = children or []                   # .. the index alone; the folder is not read
      elif not archive and self._identifiable(key):
        if children is not None and self._folder_renames(key, children):
          current, children = self._stored(key)
        children = self._reconcile(key, children or [])
      elif children is None:
        self._identify_inside(key)   # .. a folder in an archive is known from its archives' listings
        current, children = self._stored(key)
      elif not archive and self._folder_renames(key, children):
        current, children = self._stored(key)
      result = []
      held = self._stored_many([child['path'] for child in children])
      for child in children:
        cached = held.get(child['path'])
        if cached is None:
          continue
        row = cached[0]
        if recurse and (row['gppu']['type'] == 'folder' or (row['gppu']['is_container'] and cached[1] is not None)):
          # region - recursion
          # .. a recursion enters folders, and an archive only when the index holds its listing: it never opens one
          # .. a refresh here read everything below already: the folders below are listed from what it wrote, not read again
          # endregion
          below = self._listing(row['name'], recurse=True, live=live and not refresh, _enrich=False)
          result.append(self._stored(child['path'])[0])   # .. the folder as reading it left it
          result.extend(below)
        else:
          result.append(row)
      if detail and _enrich:
        result = self._enrich_local_rows(result)
      return result if detail else [row['name'] for row in result]

  def _walkable(self, key: str) -> bool:
    """Whether a recursive listing of key is one walk of this host's disk: a folder outside any archive, its index the file
    gppufs keeps and no other."""
    return (isinstance(self.fs, LocalFileSystem) and not _remote(key)
            and self._archive_parent(key) is None and os.path.isdir(self._path(key)))

  async def _walk(self, path: str | Path, maxdepth: int | None = None, topdown: bool = True, on_error: str = 'omit',
                  **kwargs) -> AsyncIterator[tuple]:
    """fsspec's walk: each folder below path with its folders and its files, the folder before what is in its folders,
    ``async for folder, folders, files in fs._walk(path, detail=True)``. It means what fsspec's walk of what ``ls`` gives
    means: every folder is entered, an ignored one too, an archive is a file, the folders a caller leaves in ``folders``
    are the ones entered, and a folder that cannot be read is given empty unless on_error says otherwise. gppufs's own
    recursion is ``ls(path, recurse=True)``. The disk is read off the event loop, a folder at a time. On this host's disk
    it is one walk, one query of the index for everything below and one write of what changed (`_walking`); anywhere
    else, to a depth or from the bottom up, it is fsspec's walk of what ``ls`` gives."""
    key = None if self._catalogued(path) is not None else self._key(path)
    if key is None or maxdepth is not None or not topdown or not await asyncio.to_thread(self._walkable, key):
      async for found in super()._walk(path, maxdepth, topdown, on_error, **kwargs):
        yield found
      return
    detail, folders = kwargs.get('detail', False), self._walking(key, on_error or 'omit')   # .. fsspec omits for any other value

    def step(kept: list[str] | None) -> tuple[str, list[dict]] | None:   # .. the next folder, given those kept of the last
      try:
        return folders.send(kept)
      except StopIteration:
        return None
    kept = None
    while (found := await asyncio.to_thread(step, kept)) is not None:
      folder, rows = found
      below = {PurePosixPath(row['name']).name: row for row in rows if row['type'] == 'directory'}
      files = {PurePosixPath(row['name']).name: row for row in rows if row['type'] != 'directory'}
      below = below if detail else list(below)
      yield folder, below, files if detail else list(files)
      kept = list(below)   # .. as the caller left them

  @staticmethod
  def _folders(top: str, rows: list[dict]) -> Iterator[tuple[str, list[dict]]]:
    """A recursive listing of top given a folder at a time, as `_walking` gives it: top with its entries, then each folder
    the listing entered."""
    held: dict[str, list[dict]] = {}
    for row in rows:
      held.setdefault(row['gppu']['parent'], []).append(row)
    def below(folder: str) -> Iterator[tuple[str, list[dict]]]:
      yield folder, held.get(folder, [])
      for row in held.get(folder, ()):
        if row['gppu']['type'] == 'folder' or row['name'] in held:
          yield from below(row['name'])
    return below(top)

  def _walking(self, key: str, on_error: str | Callable | None = None) -> Generator[tuple[str, list[dict]], list[str] | None]:
    """Each folder at and below key with its entries, the folder before what is in its folders. An entry the index holds
    with the time and size the disk gives it now is given as the index holds it; a new or changed one is identified by
    probe, nothing read. Without on_error it is gppufs's recursion, ``ls(recurse=True)``'s: a folder is entered when it is
    one, an archive when the index holds its listing. With it, fsspec's walk: every directory is entered and no archive,
    the names sent back for a folder are the folders below it entered, in their order, and a folder that cannot be read is
    given empty, passed to on_error or raised, as on_error says. A folder holding an index of its own is walked with that
    index. What changed is written when the walk ends, however it ends."""
    with self._lock:
      self._entry(key, _enrich=False)   # .. the folder itself, identified once
      owner = self._owner(key)
      here = self._relative(key, owner)
      relative = lambda child: self._relative(child, owner)

      def held() -> dict[str, tuple[str, str | None]]:
        with self._database(owner) as database:
          found = [] if database is None else database.execute(
            "SELECT path, metadata, children FROM gppufs_entries WHERE ? = '.' OR path = ? OR substr(path, 1, ?) = ?",
            (here, here, len(here) + 1, here + '/')).fetchall()
        return {self._absolute(path, owner): (metadata, children) for path, metadata, children in found}
      stored = held()
    values, children, gone, folder_updates = [], [], [], []
    seen_folder_rows: dict[str, dict] = {}

    def read(folder: str) -> list[tuple[str, dict]] | None:
      """A folder's entries as the index holds them, sorted; None when it holds an index of its own."""
      nonlocal stored
      rows = []
      dir_entries: list[os.DirEntry] = []
      with os.scandir(self._path(folder)) as entries:
        for entry in entries:
          if self._index_name.fullmatch(entry.name):
            if folder != owner and not self._kept_in_cache(owner):
              return None   # .. a folder holding an index of its own; one opened without a cache keeps one index
            continue
          dir_entries.append(entry)
      file_entries_by_name = {e.name: e for e in dir_entries if not e.is_dir(follow_symlinks=False)}
      takeout = self._scan_takeout_dir(
        folder,
        list(file_entries_by_name),
        lambda jn, _fe=file_entries_by_name: read_json_file_bounded(_fe[jn].path),
        lambda jn, _fe=file_entries_by_name: _fe[jn].stat(follow_symlinks=False).st_size,
      )
      if takeout is not None and (takeout.folder_album_metadata or takeout.folder_collection_metadata):
        folder_entry = stored.get(folder)
        base_folder_row = json.loads(folder_entry[0]) if folder_entry is not None else seen_folder_rows.get(folder)
        if base_folder_row is not None:
          f_row, f_changed = self._attach_takeout_to_folder_row(base_folder_row, takeout)
          if f_changed:
            rel_folder = relative(folder)
            f_row['name'] = rel_folder
            f_row['gppu']['path'] = rel_folder
            f_row['gppu'].pop('name', None)
            f_row['gppu'].pop('parent', None)
            f_json = json.dumps(f_row, default=_metadata_text)
            folder_updates.append((f_json, rel_folder))
            if folder_entry is not None:
              stored[folder] = (f_json, folder_entry[1])
            seen_folder_rows[folder] = f_row
      for entry in dir_entries:
        is_dir_entry = entry.is_dir(follow_symlinks=False)
        child = posixpath.join(folder, entry.name)
        if not is_dir_entry and takeout is not None and entry.name in takeout.matched_sidecar_names:
          if child in stored:
            gone.append(child)
          continue
        stat = entry.stat(follow_symlinks=False)
        if child in stored:
          row = json.loads(stored[child][0])
        elif is_dir_entry and (own := self._stored(child)) is not None:
          row = own[0]   # .. a folder whose row is in the index it holds of its own
        else:
          row = None
        t_entries = takeout.media_metadata_by_name.get(entry.name) if (takeout is not None and not is_dir_entry) else None
        u_meta = takeout.unmatched_sidecars.get(entry.name) if (takeout is not None and not is_dir_entry) else None
        stat_changed = row is None or (row['type'] != 'directory' and (row.get('mtime'), row.get('size')) != (stat.st_mtime, stat.st_size))
        takeout_changed = (
          not stat_changed
          and not is_dir_entry
          and row is not None
          and self._row_needs_takeout_update(row, fname=entry.name, takeout_entries=t_entries, unmatched_meta=u_meta)
        )
        if takeout_changed and t_entries:
          row = self._update_stored_media_row_with_takeout(row, entry.name, t_entries)
          values.append((relative(child), json.dumps({**row, 'name': relative(child), 'gppu': {**row['gppu'], 'path': relative(child)}})))
        elif stat_changed or takeout_changed:
          path = self._path(child)
          item = self.fs.info(path)
          record = handlers.probe(Path(path))
          if self._unindexed(record, item['type'] == 'directory'):
            continue
          if not is_dir_entry:
            if t_entries:
              self._apply_takeout_to_media_record(record, entry.name, t_entries)
            elif u_meta is not None:
              mod_dt = _modified(item)
              self._apply_takeout_to_unmatched_record(
                record,
                entry.name,
                relative(child),
                u_meta,
                sidecar_size=item.get('size'),
                modified_at=mod_dt.isoformat() if mod_dt is not None else None,
                created_at=record.created.isoformat() if record.created is not None else None,
              )
          row = json.loads(json.dumps(self._row(child, item, record, Path(path), id=row and row['gppu'].get('id')),
                                      default=_metadata_text))
          values.append((relative(child), json.dumps({**row, 'name': relative(child), 'gppu': {**row['gppu'], 'path': relative(child)}})))
        if is_dir_entry:
          seen_folder_rows[child] = row
        rows.append((child, row))
      rows.sort(key=lambda pair: (pair[1]['type'] != 'directory', pair[0].casefold()))
      listing = [{'path': child, 'type': row['type'], 'ino': row.get('ino')} for child, row in rows]
      before = stored.get(folder, (None, None))[1]
      before = None if before is None else [{**entry, 'path': self._absolute(entry['path'], owner)} for entry in json.loads(before)]
      now = {entry['path'] for entry in listing}
      if (any(entry['type'] == 'directory' and entry['path'] not in now for entry in before or ())
          and any(entry['type'] == 'directory' and entry['path'] not in stored for entry in listing)
          and self._folder_renames(folder, before)):
        stored = held()   # .. a folder renamed: its rows carried over by its inode, and the folder read again
        return read(folder)
      if before != listing:
        children.append((json.dumps([{**entry, 'path': relative(entry['path'])} for entry in listing]), relative(folder)))
      gone.extend(entry['path'] for entry in before or () if entry['path'] not in now)
      return rows

    def readable(folder: str) -> list[tuple[str, dict]] | None:
      """read(folder); in fsspec's walk a folder that cannot be read is empty, unless on_error says to raise."""
      try:
        return read(folder)
      except OSError as error:
        if on_error in (None, 'raise'):
          raise
        if callable(on_error):
          on_error(error)
        return []

    def below_rows(folder: str, rows: list[tuple[str, dict]]) -> Generator[tuple[str, list[dict]], list[str] | None]:
      kept = yield folder, [self._addressed(child, row) for child, row in rows]
      if kept is not None:   # .. fsspec's walk enters the folders its caller kept, in the caller's order
        named = {PurePosixPath(child).name: (child, row) for child, row in rows}
        rows = [named[name] for name in kept if name in named]
      for child, row in rows:
        if (row['gppu']['type'] == 'folder') if on_error is None else (row['type'] == 'directory'):
          if (inside := readable(child)) is None:
            yield from self._walking(child, on_error)   # .. a folder with an index of its own
            continue
          yield from below_rows(child, inside)
        elif on_error is None and row['gppu']['is_container'] and child in stored and stored[child][1] is not None:
          yield from self._folders(child, self._listing(child, recurse=True))

    try:
      yield from below_rows(key, readable(key))
    finally:
      if values or children or gone or folder_updates:
        with self._lock, self.run():
          with self._database(owner, write=True) as database:
            if values:
              database.executemany(self._upsert, [(path, metadata, None) for path, metadata in values])
            if folder_updates:
              database.executemany('UPDATE gppufs_entries SET metadata=? WHERE path=?', folder_updates)
            if children:
              database.executemany('UPDATE gppufs_entries SET children=? WHERE path=?', children)
            if gone:
              database.executemany('DELETE FROM gppufs_entries WHERE path=? OR substr(path, 1, ?)=?',
                                   [(relative(child), len(relative(child)) + 1, relative(child) + '/') for child in gone])
          self._bound(owner)

  def cp_file(self, path1: str | Path, path2: str | Path, **kwargs: Any) -> None:
    """Copy one entry's bytes inside this location. The copy is a new thing and is identified as one."""
    with self._lock:
      source, destination = self._key(path1), self._key(path2)
      self.fs.cp_file(self._path(source), self._path(destination), **kwargs)
      self._forget(destination)

  def rm_file(self, path: str | Path) -> None:
    """Remove one entry, and forget what was stored of it."""
    with self._lock:
      key = self._key(path)
      self.fs.rm_file(self._path(key))
      self._forget(key)

  def mv(self, path1: str | Path, path2: str | Path, recursive: bool = False,
         maxdepth: int | None = None, **kwargs: Any) -> None:
    """Move an entry, and move what is held of it with it.

    Alex's reason for a file manager on this filesystem: a folder moved between two indexed places
    keeps its index. So the bytes are renamed where the base filesystem can rename them — one
    operation for a folder of a million files, rather than a copy and a delete — and the rows under
    the old address are rewritten to the new one rather than dropped and read again.

    fsspec's own `mv` is a copy followed by a delete, which for a folder of that size is neither.
    """
    with self._lock:
      source, destination = self._key(path1), self._key(path2)
      if source == destination:
        return
      owner = self._owner(source)
      self._let_go(source)
      self.fs.mv(self._path(source), self._path(destination), recursive=recursive,
                 maxdepth=maxdepth, **kwargs)
      self._moved_indexes(source, destination)
      if owner is not None and not self._within(owner, source) and owner == self._owner(destination):
        self._move_rows(source, destination)   # .. one index holds both places: its rows are rewritten, not read again
      else:
        self._forget_below(source)   # .. the index moved with the folder, or another index holds where it went

  def _moved_indexes(self, source: str, destination: str) -> None:
    """What this process knows of the indexes at and below a folder that moved, dropped at both places: the indexes went
    with the folder, and the next lookup finds them where they are now."""
    for folder in (source, destination):
      self._forget_indexes(self._path(folder))
      for held in [held for held in self._memory if self._within(held, folder)]:
        self._memory.pop(held).close()
        self._tabled.discard(held)
      for known in [known for known in self._cache_held if self._within(known, folder)]:
        del self._cache_held[known]

  def _forget_below(self, key: str) -> None:
    """Forget the stored rows at and under one key, and the listing of the folder it was in."""
    owner = self._owner(key)
    if owner is None:
      return
    with self._database(owner, write=True) as database:
      if database is None:
        return
      here = self._relative(key, owner)
      database.execute('DELETE FROM gppufs_entries WHERE path=? OR substr(path,1,?)=?',
                       (here, len(here) + 1, here + '/'))
      parent = self._parent_key(key)
      if parent is not None:
        database.execute('UPDATE gppufs_entries SET children=NULL WHERE path=?',
                         (self._relative(parent, owner),))

  def preserve(self, path: str | Path, folder: str | Path) -> Path | None:
    """Put the index of the folder at path in `folder` with its provenance in the name, and leave the folder clean.

    Alex, 2026-09-17: an index that makes a folder unclean or unsynced — a repository's working tree, a
    library that will not sync a database — is preserved as a file in the lake rather than left where it
    is, and there it is a record, indexed as a file, not opened. The walk still writes one while it
    works; this is what happens at the end of the walk.

    Where the lake is is the caller's: this library knows what the file is, not where his lake keeps it.
    """
    if not isinstance(self.fs, LocalFileSystem):
      return None
    key = self._key(path)
    with self._lock:
      self._let_go(key)
    index = self._existing_index(key)
    if index is None:
      return None
    here = Path(index)
    kept = Path(folder) / f'{datetime.now().strftime("%y%m%d")} {socket.gethostname().casefold()} {here.name.lstrip(".")}'
    kept.parent.mkdir(parents=True, exist_ok=True)
    kept.write_bytes(here.read_bytes())
    if kept.read_bytes() != here.read_bytes():                 # .. compared by content, never by checksum
      raise OSError(f'{kept}: the preserved copy does not match {here}')
    here.unlink()
    with self._lock:
      if (held := self._memory.pop(key, None)) is not None:
        held.close()
      self._tabled.discard(key)
      self._forget_indexes(key)
    return kept

  def _move_rows(self, source: str, destination: str) -> None:
    """Rewrite every stored row at and under `source` to sit under `destination`, in the one index that holds both."""
    owner = self._owner(destination)
    with self._database(owner, write=True) as database:
      if database is None:
        return
      here, there = self._relative(source, owner), self._relative(destination, owner)
      for path, metadata, children in database.execute(
          'SELECT path, metadata, children FROM gppufs_entries').fetchall():
        if path != here and not path.startswith(here + '/'):
          continue
        moved = there + path[len(here):]
        value = json.loads(metadata)
        value['name'] = moved
        value['gppu']['path'] = moved
        listing = children if children is None else json.dumps([
          {**child, 'path': there + child['path'][len(here):]
           if child['path'] == here or child['path'].startswith(here + '/') else child['path']}
          for child in json.loads(children)])
        database.execute('DELETE FROM gppufs_entries WHERE path=?', (path,))
        database.execute('INSERT INTO gppufs_entries VALUES (?, ?, ?) '
          'ON CONFLICT(path) DO UPDATE SET metadata=excluded.metadata, children=excluded.children',
          (moved, json.dumps(value), listing))
      parent = self._parent_key(destination)
      if parent is not None:
        database.execute('UPDATE gppufs_entries SET children=NULL WHERE path=?',
                         (self._relative(parent, owner),))

  def mkdir(self, path: str | Path, create_parents: bool = True, **kwargs: Any) -> None:
    self.fs.mkdir(self._key(path), create_parents=create_parents, **kwargs)

  def makedirs(self, path: str | Path, exist_ok: bool = False) -> None:
    self.fs.makedirs(self._key(path), exist_ok=exist_ok)

  def rmdir(self, path: str | Path) -> None:
    with self._lock:
      key = self._key(path)
      self.fs.rmdir(key)
      self._forget(key)

  def created(self, path: str | Path) -> datetime:
    return self.fs.created(self._key(path))

  def modified(self, path: str | Path) -> datetime:
    return self.fs.modified(self._key(path))

  def _open(self, path: str | Path, mode: str = 'rb', **kwargs) -> BinaryIO:
    """The bytes of one entry: a physical file through the base filesystem, a member through its archive.

    fsspec builds `cat_file`, `open`, `head`, `tail`, `get_file`, `pipe_file` and `read_text` on this
    one call, and its own default reads through `cat_file`, which reads through `_open` — so a
    filesystem that leaves `_open` alone recurses until the stack ends.

    Bytes are the base filesystem's, and the index is not touched: a write changes the file, and what
    was identified stands until the folder is read again with `refresh=True`, exactly as it does for a
    file some other writer changed.
    """
    if (address := self._catalogued(path)) is not None:
      return self.catalog._open(address, mode, **kwargs)
    key = self._key(path)
    if self._archive_parent(key) is None:
      return self.fs._open(self._path(key), mode, **kwargs)
    if 'r' not in mode:
      raise ValueError(f'{key}: a member of an archive is read-only')
    with self._filesystem(key) as (fs, source):
      return io.BytesIO(fs.cat_file(source))

  # region - fsspec's async base
  # .. fsspec's async base reads, writes, copies and removes through these; each is what gppufs did before it, the base
  # .. class's own through `_open` and gppufs's `cp_file` and `rm_file`, run off the event loop.
  # endregion
  async def _cat_file(self, path: str | Path, start: int | None = None, end: int | None = None, **kwargs: Any) -> bytes:
    return await asyncio.to_thread(AbstractFileSystem.cat_file, self, path, start, end, **kwargs)

  async def _pipe_file(self, path: str | Path, value: bytes, mode: str = 'overwrite', **kwargs: Any) -> None:
    return await asyncio.to_thread(AbstractFileSystem.pipe_file, self, path, value, mode, **kwargs)

  async def _get_file(self, rpath: str | Path, lpath: str | Path, **kwargs: Any) -> None:
    return await asyncio.to_thread(AbstractFileSystem.get_file, self, rpath, lpath, **kwargs)

  async def _put_file(self, lpath: str | Path, rpath: str | Path, **kwargs: Any) -> None:
    return await asyncio.to_thread(AbstractFileSystem.put_file, self, lpath, rpath, **kwargs)

  async def _cp_file(self, path1: str | Path, path2: str | Path, **kwargs: Any) -> None:
    return await asyncio.to_thread(self.cp_file, path1, path2, **kwargs)

  async def _rm_file(self, path: str | Path, **kwargs: Any) -> None:
    return await asyncio.to_thread(self.rm_file, path)


class PostgresFileSystem(AbstractFileSystem):
  """A Postgres database read as folders and entries, so gppufs can index one like any other place.

  Alex, 2026-09-17 04:21: an index in Postgres of his other Postgres databases and tables, every
  database, schema and table written down as a source of data he may or may not trust yet. gppufs and
  the handlers are how everything reads files, so a database is read the same way rather than by a
  script of its own: a schema is a folder, a table or view is an entry in it, and what `pg_catalog`
  knows about each is its metadata.

      GppuFileSystem('pg://pg.karel.in/files', dsn='postgresql://…')

  `dsn` is the caller's, because which databases exist and how one connects to them is his
  configuration and not this library's. Nothing here writes: a database is read, never indexed into.
  """

  protocol = 'pg'
  cachable = False
  root_marker = ''

  SCHEMAS = ("select nspname from pg_namespace"
             " where nspname not like 'pg\\_%' and nspname <> 'information_schema' order by nspname")
  ENTRIES = ("select c.relname as name, c.relkind as kind,"
             "       pg_total_relation_size(c.oid) as bytes, c.reltuples::bigint as rows,"
             "       obj_description(c.oid) as comment"
             "  from pg_class c join pg_namespace n on n.oid = c.relnamespace"
             " where n.nspname = %s and c.relkind in ('r', 'v', 'm', 'p', 'f') order by c.relname")
  COLUMNS = ("select a.attname, format_type(a.atttypid, a.atttypmod) as type, a.attnotnull"
             "  from pg_attribute a join pg_class c on c.oid = a.attrelid"
             "  join pg_namespace n on n.oid = c.relnamespace"
             " where n.nspname = %s and c.relname = %s and a.attnum > 0 and not a.attisdropped"
             " order by a.attnum")
  KINDS = {'r': 'table', 'v': 'view', 'm': 'materialized view', 'p': 'partitioned table',
           'f': 'foreign table'}

  # region - ^^ when a table's records happened
  # ^^ Alex, 2026-09-17: "Every entity has a date. It can be called date_sent or date_created, but
  # ^^ every entity has a date. Timestamps of systems that process entities should never be used."
  # ^^
  # ^^ So a table's span is the range its own records cover, read from the entity's own date and never
  # ^^ from the stamp a loader left. `loaded_at`, `indexed_at`, `read_at` say when something read the
  # ^^ row, not when the thing happened, and a span read off one of those says every table covers the
  # ^^ hour the loader ran. They are left out by name; what remains is judged by what it holds, and the
  # ^^ widest real range wins, because a record's own date spreads over the life of the data while a
  # ^^ processing stamp collapses into the run that wrote it.
  # endregion
  PROCESSED = ('loaded', 'indexed', 'read', 'seen', 'gone', 'ingested', 'imported', 'synced',
               'probed', 'analysed', 'analyzed', 'refreshed', 'fetched', 'crawled', 'scanned',
               'exported', 'processed', 'harvested', 'dumped', 'etl')
  # region - ^^ row stamps
  # ^^ A bare verb and `_at` is the stamp on the row, written when the row was written: an index's
  # ^^ `created_at` is when it indexed the thing, not when the thing was created. A date of the thing
  # ^^ says so in its name — `date_created`, `date_sent`, `changed_at` for a file's own mtime — which
  # ^^ is the difference between his two examples. A table whose only date is a row stamp has no date
  # ^^ of its own and gets no span, which is truer than a span of when the loader ran.
  # endregion
  STAMPS = ('created_at', 'updated_at', 'inserted_at', 'written_at', 'recorded_at', 'stored_at')
  # region - ^^ clock zeros
  # ^^ The day each system's clock starts from, which is what it writes where a date is unknown. Read
  # ^^ off his own databases: .NET's minimum, Excel and OLE's zero, SQL Server's, and Unix's in both
  # ^^ the spellings a stored value takes here.
  # endregion
  ZEROS = ('0001-01-01', '0001-12-31', '1899-12-30', '1899-12-31', '1900-01-01',
           '1969-12-31', '1970-01-01')
  DATED = ("select a.attname from pg_attribute a join pg_class c on c.oid = a.attrelid"
           "  join pg_namespace n on n.oid = c.relnamespace"
           " where n.nspname = %s and c.relname = %s and a.attnum > 0 and not a.attisdropped"
           "   and a.atttypid in ('timestamptz'::regtype, 'timestamp'::regtype, 'date'::regtype)"
           " order by a.attnum")

  def dated(self, schema: str, name: str) -> list[str]:
    """The columns of a table that could carry the date of the thing each row is."""
    with self._asking() as cursor:
      cursor.execute(self.DATED, (schema, name))
      found = [row['attname'] for row in cursor.fetchall()]
    return [column for column in found
            if column.casefold() not in self.STAMPS
            and not any(word in column.casefold() for word in self.PROCESSED)]

  def span(self, path: str) -> dict[str, Any] | None:
    """When one table's records happened: the column their date is in, and its first and last.

    A zero is not a date. Where the date was unknown a system writes the day its own clock starts
    from, and every one of them reads as a real date: Unix writes 1970-01-01, or the evening of
    1969-12-31 when it was stored without a zone in a western one; .NET writes 0001-01-01; Excel and
    OLE write 1899-12-30; SQL Server writes 1900-01-01. Taking any of them says the table begins at
    the beginning of that system's time. They are left out of the reading rather than corrected in
    the data, and nothing is clamped: a date that is merely old, a photograph from 1967, is a date.
    """
    schema, _, name = self._under(path).partition('/')
    columns = self.dated(schema, name) if name else []
    if not columns:
      return None
    zeros = ', '.join(f"'{day}'" for day in self.ZEROS)
    real = '("{0}"::date <> all(array[' + zeros + ']::date[]))'
    reads = ', '.join(f'min("{column}") filter (where {real.format(column)}) as "from_{i}",'
                      f' max("{column}") filter (where {real.format(column)}) as "to_{i}"'
                      for i, column in enumerate(columns))
    with self._asking() as cursor:
      cursor.execute(f'select {reads} from "{schema}"."{name}"')   # noqa: S608 - names from pg_catalog
      read = list(cursor.fetchone().values())
    widest = None
    for column, first, last in zip(columns, read[::2], read[1::2]):
      if first is None or last is None:
        continue
      if widest is None or (last - first) > (widest['last'] - widest['first']):
        widest = {'column': column, 'first': first, 'last': last}
    return widest

  def __init__(self, database: str, dsn: str | None = None, **storage_options: Any) -> None:
    if not dsn:
      raise ValueError('a Postgres location is read with a dsn; which databases exist is configuration')
    super().__init__()
    self.root = self._strip_protocol(database)
    self.dsn = dsn
    self.location = f'pg://{self.root}'

  @classmethod
  def _strip_protocol(cls, path: str) -> str:
    path = stringify_path(path)
    for prefix in ('pg://', 'postgresql://', 'postgres://'):
      if path.startswith(prefix):
        path = path[len(prefix):]
    return path.strip('/')

  @contextmanager
  def _asking(self):
    import psycopg2                                            # noqa: PLC0415 - the pg extra, asked for here only
    from psycopg2.extras import RealDictCursor                 # noqa: PLC0415
    with closing(psycopg2.connect(self.dsn)) as connection:
      with connection.cursor(cursor_factory=RealDictCursor) as cursor:
        yield cursor

  def _under(self, path: str) -> str:
    """What is asked about, below this database: '' for the database, else the schema or schema/entry."""
    here = self._strip_protocol(path or '')
    return here[len(self.root):].strip('/') if here.startswith(self.root) else here

  def ls(self, path: str = '', detail: bool = True, **kwargs: Any) -> list:
    """The schemas of a database, or the tables and views of a schema."""
    under = self._under(path)
    with self._asking() as cursor:
      if not under:
        cursor.execute(self.SCHEMAS)
        found = [{'name': f'{self.root}/{row["nspname"]}', 'type': 'directory', 'size': 0}
                 for row in cursor.fetchall()]
      else:
        cursor.execute(self.ENTRIES, (under,))
        found = [{'name': f'{self.root}/{under}/{row["name"]}', 'type': 'file',
                  'size': int(row['bytes'] or 0), 'kind': self.KINDS.get(row['kind'], row['kind']),
                  'rows': int(row['rows'] or 0), 'comment': row['comment']}
                 for row in cursor.fetchall()]
    return found if detail else [row['name'] for row in found]

  def info(self, path: str = '', **kwargs: Any) -> dict:
    """What one schema or one entry is."""
    under = self._under(path)
    if not under:
      return {'name': self.root, 'type': 'directory', 'size': 0}
    schema, _, name = under.partition('/')
    if not name:
      return {'name': f'{self.root}/{schema}', 'type': 'directory', 'size': 0}
    for row in self.ls(f'{self.root}/{schema}'):
      if row['name'].rsplit('/', 1)[-1] == name:
        return row
    raise FileNotFoundError(f'pg://{self.root}/{under}')

  def _open(self, path: str, mode: str = 'rb', **kwargs: Any) -> BinaryIO:
    """One entry's columns, as text, so what a table holds can be read and identified like a file."""
    if 'r' not in mode:
      raise ValueError(f'pg://{self.root}: a database is read here, never written')
    schema, _, name = self._under(path).partition('/')
    with self._asking() as cursor:
      cursor.execute(self.COLUMNS, (schema, name))
      columns = cursor.fetchall()
    text = '\n'.join(f'{row["attname"]} {row["type"]}'
                      + ('' if not row['attnotnull'] else ' not null') for row in columns)
    return io.BytesIO(text.encode('utf-8'))

  def created(self, path: str) -> None:
    return None

  def modified(self, path: str) -> None:
    return None


register_implementation('pg', PostgresFileSystem, clobber=True)
register_implementation('gppu', GppuFileSystem, clobber=True)


class SharePointFileSystem(AbstractFileSystem):
  """A SharePoint or OneDrive drive read as folders and files, so gppufs can index one like any other place.

  The address is Alex's, written down in his FileIndexer inventory: ``m365://$tenant/$service/$path``,
  with ``sharepoint`` and ``onedrive`` as sibling services of a tenant. The last name of the path is
  the drive and what comes before it is the site, so a document library is a Location the way a
  Synology share is one.

      GppuFileSystem('m365://karelin/sharepoint/teams/Alex/Finance', token=lambda: '...')

  ``token`` is the caller's: which app registration reaches which tenant is his configuration and
  not this library's. Nothing here writes. A drive is read, never written to.

  A listing carries each item's SharePoint metadata with it, in the call that lists the folder:
  the content type and every custom column come back with the item, so what a library says about a
  document is in the index without the document being opened. That is also why this store sets
  ``listing_is_enough``: its listing gives a name, a type and a size, which is what identification
  asks about, and only a file that is probed is ever fetched.
  """

  protocol = 'm365'
  cachable = False
  root_marker = ''
  listing_is_enough = True

  GRAPH = 'https://graph.microsoft.com/v1.0'
  # .. The content type and every custom column arrive with the item; this is the whole of the metadata.
  EXPAND = 'listItem($expand=fields)'
  PAGE = 200
  DEADLINE = (10, 120)          # .. seconds to reach Graph, and to wait for it to answer
  PATIENCE = 6                  # .. how many times a throttled call is asked again before it is raised
  LONGEST_WAIT = 120            # .. seconds, whatever Retry-After says

  def __init__(self, tenant: str, service: str, site: str, drive: str,
               token: Callable[[], str] | None = None, **storage_options: Any) -> None:
    if token is None:
      raise ValueError('a SharePoint location is read with a token; which app reaches a tenant is configuration')
    super().__init__()
    self.tenant, self.service, self.site, self.drive = tenant, service, site, drive
    self.token = token
    self.root = '/'.join(part for part in (tenant, service, site, drive) if part)
    self.location = f'm365://{self.root}'
    self.host = f'{tenant}-my.sharepoint.com' if service == 'onedrive' else f'{tenant}.sharepoint.com'
    self._drive_id: str | None = None
    self._asked = None               # .. one pooled connection: a walk is thousands of calls to one host

  @classmethod
  def _get_kwargs_from_urls(cls, path: str) -> dict[str, str]:
    """The tenant, the service, the site and the drive, read out of the address itself."""
    parts = [part for part in cls._strip_protocol(path).split('/') if part]
    if len(parts) < 3:
      raise ValueError(f'{path}: an m365 location is m365://tenant/service/site/drive')
    return {'tenant': parts[0], 'service': parts[1], 'site': '/'.join(parts[2:-1]), 'drive': parts[-1]}

  @classmethod
  def _strip_protocol(cls, path: str) -> str:
    path = stringify_path(path)
    return (path[len('m365://'):] if path.startswith('m365://') else path).strip('/')

  def _asking(self, url: str, params: dict[str, str] | None = None):
    """One call to Graph, waited on for a bounded time and asked again while Graph says to wait.

    A walk of a tenant is hundreds of thousands of calls. Without a deadline one stalled read stops
    the walk for good and says nothing, which is how a library comes to be missing from an index
    that reports no error. Graph also throttles a walk of this size as a matter of course and says
    with 429 how long to wait; waiting as told is its protocol rather than a way around a failure.
    Everything else is raised.
    """
    import requests                                             # noqa: PLC0415 - the m365 extra, asked for here only
    if self._asked is None:
      self._asked = requests.Session()
    where = url if url.startswith('https://') else f'{self.GRAPH}/{url.lstrip("/")}'
    for attempt in range(self.PATIENCE):
      response = self._asked.get(where, headers={'Authorization': f'Bearer {self.token()}'},
                                 params=params, timeout=self.DEADLINE)
      if response.status_code not in (429, 503, 504):
        break
      if attempt == self.PATIENCE - 1:
        raise OSError(f'{response.status_code} {where}: still asked to wait after {self.PATIENCE} tries')
      time.sleep(min(int(response.headers.get('Retry-After', 2 ** attempt)), self.LONGEST_WAIT))
    if response.status_code == 404:
      raise FileNotFoundError(url)
    if response.status_code >= 400:
      raise OSError(f'{response.status_code} {where}: {response.text[:200]}')
    return response

  def _identity(self) -> str:
    """The drive this Location is, resolved once from the site and the drive's own name."""
    if self._drive_id is None:
      address = f'sites/{self.host}:/{self.site}:' if self.site else f'sites/{self.host}'
      site = self._asking(address).json()
      for found in self._asking(f'sites/{site["id"]}/drives?$select=id,name').json()['value']:
        if found['name'] == self.drive:
          self._drive_id = found['id']
          break
      else:
        raise FileNotFoundError(f'{self.location}: the site has no drive named {self.drive}')
    return self._drive_id

  def _under(self, path: str) -> str:
    """What is asked about, below this drive: '' for the drive itself, else the item's path in it."""
    here = self._strip_protocol(path or '')
    return here[len(self.root):].strip('/') if here.startswith(self.root) else here

  def _address(self, under: str) -> str:
    return f'drives/{self._identity()}/root' + (f':/{quote(under)}:' if under else '')

  def _entry(self, item: dict, under: str) -> dict:
    """One item as this store lists it: what it is, and what SharePoint says about it."""
    listed = item.get('listItem') or {}
    return {'name': f'{self.root}/{under}'.rstrip('/') if under else self.root,
            'type': 'directory' if 'folder' in item else 'file',
            'size': int(item.get('size') or 0),
            'mtime': item.get('lastModifiedDateTime'),
            'ino': item.get('id'),
            'etag': item.get('eTag'),
            'created_at': item.get('createdDateTime'),
            'web_url': item.get('webUrl'),
            'content_type': (listed.get('contentType') or {}).get('name'),
            'columns': listed.get('fields') or {}}

  def ls(self, path: str = '', detail: bool = True, **kwargs: Any) -> list:
    """What is directly in one folder of the drive, each entry carrying its SharePoint metadata."""
    under = self._under(path)
    url = f'{self.GRAPH}/{self._address(under)}/children'
    params: dict[str, str] | None = {'$expand': self.EXPAND, '$top': str(self.PAGE)}
    found = []
    while url:
      page = self._asking(url, params).json()
      params = None                       # .. the next link carries the query it was made with
      for item in page.get('value', []):
        found.append(self._entry(item, f'{under}/{item["name"]}'.lstrip('/')))
      url = page.get('@odata.nextLink')
    return found if detail else [row['name'] for row in found]

  def info(self, path: str = '', **kwargs: Any) -> dict:
    """What one item is, with its content type and its custom columns."""
    under = self._under(path)
    item = self._asking(self._address(under), {'$expand': self.EXPAND}).json()
    return self._entry(item, under)

  def _open(self, path: str, mode: str = 'rb', **kwargs: Any) -> BinaryIO:
    """One item's bytes, fetched only when something asks to read it."""
    if 'r' not in mode:
      raise NotImplementedError(f'{self.location}: a drive is read here, never written')
    return io.BytesIO(self._asking(f'{self._address(self._under(path))}/content').content)

  def created(self, path: str) -> None:
    return None

  def modified(self, path: str) -> None:
    return None


