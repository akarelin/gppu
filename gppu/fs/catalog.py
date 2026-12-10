r"""The catalog: where every location is and what is in each.

  GppuCatalog             the locations as Location objects, each with the Provider of its connection
  catalog(records)        the catalog of Linked Data's location records, as its user read them from /fs/locations
  Catalog(records, ld)    what is in the locations: the catalog's database, Linked Data's fs files and instances, its API /lake/catalog, and
  CatalogFileSystem(url)  what is in the locations through that API as an fsspec filesystem, read-only"""
import asyncio
import functools
import hashlib
import importlib
import json
import os
import posixpath
import re
import socket
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing
from copy import deepcopy
from datetime import date, datetime
from pathlib import Path, PurePosixPath
from threading import RLock
from typing import Any, BinaryIO
from urllib.parse import quote, unquote, urlsplit, urlunsplit
from uuid import UUID

import yaml
from fsspec import register_implementation
from fsspec.asyn import AsyncFileSystem
from fsspec.core import split_protocol
from fsspec.spec import AbstractFileSystem

from ..core import Flags, Shard, Status
from ..gppu import glob
from ..gppu import TimeSpan, apply_template, full_path, jinja_template, render_template, y2path
from .uri import y2uri
from . import CACHE, FileSystem, Location, Provider, SmbFileSystem, _address, _below
from .archives import _win_long_path, is_offline_placeholder
from .gppufs import GppuFileSystem, uuid_create


# region - locations

def _resolve(row: dict, templates: dict, context: dict) -> dict:
  """row over the templates it names, one or a list stacked in order (each with apply_template), the row winning; each
  Jinja value of the templates rendered in order against context and the row as it stands, the row's own values
  being data. template, refs and nulls drop out."""
  names = [row['template']] if isinstance(row.get('template'), str) else list(row.get('template') or [])
  template = {}
  for name in names:
    if name not in templates: raise KeyError(f"{row.get('uid', 'row')}: no template named {name!r}")
    template |= apply_template(templates[name], templates)
  data = template | row
  for key, value in template.items():
    if key not in row and isinstance(value, str) and ('{{' in value or '{%' in value):
      data[key] = render_template(value, context | data)
  return {key: value for key, value in data.items() if key not in ('template', 'refs') and value is not None}


class GppuCatalog(AsyncFileSystem):
  """A catalog of Locations keyed by uid.

  ``GppuCatalog(rows)`` resolves the connections and nested Locations its user
  gives it: the rows are loaded by whoever uses the catalog, from its
  configuration or from Linked Data. ``ls(recurse=True)`` walks that tree.
  ``location(uid)`` returns the Location whose ``ls`` and ``walk`` enumerate
  its child Locations.

  FileSystem is built in. A connection's ``provider`` can name an external
  Provider by its Python module and class; configuration loading imports it and
  registers its declared scheme. ``schemas`` reports the loaded schemes. Each
  connection gets one Provider instance, shared by every Location it reaches.

  The explicit folder argument retains the existing exported-host catalog:

  ``catalog`` is an absolute folder with one subfolder per host or server, named
  as the Locations table names it, holding that host's ``locations.yaml``: one
  row per Location as the table has it, plus ``root_path`` and ``index``, where
  that Location keeps its gppufs index. The host's folder is chosen by the
  machine name unless ``host`` says otherwise. The JSON files beside the host
  folders are the global catalog, one per service, the file name being the
  service: ``sharepoint.yaml``, ``synology-drive.yaml``, ``git.yaml`` and
  so on. Each holds the canonical ``locations`` of that service, nested, a
  location carrying its children in its own ``locations``, servers at the top.
  The host folder's ``replicas.yaml`` says, per service, where this host holds
  a copy of a location, named by its path of names in that tree, and when that
  was last checked. A folder that is a replica carries a ``source`` block: the
  service, the location's path of names, its server, what the catalog says of
  it, and ``checked_at``. The catalog root lists the Locations without touching
  them. Every address at or below a Location is listed by the catalog's one
  :class:`GppuFileSystem`; the deepest Location whose root contains the address
  owns it. A Location root's parent is its parent Location when the catalog
  names one, otherwise the catalog root, so a browser walks the Locations tree.
  """

  protocol = 'gppu-catalog'
  cachable = False

  def __init__(self, catalog: str | Path | Mapping, host: str | None = None,
               location_types: Mapping | None = None, templates: Mapping[str, str] | None = None) -> None:
    self.location_types = {'file': FileSystem}
    if location_types is not None:
      self.location_types.update(location_types)
    self.templates = templates
    self._providers: dict[str | None, Provider] = {}
    self._configuration = isinstance(catalog, Mapping)
    if self._configuration:
      super().__init__()
      self.host = host or socket.gethostname().split('.')[0].lower()
      self.root = 'gppu-catalog://'
      self._lock = RLock()
      self._config = deepcopy(dict(catalog))
      self._bound_locations = {}
      self._here: dict[str, str] | None = None   # .. each location's folder on this host, found once (`reached`)
      self._load_configuration()
      return
    if not Path(catalog).is_absolute():
      raise ValueError(f'{catalog}: the catalog is an absolute folder path')
    super().__init__()
    self.catalog = Path(catalog)
    self.host = host or socket.gethostname()
    folders = {folder.name.casefold(): folder for folder in self.catalog.iterdir() if folder.is_dir()}
    if self.host.casefold() not in folders:
      raise ValueError(f'{catalog}: no folder for host {self.host}')
    self.folder = folders[self.host.casefold()]
    self.sources: dict[str, dict] = {file.stem: yaml.safe_load(file.read_text(encoding='utf-8'))
      for file in sorted(self.catalog.glob('*.yaml'))}
    canonical: dict[tuple[str, str], dict] = {}
    def walk(service: str, entries: list[dict], above: tuple[str, ...]) -> None:
      for location in entries:  # .. a location carries its children in its own ``locations``; the top level is a server
        names = (*above, location['name'])
        canonical[service, '/'.join(names)] = {'service': service, 'location': '/'.join(names),
          **({'server': names[0]} if len(names) > 1 else {}),
          **{field: value for field, value in location.items() if field != 'locations'}}
        walk(service, location.get('locations', []), names)
    for service, source in self.sources.items():
      walk(service, source['locations'], ())
    replicas = self.folder / 'replicas.yaml'
    self._replicas: dict[str, dict] = {}
    listed = yaml.safe_load(replicas.read_text(encoding='utf-8')) or {} if replicas.is_file() else {}
    for service, entries in listed.items():
      for replica in entries:
        location = canonical.get((service, replica['location']))
        if location is None:
          raise ValueError(f"{replicas}: {replica['path']} is a replica of {service} {replica['location']}, which {service}.yaml does not list")
        self._replicas[os.path.normcase(os.path.normpath(replica['path']))] = {**location, 'checked_at': replica['checked_at']}
    self.root = f'gppu-catalog://{self.catalog.as_posix()}'
    self._lock = RLock()
    self.files = GppuFileSystem()   # .. what is in the locations, as gppufs lists it
    self._roots: dict[str, str] = {}   # .. a location's root_path -> its folder as gppufs names it
    self._split: set[str] = set()   # .. the locations given their own index by this instance
    self._load()

  def _load_configuration(self) -> None:
    """Resolve configured Locations without opening any provider or index.

    The input is the tree the catalog's user loaded, from its configuration or
    from a database. Nested paths are provider-relative, never appended to
    their parent's path. Loading does not mutate the supplied mapping.
    """
    config = self._config
    definitions = config['connections']
    connection_templates = definitions['templates'] if 'templates' in definitions else {}
    def connection(uid: str, row: dict) -> dict:
      resolved = _resolve({'uid': uid, **row}, connection_templates, config)
      return jinja_template(resolved, **resolved)   # .. Jinja reading the row, as loading leaves it, renders with the row
    self.connections = {
      uid: connection(uid, row)
      for uid, row in definitions.items()
      if uid not in ('templates', 'macros') and not uid.endswith('_templates')
    }
    for connection in self.connections.values():
      if 'provider' not in connection:
        continue
      provider = connection['provider']
      if provider in self.location_types:
        continue
      module, _, name = provider.rpartition('.')
      if not module:
        raise ValueError(f'{provider}: unknown configured provider')
      kind = getattr(importlib.import_module(module), name)
      if not isinstance(kind, type) or not issubclass(kind, Provider):
        raise TypeError(f'{provider}: provider must implement Provider')
      if kind.scheme in self.location_types and self.location_types[kind.scheme] is not kind:
        raise ValueError(f'{kind.scheme}: provider already registered')
      self.location_types[kind.scheme] = kind
    tree = config['locations']
    if isinstance(tree, Mapping):
      templates = tree['templates'] if 'templates' in tree else {}
      entries = [{'uid': uid, **row} for uid, row in tree.items()
                 if uid not in ('templates', 'macros') and not uid.endswith('_templates')]
    elif isinstance(tree, list):
      templates = config['location_templates'] if 'location_templates' in config else {}
      entries = tree
    else:
      raise TypeError('locations must be a list or a mapping keyed by uid')
    context = {**config, 'connections': self.connections, 'host': self.host}
    self.locations = {}
    self._parents = {}

    def add(items, parent=None, connection=None):
      if not isinstance(items, list):
        raise TypeError('nested locations must be a list')
      for item in items:
        row = dict(item)
        uid = row['uid']
        if not isinstance(uid, str) or not uid:
          raise ValueError('every Location requires a nonempty uid')
        if uid in self.locations:
          raise ValueError(f'duplicate Location uid: {uid}')
        children = row.pop('locations') if 'locations' in row else []
        owner = row['parent'] if 'parent' in row else parent
        if parent is not None and owner != parent:
          raise ValueError(f'{uid}: parent conflicts with its nested Location')
        serving = row['connection'] if 'connection' in row else connection
        if serving is not None:
          if serving not in self.connections:
            raise KeyError(f'{uid}: unknown connection {serving}')
          row['connection'] = serving
        if templates and 'template' not in row:
          row['template'] = 'connected' if serving is not None else 'location'
        row['parent'] = owner
        resolved = _resolve(row, templates, context)
        resolved['parent'] = owner
        self.locations[uid] = resolved
        self._parents[uid] = owner
        add(children, uid, serving)

    add(entries)
    for uid, parent in self._parents.items():
      visited = {uid}
      while parent is not None:
        if parent not in self.locations:
          raise KeyError(f'{uid}: unknown parent Location {parent}')
        if parent in visited:
          raise ValueError(f'{uid}: Location hierarchy contains a cycle')
        visited.add(parent)
        parent = self._parents[parent]

  def _provider(self, scheme: str, connection: str | None) -> Provider | None:
    """The one Provider instance for a connection, or for a scheme reached without one."""
    if scheme not in self.location_types:
      return None
    key = connection if connection is not None else scheme + '://'
    if key not in self._providers:
      self._providers[key] = self.location_types[scheme](self.connections[connection] if connection is not None else None)
    return self._providers[key]

  def location(self, uid: str) -> Location:
    """Return the Location with this UID, with the Provider of its connection, and its folder on this host when it has one
    (`reached`), which its Container reads.

    Args:
      uid (str): Location UID from the configured tree.

    Returns:
      Location: The configured Location. Repeated calls with the same UID return
        the same instance. A missing UID raises KeyError.
    """
    if not self._configuration:
      raise TypeError('Location operations require a configured catalog')
    with self._lock:
      if uid not in self._bound_locations:
        row = self.locations[uid]
        parent = self._parents[uid]
        if self._here is None:
          self._here = {found['location']: folder for folder, found in reached(self).items()}
        folder = self._here.get(uid)
        self._bound_locations[uid] = Location(row,
          provider=self._provider(urlsplit(row['canonical']).scheme, row.get('connection')),
          parent=self.location(parent) if parent is not None else None,
          children=lambda: (self.location(child) for child, owner in self._parents.items() if owner == uid),
          templates=self.templates,
          here=None if folder is None else (self._provider('file', None), y2uri(Path(folder).as_uri())))
      return self._bound_locations[uid]

  def location_of(self, uri: y2uri | str) -> tuple[Location, y2path]:
    """The nearest configured Location at or above uri, walking up one segment at a time, and the path below it."""
    by_uri = {self._bare(row['canonical']): uid for uid, row in self.locations.items()}
    by_unquoted = {self._bare(unquote(row['canonical'])): uid for uid, row in self.locations.items()}
    at, below = self._bare(uri), []
    while at not in by_uri and self._bare(unquote(at)) not in by_unquoted:
      scheme, _, rest = at.partition('://')
      if not rest:
        raise KeyError(f'{uri}: no configured Location holds this uri')
      head, _, name = rest.rpartition('/')
      at = f'{scheme}://{head}'
      below.insert(0, name)
    uid = by_uri.get(at) or by_unquoted[self._bare(unquote(at))]
    location = self.location(uid)
    if isinstance(location.provider, FileSystem) and not urlsplit(at).path and below:
      # .. A host has no folder of its own: the drive below it is the root of what is listed.
      location = Location({'uid': location.uid, 'canonical': f'{at}/{below.pop(0)}'}, provider=location.provider,
                          parent=location, templates=location.templates)
    return location, y2path(unquote('/'.join(below)))

  @staticmethod
  def _bare(uri: y2uri | str) -> str:
    """uri without a trailing slash; a scheme's own root keeps its '://'."""
    scheme, _, rest = str(uri).partition('://')
    return f'{scheme}://{rest.rstrip("/")}'

  @property
  def schemas(self) -> list[dict[str, str]]:
    """URI schemes served by the implementations loaded in this catalog."""
    return [{'scheme': scheme + '://',
             'implementation': (kind.func if hasattr(kind, 'func') else kind).__name__}
            for scheme, kind in self.location_types.items()]

  def _configured_row(self, uid: str | None) -> dict:
    if uid is None:
      return {'name': self.root, 'type': 'directory', 'size': 0,
              'gppu': {'uid': None, 'parent': None, 'locations': len(self.locations)}}
    return {'name': uid, 'type': 'directory', 'size': 0, 'gppu': deepcopy(self.locations[uid])}

  def _configured_listing(self, path, detail, recurse, refresh) -> list:
    if refresh:
      raise ValueError('reload configuration explicitly; catalog listing does not refresh storage')
    parent = None if path is None or path == self.root or path == '' else str(path)
    if parent is not None:
      self.locations[parent]
    result = []

    def children(uid):
      for child, owner in self._parents.items():
        if owner == uid:
          result.append(self._configured_row(child))
          if recurse:
            children(child)

    children(parent)
    return result if detail else [row['name'] for row in result]

  def _load(self) -> None:
    """Read the host's ``locations.yaml``; a Location whose ``index`` is not where gppufs keeps it is an error, not a redirect."""
    rows = yaml.safe_load((self.folder / 'locations.yaml').read_text(encoding='utf-8')) or []
    locations: dict[str, dict] = {}
    for row in rows:
      root = self.files._key(row['root_path'])
      if Path(row['index']) != Path(self.files._database_path(root)):
        raise ValueError(f"{row['root_path']}: catalog index {row['index']} is not {self.files._database_path(root)}")
      self._roots[row['root_path']] = root
      locations[row['root_path']] = row
    self.locations = locations
    by_id = {row['id']: row['root_path'] for row in rows}
    self._parents = {row['root_path']: by_id.get(row['parent_file_location_id']) for row in rows}

  def _location(self, path: str | Path) -> str:
    """The Location serving an absolute address: the deepest one whose root contains it."""
    physical = str(path).replace('\\', '/')
    if '://' not in physical and not Path(physical).is_absolute():
      raise ValueError(f'{path}: catalog addresses are absolute paths or URLs')
    key = self.files._key(path)
    owners = [location for location, root in self._roots.items() if GppuFileSystem._within(key, root)]
    if not owners:
      raise FileNotFoundError(f'{path}: not inside a catalog Location')
    location = max(owners, key=lambda location: len(self._roots[location]))
    if location not in self._split and self.files.fs.isdir(self._roots[location]):
      self.files.split(self._roots[location])   # .. a Location keeps its own index, where the catalog says it is
      self._split.add(location)
    return location

  def _parent(self, location: str) -> str:
    parent = self._parents[location]
    return self.root if parent is None else self._roots[parent]

  def _ancestors(self, path: str) -> Iterator[str]:
    parent = self._parents.get(path)
    while parent is not None:
      yield parent
      parent = self._parents.get(parent)

  def _catalog_row(self) -> dict:
    """The catalog: its Locations, how many have an index, and the totals and latest refresh their indexes hold.

    A Location below a Location whose totals are known is already inside them
    and is not counted again.
    """
    rows = {location: self._location_row(location)['gppu'] for location in self._roots}
    counted = [row for path, row in rows.items() if row['files'] is not None
      and not any(rows[parent]['files'] is not None for parent in self._ancestors(path))]
    spans = [TimeSpan(start=row['span'][0], end=row['span'][1]) for row in counted if row['span']]
    refreshed = [datetime.fromisoformat(row['probed_at']) for row in rows.values() if row['probed_at']]
    return {'name': self.root, 'type': 'directory', 'size': 0, 'gppu': {
      'name': self.catalog.name, 'path': self.root, 'parent': None, 'type': 'folder', 'modified_at': None,
      'handlers': [], 'files': sum(row['files'] for row in counted) if counted else None,
      'folders': sum(row['folders'] for row in counted) if counted else None,
      'bytes': sum(row['bytes'] for row in counted) if counted else None,
      'span': [str(min(span.start for span in spans)), str(max(span.end for span in spans))] if spans else None,
      'stats': {}, 'probed': False, 'probed_at': str(max(refreshed)) if refreshed else None, 'is_container': True,
      'locations': len(self.locations), 'indexed': sum(row['indexed'] for row in rows.values())}}

  def _location_row(self, location: str) -> dict:
    """A Location as the catalog knows it: the catalog's row, with the totals and last refresh its own index holds."""
    row, root = self.locations[location], self._roots[location]
    cached = self.files._stored(root)
    known = cached[0]['gppu'] if cached is not None else {}
    return {'name': root, 'type': 'directory', 'size': 0, 'gppu': {
      'name': PurePosixPath(root).name or root, 'path': root, 'parent': self._parent(location),
      'type': 'folder', 'modified_at': known.get('modified_at'), 'handlers': known.get('handlers', []),
      'files': known.get('files'), 'folders': known.get('folders'), 'bytes': known.get('bytes'),
      'span': known.get('span'), 'stats': known.get('stats', {}), 'probed': known.get('probed', False),
      'probed_at': known.get('probed_at'), 'is_container': True, 'indexed': cached is not None, 'location': row,
      **({'source': source} if (source := self._source(root)) is not None else {})}}

  def _source(self, path: str) -> dict | None:
    """What a folder is by the catalog: the canonical location it is a replica of on this host, or None."""
    return self._replicas.get(os.path.normcase(os.path.normpath(path)))

  def _served(self, location: str, row: dict) -> dict:
    """A row from a Location's folder: its root carries the catalog's parent and Location, a replica its source."""
    extra = {}
    if row['name'] == self._roots[location]:
      extra.update(parent=self._parent(location), location=self.locations[location])
    if row['type'] == 'directory' and (source := self._source(row['name'])) is not None:
      extra['source'] = source
    return {**row, 'gppu': {**row['gppu'], **extra}} if extra else row

  async def _info(self, path: str | Path | None = None, refresh: bool = False, **kwargs) -> dict:
    """The catalog itself, or one entry served by its Location: fsspec's ``info``; inside an event loop
    ``await catalog._info(path)``, read off the event loop either way."""
    return await asyncio.to_thread(self._entry, path, refresh)

  def _entry(self, path: str | Path | None = None, refresh: bool = False) -> dict:
    """``info`` on the calling thread, what ``_info`` runs off the event loop."""
    with self._lock:
      if self._configuration:
        if refresh:
          raise ValueError('reload configuration explicitly; catalog lookup does not refresh storage')
        uid = None if path is None or path == self.root or path == '' else str(path)
        return self._configured_row(uid)
      if path is None or path == self.root:
        if refresh:
          self._load()
        return self._catalog_row()
      location = self._location(path)
      return self._served(location, self.files._entry(path, refresh=refresh))

  async def _ls(self, path: str | Path | None = None, detail: bool = True,
                recurse: bool = False, refresh: bool = False, **kwargs) -> list:
    """The Locations at the catalog root, otherwise the listing the owning Location gives.

    fsspec's ``ls``; inside an event loop ``await catalog._ls(path)``, read off the event loop either way. ``refresh=True``
    at the root rereads ``locations.yaml``. Recursion from the root descends
    the Locations that have no parent Location; their subtrees hold the rest.
    """
    return await asyncio.to_thread(self._listing, path, detail, recurse, refresh)

  def _listing(self, path: str | Path | None = None, detail: bool = True,
               recurse: bool = False, refresh: bool = False) -> list:
    """``ls`` on the calling thread, what ``_ls`` runs off the event loop."""
    with self._lock:
      if self._configuration:
        return self._configured_listing(path, detail, recurse, refresh)
      if path is None or path == self.root:
        if refresh:
          self._load()
        result = []
        for location in sorted(self._roots, key=str.casefold):
          if recurse and self._parents[location] is not None:
            continue
          result.append(self._location_row(location))
          if recurse:
            result.extend(self.files._listing(self._roots[location], recurse=True))
      else:
        location = self._location(path)
        result = [self._served(location, row) for row in self.files._listing(path, recurse=recurse, refresh=refresh)]
      return result if detail else [row['name'] for row in result]

