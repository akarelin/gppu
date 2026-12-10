"""Comprehensive tests for gppu.core shared Linked Data and Lake types.

Verifies exact conformance to:
- UUID.md v0.2.0 (RFC 9562 shard-aware UUIDv8)
- Time.md v0.2.0 (Span / TimeSpan / tstzrange)
- Linked Data.md v0.4.1 (Flags, Status, Slug, Record, Type, Link, Node, Entity, Event, Activity, Table; ld.instances 0x000A)
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from uuid import RFC_4122, uuid4

import pytest

from gppu import (
    Activity,
    DataShard,
    Entity,
    Event,
    Flags,
    FsEvent,
    FsFile,
    FsInstance,
    FsLocation,
    Link,
    Message,
    Node,
    Record,
    SchemaShard,
    Session,
    Shard,
    ShardUUID,
    Slug,
    Span,
    Status,
    Table,
    TimeSpan,
    Type,
    uuid_create,
)
from gppu.core import INACTIVE, OUT_OF_SIGHT, READ_ONLY, STATUS_FLAGS_MASK, UNSEEN, UUID_V8_PATTERN


class TestShardUUID:
    def test_exact_bit_layout_matches_uuid_md_v020(self):
        # Known values so every single bit field is verified explicitly.
        shard = Shard.LD_INSTANCES  # schema=0x00 (ld), data=0x0A (instances)
        ts_ms = 0x19AB_CDEF_0123  # 48-bit Unix ms
        rand = 0x2_ABCD_EF12_3456 & ((1 << 50) - 1)

        uid = ShardUUID.create(shard, timestamp_ms=ts_ms, random_bits=rand)

        assert uid.version == 8
        assert uid.variant == RFC_4122
        assert UUID_V8_PATTERN.match(str(uid))
        assert uid.shard == shard
        assert uid.schema_byte == 0x00
        assert uid.data_byte == 0x0A
        assert uid.format_version == 1
        assert uid.timestamp_ms == ts_ms
        assert uid.random_bits == rand
        assert uid.is_valid_shard_uuidv8 is True

        # Verify byte-level positions: bytes 0..1 = shard, byte 2 = 0x01
        raw = uid.bytes
        assert raw[0] == 0x00
        assert raw[1] == 0x0A
        assert raw[2] == 0x01
        # Upper nibble of byte 6 must be 0x8 (RFC 9562 version 8)
        assert (raw[6] >> 4) == 0x8
        # Top 2 bits of byte 8 must be 0b10 (RFC 9562 variant)
        assert (raw[8] >> 6) == 0b10

    def test_parse_accepts_str_uuid_bytes_and_rejects_non_v8(self):
        uid = ShardUUID.create(Shard.LD_LINKS)
        assert ShardUUID.parse(str(uid)) == uid
        assert ShardUUID.parse(uid.bytes) == uid
        assert ShardUUID.parse(uid) == uid

        with pytest.raises(ValueError, match="not a valid"):
            ShardUUID.parse(uuid4())

    def test_shard_make_split_and_bounds(self):
        assert Shard.make(SchemaShard.LD, DataShard.INSTANCES) == Shard.LD_INSTANCES
        assert Shard.make(SchemaShard.FS, DataShard.INSTANCES) == Shard.FS_INSTANCES
        assert Shard.split(Shard.SESSIONS_MESSAGES) == (0x20, 0x02)
        assert not hasattr(Shard, "LD_RULES")
        with pytest.raises(ValueError):
            ShardUUID.create(0x10000)
        with pytest.raises(ValueError):
            Shard.make(0x100, 0x00)

    def test_uuid_create_exported_at_top_level_returns_shard_uuid(self):
        uid = uuid_create(Shard.FS_FILES)
        assert isinstance(uid, ShardUUID)
        assert uid.shard == Shard.FS_FILES
        assert uid.is_valid_shard_uuidv8


class TestSpanAndTimeSpan:
    def test_four_time_md_forms(self):
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=UTC)
        t1 = datetime(2026, 12, 8, 11, 30, 0, tzinfo=UTC)

        # 1. start and end -> [start, end]
        s1 = Span(t0, t1)
        assert (s1.start, s1.end, s1.bounds) == (t0, t1, "[]")
        assert s1.ts == t0
        assert s1.duration == timedelta(minutes=90)

        # 2. date and duration -> [date, date + duration]
        s2 = Span(date=date(2026, 12, 8), duration=timedelta(hours=2))
        assert s2.start == datetime(2026, 12, 8, 0, 0, 0, tzinfo=UTC)
        assert s2.end == datetime(2026, 12, 8, 2, 0, 0, tzinfo=UTC)
        assert s2.bounds == "[]"

        # 3. date alone -> [date, date + 1 day)
        s3 = Span(date=date(2026, 12, 8))
        assert s3.start == datetime(2026, 12, 8, 0, 0, 0, tzinfo=UTC)
        assert s3.end == datetime(2026, 12, 9, 0, 0, 0, tzinfo=UTC)
        assert s3.bounds == "[)"

        # 4. ts alone -> [ts, ts + 1 second)
        s4 = Span(ts="2026-12-08T10:00:00Z")
        assert s4.start == t0
        assert s4.end == t0 + timedelta(seconds=1)
        assert s4.bounds == "[)"

    def test_contains_respects_bounds_and_open_end(self):
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=UTC)
        t1 = datetime(2026, 12, 8, 11, 0, 0, tzinfo=UTC)

        closed = Span(t0, t1, bounds="[]")
        half_open = Span(t0, t1, bounds="[)")
        ongoing = Span(t0, None)

        assert t0 in closed
        assert t1 in closed
        assert t0 in half_open
        assert t1 not in half_open
        assert Span(t0, t1, bounds="[)") in closed
        assert closed not in half_open
        assert t1 in ongoing
        assert Span(t0, t1) in ongoing
        assert (t0 - timedelta(seconds=1)) not in ongoing

    def test_tstzrange_and_dict_round_trip(self):
        s = Span("2026-12-08T10:00:00Z", "2026-12-08T12:00:00Z", bounds="[)")
        literal = s.to_tstzrange()
        assert literal == "[2026-12-08T10:00:00+00:00,2026-12-08T12:00:00+00:00)"
        assert Span.from_tstzrange(literal) == s
        assert Span.from_dict(s.to_dict()) == s

        open_span = Span("2026-12-08T10:00:00Z", None)
        assert open_span.to_tstzrange() == "[2026-12-08T10:00:00+00:00,)"
        parsed_open = Span.from_tstzrange(open_span.to_tstzrange())
        assert parsed_open.start == open_span.start and parsed_open.end is None

    def test_timespan_accepts_date_object(self):
        ts = TimeSpan(date=date(2026, 12, 8))
        assert ts.end - ts.start == timedelta(days=1)
        assert ts.bounds == "[)"


class TestFlagsStatusSlugAndRecords:
    def test_flags_visibility_ro_effect_and_transitions(self):
        assert int(OUT_OF_SIGHT) == 0x1E == 30
        assert UNSEEN == OUT_OF_SIGHT
        assert int(READ_ONLY) == 0x17 == 23
        assert int(INACTIVE) == 0x14 == 20
        assert int(STATUS_FLAGS_MASK) == 0x1C == 28

        assert Flags.NONE.is_visible and not Flags.NONE.is_read_only and Flags.NONE.has_full_effect
        assert not Flags.HIDDEN.is_visible and not Flags.HIDDEN.is_read_only and Flags.HIDDEN.has_full_effect
        assert Flags.RO.is_visible and Flags.RO.is_read_only and Flags.RO.has_full_effect
        assert not Flags.SYSTEM.is_visible and Flags.SYSTEM.is_read_only and Flags.SYSTEM.has_full_effect and Flags.SYSTEM.is_fixed
        assert not Flags.DELETED.is_visible and Flags.DELETED.is_read_only and not Flags.DELETED.has_full_effect
        assert not Flags.ARCHIVED.is_visible and Flags.ARCHIVED.is_read_only and not Flags.ARCHIVED.has_full_effect

        assert Flags.NONE.transition_to(Flags.DELETED) == Flags.DELETED
        assert Flags.DELETED.transition_to(Flags.NONE) == Flags.NONE
        with pytest.raises(ValueError, match="cannot transition"):
            Flags.SYSTEM.transition_to(Flags.NONE)
        with pytest.raises(ValueError, match="cannot transition"):
            (Flags.SYSTEM | Flags.RO).transition_to(Flags.SYSTEM)
        with pytest.raises(ValueError, match="cannot transition"):
            Flags.NONE.transition_to(Flags.RO | Flags.DELETED)

    def test_status_universal_five_states_coupling_and_slug(self):
        assert [s.value for s in Status] == ["new", "active", "archived", "deleted", "rejected"]
        assert Status.NEW.flag == Flags.HIDDEN
        assert Status.ACTIVE.flag == Flags.NONE
        assert Status.ARCHIVED.flag == Flags.ARCHIVED
        assert Status.DELETED.flag == Flags.DELETED
        assert Status.REJECTED.flag == Flags.DELETED

        # Non-spec workflow/processing statuses are rejected
        for bad in ("planned", "suspended", "abandoned", "completed", "parsed", "proposed", "superseded", "candidate", "approved"):
            with pytest.raises(ValueError):
                Status(bad)

        # 1:1 status-to-flag coupling clears prior status bit while preserving orthogonal bits (RO)
        assert Status.ACTIVE.apply_flags(Flags.HIDDEN | Flags.RO, previous=Status.NEW) == Flags.RO
        assert Status.REJECTED.apply_flags(Flags.HIDDEN, previous=Status.NEW) == Flags.DELETED
        assert Status.NEW.apply_flags(Flags.ARCHIVED | Flags.RO, previous=Status.ARCHIVED) == (Flags.HIDDEN | Flags.RO)
        assert Status.ARCHIVED.apply_flags(Flags.HIDDEN) == Flags.ARCHIVED

        # Record construction auto-couples status -> flag
        rec_new = Record(id=ShardUUID.create(Shard.LD_NODES), type=Slug("note"), status=Status.NEW)
        assert rec_new.flags == Flags.HIDDEN
        rec_rej = Record(id=ShardUUID.create(Shard.LD_LINKS), type=Slug("link"), status=Status.REJECTED)
        assert rec_rej.flags == Flags.DELETED

        assert Slug("contact_link") == "contact_link"
        assert Slug.from_name("M365 Contact!") == "m365_contact"
        with pytest.raises(ValueError):
            Slug("Invalid Space")

    def test_record_link_type_node_event_activity_table(self):
        person_id = ShardUUID.create(Shard.LD_ENTITIES)
        contact_id = ShardUUID.create(Shard.LD_NODES)
        instance_id = ShardUUID.create(Shard.LD_INSTANCES)
        span = Span(ts="2026-12-08T02:00:00Z")

        entity = Entity(
            id=person_id,
            type=Slug("person"),
            kind=Slug("human"),
            status=Status.ACTIVE,
            meta={"display_name": "Alex Karelin"},
            data={"company_name": "Karelin"},
            span=span,
        )
        assert isinstance(entity, Node)
        row = entity.to_row()
        assert row["id"] == str(person_id)
        assert row["title"] == "Alex Karelin"
        assert row["ts"] == "2026-12-08T02:00:00+00:00"
        assert row["flags"] == 0

        link1 = Link(
            id=ShardUUID.create(Shard.LD_LINKS),
            type=Slug("instance_of"),
            kind=Slug("m365"),
            status=Status.ACTIVE,
            from_id=instance_id,
            to_id=contact_id,
        )
        link2 = Link(
            id=ShardUUID.create(Shard.LD_LINKS),
            type=Slug("belongs_to"),
            kind=Slug("email"),
            status=Status.ACTIVE,
            from_id=contact_id,
            to_id=person_id,
            data={"match_key": "email:alex@karelin.com"},
        )
        assert link1.to_row()["from_id"] == str(instance_id)
        assert link2.to_row()["to_id"] == str(person_id)

        typ = Type(
            id=ShardUUID.create(Shard.LD_TYPES),
            type=Slug("type"),
            meta={"display_name": "Person", "iri": "uo:Person", "stored_as": "ld.entities"},
        )
        assert typ.iri == "uo:Person"
        assert typ.stored_as == "ld.entities"

        ev = Event(id=ShardUUID.create(Shard.LD_EVENTS), type=Slug("event"), span=span)
        act = Activity(id=ShardUUID.create(Shard.LD_EVENTS), type=Slug("activity"), span=Span(date=date(2026, 12, 8)))
        tbl = Table(id=ShardUUID.create(Shard.LD_TABLES), type=Slug("table"), meta={"display_name": "ld.entities"})
        assert isinstance(act, Event) and isinstance(ev, Node) and isinstance(tbl, Record)

    def test_session_and_message_core_records(self):
        sess_id = ShardUUID.create(Shard.SESSIONS_SESSIONS)
        msg_id = ShardUUID.create(Shard.SESSIONS_MESSAGES)
        span = Span("2026-12-08T01:00:00Z", "2026-12-08T01:10:00Z")

        sess = Session(
            id=sess_id,
            type=Slug("session"),
            kind=Slug("cc"),
            status=Status.ACTIVE,
            span=span,
            data={"cwd": "D:/Projects", "turns": 4, "state": "completed"},
            meta={"display_name": "Test session", "harness": "cc", "uid": "u-1", "parent_uid": "p-0"},
        )
        assert isinstance(sess, Activity)
        assert sess.harness == "cc"
        assert sess.uid == "u-1"
        assert sess.parent_uid == "p-0"
        assert sess.to_row()["id"] == str(sess_id)
        assert sess.to_row()["title"] == "Test session"
        assert ShardUUID.parse(sess.to_row()["id"]).shard == Shard.SESSIONS_SESSIONS

        msg = Message(
            id=msg_id,
            type=Slug("message"),
            kind=Slug("user"),
            status=Status.ACTIVE,
            parent_id=sess_id,
            span=Span(ts="2026-12-08T01:00:00Z"),
            data={"type": "user", "message": {"role": "user", "content": "Hello"}},
            meta={"display_name": "Hello", "uid": "m-1", "line": 1},
        )
        assert isinstance(msg, Record)
        assert msg.uid == "m-1"
        assert msg.line == 1
        assert msg.to_row()["parent_id"] == str(sess_id)
        assert ShardUUID.parse(msg.to_row()["id"]).shard == Shard.SESSIONS_MESSAGES

    def test_fs_location_file_and_instance_core_records(self):
        loc_id = ShardUUID.create(Shard.FS_LOCATIONS)
        file_id = ShardUUID.create(Shard.FS_FILES)
        inst_id = ShardUUID.create(Shard.FS_INSTANCES)
        span = Span("2026-12-08T01:00:00Z", "2026-12-08T02:00:00Z")

        loc = FsLocation(
            id=loc_id,
            type=Slug("drive"),
            kind=Slug("m365_onedrive"),
            status=Status.ACTIVE,
            data={"scheme": "m365", "tenant": "karelin"},
            meta={"display_name": "OneDrive", "uri": "m365://karelin/sharepoint/personal/alex_karelin_com/files/Documents"},
        )
        assert isinstance(loc, Node)
        assert loc.uri == "m365://karelin/sharepoint/personal/alex_karelin_com/files/Documents"
        assert ShardUUID.parse(loc.to_row()["id"]).shard == Shard.FS_LOCATIONS

        folder = FsFile(
            id=file_id,
            type=Slug("project_folder"),
            kind=Slug("onedrive_project"),
            status=Status.ACTIVE,
            parent_id=loc_id,
            span=span,
            data={"is_folder": True, "is_project_folder": True},
            meta={
                "display_name": "Creekview Foundation",
                "uri": "m365://karelin/sharepoint/personal/alex_karelin_com/files/Documents/Projects Everlasting/Creekview Foundation",
                "host": "alex-pc",
            },
        )
        assert isinstance(folder, Node)
        assert folder.host == "alex-pc"
        assert folder.to_row()["parent_id"] == str(loc_id)
        assert ShardUUID.parse(folder.to_row()["id"]).shard == Shard.FS_FILES

        inst = FsInstance(
            id=inst_id,
            type=Slug("instance"),
            kind=Slug("m365_onedrive"),
            status=Status.ACTIVE,
            parent_id=file_id,
            span=span,
            data={"m365_drive_id": "drv-1", "m365_item_id": "itm-1"},
            meta={
                "display_name": "Creekview Foundation",
                "uri": folder.uri,
                "source": "m365",
                "source_key": "karelin:drv-1:itm-1",
            },
        )
        assert isinstance(inst, Node)
        assert inst.source == "m365"
        assert inst.source_key == "karelin:drv-1:itm-1"
        assert ShardUUID.parse(inst.to_row()["id"]).shard == Shard.FS_INSTANCES

    def test_fs_event_core_record_and_shard(self):
        assert Shard.FS_EVENTS == 0x1020
        assert Shard.make(SchemaShard.FS, DataShard.EVENTS) == Shard.FS_EVENTS
        assert Shard.split(Shard.FS_EVENTS) == (0x10, 0x20)

        file_id = ShardUUID.create(Shard.FS_FILES)
        ev_id = ShardUUID.create(Shard.FS_EVENTS)
        ev = FsEvent(
            id=ev_id,
            type=Slug("file_event"),
            kind=Slug("rename"),
            status=Status.ACTIVE,
            parent_id=file_id,
            span=Span(ts="2026-12-08T10:15:00Z"),
            data={
                "service": "synology_drive",
                "server": "s1",
                "share_name": "SD",
                "actor": "Alex",
                "old_uri": "smb://s1.karel.in/SD/old.txt",
                "size_bytes": 1234,
            },
            meta={
                "display_name": "rename: new.txt",
                "uri": "smb://s1.karel.in/SD/new.txt",
                "source": "synology_drive_log",
                "source_key": "s1:999",
            },
        )
        assert isinstance(ev, Event)
        assert ev.action == "rename"
        assert ev.service == "synology_drive"
        assert ev.server == "s1"
        assert ev.share_name == "SD"
        assert ev.actor == "Alex"
        assert ev.uri == "smb://s1.karel.in/SD/new.txt"
        assert ev.old_uri == "smb://s1.karel.in/SD/old.txt"
        assert ev.source == "synology_drive_log"
        assert ev.source_key == "s1:999"
        assert ev.size_bytes == 1234
        assert ShardUUID.parse(ev.to_row()["id"]).shard == Shard.FS_EVENTS
