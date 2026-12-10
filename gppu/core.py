"""Core shared Linked Data and Lake types with zero optional dependencies.

Implements Alex's active Obsidian specifications:
- UUID.md v0.2.0 (RFC 9562 shard-aware UUIDv8)
- Time.md v0.2.0 (Span / tstzrange and ts)
- Linked Data.md v0.4.1 (Flags, Status, Slug, Record, Type, Link, Node, Entity, Event, Activity, Table; ld.instances 0x000A)
"""

from __future__ import annotations

import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import UTC, date as Date, datetime, timedelta
from enum import IntEnum, IntFlag, StrEnum
from typing import Any, Self
from uuid import RFC_4122, UUID

from .gppu import TimeSpan

UUID_FORMAT_VERSION = 1
UUID_V8 = 8
UUID_VARIANT_RFC9562 = 0b10
UUID_TIME_MASK = (1 << 48) - 1
UUID_RANDOM_MASK = (1 << 50) - 1
UUID_V8_PATTERN = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-8[0-9a-fA-F]{3}-[89aAbB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$"
)
SLUG_PATTERN = re.compile(r"^[0-9a-z_-]+$")
_SLUG_STRIP_RE = re.compile(r"[^0-9a-z_-]+")
_TSTZRANGE_RE = re.compile(r"^([\[(])\s*(.*?)\s*,\s*(.*?)\s*([\])])$")


class SchemaShard(IntEnum):
    """First shard byte (schema) from UUID.md v0.2.0."""

    LD = 0x00
    FS = 0x10
    SESSIONS = 0x20
    MESSAGES = 0x30


class DataShard(IntEnum):
    """Second shard byte (table role within schema) from UUID.md v0.2.0."""

    TYPES = 0x00
    DATA1 = 0x01
    DATA2 = 0x02
    DATA3 = 0x03
    DATA4 = 0x04
    DATA5 = 0x05
    DATA6 = 0x06
    DATA7 = 0x07
    DATA8 = 0x08
    DATA9 = 0x09
    INSTANCES = 0x0A
    LINKS = 0x10
    EVENTS = 0x20
    TABLES = 0x30


class Shard:
    """Two-byte storage shard constants (schema << 8 | data) from UUID.md & Linked Data.md 0.4.1."""

    LD_TYPES = 0x0000
    LD_NODES = 0x0001
    LD_ENTITIES = 0x0002
    LD_WORK = 0x0003
    LD_INSTANCES = 0x000A
    LD_LINKS = 0x0010
    LD_EVENTS = 0x0020
    LD_TABLES = 0x0030

    FS_TYPES = 0x1000
    FS_LOCATIONS = 0x1001
    FS_FILES = 0x1002
    FS_INSTANCES = 0x100A
    FS_LINKS = 0x1010
    FS_EVENTS = 0x1020

    SESSIONS_TYPES = 0x2000
    SESSIONS_SESSIONS = 0x2001
    SESSIONS_MESSAGES = 0x2002
    SESSIONS_LINKS = 0x2010

    MESSAGES_TYPES = 0x3000
    MESSAGES_THREADS = 0x3001
    MESSAGES_MESSAGES = 0x3002
    MESSAGES_INSTANCES = 0x300A
    MESSAGES_LINKS = 0x3010

    @classmethod
    def make(cls, schema: int, data: int) -> int:
        if not (0 <= schema <= 0xFF and 0 <= data <= 0xFF):
            raise ValueError(f"shard bytes must be 0..255, got schema={schema!r} data={data!r}")
        return (int(schema) << 8) | int(data)

    @classmethod
    def split(cls, shard: int) -> tuple[int, int]:
        if not (0 <= shard <= 0xFFFF):
            raise ValueError(f"shard must be 0..0xFFFF, got {shard!r}")
        return (int(shard) >> 8) & 0xFF, int(shard) & 0xFF