# endregion
# region - Linked Data

class Drives(FileSystem):
    """gppufs's FileSystem in a Windows host's WSL: a file uri naming a drive, file://alex-pc/D:/Dev, is that drive as WSL mounts it,
    /mnt/d/Dev (`drives` in the app's configuration), so a location configured on the host is walked from its WSL as it is configured."""

    def local(self, uri: Any) -> Path:
        parsed = urlsplit(str(uri))
        path = unquote(parsed.path)
        if len(path) >= 3 and path[0] == '/' and path[2] == ':':
            if not (drives := glob('drives')):
                raise ValueError("`drives`, where WSL mounts this host's drives, is not in the app's configuration")
            uri = urlunsplit(parsed._replace(path=quote(f"{drives}/{path[1].casefold()}{path[3:]}")))
        return super().local(uri)


def catalog(records: list[dict], **location_types: Any) -> GppuCatalog:
    """gppufs's catalog of Linked Data's location records, the items of GET /fs/locations as the catalog's user read them: every location
    that has a uri, as a row of gppufs's configuration table, known by its id and reached by its uri (`meta.uri`), its data with its
    name (`meta.display_name`) and parent's id. One out of sight is not listed at all, and a location below one not listed is not
    listed either, since a location is part of the location above it; its connection is its root location, reached by the scheme of
    the root's uri. location_types are the Providers a caller adds by scheme, as GppuCatalog takes them; gppufs's FileSystem reaches
    file://, and in a Windows host's WSL, Drives does."""
    records = {r['id']: r for r in records if r['meta'].get('uri')}

    def root(r: dict) -> dict | None:
        """The root location above it; none when one above it is not listed, so it is not listed either."""
        while r['parent_id']:
            if not (r := records.get(r['parent_id'])):
                return None
        return r
    rows = [r['data'] | {'uid': r['id'], 'canonical': r['meta']['uri'], 'id': r['id'], 'name': r['meta'].get('display_name'),
                         'parent': r['parent_id'], 'connection': top['id'],
                         **{k: r[k] for k in ('kind', 'synced_to_id', 'synced_to_uri', 'sync_provider') if r.get(k) is not None}}
            for r in records.values() if (top := root(r))]
    connections = {r['uid']: {'kind': urlsplit(r['canonical']).scheme} for r in rows if r['connection'] == r['uid']}
    return GppuCatalog({'locations': rows, 'connections': connections}, location_types={'smb': SmbFileSystem, **location_types})


def here(catalog: GppuCatalog, uri: str) -> Path | None:
    """The folder on this host a location's file uri names, as the catalog's FileSystem reaches it (Drives in a Windows host's WSL);
    none when it names another host or is not a file uri. Which host is decided from the uri alone, as FileIndexer 0.1.3 decided it:
    another host's share is that host's location, and asking it from here waits out the network for every share that does not
    answer."""
    if urlsplit(uri).netloc.casefold() not in ('', socket.gethostname().split('.')[0].casefold()):
        return None
    try:
        return catalog.location_types['file']().local(uri)
    except ValueError:
        return None


def _accessed(row: Mapping[str, Any]) -> Path | None:
    """The folder a location's handler says it is at on this host, `handler.access` by host (gppu.fs.files); none when it
    names none here."""
    access = (row.get('handler') or {}).get('access') or {}
    path = access.get(socket.gethostname().split('.')[0].casefold()) if isinstance(access, Mapping) else None
    return None if path is None else Path(path)


def reached(catalog: GppuCatalog) -> dict[str, dict[str, str]]:
    """The folders on this host the catalog's locations are: where its handler's access says, else where its file uri names, else
    below the folder of the location above it, by its uri below that one's; the location map locate() and resolve() take. Each is
    looked for once, so a caller reads it once."""
    found: dict[str, Path] = {}

    def folder(uid: str) -> Path | None:
        if uid not in found:
            row = catalog.locations[uid]
            path = _accessed(row) or here(catalog, row['canonical'])
            if path is None and (parent := row.get('parent')) and (above := folder(parent)) is not None:
                rest = _below(str(catalog.locations[parent]['canonical']), str(row['canonical']))
                path = None if rest is None else above / unquote(rest)
            found[uid] = path
        return found[uid]
    return {full_path(path).as_posix(): {'location': uid, 'canonical': row['canonical']}
            for uid, row in catalog.locations.items() if (path := folder(uid)) is not None and path.is_dir()}


@functools.lru_cache(maxsize=4096)
def _on_host(folder: str) -> str:
    """A folder as the location map names folders: resolved, once for each folder."""
    return full_path(folder).as_posix()


def locate(folders: dict[str, dict[str, str]], row: dict[str, Any]) -> dict[str, Any]:
    """A gppufs row with the configured location it is in, the deepest of folders containing it: its location, its canonical
    address, the entry's address and its folder in it, and `location` among its handlers; outside them, the row as it is."""
    parent, _, name = row['name'].rpartition('/')
    here = f"{_on_host(parent).rstrip('/')}/{name}" if parent and name else _on_host(row['name'])
    base = max((folder for folder in folders if here == folder or here.startswith(folder.rstrip('/') + '/')), key=len, default=None)
    if base is None:
        return row
    location, folder = folders[base], '' if here == base else here[len(base.rstrip('/')) + 1:]
    found = {'location': str(location['location']), 'canonical': str(location['canonical']),
             'address': _address(str(location['canonical']), folder), 'folder': folder}
    return row | {'gppu': row['gppu'] | {'location': found, 'handlers': [*row['gppu']['handlers'], 'location']}}


def resolve(folders: dict[str, dict[str, str]], address: str) -> str:
    """The path on this host a configured location's address names, `sd://SD.agents/memory/MEMORY.md` among them, the deepest
    location winning; any other address as it is."""
    for folder, location in sorted(folders.items(), key=lambda item: len(str(item[1]['canonical'])), reverse=True):
        if (rest := _below(str(location['canonical']), address)) is not None:
            return posixpath.join(folder, rest) if rest else folder
    return address


# endregion
# region - what is in the locations

PAGE = 1000   # ^^ the records a listing asks Linked Data for at a time, so a folder of any size is never held whole
DELETED = int(Flags.DELETED)   # .. the flag deleted (Linked Data.md # Flags): a record kept, read only and out of sight until it is un-deleted
IDS = 120   # ^^ ids to one read of what is inside them, so its address, escaped, stays under the 8 kB request line a proxy takes


def _name(uri: str) -> str:
    """The name a uri ends in, as it is: a # or a ? in a name is part of it."""
    return uri.rstrip('/').rpartition('/')[2]