class ShardUUID(UUID):
    """RFC 9562 shard-aware UUIDv8 matching UUID.md v0.2.0 and generated/tables.sql.

    Bit layout (128 bits, big-endian):
      shard:16 | version:8=1 | time_high:24 | v8:4=8 | time_mid:12 | variant:2=2 | time_low:12 | random:50
    """

    PG_SQL = """
CREATE OR REPLACE FUNCTION shard_uuidv8(shard int) RETURNS uuid LANGUAGE sql VOLATILE AS $$
    SELECT (
        lpad(to_hex(substring(bits from 1 for 32)::bit(32)::int), 8, '0')
        || lpad(to_hex(substring(bits from 33 for 32)::bit(32)::int), 8, '0')
        || lpad(to_hex(substring(bits from 65 for 32)::bit(32)::int), 8, '0')
        || lpad(to_hex(substring(bits from 97 for 32)::bit(32)::int), 8, '0')
    )::uuid
    FROM (
        SELECT
            shard::bit(16)
            || 1::bit(8)
            || substring(ms::bit(48) from 1 for 24)
            || 8::bit(4)
            || substring(ms::bit(48) from 25 for 12)
            || 2::bit(2)
            || substring(ms::bit(48) from 37 for 12)
            || substring(('x' || right(replace(gen_random_uuid()::text, '-', ''), 13))::bit(52) from 1 for 50) AS bits
        FROM (SELECT (extract(epoch FROM clock_timestamp()) * 1000)::bigint AS ms) AS now
    ) AS made
$$;
""".strip()

    @classmethod
    def create(
        cls,
        shard: int,
        *,
        timestamp_ms: int | None = None,
        random_bits: int | None = None,
    ) -> Self:
        if not (0 <= shard <= 0xFFFF):
            raise ValueError(f"shard must be in 0..0xFFFF, got {shard!r}")
        ms = int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms)
        if not (0 <= ms <= UUID_TIME_MASK):
            raise ValueError(f"timestamp_ms must fit in 48 bits, got {ms!r}")
        rand = secrets.randbits(50) if random_bits is None else int(random_bits)
        if not (0 <= rand <= UUID_RANDOM_MASK):
            raise ValueError(f"random_bits must fit in 50 bits, got {rand!r}")

        time_high = (ms >> 24) & 0xFFFFFF
        time_mid = (ms >> 12) & 0xFFF
        time_low = ms & 0xFFF
        value = (
            (int(shard) << 112)
            | (UUID_FORMAT_VERSION << 104)
            | (time_high << 80)
            | (UUID_V8 << 76)
            | (time_mid << 64)
            | (UUID_VARIANT_RFC9562 << 62)
            | (time_low << 50)
            | rand
        )
        return cls(int=value)

    @classmethod
    def parse(cls, value: str | UUID | bytes) -> Self:
        if isinstance(value, cls):
            parsed = value
        elif isinstance(value, UUID):
            parsed = cls(int=value.int)
        elif isinstance(value, bytes):
            parsed = cls(bytes=value)
        elif isinstance(value, str):
            parsed = cls(value)
        else:
            raise TypeError(f"expected UUID, str, or bytes, got {type(value).__name__}")
        if not parsed.is_valid_shard_uuidv8:
            raise ValueError(
                f"{parsed} is not a valid v{UUID_FORMAT_VERSION} shard UUIDv8 "
                f"(version={parsed.version}, variant={parsed.variant}, format={parsed.format_version})"
            )
        return parsed

    @property
    def shard(self) -> int:
        return (self.int >> 112) & 0xFFFF

    @property
    def schema_byte(self) -> int:
        return (self.int >> 120) & 0xFF

    @property
    def data_byte(self) -> int:
        return (self.int >> 112) & 0xFF

    @property
    def format_version(self) -> int:
        return (self.int >> 104) & 0xFF

    @property
    def timestamp_ms(self) -> int:
        time_high = (self.int >> 80) & 0xFFFFFF
        time_mid = (self.int >> 64) & 0xFFF
        time_low = (self.int >> 50) & 0xFFF
        return (time_high << 24) | (time_mid << 12) | time_low

    @property
    def created_at(self) -> datetime:
        return datetime.fromtimestamp(self.timestamp_ms / 1000.0, tz=UTC)

    @property
    def random_bits(self) -> int:
        return self.int & UUID_RANDOM_MASK

    @property
    def is_valid_shard_uuidv8(self) -> bool:
        return (
            self.version == UUID_V8
            and self.variant == RFC_4122
            and self.format_version == UUID_FORMAT_VERSION
        )