WHEN = re.compile(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ')   # .. how SharePoint gives a date or a time


def _json(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    raise TypeError(f'{type(value).__name__} is not JSON')


def _text(value: Any) -> str:
    """A column's value as a file manager shows it: a date or a time as the local date it falls on, a whole number without
    decimals, a term by its label, a link by its description, a list joined."""
    if isinstance(value, dict):
        return str(value.get('Label') or value.get('Description') or '')
    if isinstance(value, list):
        return ', '.join(_text(item) for item in value)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, str) and WHEN.fullmatch(value):
        return datetime.fromisoformat(value).astimezone().date().isoformat()
    return '' if value is None else str(value)


def label(name: str) -> str:
    """A column's internal name, as SharePoint gives it, in words: _StartDate is Start Date, TaxYear is Tax Year."""
    return re.sub(r'(?<=[a-z0-9])(?=[A-Z])', ' ', name.replace('_x0020_', ' ').strip('_')).replace('_', ' ')


def paths(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Linked Data's locations by path, as the desktop shows them: each by its name, and by its name and uid where locations beside
    it share the name, as Windows shows one folder per name."""
    found = {row['id']: row for row in rows}
    names = Counter((row['parent'], row['name'].casefold()) for row in found.values())

    def path(row: dict[str, Any]) -> str:
        name = row['name'] if names[row['parent'], row['name'].casefold()] == 1 else f"{row['name']} ({row['id']})"
        return f"{path(found[row['parent']])}/{name}" if row['parent'] else name
    return {path(row): row for row in found.values()}


def where(tree: dict[str, dict[str, Any]], path: str) -> tuple[dict[str, Any] | None, str]:
    """The location a path is in, the longest location path in tree it starts with, and the path below it."""
    parts = [part for part in path.split('/') if part]
    for n in range(len(parts), 0, -1):
        if (location := tree.get('/'.join(parts[:n]))) is not None:
            return location, '/'.join(parts[n:])
    return None, path


INSTANCE_KINDS = ('symlink', 'junction', 'offline')   # .. what a copy is when nothing is read from it, its instance's kind (Linked Data.md # FS)


def _earliest(*times: str | None) -> str | None:
    """The earliest of times given as ISO text."""
    given = [time for time in times if time]
    return min(given, key=lambda time: datetime.fromisoformat(time)) if given else None


def rows(index: Path) -> list[dict[str, Any]]:
    """What a gppufs index holds, read from a copy of it on this host, each row as the catalog keeps it, the folder's own first and
    every folder before what is in it: its gppufs id, which is its instance's, its path below the index's folder ('' for the
    folder itself), its file's type, the handler's, its instance's kind where nothing is read from it, when its source says it was
    created, and what its file and its instance hold."""
    import sqlite3
    with closing(sqlite3.connect(f'{index.as_uri()}?mode=ro', uri=True)) as db:
        held = db.execute('SELECT path, metadata FROM gppufs_entries').fetchall()
    found = []
    for path, metadata in held:
        row, path = json.loads(metadata), '' if path == '.' else path
        own = row['gppu']
        if not own.get('id'):
            raise ValueError(f'{index.name}: {path or "its folder"} has no id; gppufs gives every row one when it next writes the index')
        if not own.get('handlers'):   # .. a row gppufs kept for what its folder no longer holds, as it did before gppu 4c73238
            raise ValueError(f'{index.name}: {path or "its folder"} has no handler, a row for what is no longer there; gppufs drops it '
                             'when it next lists the folder, and the index is sent again')
        created = row.get('created_at') or (datetime.fromtimestamp(row['created']).astimezone().isoformat() if row.get('created') else None)
        handler = own['handlers'][0]
        found.append({'id': own['id'], 'path': path, 'type': 'file' if handler in INSTANCE_KINDS else handler,
                      'kind': handler if handler in INSTANCE_KINDS else None, 'created': created,
                      'file': {'kind': own['type'], 'size': own.get('size'), 'files': own.get('files'), 'folders': own.get('folders'),
                               'modified': own.get('modified_at'), 'created': created, 'content_type': row.get('content_type'),
                               'columns': row.get('columns') or {}},
                      'instance': {'size': own.get('size'), 'modified': own.get('modified_at')}})
    return sorted(found, key=lambda row: (row['path'].count('/') + bool(row['path']), row['path']))


class Catalog:
    """What is in Linked Data's locations: the catalog's database, Linked Data's fs, reached through its API by ld, a client whose
    base is Linked Data's /ld/v1. As Linked Data.md # FS has it, a file (fs.files) is what its instances are copies of, typed by the
    handler that reads it, a folder a file among them, and an instance (fs.instances) is one copy at one uri. Files make the tree:
    a file is inside the file of its folder (parent_id), a top folder's file inside the location whose uri it is; an instance is
    inside its file. The file of a copy under a location that a link (fs.links) links to another, a local synced folder to the
    cloud folder it copies, is at the linked location's uri and the same path below it, so every host's copy is an instance of the
    one file; elsewhere the file is at its instance's uri. Every index the Lake receives is loaded as the latest copy of its
    folder's, every file the Lake saves is recorded, and the catalog answers from the database alone. records reads Linked Data's
    location records, the items of GET /fs/locations."""

    def __init__(self, records: Callable[[], list[dict]], ld: Any) -> None:
        self.records = records
        self.ld = ld
        self._columns: list[str] | None = None   # .. columns(), read once and again after an m365 index is loaded
        self._received: dict[str, dict[str, Any]] = {}   # .. each folder whose index this process received, and how its load went
        self._guard = RLock()

    def _get(self, route: str, **params: Any) -> Any:
        r = self.ld.get(route, params=params)
        r.raise_for_status()
        return r.json()

    def _all(self, table: str, filters: dict[str, Any], **params: Any) -> Iterator[dict[str, Any]]:
        """The records of fs.files or fs.instances, table, that filters selects, a page at a time."""
        cursor = None
        while True:
            page = self._get(f'/fs/{table}', filters=json.dumps(filters), limit=PAGE, **params, **({'cursor': cursor} if cursor else {}))
            yield from page['items']
            if not (cursor := page.get('next')):
                return

    def _places(self) -> dict[str, dict[str, Any]]:
        """Linked Data's locations by their uris, each without a closing /."""
        return {r['meta']['uri'].rstrip('/'): r for r in self.records() if r['meta'].get('uri')}

    def _first(self, table: str, filters: dict[str, Any], flagged: bool) -> dict[str, Any] | None:
        """The file or the instance filters select, in sight; with flagged, one flagged deleted too, one in sight first."""
        filters = filters | ({'flags': {'$gte': 0}} if flagged else {})
        items = self._get(f'/fs/{table}', filters=json.dumps(filters), sort='flags:asc', limit=1)['items']
        return items[0] if items else None

    def _top(self, table: str, uri: str, flagged: bool, places: dict[str, dict[str, Any]] | None = None
             ) -> tuple[dict[str, Any] | None, str]:
        """Where the tree a uri is in starts, and the path below it: the file or the instance at the address of the deepest location
        at or above the uri, inside that location; where no location is, the one with no parent at or above it, which keeps its
        own address. None when the catalog holds none."""
        places = self._places() if places is None else places
        if (at := max((u for u in places if _below(u, uri) is not None), key=len, default=None)) is not None:
            return self._first(table, {'parent_id': {'$eq': places[at]['id']}}, flagged), _below(at, uri)
        parts = uri.rstrip('/').split('/')
        above = ['/'.join(parts[:n]) for n in range(len(parts), 3, -1)]   # .. the uri and each folder above it, below its host
        if not above:
            return None, ''
        found = self._get(f'/fs/{table}', filters=json.dumps({'meta.uri': {'$in': above}, 'flags': {'$gte': 0}}), limit=len(above))['items']
        found = sorted((r for r in found if not r['parent_id'] and (flagged or not r['flags'] & DELETED)),
                       key=lambda r: (-len(r['meta']['uri']), r['flags']))
        return (found[0], _below(found[0]['meta']['uri'], uri)) if found else (None, '')

    def _at(self, table: str, uri: str, flagged: bool = False, places: dict[str, dict[str, Any]] | None = None) -> dict[str, Any] | None:
        """The file or the instance at a uri, found by name from where its tree starts, in sight; with flagged, one flagged deleted
        too, one in sight first, as a write un-deletes what it writes again. None when the catalog holds none."""
        found, below = self._top(table, uri, flagged, places)
        for name in below.split('/') if below else ():
            if found is None:
                return None
            found = self._first(table, {'parent_id': {'$eq': found['id']}, 'meta.display_name': {'$eq': name}}, flagged)
        return found

    def _tree(self, table: str, top: dict[str, Any], uri: str, held: Callable[[dict[str, Any]], bool] | None = None,
              left: dict[str, dict[str, Any]] | None = None) -> dict[str, dict[str, Any]]:
        """A file or an instance at a uri and everything inside it, those flagged deleted among them, by their uris, one in sight at
        a uri before one flagged; held names what another holds, left out with what is inside it and put in left by its uri."""
        found, level = {uri: top}, {top['id']: uri}
        while level:
            ids, inside = list(level), {}
            for some in (ids[n:n + IDS] for n in range(0, len(ids), IDS)):
                for r in self._all(table, {'parent_id': {'$in': some}, 'flags': {'$gte': 0}}):
                    at = _address(level[r['parent_id']], r['meta']['display_name'])
                    if held and held(r):
                        if left is not None:
                            left[at] = r
                        continue
                    if at not in found or found[at]['flags'] & DELETED:
                        found[at] = r
                    inside[r['id']] = at
            level = inside
        return found

    def _address_of(self, r: dict[str, Any], table: str) -> str | None:
        """Where a file or an instance is: the address of the location its tree starts in, or of the one at its top with no parent,
        and the names down to it."""
        names = []
        while True:
            if (parent := r['parent_id']) is None:
                return _address(r['meta']['uri'], '/'.join(reversed(names))) if r['meta'].get('uri') else None
            if parent.startswith('1001'):   # .. a location (Linked Data.md # fs: 0x1001)
                place = next((p for p in self.records() if p['id'] == parent), None)
                return _address(place['meta']['uri'], '/'.join(reversed(names))) if place and place['meta'].get('uri') else None
            names.append(r['meta']['display_name'])
            r = self._get(f'/fs/{table}/{parent}')

    def _index(self, r: dict[str, Any]) -> bool:
        """Whether an instance is the folder of an index, whose load stamps it loaded."""
        return 'loaded' in r['data']

    def _inside(self, id: str) -> Iterator[dict[str, Any]]:
        """The files directly inside one, by name."""
        return self._all('files', {'parent_id': {'$eq': id}}, sort='meta.display_name:asc')

    def _put(self, table: str, id: str, type: str, parent: str | None, uri: str, data: dict[str, Any],
             span: dict[str, Any] | None = None, kind: str | None = None, name: str | None = None) -> None:
        """A file or an instance written by its id, inside its parent under its name, its address its parent's and its name: only
        one with no parent keeps its address. One flagged deleted, a copy of it back in an index or the Lake, is un-deleted first
        (# Flags), so it keeps its id, its links and its place on a timeline."""
        meta = {'display_name': _name(uri) if name is None else name} | ({} if parent else {'uri': uri})
        body = {'type': type, 'status': str(Status.ACTIVE), 'parent_id': parent, 'data': data, 'span': span, 'meta': meta} \
            | ({'kind': kind} if kind else {})
        r = self.ld.put(f'/fs/{table}/{id}', json=body)
        if r.status_code == 422 and (held := self.ld.get(f'/fs/{table}/{id}')).is_success and held.json()['flags'] & DELETED:
            self.ld.put(f'/fs/{table}/{id}', json={'flags': held.json()['flags'] & ~DELETED}).raise_for_status()   # .. un-delete: only its flags
            r = self.ld.put(f'/fs/{table}/{id}', json=body)
        r.raise_for_status()

    def _delete(self, table: str, id: str) -> None:
        """A file or an instance flagged deleted (# Flags): kept, read only and out of sight until it is un-deleted."""
        self.ld.delete(f'/fs/{table}/{id}').raise_for_status()

    def _linked(self) -> dict[str, str]:
        """Each location a link links to another, by its uri, the linked location's uri: a local synced folder's cloud folder."""
        by_id = {r['id']: r['meta'].get('uri') for r in self.records()}
        cursor, linked = None, {}
        while True:
            page = self._get('/fs/links', limit=PAGE, **({'cursor': cursor} if cursor else {}))
            for link in page['items']:
                if by_id.get(link['from_id']) and by_id.get(link['to_id']):
                    linked[by_id[link['from_id']].rstrip('/')] = by_id[link['to_id']].rstrip('/')
            if not (cursor := page.get('next')):
                return linked

    def _file_of(self, uri: str, linked: dict[str, str] | None = None) -> str:
        """The uri of the file a copy at uri is an instance of: below the deepest location at or above it that is linked to
        another, the linked location's uri and the same path below it; elsewhere uri itself."""
        linked = self._linked() if linked is None else linked
        for local in sorted(linked, key=len, reverse=True):
            if (below := _below(local, uri)) is not None:
                return _address(linked[local], below)
        return uri

    def _inside_of(self, table: str, uri: str) -> str | None:
        """The id of what the file or the instance at a uri is inside: the location whose uri it is, else the file or the instance of
        the folder holding it, made when the catalog holds none; none at the top of its host or tenant, where no location is."""
        places = self._places()
        if (location := places.get(uri.rstrip('/'))) is not None:
            return location['id']
        above = uri.rstrip('/').rpartition('/')[0]
        if urlsplit(above).path in ('', '/') and above.rstrip('/') not in places:
            return None
        if (found := self._at(table, above, flagged=True, places=places)) is not None:
            if found['flags'] & DELETED:
                self._put(table, found['id'], found['type'], found['parent_id'], above, found['data'], span=found['span'],
                          kind=found.get('kind'), name=found['meta']['display_name'])
            return found['id']
        made = str(uuid_create(Shard.FS_FILES if table == 'files' else Shard.FS_INSTANCES))
        self._put(table, made, 'folder' if table == 'files' else 'instance', self._inside_of(table, above), above,
                  {'kind': 'folder'} if table == 'files' else {})
        return made

    def _parent(self, uri: str) -> str | None:
        """What the file at a uri is inside (_inside_of)."""
        return self._inside_of('files', uri)

    def _copies(self, uri: str, linked: dict[str, str] | None = None) -> list[str]:
        """The uris every copy of the file at a uri can be at: its own, and the same path below each location a link links to the
        location it is in, a local synced folder of its cloud folder."""
        linked = self._linked() if linked is None else linked
        return [uri] + [_address(local, below) for local, cloud in linked.items() if (below := _below(cloud, uri)) is not None]

    def _orphans(self, copies: set[str]) -> None:
        """The files of copies, uris whose instances are gone, each found by its uri, flagged deleted when it is left with no
        instance in sight at any of its copies' uris and no file in sight inside it, the deepest first; it keeps its record, its
        links and its place on a timeline."""
        linked = self._linked()
        for uri in sorted({self._file_of(copy, linked) for copy in copies}, key=len, reverse=True):
            file = self._at('files', uri)
            if file is not None and not any(self._at('instances', copy) for copy in self._copies(uri, linked)) \
                    and not self._get('/fs/files', filters=json.dumps({'parent_id': {'$eq': file['id']}}), limit=1)['items']:
                self._delete('files', file['id'])

    def load(self, source: str, copy: Path) -> None:
        """An index the Lake received, copy on this host, loaded as the latest copy of its folder's: source is the uri it came from,
        its folder's uri as Linked Data names it and the index's name (FileIndexer's store.send). Each row is put as its instance,
        by its gppufs id, inside its file, which is found by its uri or made once, and un-deleted when it was flagged deleted; what the
        folder's earlier copy held and this one does not is flagged deleted (# Flags), and a file left with no instance with it. An
        index whose rows have no ids is refused. How the load goes is kept for loaded()."""
        folder = self.received(source)
        try:
            self._load(folder, copy)
        except BaseException as error:
            with self._guard:
                self._received[folder] |= {'loading': False, 'error': f'{type(error).__name__}: {error}'}
            raise
        with self._guard:
            self._received[folder] |= {'loading': False, 'error': None}

    def received(self, source: str) -> str:
        """An index from source received, its load to come, and the folder it is of; loaded() answers it as loading until it is
        loaded."""
        folder = source.rpartition('/')[0]
        with self._guard:
            if not self._received.get(folder, {}).get('loading'):
                self._received[folder] = {'received': datetime.now().astimezone().isoformat(), 'loading': True, 'error': None}
        return folder

    def _load(self, folder: str, copy: Path) -> None:
        held = rows(copy)
        if not held or held[0]['path']:
            raise ValueError(f'{folder}: the index holds no row for its folder')
        top = self._file_of(folder)
        file, copy = self._at('files', top, flagged=True), self._at('instances', folder, flagged=True)
        files = self._tree('files', file, top) if file else {}
        deeper: dict[str, dict[str, Any]] = {}   # .. the folders of the indexes inside this one, by their uris
        instances = self._tree('instances', copy, folder, held=self._index, left=deeper) if copy else {}   # .. what this index put there
        ids: dict[str, str] = {}   # .. each row's path -> its file's id
        copies = {row['path']: row['id'] for row in held}   # .. each row's path -> its instance's id, its gppufs id
        inside: dict[str, str | None] = {}   # .. each row's path -> the id of what its instance is inside
        for row in held:
            path = row['path']
            uri, at = _address(top, path), _address(folder, path)
            found = files.get(uri)
            ids[path] = found['id'] if found else str(uuid_create(Shard.FS_FILES))
            start = _earliest(row['created'], ((found or {}).get('span') or {}).get('start'))
            above = path.rpartition('/')[0] if path else None
            parent = ids[above] if above in ids else self._parent(uri)   # .. a row whose folder the index holds no row for: that folder's file
            name = path.rpartition('/')[2] if path else None   # .. as the index names it; the folder's own as its uri does
            self._put('files', ids[path], row['type'], parent, uri,
                      row['file'], span={'start': start, 'end': None, 'bounds': '[)'} if start else None, name=name)
            # .. its folder's instance; the folder's own, and a row whose folder the index holds no row for, inside the location at its address or the instance of the folder holding it, found or made
            inside[path] = copies[above] if above in copies else self._inside_of('instances', at)
            self._put('instances', row['id'], 'instance', inside[path], at, row['instance'], kind=row['kind'], name=name)
        for at, inner in deeper.items():   # .. an index inside this one stays inside its folder's instance, under its id in this copy
            above = _below(folder, at).rpartition('/')[0]
            if above in copies and inner['parent_id'] != copies[above] and not inner['flags'] & DELETED:
                self._put('instances', inner['id'], inner['type'], copies[above], at, inner['data'], kind=inner.get('kind'),
                          name=inner['meta']['display_name'])
        kept, left = {row['id'] for row in held}, set()
        for at, instance in instances.items():
            if instance['id'] not in kept and not instance['flags'] & DELETED:   # .. gone from the latest copy
                self._delete('instances', instance['id'])
                left.add(at)
        self._orphans(left)
        root = held[0]   # .. the folder's own instance, stamped loaded last, so a load that fails before its end is never taken as loaded
        self._put('instances', root['id'], 'instance', inside[''], folder,
                  root['instance'] | {'loaded': datetime.now().astimezone().isoformat()}, kind=root['kind'])
        if urlsplit(top).scheme == 'm365':
            self._columns = None

    def record(self, uri: str, type: str, data: dict[str, Any]) -> dict[str, Any]:
        """A file the Lake holds at uri recorded as what its handler read, type and data: its file and its instance, each keeping
        the record the catalog has for it; the file as the catalog lists it."""
        file, instance = self._at('files', uri, flagged=True), self._at('instances', uri, flagged=True)
        id = file['id'] if file else str(uuid_create(Shard.FS_FILES))
        self._put('files', id, type, file['parent_id'] if file else self._parent(uri), uri, data)
        self._put('instances', instance['id'] if instance else str(uuid_create(Shard.FS_INSTANCES)), 'instance',
                  instance['parent_id'] if instance else self._inside_of('instances', uri), uri,
                  {'size': data.get('size'), 'modified': data.get('modified')})
        return self.info(uri)

    def locations(self) -> list[dict[str, Any]]:
        """Linked Data's locations the catalog holds the folder of, with every location above them, so they make one tree: each
        its id, name, canonical address, parent's id and whether the catalog holds its folder."""
        records = {r['id']: r for r in self.records() if r['meta'].get('uri')}
        linked, places = self._linked(), self._places()
        indexed = {id for id, r in records.items() if self._at('files', self._file_of(r['meta']['uri'], linked), places=places) is not None}
        kept: set[str] = set()
        for id in indexed:
            while id in records and id not in kept:
                kept.add(id)
                id = records[id]['parent_id']
        return [{'id': id, 'name': records[id]['meta'].get('display_name'), 'canonical': records[id]['meta']['uri'],
                 'parent': records[id]['parent_id'] if records[id]['parent_id'] in kept else None, 'indexed': id in indexed}
                for id in kept]

    def columns(self) -> list[str]:
        """The columns an entry is described by, by their internal names: its content type, then each column SharePoint gave some
        of its items and not every one, those carried most first. Every item carries SharePoint's own columns, its file name, its
        version, who edited it; what only some carry is what a library or a content type adds, a statement's period, a tax form's
        year. Read from every m365 file, the store whose listing carries them."""
        if self._columns is None:
            counted, items, places = Counter(), 0, self._places()
            held_by = [self._at('files', uri, places=places) for uri in places if uri.startswith('m365://')]
            for file in (r for top in held_by if top for r in self._tree('files', top, '').values() if not r['flags'] & DELETED):
                if held := file['data'].get('columns'):
                    items += 1
                    counted.update(held.keys())
            self._columns = ['ContentType'] + [name for name, n in sorted(counted.items(), key=lambda c: (-c[1], c[0])) if n < items]
        return self._columns

    def _entry(self, file: dict[str, Any]) -> dict[str, Any]:
        """A file as the catalog lists it: its id, kind, name, size, totals, when it was modified and created, and its content type
        and the text of its columns where its store gave them."""
        data, held = file['data'], file['data'].get('columns') or {}
        return {'id': file['id'], 'kind': data.get('kind'), 'name': file['meta'].get('display_name'), 'size': data.get('size'),
                'files': data.get('files'), 'folders': data.get('folders'), 'modified': data.get('modified'), 'created': data.get('created'),
                'content_type': data.get('content_type'),
                'columns': {name: text for name in self.columns() if (text := _text(held.get(name)))}}

    def _uri(self, location: str) -> str:
        """A location's uri, by its Linked Data id."""
        for r in self.records():
            if r['id'] == location and r['meta'].get('uri'):
                return r['meta']['uri']
        raise LookupError(f'location {location}: Linked Data has no location with a uri by that id')

    def _held(self, uri: str) -> dict[str, Any]:
        """The file a copy at uri is an instance of."""
        if (found := self._at('files', self._file_of(uri))) is None:
            raise LookupError(f'{uri}: the catalog holds nothing there')
        return found

    def entries(self, location: str | None = None, parent: UUID | None = None, path: str | None = None,
                uri: str | None = None) -> Iterator[dict[str, Any]]:
        """What is directly inside a file, parent, at a location's root, in the folder a path names as the desktop shows the
        catalog, or at a uri, by name, each with the text of its columns. What is asked for is found before the first row is."""
        if parent is not None:
            id = self.entry(parent)['id']
        elif path is not None:
            if not path.strip('/'):
                return iter(())   # .. the catalog's root holds only locations
            found, below = where(paths(self.locations()), path)
            if found is None:
                raise LookupError(f'{path}: the catalog holds no location there')
            if not below and not found['indexed']:
                return iter(())
            id = self._held(_address(found['canonical'], below))['id']
        else:
            id = self._held(uri if uri is not None else self._uri(location))['id']
        return (self._entry(file) for file in self._inside(id))

    def at(self, location: str, path: str) -> UUID:
        """The id of the file path names below a location's root."""
        if not path.strip('/'):
            raise LookupError(f'location {location}: an empty path names its root, which is no entry')
        return UUID(self._held(_address(self._uri(location), path.strip('/')))['id'])

    def entry(self, uid: UUID) -> dict[str, Any]:
        """One file by its id, with its uri, the id of what it is inside and its handler's type."""
        r = self.ld.get(f'/fs/files/{uid}')
        if r.status_code == 404 or (r.is_success and r.json()['flags'] & DELETED):
            raise LookupError(f'entry {uid}: the catalog holds no such entry')
        r.raise_for_status()
        file = r.json()
        return self._entry(file) | {'uri': self._address_of(file, 'files'), 'parent': file['parent_id'], 'type': file['type'],
                                    'span': file['span']}

    def info(self, uri: str) -> dict[str, Any]:
        """The file a copy at uri is an instance of, as entry() answers it."""
        return self.entry(UUID(self._held(uri)['id']))

    def file_at(self, uri: str, linked: dict[str, str] | None = None) -> str | None:
        """The id of the file a copy at a uri is an instance of, when the catalog holds that copy; none when it does not. linked is
        _linked()'s answer, read once by a caller asking for many."""
        if self._at('instances', uri) is None:
            return None
        found = self._at('files', self._file_of(uri, linked))
        return found['id'] if found else None

    def instances(self, uri: str) -> list[dict[str, Any]]:
        """The copies of the file a copy at uri is an instance of: each its id, uri and kind."""
        linked = self._linked()
        self._held(uri)
        return [{'id': r['id'], 'uri': copy, 'kind': r.get('kind')}
                for copy in self._copies(self._file_of(uri, linked), linked) if (r := self._at('instances', copy))]

    def loaded(self, folder: str) -> dict[str, Any]:
        """The copy of a folder's index the catalog holds and the one it received last: when it was loaded, from the database; when
        this process received one, whether it is still loading and why its load failed. An indexer sends an index written since
        the copy it received, or one the catalog lacks."""
        found = self._at('instances', folder)
        held = found is not None and self._index(found)
        with self._guard:
            state = dict(self._received.get(folder, {}))
        if not held and not state:
            raise LookupError(f'{folder}: the catalog holds no index of it')
        return {'folder': folder, 'loaded': found['data'].get('loaded') if held else None, 'received': state.get('received'),
                'loading': state.get('loading', False), 'error': state.get('error')}

    def unload(self, folder: str) -> None:
        """Everything a folder's index put in the catalog flagged deleted: its instances, and each file left with no instance, as
        when the folder is no longer indexed."""
        left = set()
        copy = self._at('instances', folder)
        for at, instance in (self._tree('instances', copy, folder, held=self._index) if copy and self._index(copy) else {}).items():
            if not instance['flags'] & DELETED:
                self._delete('instances', instance['id'])
                left.add(at)
        if not left:
            raise LookupError(f'{folder}: the catalog holds no index of it')
        self._orphans(left)

    def forget(self, uri: str) -> None:
        """The file the Lake held at a uri, removed from there, flagged deleted in the catalog: its instance, and its file with it."""
        instance = self._at('instances', uri)
        if instance is None:
            raise LookupError(f'{uri}: the catalog holds nothing there')
        self._delete('instances', instance['id'])
        self._orphans({uri})


def api(catalog: Catalog):
    """catalog as REST resources, a FastAPI app an APIApp serves at /lake/catalog, mounted before the Lake's at /lake, whose paths
    are uris and would take it. Needs FastAPI (the `ld` extra).

    GET /locations                  Linked Data's locations the catalog holds the folder of, as one tree
    GET /locations/{id}/entries     what is at a location's root, a line of JSON each, by name
    GET /locations/{id}/entry?path= the entry path names below a location's root
    GET /entries/{uid}              one entry by its gppufs id
    GET /entries/{uid}/entries      what is directly inside an entry, a line of JSON each, by name
    GET /entries?path=              what is directly inside the folder path names as the desktop shows the catalog, a line each
    GET /columns                    the columns an entry is described by, each its internal name and its name in words
    GET /indexes?folder=            the copy of the index of the folder a uri names the catalog holds, and the one it received last

    An entry listed carries the text of its columns. What the catalog does not hold answers 404 with its error."""
    from fastapi import FastAPI, Response
    from fastapi.responses import StreamingResponse

    def reply(payload: Any, status: int = 200) -> Response:
        return Response(json.dumps(payload, default=_json, ensure_ascii=False), status_code=status, media_type='application/json; charset=utf-8')

    def lines(rows: Iterator[dict[str, Any]]) -> StreamingResponse:
        return StreamingResponse((json.dumps(row, default=_json, ensure_ascii=False) + '\n' for row in rows),
                                 media_type='application/x-ndjson; charset=utf-8')   # .. as a client takes text without one differs

    app = FastAPI(title='Catalog')
    app.add_exception_handler(LookupError, lambda request, error: reply({'error': str(error)}, 404))

    @app.get('/locations')
    def locations():
        return reply(catalog.locations())

    @app.get('/locations/{id}/entries')
    def at_root(id: str):
        return lines(catalog.entries(location=id))

    @app.get('/locations/{id}/entry')
    def entry_at(id: str, path: str):
        return reply(catalog.entry(catalog.at(id, path)))

    @app.get('/entries/{uid}')
    def entry(uid: UUID):
        return reply(catalog.entry(uid))

    @app.get('/entries/{uid}/entries')
    def inside(uid: UUID):
        return lines(catalog.entries(parent=uid))

    @app.get('/entries')
    def at_path(path: str):
        return lines(catalog.entries(path=path))

    @app.get('/columns')
    def columns():
        return reply([{'name': name, 'label': label(name)} for name in catalog.columns()])

    @app.get('/indexes')
    def indexes(folder: str):
        return reply(catalog.loaded(folder))

    return app


DEFAULT_CATALOG_URL = 'https://api.karel.in/ld/v1/fs'


def _seconds(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        return value.timestamp()
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace('Z', '+00:00')).timestamp()
    except ValueError:
        return None


def _normalize_fs_api_url(url: str) -> tuple[str, str]:
    """Normalize a catalog/LD API URL into `(origin, fs_prefix)`.

    Examples:
        - `https://api.karel.in/ld/v1/fs` -> `('https://api.karel.in', '/ld/v1/fs')`
        - `https://api.karel.in/ld/v1`    -> `('https://api.karel.in', '/ld/v1/fs')`
        - `https://api.karel.in`          -> `('https://api.karel.in', '/ld/v1/fs')`
        - `https://d26.karel.in`          -> `('https://d26.karel.in', '/api/fs')`
        - `http://testserver/api/fs`      -> `('http://testserver', '/api/fs')`
        - `http://testserver/ld/v1/fs`    -> `('http://testserver', '/ld/v1/fs')`
        - `http://testserver`             -> `('http://testserver', '/api/fs')`
    """
    raw = str(url or '').strip().rstrip('/')
    if not raw:
        return '', '/api/fs'
    parsed = urlsplit(raw)
    origin = f'{parsed.scheme}://{parsed.netloc}' if parsed.scheme and parsed.netloc else ''
    path = parsed.path.rstrip('/')
    path_ci = path.casefold()
    host_ci = (parsed.hostname or '').casefold()
    if path_ci.endswith('/ld/v1/fs') or path_ci.endswith('/api/fs'):
        return origin, path
    if path_ci.endswith('/ld/v1'):
        return origin, f'{path}/fs'
    if path_ci.endswith('/api'):
        return origin, f'{path}/fs'
    if not path and host_ci == 'api.karel.in':
        return origin, '/ld/v1/fs'
    if path:
        return origin, f'{path}/fs' if not path_ci.endswith('/fs') else path
    return origin, '/api/fs'


def _norm_local_posix(path: str | Path) -> str:
    text = str(path).replace('\\', '/')
    if re.fullmatch(r'[A-Za-z]:/?', text):
        return text[:2] + '/'
    return text.rstrip('/') or '/'


def _path_key(path: str) -> str:
    return path.casefold() if os.name == 'nt' else path


def _local_root_for_location(loc: Mapping[str, Any], host: str) -> str | None:
    """Resolve the local POSIX folder path on `host` for a `fs.locations` item, or None."""
    loc_host = str(loc.get('host') or (loc.get('meta') or {}).get('host') or (loc.get('data') or {}).get('host') or '').split('.')[0].casefold()
    local_path = loc.get('local_path') or (loc.get('data') or {}).get('local_path')
    if local_path:
        if not loc_host or loc_host == host:
            return _norm_local_posix(str(local_path))
    uri = str(loc.get('uri') or (loc.get('meta') or {}).get('uri') or '').strip()
    if uri.casefold().startswith('file://'):
        parsed = urlsplit(uri)
        netloc = parsed.netloc.split('.')[0].casefold()
        if netloc and netloc != host:
            return None
        path = unquote(parsed.path)
        if len(path) >= 3 and path[0] == '/' and path[2] == ':':
            path = path[1:]
        if path and path != '/':
            return _norm_local_posix(path)
    return None


class CatalogFileSystem(AbstractFileSystem):
    """Read-only fsspec catalog filesystem backed by LD 0.4.1 `/ld/v1/fs` (`d26.fs.*`).

    Replaces both dead `/lake/catalog` and `d26fs.py` with one unified catalog backend for `gppufs`:
    - Browses locations, folders, files, and indexed archive contents (including SharePoint/OneDrive
      archives) over `GET /ld/v1/fs/{locations,browse,search,archives,links}` with zero live Graph calls
      and zero archive extraction.
    - Supports virtual hierarchy paths (`/karelin/SharePoint/.../map.zip/layers/grid.shp`),
      `catalog://...` paths, and canonical URIs (`m365://...`, `file://...`), following `synced_to`
      links transparently.
    - Enriches local `gppufs` entries for synced folders (e.g. `D:\\Karelin`, `D:\\OneDrive - Karelin`)
      in memory and ephemeral `C:\\.cache\\gppufs\\catalog` without ever modifying `.gppufs.sqlite`
      sidecars on disk.
    """

    protocol = 'catalog'
    cachable = False

    def __init__(
        self,
        url: str = DEFAULT_CATALOG_URL,
        *,
        client: Any = None,
        include_hidden: bool = False,
        show_archives_as_dirs: bool = True,
        offline_only: bool = False,
        host: str | None = None,
        cache_dir: Path | None = None,
        cache_ttl: float = 300.0,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.url = str(url or '').strip()
        self._origin, self.fs_prefix = _normalize_fs_api_url(self.url)
        if client is not None:
            self.client = client
        else:
            import httpx
            self.client = httpx.Client(base_url=self._origin, timeout=120.0)
        self.include_hidden = bool(include_hidden)
        self.show_archives_as_dirs = bool(show_archives_as_dirs)
        self.offline_only = bool(offline_only)
        self.host = (str(host).strip() if host else socket.gethostname()).split('.')[0].casefold()
        self.cache_dir = Path(cache_dir) if cache_dir is not None else (CACHE / 'gppufs' / 'catalog')
        self.cache_ttl = float(cache_ttl)
        self._lock = RLock()
        self._loc_by_id: dict[str, dict[str, Any]] | None = None
        self._loc_by_path: dict[str, dict[str, Any]] | None = None
        self._loc_by_path_ci: dict[str, str] | None = None
        self._loc_by_uri: dict[str, dict[str, Any]] | None = None
        self._loc_by_uri_ci: dict[str, dict[str, Any]] | None = None
        self._loc_path_by_id: dict[str, str] | None = None
        self._loc_children: dict[str | None, list[dict[str, Any]]] | None = None
        self._local_roots: list[tuple[str, str, dict[str, Any]]] | None = None
        self._synced_cache: dict[str, tuple[str | None, str | None]] = {}
        self._folder_cache: dict[str, tuple[float, dict[str, dict[str, Any]]]] = {}

    def refresh_locations(self) -> None:
        """Clear cached locations, synced_to mappings, and in-memory folder enrichment cache."""
        with self._lock:
            self._loc_by_id = None
            self._loc_by_path = None
            self._loc_by_path_ci = None
            self._loc_by_uri = None
            self._loc_by_uri_ci = None
            self._loc_path_by_id = None
            self._loc_children = None
            self._local_roots = None
            self._synced_cache.clear()
            self._folder_cache.clear()

    @classmethod
    def _strip_protocol(cls, path: str | list[str]) -> Any:
        if isinstance(path, list):
            return [cls._strip_protocol(p) for p in path]
        text = str(path or '').strip()
        if text.startswith('catalog://'):
            text = text[len('catalog://'):]
        return text

    def unstrip_protocol(self, name: str) -> str:
        text = str(name or '')
        if '://' in text:
            return text
        return f'catalog://{text.lstrip("/")}' if text else 'catalog://'

    @staticmethod
    def _is_canonical_uri(path: str) -> bool:
        return '://' in path and not path.startswith('catalog://')

    def _get_json(self, route: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        clean_params = {k: v for k, v in (params or {}).items() if v is not None and v != ''}
        resp = self.client.get(f'{self.fs_prefix}{route}', params=clean_params)
        if resp.status_code == 404:
            raise FileNotFoundError(f'{self.fs_prefix}{route}: {resp.text[:300]}')
        resp.raise_for_status()
        return resp.json()

    def _browse_all(self, *, node_id: str | None = None, uri: str | None = None, limit: int = 1000) -> dict[str, Any]:
        """Fetch a complete `/browse` response, paging through all items when `total > limit`."""
        params: dict[str, Any] = {'limit': limit, 'offset': 0}
        if node_id:
            params['node_id'] = node_id
        elif uri:
            params['uri'] = uri
        if self.include_hidden:
            params['show_hidden'] = 'true'
        first = self._get_json('/browse', params)
        items = list(first.get('items') or [])
        total = int(first.get('total') or len(items))
        offset = len(items)
        while offset < total and items:
            page = self._get_json('/browse', {**params, 'offset': offset})
            batch = list(page.get('items') or [])
            if not batch:
                break
            items.extend(batch)
            offset += len(batch)
        return {**first, 'items': items, 'total': total}

    def _ensure_locations(self) -> None:
        with self._lock:
            if self._loc_by_id is not None:
                return
            payload = self._get_json('/locations')
            raw_items = payload.get('items') if isinstance(payload, Mapping) else payload
            rows = [dict(r) for r in (raw_items or ())]
            by_id: dict[str, dict[str, Any]] = {}
            for r in rows:
                lid = str(r['id'])
                meta = dict(r.get('meta') or {})
                data = dict(r.get('data') or {})
                uri = r.get('uri') or meta.get('uri')
                display_name = str(
                    r.get('display_name') or r.get('title') or meta.get('display_name') or uri or lid
                )
                norm = {
                    **r,
                    'id': lid,
                    'parent_id': str(r['parent_id']) if r.get('parent_id') else None,
                    'display_name': display_name,
                    'uri': str(uri).rstrip('/') if uri else None,
                    'data': data,
                    'meta': meta,
                }
                by_id[lid] = norm
                if norm.get('synced_to_id') or norm.get('synced_to_uri'):
                    self._synced_cache[lid] = (
                        str(norm['synced_to_id']) if norm.get('synced_to_id') else None,
                        str(norm['synced_to_uri']).rstrip('/') if norm.get('synced_to_uri') else None,
                    )

            children: dict[str | None, list[dict[str, Any]]] = {}
            for r in by_id.values():
                pid = r['parent_id'] if r['parent_id'] in by_id else None
                children.setdefault(pid, []).append(r)
            for kids in children.values():
                kids.sort(key=lambda x: (x['display_name'].casefold(), x['id']))

            name_counts = Counter(
                (r['parent_id'] if r['parent_id'] in by_id else None, r['display_name'].replace('/', '_').casefold())
                for r in by_id.values()
            )
            suffix_counts = Counter(
                (r['parent_id'] if r['parent_id'] in by_id else None, r['display_name'].replace('/', '_').casefold(), r['id'][-8:].casefold())
                for r in by_id.values()
            )
            path_by_id: dict[str, str] = {}
            by_path: dict[str, dict[str, Any]] = {}
            by_path_ci: dict[str, str] = {}
            by_uri: dict[str, dict[str, Any]] = {}
            by_uri_ci: dict[str, dict[str, Any]] = {}

            def _build_path(lid: str, seen: set[str]) -> str:
                if lid in path_by_id:
                    return path_by_id[lid]
                if lid in seen:
                    return lid
                seen.add(lid)
                rec = by_id[lid]
                pid = rec['parent_id'] if rec['parent_id'] in by_id else None
                raw_name = rec['display_name'].replace('/', '_')
                name_key = (pid, raw_name.casefold())
                if name_counts[name_key] == 1:
                    seg = raw_name
                elif suffix_counts[(pid, raw_name.casefold(), lid[-8:].casefold())] == 1:
                    # ShardUUIDv8 prefixes share shard+version+high-timestamp (e.g. `10010101`);
                    # disambiguate colliding siblings with the random trailing 8 chars.
                    seg = f'{raw_name} ({lid[-8:]})'
                else:
                    seg = f'{raw_name} ({lid})'
                full = f'{_build_path(pid, seen)}/{seg}' if pid else seg
                path_by_id[lid] = full
                by_path[full] = rec
                by_path_ci[full.casefold()] = full
                if rec['uri']:
                    by_uri[rec['uri']] = rec
                    by_uri_ci[rec['uri'].casefold()] = rec
                return full

            for lid in by_id:
                _build_path(lid, set())

            local_roots: list[tuple[str, str, dict[str, Any]]] = []
            for rec in by_id.values():
                lroot = _local_root_for_location(rec, self.host)
                if lroot:
                    local_roots.append((lroot, _path_key(lroot), rec))
            local_roots.sort(
                key=lambda item: (
                    len(item[0]),
                    1 if str(item[2].get('uri') or '').casefold().startswith('file://') else 0,
                ),
                reverse=True,
            )

            self._loc_by_id = by_id
            self._loc_by_path = by_path
            self._loc_by_path_ci = by_path_ci
            self._loc_by_uri = by_uri
            self._loc_by_uri_ci = by_uri_ci
            self._loc_path_by_id = path_by_id
            self._loc_children = children
            self._local_roots = local_roots

    def _synced_for_location(self, loc_id: str) -> tuple[str | None, str | None]:
        """Return `(synced_to_id, synced_to_uri)` for a location, querying `/browse?node_id=...&limit=1` once if needed."""
        with self._lock:
            if loc_id in self._synced_cache:
                return self._synced_cache[loc_id]
        try:
            payload = self._get_json('/browse', {'node_id': loc_id, 'limit': 1})
        except FileNotFoundError:
            res = (None, None)
        else:
            node = payload.get('node') or {}
            sid = str(node['synced_to_id']) if node.get('synced_to_id') else None
            suri = str(node['synced_to_uri']).rstrip('/') if node.get('synced_to_uri') else None
            if sid and not suri and self._loc_by_id and sid in self._loc_by_id:
                suri = self._loc_by_id[sid].get('uri')
            res = (sid, suri)
        with self._lock:
            self._synced_cache[loc_id] = res
        return res

    def _entry_from_location(self, loc: Mapping[str, Any], vpath: str) -> dict[str, Any]:
        sid, suri = self._synced_cache.get(str(loc['id']), (loc.get('synced_to_id'), loc.get('synced_to_uri')))
        entry: dict[str, Any] = {
            'name': vpath,
            'type': 'directory',
            'size': 0,
            'id': str(loc['id']),
            'parent_id': loc.get('parent_id'),
            'ld_type': loc.get('type') or 'location',
            'kind': loc.get('kind'),
            'status': loc.get('status'),
            'flags': int(loc.get('flags') or 0),
            'uri': loc.get('uri'),
            'is_location': True,
            'is_folder': False,
            'is_archive': False,
            'is_container': True,
            'in_archive': False,
            'web_url': loc.get('web_url') or (loc.get('data') or {}).get('web_url'),
            'synced_to_id': sid,
            'synced_to_uri': suri,
            'm365_tenant': loc.get('tenant') or (loc.get('data') or {}).get('m365_tenant'),
            'm365_drive_id': loc.get('drive_id') or (loc.get('data') or {}).get('m365_drive_id'),
        }
        if (mtime := _seconds(loc.get('updated'))) is not None:
            entry['mtime'] = mtime
        if (ctime := _seconds(loc.get('created'))) is not None:
            entry['ctime'] = ctime
        return entry

    def _entry_from_browse_item(self, item: Mapping[str, Any], vpath: str) -> dict[str, Any]:
        is_location = bool(item.get('is_location'))
        is_archive = bool(item.get('is_archive')) or item.get('type') == 'archive'
        is_folder = bool(item.get('is_folder')) or (
            not is_location and not is_archive and item.get('type') in (
                'folder', 'repo', 'project_folder', 'projects', 'work', 'sessionfolder',
            )
        )
        is_dir = is_location or is_folder or (is_archive and self.show_archives_as_dirs)
        raw_size = item.get('size')
        size = 0 if (is_location or is_folder) else int(raw_size or 0)
        entry: dict[str, Any] = {
            'name': vpath,
            'type': 'directory' if is_dir else 'file',
            'size': 0 if is_dir else size,
            'archive_size': size if is_archive else None,
            'id': str(item['id']),
            'parent_id': item.get('parent_id'),
            'display_name': item.get('display_name'),
            'ld_type': item.get('type') or ('location' if is_location else 'file'),
            'kind': item.get('kind'),
            'status': item.get('status'),
            'flags': int(item.get('flags') or 0),
            'uri': item.get('uri'),
            'is_location': is_location,
            'is_folder': is_folder,
            'is_archive': is_archive,
            'is_container': is_location or is_folder or is_archive,
            'in_archive': bool(item.get('in_archive') or item.get('is_archive_member')),
            'is_archive_member': bool(item.get('is_archive_member') or item.get('in_archive')),
            'archive_uri': item.get('archive_uri'),
            'member_path': item.get('member_path'),
            'archive_format': item.get('archive_format'),
            'archive_indexed': item.get('archive_indexed'),
            'compressed_size': item.get('compressed_size'),
            'members_files': item.get('members_files'),
            'members_folders': item.get('members_folders'),
            'members_bytes': item.get('members_bytes'),
            'web_url': item.get('web_url'),
            'm365_tenant': item.get('m365_tenant'),
            'm365_drive_id': item.get('m365_drive_id'),
            'synced_to_id': item.get('synced_to_id'),
            'synced_to_uri': item.get('synced_to_uri'),
            'doc_title': item.get('doc_title'),
            'doc_source': item.get('doc_source'),
            'file_class': item.get('file_class'),
            'tags': item.get('tags'),
            'ov_abstract': item.get('ov_abstract'),
            'obsidian_open_url': item.get('obsidian_open_url'),
        }
        mtime = _seconds(item.get('modified_at')) or _seconds(item.get('updated'))
        if mtime is not None:
            entry['mtime'] = mtime
        if (ctime := _seconds(item.get('created'))) is not None:
            entry['ctime'] = ctime
        return entry

    def _resolve_target(self, path: str) -> tuple[str, dict[str, Any] | None, str, list[dict[str, Any]] | None]:
        """Resolve virtual path or canonical URI to `(kind, row, display_path, prefetched_items)`.

        `kind` is `'root'`, `'location'`, or `'file'`. Raises `FileNotFoundError` if missing.
        """
        self._ensure_locations()
        assert self._loc_by_id is not None
        assert self._loc_by_path is not None
        assert self._loc_by_path_ci is not None
        assert self._loc_by_uri is not None
        assert self._loc_by_uri_ci is not None

        raw = self._strip_protocol(path)

        # 1. Direct canonical URI (`m365://...`, `file://...`, `smb://...`), accepting raw or percent-encoded forms
        if self._is_canonical_uri(raw):
            clean_uri = raw.rstrip('/')
            unquoted_uri = unquote(clean_uri).rstrip('/')
            uri_candidates = [clean_uri] + ([unquoted_uri] if unquoted_uri != clean_uri else [])
            for cand in uri_candidates:
                if cand in self._loc_by_uri:
                    return 'location', self._loc_by_uri[cand], cand, None
                if cand.casefold().startswith('file://') and cand.casefold() in self._loc_by_uri_ci:
                    matched = self._loc_by_uri_ci[cand.casefold()]
                    return 'location', matched, matched.get('uri') or cand, None
            for cand in uri_candidates:
                try:
                    resp = self._browse_all(uri=cand)
                    node = resp.get('node')
                    if node is not None:
                        kind = 'location' if node.get('is_location') else 'file'
                        return kind, node, node.get('uri') or cand, list(resp.get('items') or [])
                except FileNotFoundError:
                    pass
            # Check if a local synced URI maps onto a canonical remote URI
            for cand in uri_candidates:
                cand_ci = cand.casefold()
                is_file_uri = cand_ci.startswith('file://')
                for loc in sorted(self._loc_by_id.values(), key=lambda r: len(r.get('uri') or ''), reverse=True):
                    luri = loc.get('uri')
                    if not luri:
                        continue
                    matched_prefix = (
                        cand.startswith(luri + '/')
                        or (is_file_uri and cand_ci.startswith(luri.casefold() + '/'))
                    )
                    if matched_prefix:
                        _, suri = self._synced_for_location(loc['id'])
                        if suri:
                            mapped = suri + cand[len(luri):]
                            try:
                                resp = self._browse_all(uri=mapped)
                                node = resp.get('node')
                                if node is not None:
                                    kind = 'location' if node.get('is_location') else 'file'
                                    return kind, node, cand, list(resp.get('items') or [])
                            except FileNotFoundError:
                                continue
            raise FileNotFoundError(raw)

        # 2. Virtual hierarchy path
        clean = raw.strip('/')
        if not clean:
            return 'root', None, '', None

        if clean.casefold() in self._loc_by_path_ci:
            exact = self._loc_by_path_ci[clean.casefold()]
            return 'location', self._loc_by_path[exact], exact, None

        parts = [p for p in clean.split('/') if p]
        matched_loc: dict[str, Any] | None = None
        matched_prefix = ''
        rest_parts: list[str] = []
        for idx in range(len(parts), 0, -1):
            candidate = '/'.join(parts[:idx]).casefold()
            if candidate in self._loc_by_path_ci:
                matched_prefix = self._loc_by_path_ci[candidate]
                matched_loc = self._loc_by_path[matched_prefix]
                rest_parts = parts[idx:]
                break

        if matched_loc is None:
            raise FileNotFoundError(path)

        # Fast path: try direct URI lookup on synced_to target URI then location URI
        candidate_uris: list[str] = []
        _, suri = self._synced_for_location(matched_loc['id'])
        if suri:
            candidate_uris.append(f"{suri}/{'/'.join(rest_parts)}")
        if matched_loc.get('uri'):
            candidate_uris.append(f"{matched_loc['uri']}/{'/'.join(rest_parts)}")
        for cand_uri in candidate_uris:
            try:
                resp = self._browse_all(uri=cand_uri)
                node = resp.get('node')
                if node is not None:
                    return 'file', node, f"{matched_prefix}/{'/'.join(rest_parts)}", list(resp.get('items') or [])
            except FileNotFoundError:
                continue

        # Fallback: segment walk by display_name via `/browse?node_id=...`
        cur_node_id = matched_loc['id']
        cur_node: dict[str, Any] | None = None
        resolved_parts = [matched_prefix]
        for seg in rest_parts:
            resp = self._browse_all(node_id=cur_node_id)
            kids = list(resp.get('items') or [])
            hit = next((k for k in kids if str(k.get('display_name') or '') == seg), None)
            if hit is None:
                hit = next((k for k in kids if str(k.get('display_name') or '').casefold() == seg.casefold()), None)
            if hit is None:
                raise FileNotFoundError(path)
            cur_node = hit
            cur_node_id = str(hit['id'])
            resolved_parts.append(str(hit.get('display_name') or seg))

        if cur_node is None:
            raise FileNotFoundError(path)
        return 'file', cur_node, '/'.join(resolved_parts), None

    def info(self, path: str = '', **kwargs: Any) -> dict[str, Any]:
        """Return metadata for a root, location, folder, archive, or archive member from `/ld/v1/fs`."""
        kind, row, display_path, _ = self._resolve_target(path)
        if kind == 'root':
            return {'name': '', 'type': 'directory', 'size': 0, 'ld_type': 'root', 'is_location': True}
        assert row is not None
        if kind == 'location':
            self._synced_for_location(str(row['id']))
            return self._entry_from_location(row, display_path)
        return self._entry_from_browse_item(row, display_path)

    def ls(self, path: str = '', detail: bool = True, **kwargs: Any) -> list[dict[str, Any]] | list[str]:
        """List immediate children of a location, folder, or archive strictly from `/ld/v1/fs`."""
        kind, row, display_path, prefetched = self._resolve_target(path)
        use_uri_names = self._is_canonical_uri(display_path)
        rows: list[dict[str, Any]] = []

        if kind == 'root':
            assert self._loc_children is not None and self._loc_path_by_id is not None
            for child in self._loc_children.get(None, []):
                rows.append(self._entry_from_location(child, self._loc_path_by_id[child['id']]))
        elif kind == 'location':
            assert row is not None and self._loc_path_by_id is not None
            items = prefetched if prefetched is not None else list(self._browse_all(node_id=row['id']).get('items') or [])
            for item in items:
                if item.get('is_location'):
                    iid = str(item['id'])
                    cname = str(item.get('uri') or '') if use_uri_names else self._loc_path_by_id.get(iid, f"{display_path}/{item.get('display_name') or iid}")
                    rows.append(self._entry_from_browse_item(item, cname))
                else:
                    title = str(item.get('display_name') or item['id'])
                    cname = str(item.get('uri') or f'{display_path}/{title}') if use_uri_names else f'{display_path}/{title}'
                    rows.append(self._entry_from_browse_item(item, cname))
        else:
            assert row is not None
            entry = self._entry_from_browse_item(row, display_path)
            if entry['type'] != 'directory':
                return [entry] if detail else [entry['name']]
            items = prefetched if prefetched is not None else list(self._browse_all(node_id=row['id']).get('items') or [])
            for item in items:
                title = str(item.get('display_name') or item['id'])
                cname = str(item.get('uri') or f'{display_path}/{title}') if use_uri_names else f'{display_path}/{title}'
                rows.append(self._entry_from_browse_item(item, cname))

        return rows if detail else [r['name'] for r in rows]

    def find(
        self,
        path: str = '',
        maxdepth: int | None = None,
        withdirs: bool = False,
        detail: bool = False,
        **kwargs: Any,
    ) -> list[str] | dict[str, dict[str, Any]]:
        """Recursively find entries under a location, folder, or archive."""
        kind, row, display_path, prefetched = self._resolve_target(path)
        use_uri_names = self._is_canonical_uri(display_path)
        if kind == 'root':
            top = {'name': '', 'type': 'directory', 'size': 0, 'ld_type': 'root', 'is_location': True}
        else:
            assert row is not None
            if kind == 'location':
                self._synced_for_location(str(row['id']))
                top = self._entry_from_location(row, display_path)
            else:
                top = self._entry_from_browse_item(row, display_path)

        results: dict[str, dict[str, Any]] = {}
        if top['type'] != 'directory':
            return {top['name']: top} if detail else [top['name']]
        if withdirs:
            results[top['name']] = top

        visited_ids: set[str] = set()
        if row is not None:
            visited_ids.add(str(row['id']))

        def _format_children(parent_kind: str, parent_display: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
            assert self._loc_path_by_id is not None
            out: list[dict[str, Any]] = []
            for item in items:
                if parent_kind == 'location' and item.get('is_location'):
                    iid = str(item['id'])
                    cname = (
                        str(item.get('uri') or '')
                        if use_uri_names
                        else self._loc_path_by_id.get(iid, f"{parent_display}/{item.get('display_name') or iid}")
                    )
                else:
                    title = str(item.get('display_name') or item['id'])
                    cname = str(item.get('uri') or f'{parent_display}/{title}') if use_uri_names else f'{parent_display}/{title}'
                out.append(self._entry_from_browse_item(item, cname))
            return out

        def _walk(cur_kind: str, cur_id: str | None, cur_display: str, remaining: int | None, cur_prefetched: list[dict[str, Any]] | None = None) -> None:
            if remaining is not None and remaining <= 0:
                return
            next_rem = None if remaining is None else remaining - 1
            if cur_kind == 'root':
                assert self._loc_children is not None and self._loc_path_by_id is not None
                children = [
                    self._entry_from_location(child, self._loc_path_by_id[child['id']])
                    for child in self._loc_children.get(None, [])
                ]
            else:
                assert cur_id is not None
                raw_items = (
                    cur_prefetched
                    if cur_prefetched is not None
                    else list(self._browse_all(node_id=cur_id).get('items') or [])
                )
                children = _format_children(cur_kind, cur_display, raw_items)
            for item in children:
                if item['type'] == 'directory':
                    if withdirs:
                        results[item['name']] = item
                    cid = str(item['id'])
                    if cid not in visited_ids:
                        visited_ids.add(cid)
                        _walk('location' if item.get('is_location') else 'file', cid, item['name'], next_rem)
                else:
                    results[item['name']] = item

        _walk(kind, str(row['id']) if row is not None else None, display_path, maxdepth, prefetched)
        return results if detail else list(results.keys())

    def search(
        self,
        query: str,
        *,
        under: str | None = None,
        in_archive: bool | None = None,
        scheme: str | None = None,
        ld_type: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Search files, folders, and archive members through `GET /ld/v1/fs/search`."""
        under_uri: str | None = None
        if under:
            kind, row, _, _ = self._resolve_target(under)
            if kind == 'location' and row is not None:
                _, suri = self._synced_for_location(row['id'])
                under_uri = suri or row.get('uri')
            elif kind == 'file' and row is not None:
                under_uri = row.get('uri')
        params: dict[str, Any] = {'q': query, 'limit': limit}
        if in_archive is not None:
            params['in_archive'] = str(bool(in_archive)).lower()
        if scheme:
            params['scheme'] = scheme
        if ld_type:
            params['type'] = ld_type
        payload = self._get_json('/search', params)
        rows = [self._entry_from_browse_item(item, str(item.get('uri') or item['id'])) for item in (payload.get('items') or ())]
        if under_uri:
            prefix = under_uri.rstrip('/')
            rows = [r for r in rows if (r.get('uri') or '') == prefix or (r.get('uri') or '').startswith(prefix + '/')]
        return rows

    def archives(
        self,
        under: str | None = None,
        *,
        scheme: str | None = None,
        archive_format: str | None = None,
        indexed_only: bool = False,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """List archives stored in `d26.fs.files` through `GET /ld/v1/fs/archives`."""
        under_uri: str | None = None
        if under:
            kind, row, _, _ = self._resolve_target(under)
            if kind == 'location' and row is not None:
                _, suri = self._synced_for_location(row['id'])
                under_uri = suri or row.get('uri')
            elif kind == 'file' and row is not None:
                under_uri = row.get('uri')
        params: dict[str, Any] = {'limit': limit}
        if scheme == 'm365':
            params['source'] = 'm365'
        elif scheme == 'file':
            params['source'] = 'local'
        if archive_format:
            params['archive_format'] = archive_format
        if indexed_only:
            params['indexed'] = 'yes'
        payload = self._get_json('/archives', params)
        rows = [self._entry_from_browse_item(item, str(item.get('uri') or item['id'])) for item in (payload.get('items') or ())]
        if under_uri:
            prefix = under_uri.rstrip('/')
            rows = [r for r in rows if (r.get('uri') or '') == prefix or (r.get('uri') or '').startswith(prefix + '/')]
        return rows

    def links(self, path: str) -> list[dict[str, Any]]:
        """Return active LD links touching the location or file at `path` via `GET /ld/v1/fs/links`."""
        kind, row, _, _ = self._resolve_target(path)
        if kind == 'root' or row is None:
            return []
        payload = self._get_json('/links', {'id': str(row['id'])})
        return list(payload.get('items') or ())

    def _local_copy_path(self, entry: Mapping[str, Any]) -> Path | None:
        """Resolve a hydrated local filesystem path on `self.host` for a catalog entry, or None."""
        self._ensure_locations()
        uri = str(entry.get('uri') or '').strip().rstrip('/')
        if not uri:
            return None
        if uri.casefold().startswith('file://'):
            parsed = urlsplit(uri)
            netloc = parsed.netloc.split('.')[0].casefold()
            if not netloc or netloc == self.host:
                p = unquote(parsed.path)
                if len(p) >= 3 and p[0] == '/' and p[2] == ':':
                    p = p[1:]
                return Path(p)
        for local_root, _, loc in (self._local_roots or ()):
            _, suri = self._synced_for_location(loc['id'])
            if suri and (uri == suri or uri.startswith(suri + '/')):
                rel = uri[len(suri):].lstrip('/')
                return Path(local_root) / rel if rel else Path(local_root)
        return None

    def _open(self, path: str, mode: str = 'rb', **kwargs: Any) -> BinaryIO:
        """Read-only open against a hydrated local copy only. Never calls Graph, Lake, or extracts archives."""
        if mode != 'rb':
            raise PermissionError(f'{path}: CatalogFileSystem is read-only')
        if self.offline_only:
            raise PermissionError(
                f'{path}: CatalogFileSystem is in offline_only mode (metadata browsing only; no file read or extraction)'
            )
        entry = self.info(path)
        if entry['type'] == 'directory':
            raise IsADirectoryError(path)
        if entry.get('in_archive') or entry.get('is_archive_member'):
            raise PermissionError(
                f'{path}: archive member browsing uses catalog metadata only (live extraction is disabled)'
            )
        local = self._local_copy_path(entry)
        if local is not None and not is_offline_placeholder(local) and os.path.isfile(_win_long_path(local)):
            return open(_win_long_path(local), 'rb')
        raise FileNotFoundError(
            f'{path}: no hydrated local copy on host {self.host!r} (CatalogFileSystem makes no live cloud service calls)'
        )

    # region - local synced-folder enrichment (memory + ephemeral C:\.cache, NEVER written to .gppufs.sqlite)

    def resolve_synced_uri(self, local_path: str | Path) -> tuple[str, str, str] | None:
        """Map a local path under a synced location (e.g. `D:/OneDrive - Karelin/AKIBA/Creekview`) to
        `(local_root, relative_path, canonical_remote_uri)`, or None if not under a synced location."""
        self._ensure_locations()
        norm = _norm_local_posix(local_path)
        norm_key = _path_key(norm)
        for local_root, root_key, loc in (self._local_roots or ()):
            prefix = root_key.rstrip('/') + '/'
            if norm_key == root_key or norm_key.startswith(prefix):
                _, suri = self._synced_for_location(loc['id'])
                if not suri:
                    continue
                rel = '' if norm_key == root_key else norm[len(local_root.rstrip('/')) + 1:]
                remote_uri = f'{suri}/{rel}' if rel else suri
                return local_root, rel, remote_uri
        return None

    def _cache_file_for_uri(self, remote_uri: str) -> Path:
        digest = hashlib.sha256(remote_uri.encode('utf-8')).hexdigest()
        return self.cache_dir / f'{digest}.json'

    @staticmethod
    def _enrichment_payload(item: Mapping[str, Any]) -> dict[str, Any]:
        keys = (
            'id', 'uri', 'display_name', 'type', 'kind', 'web_url', 'm365_tenant', 'm365_drive_id',
            'synced_to_id', 'synced_to_uri', 'is_archive', 'archive_format', 'archive_indexed',
            'members_files', 'members_folders', 'members_bytes', 'doc_title', 'doc_source',
            'file_class', 'tags', 'ov_abstract', 'obsidian_open_url', 'modified_at',
        )
        return {k: item[k] for k in keys if item.get(k) is not None}

    def enrich_local_folder(self, local_folder: str | Path) -> dict[str, dict[str, Any]]:
        """Fetch catalog metadata for a synced local folder, cached in memory and `C:\\.cache\\gppufs\\catalog`.

        Returns `{'' : folder_meta, child_name_casefold: child_meta, ...}`. Never touches `.gppufs.sqlite`.
        """
        mapped = self.resolve_synced_uri(local_folder)
        if mapped is None:
            return {}
        _, _, remote_uri = mapped
        now = time.time()
        with self._lock:
            cached = self._folder_cache.get(remote_uri)
            if cached is not None and (now - cached[0]) <= self.cache_ttl:
                return cached[1]

        cache_path = self._cache_file_for_uri(remote_uri)
        if cache_path.is_file() and (now - cache_path.stat().st_mtime) <= self.cache_ttl:
            try:
                loaded = json.loads(cache_path.read_text(encoding='utf-8'))
                if isinstance(loaded, dict):
                    with self._lock:
                        self._folder_cache[remote_uri] = (now, loaded)
                    return loaded
            except (OSError, ValueError):
                pass

        mapping: dict[str, dict[str, Any]] = {}
        try:
            resp = self._browse_all(uri=remote_uri)
        except FileNotFoundError:
            mapping = {}
        else:
            node = resp.get('node')
            if isinstance(node, Mapping):
                mapping[''] = self._enrichment_payload(node)
            for item in (resp.get('items') or ()):
                dname = str(item.get('display_name') or '').strip()
                if dname:
                    mapping[dname.casefold()] = self._enrichment_payload(item)

        with self._lock:
            self._folder_cache[remote_uri] = (now, mapping)
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=f'.{cache_path.stem}.', suffix='.tmp', dir=cache_path.parent)
            tmp = Path(tmp_name)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as fh:
                    json.dump(mapping, fh, ensure_ascii=False)
                os.replace(tmp, cache_path)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
        except OSError:
            pass
        return mapping

    def enrich_local_row(self, row: dict[str, Any], *, folder_map: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
        """Return a shallow-copied `gppufs` row enriched with online catalog metadata in memory only."""
        name = row.get('name')
        if not name or not isinstance(row.get('gppu'), Mapping):
            return row
        norm = _norm_local_posix(str(name))
        if folder_map is None:
            mapped = self.resolve_synced_uri(norm)
            if mapped is None:
                return row
            _, rel, _ = mapped
            if not rel:
                folder_map = self.enrich_local_folder(norm)
                match = folder_map.get('')
            else:
                parent, _, base = norm.rpartition('/')
                folder_map = self.enrich_local_folder(parent)
                match = folder_map.get(base.casefold())
        else:
            _, _, base = norm.rpartition('/')
            match = folder_map.get(base.casefold()) if base else folder_map.get('')
        if not match:
            return row
        enriched = {**row, 'gppu': {**row['gppu'], 'catalog': dict(match)}}
        if match.get('web_url') and 'web_url' not in enriched:
            enriched['web_url'] = match['web_url']
        return enriched

    def enrich_local_rows(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Batch-enrich local `gppufs` rows grouped by parent folder (at most one `/browse` per folder)."""
        if not rows:
            return rows
        folder_maps: dict[str, dict[str, dict[str, Any]]] = {}
        out: list[dict[str, Any]] = []
        for row in rows:
            name = row.get('name')
            if not name or not isinstance(row.get('gppu'), Mapping):
                out.append(row)
                continue
            norm = _norm_local_posix(str(name))
            mapped = self.resolve_synced_uri(norm)
            if mapped is None:
                out.append(row)
                continue
            _, rel, _ = mapped
            if not rel:
                if norm not in folder_maps:
                    folder_maps[norm] = self.enrich_local_folder(norm)
                fmap = folder_maps[norm]
                match = fmap.get('')
                if match:
                    enriched = {**row, 'gppu': {**row['gppu'], 'catalog': dict(match)}}
                    if match.get('web_url') and 'web_url' not in enriched:
                        enriched['web_url'] = match['web_url']
                    out.append(enriched)
                else:
                    out.append(row)
            else:
                parent = norm.rpartition('/')[0]
                if parent not in folder_maps:
                    folder_maps[parent] = self.enrich_local_folder(parent)
                out.append(self.enrich_local_row(row, folder_map=folder_maps[parent]))
        return out

    # endregion


register_implementation('catalog', CatalogFileSystem, clobber=True)

# endregion