def _to_utc(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    if isinstance(value, Date):
        return datetime(value.year, value.month, value.day, tzinfo=UTC)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=UTC)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    raise TypeError(f"unsupported timestamp value: {value!r}")


class Span(TimeSpan):
    """UTC-normalized timespan with Postgres tstzrange support matching Time.md v0.2.0.

    Forms:
      - start and end        -> [start, end] (or open-ended [start, None) when end is None)
      - date and duration    -> [date, date + duration]
      - date alone           -> [date, date + 1 day)
      - ts alone             -> [ts, ts + 1 second)
    """

    def __init__(
        self,
        start: Any = None,
        end: Any = None,
        *,
        date: Any = None,
        duration: timedelta | int | float | None = None,
        ts: Any = None,
        bounds: str = "[]",
    ):
        super().__init__(
            _to_utc(start),
            _to_utc(end),
            date=_to_utc(date),
            duration=duration,
            ts=_to_utc(ts),
            bounds=bounds,
        )
        self.start = self.start.astimezone(UTC)
        if self.end is not None:
            self.end = self.end.astimezone(UTC)

    def to_tstzrange(self) -> str:
        lower_bracket = self.bounds[0]
        upper_bracket = ")" if self.end is None else self.bounds[1]
        start_iso = self.start.astimezone(UTC).isoformat()
        end_iso = "" if self.end is None else self.end.astimezone(UTC).isoformat()
        return f"{lower_bracket}{start_iso},{end_iso}{upper_bracket}"

    @classmethod
    def from_tstzrange(cls, raw: str) -> Self:
        if not isinstance(raw, str):
            raise TypeError(f"expected tstzrange string, got {type(raw).__name__}")
        match = _TSTZRANGE_RE.match(raw.strip())
        if not match:
            raise ValueError(f"invalid tstzrange literal: {raw!r}")
        lb, low_text, high_text, ub = match.groups()
        if lb != "[":
            raise ValueError(f"Span lower bound must be inclusive '[', got {raw!r}")
        low = low_text.strip().strip('"')
        high = high_text.strip().strip('"')
        if not low:
            raise ValueError(f"Span requires a lower bound, got {raw!r}")
        bounds = "[)" if (not high or ub == ")") else "[]"
        return cls(start=low, end=high or None, bounds=bounds)

    def to_dict(self) -> dict[str, Any]:
        return {
            "start": self.start.astimezone(UTC).isoformat(),
            "end": None if self.end is None else self.end.astimezone(UTC).isoformat(),
            "bounds": self.bounds,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        if not isinstance(data, dict):
            raise TypeError(f"expected mapping for Span, got {type(data).__name__}")
        return cls(**data)


class Flags(IntFlag):
    """Bitfield flags on a Record matching Linked Data.md v0.4.1."""

    NONE = 0x00
    RO = 0x01
    SYSTEM = 0x02
    DELETED = 0x04
    HIDDEN = 0x08
    ARCHIVED = 0x10

    @property
    def is_read_only(self) -> bool:
        return bool(self & READ_ONLY)

    @property
    def is_visible(self) -> bool:
        return not bool(self & OUT_OF_SIGHT)

    @property
    def is_fixed(self) -> bool:
        return bool(self & Flags.SYSTEM)

    @property
    def has_full_effect(self) -> bool:
        """True when operationally active (`effect = Full`): excludes `deleted` and `archived`, keeps `hidden` and `system`."""
        return not bool(self & INACTIVE)

    def transitions(self) -> dict[Flags, str]:
        if self & Flags.SYSTEM:
            return {}
        if not self:
            return dict(NONE_SET)
        return {flag: name for flag, name in OWN.items() if self & flag}

    def transition_to(self, target: int | Flags) -> Flags:
        dest = Flags(target)
        if dest == self:
            return dest
        allowed = self.transitions()
        delta = dest ^ self
        if delta not in allowed:
            allowed_names = ", ".join(allowed.values()) or "no transition"
            raise ValueError(
                f"flags {self.name or 'none'} cannot transition to {dest.name or 'none'}; "
                f"allowed: {allowed_names}"
            )
        return dest


READ_ONLY = Flags.RO | Flags.SYSTEM | Flags.DELETED | Flags.ARCHIVED
OUT_OF_SIGHT = Flags.SYSTEM | Flags.DELETED | Flags.HIDDEN | Flags.ARCHIVED
INACTIVE = Flags.DELETED | Flags.ARCHIVED
STATUS_FLAGS_MASK = Flags.DELETED | Flags.HIDDEN | Flags.ARCHIVED
UNSEEN = OUT_OF_SIGHT
NONE_SET: dict[Flags, str] = {
    Flags.DELETED: "delete",
    Flags.ARCHIVED: "archive",
    Flags.HIDDEN: "toggle hidden",
    Flags.RO: "toggle ro",
}
OWN: dict[Flags, str] = {
    Flags.RO: "toggle ro",
    Flags.DELETED: "un-delete",
    Flags.HIDDEN: "toggle hidden",
    Flags.ARCHIVED: "un-archive",
}


class Status(StrEnum):
    """Universal Record lifecycle statuses coupled 1:1 with `Flags` (Linked Data.md v0.4.1).

    Domain workflow states (e.g. work/activity planned, suspended, abandoned, completed) live in `data`.
    """

    NEW = "new"
    ACTIVE = "active"
    ARCHIVED = "archived"
    DELETED = "deleted"
    REJECTED = "rejected"

    @property
    def flag(self) -> Flags:
        return _STATUS_FLAGS[self]

    def apply_flags(self, flags: int | Flags = Flags.NONE, previous: Status | str | None = None) -> Flags:
        """Clear `previous` status's flag bit (or all status-coupled bits if unknown) and set `self.flag`."""
        base = Flags(flags)
        clear = _STATUS_FLAGS[Status(previous)] if previous is not None else STATUS_FLAGS_MASK
        return (base & ~clear) | self.flag


_STATUS_FLAGS: dict[Status, Flags] = {
    Status.NEW: Flags.HIDDEN,
    Status.ACTIVE: Flags.NONE,
    Status.ARCHIVED: Flags.ARCHIVED,
    Status.DELETED: Flags.DELETED,
    Status.REJECTED: Flags.DELETED,
}


class Slug(str):
    """Validated lowercase slug matching `[0-9a-z_-]+` (Linked Data.md v0.4.1)."""

    def __new__(cls, value: str) -> Self:
        if not isinstance(value, str) or not SLUG_PATTERN.match(value):
            raise ValueError(f"invalid slug {value!r}: must match {SLUG_PATTERN.pattern}")
        return super().__new__(cls, value)

    @classmethod
    def from_name(cls, name: str) -> Self:
        normalized = _SLUG_STRIP_RE.sub("_", str(name).strip().lower()).strip("_-")
        if not normalized:
            raise ValueError(f"cannot build slug from empty name: {name!r}")
        return cls(normalized)


@dataclass
class Record:
    """Base Linked Data 0.4.1 Record (specialized by domain tables)."""

    id: ShardUUID
    type: Slug
    kind: Slug | None = None
    status: Status | None = Status.ACTIVE
    flags: Flags = Flags.NONE
    parent_id: ShardUUID | None = None
    span: Span | None = None
    data: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)
    created: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        self.id = ShardUUID.parse(self.id)
        self.type = Slug(self.type)
        if self.kind is not None:
            self.kind = Slug(self.kind)
        if self.status is not None and not isinstance(self.status, Status):
            self.status = Status(self.status)
        self.flags = Flags(self.flags)
        if self.status is not None:
            self.flags |= self.status.flag
        if self.parent_id is not None:
            self.parent_id = ShardUUID.parse(self.parent_id)
        if self.span is not None and not isinstance(self.span, Span):
            self.span = Span.from_tstzrange(self.span) if isinstance(self.span, str) else Span(self.span.start, self.span.end, bounds=self.span.bounds)

    @property
    def title(self) -> str | None:
        val = self.meta.get("display_name")
        return None if val is None else str(val)

    @property
    def ts(self) -> datetime | None:
        return None if self.span is None else self.span.ts

    def to_row(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "type": str(self.type),
            "kind": None if self.kind is None else str(self.kind),
            "status": None if self.status is None else str(self.status),
            "flags": int(self.flags),
            "title": self.title,
            "parent_id": None if self.parent_id is None else str(self.parent_id),
            "span": None if self.span is None else self.span.to_tstzrange(),
            "ts": None if self.ts is None else self.ts.isoformat(),
            "data": self.data,
            "meta": self.meta,
            "created": self.created.astimezone(UTC).isoformat(),
            "updated": self.updated.astimezone(UTC).isoformat(),
        }


@dataclass
class Type(Record):
    """Linked Data 0.4.1 Type metadata record."""

    @property
    def iri(self) -> str | None:
        val = self.meta.get("iri")
        return None if val is None else str(val)

    @property
    def stored_as(self) -> str | None:
        val = self.meta.get("stored_as")
        return None if val is None else str(val)


@dataclass
class Link(Record):
    """Linked Data 0.4.1 Link record connecting two ShardUUIDs across any schema."""

    from_id: ShardUUID | None = None
    to_id: ShardUUID | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.from_id is not None:
            self.from_id = ShardUUID.parse(self.from_id)
        if self.to_id is not None:
            self.to_id = ShardUUID.parse(self.to_id)

    def to_row(self) -> dict[str, Any]:
        row = super().to_row()
        row["from_id"] = None if self.from_id is None else str(self.from_id)
        row["to_id"] = None if self.to_id is None else str(self.to_id)
        return row


@dataclass
class Node(Record):
    """Linked Data 0.4.1 Node record."""


@dataclass
class Entity(Node):
    """Linked Data 0.4.1 canonical Entity record (Person, Org, named entities in ld.entities)."""


@dataclass
class Event(Node):
    """Linked Data 0.4.1 Event record (something that happened at one moment)."""


@dataclass
class Activity(Event):
    """Linked Data 0.4.1 Activity record (an Event with duration)."""


@dataclass
class Table(Record):
    """Linked Data 0.4.1 Table reference record."""


@dataclass
class Session(Activity):
    """Linked Data 0.4.1 Session record (sessions.sessions, shard 0x2001)."""

    @property
    def harness(self) -> str | None:
        val = self.meta.get("harness")
        if val is not None:
            return str(val)
        return None if self.kind is None else str(self.kind)

    @property
    def uid(self) -> str | None:
        val = self.meta.get("uid")
        return None if val is None else str(val)

    @property
    def parent_uid(self) -> str | None:
        val = self.meta.get("parent_uid")
        return None if val is None else str(val)


@dataclass
class Message(Record):
    """Linked Data 0.4.1 Session Message record (sessions.messages, shard 0x2002)."""

    @property
    def uid(self) -> str | None:
        val = self.meta.get("uid")
        return None if val is None else str(val)

    @property
    def line(self) -> int | None:
        val = self.meta.get("line")
        return None if val is None else int(val)


@dataclass
class FsLocation(Node):
    """Linked Data 0.4.1 filesystem Location record (fs.locations, shard 0x1001)."""

    @property
    def uri(self) -> str | None:
        val = self.meta.get("uri")
        return None if val is None else str(val)

    @property
    def scheme(self) -> str | None:
        val = self.data.get("scheme")
        if val is not None:
            return str(val)
        uri = self.uri
        if uri and "://" in uri:
            return uri.split("://", 1)[0]
        return None

    @property
    def host(self) -> str | None:
        val = self.data.get("host") or self.meta.get("host")
        return None if val is None else str(val)

    @property
    def tenant(self) -> str | None:
        val = self.data.get("tenant")
        return None if val is None else str(val)


@dataclass
class FsFile(Node):
    """Linked Data 0.4.1 canonical File/Folder record (fs.files, shard 0x1002)."""

    @property
    def uri(self) -> str | None:
        val = self.meta.get("uri")
        return None if val is None else str(val)

    @property
    def host(self) -> str | None:
        val = self.meta.get("host") or self.data.get("host")
        return None if val is None else str(val)

    @property
    def rel_path(self) -> str | None:
        val = self.data.get("rel_path")
        return None if val is None else str(val)

    @property
    def extension(self) -> str | None:
        val = self.data.get("extension")
        return None if val is None else str(val)

    @property
    def is_folder(self) -> bool:
        if "is_folder" in self.data:
            return bool(self.data["is_folder"])
        return str(self.type) in ("folder", "repo", "project_folder", "projects", "work", "sessionfolder")


@dataclass
class FsInstance(Node):
    """Linked Data 0.4.1 File/Folder copy Instance record (fs.instances, shard 0x100A)."""

    @property
    def uri(self) -> str | None:
        val = self.meta.get("uri")
        return None if val is None else str(val)

    @property
    def host(self) -> str | None:
        val = self.meta.get("host") or self.data.get("host")
        return None if val is None else str(val)

    @property
    def source(self) -> str | None:
        val = self.meta.get("source") or self.data.get("source")
        return None if val is None else str(val)

    @property
    def source_key(self) -> str | None:
        val = self.meta.get("source_key") or self.data.get("source_key")
        return None if val is None else str(val)

    @property
    def size(self) -> int | None:
        val = self.data.get("size")
        return None if val is None else int(val)

    @property
    def etag(self) -> str | None:
        val = self.data.get("etag")
        return None if val is None else str(val)

    @property
    def gone_at(self) -> str | None:
        val = self.meta.get("gone_at")
        return None if val is None else str(val)


@dataclass
class FsEvent(Event):
    """Linked Data 0.4.1 filesystem history Event record (fs.events, shard 0x1020)."""

    @property
    def uri(self) -> str | None:
        val = self.meta.get("uri") or self.data.get("uri")
        return None if val is None else str(val)

    @property
    def action(self) -> str | None:
        return None if self.kind is None else str(self.kind)

    @property
    def service(self) -> str | None:
        val = self.data.get("service")
        return None if val is None else str(val)

    @property
    def source(self) -> str | None:
        val = self.meta.get("source") or self.data.get("source")
        return None if val is None else str(val)

    @property
    def source_key(self) -> str | None:
        val = self.meta.get("source_key") or self.data.get("source_key")
        return None if val is None else str(val)

    @property
    def server(self) -> str | None:
        val = self.data.get("server") or self.meta.get("host")
        return None if val is None else str(val)

    @property
    def share_name(self) -> str | None:
        val = self.data.get("share_name")
        return None if val is None else str(val)

    @property
    def actor(self) -> str | None:
        val = self.data.get("actor")
        return None if val is None else str(val)

    @property
    def old_uri(self) -> str | None:
        val = self.data.get("old_uri")
        return None if val is None else str(val)

    @property
    def size_bytes(self) -> int | None:
        val = self.data.get("size_bytes")
        return None if val is None else int(val)
