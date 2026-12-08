"""Tests for uuid_create / ShardUUID: RFC 9562 shard-aware UUIDv8 matching UUID.md v0.2.0."""
from datetime import datetime, timezone
from uuid import RFC_4122

from gppu.core import UUID_V8_PATTERN, ShardUUID
from gppu.fs.gppufs import uuid_create


def test_header_is_shard_and_format_version_1_with_rfc9562_v8():
    made = uuid_create(0x1002)
    assert isinstance(made, ShardUUID)
    assert made.bytes[:3] == bytes([0x10, 0x02, 1])
    assert made.shard == 0x1002
    assert made.schema_byte == 0x10
    assert made.data_byte == 0x02
    assert made.format_version == 1
    assert made.version == 8
    assert made.variant == RFC_4122
    assert UUID_V8_PATTERN.match(str(made))


def test_time_is_48_bit_unix_milliseconds():
    before = int(datetime.now(timezone.utc).timestamp() * 1000)
    made = uuid_create(0x1002)
    after = int(datetime.now(timezone.utc).timestamp() * 1000)
    assert before <= made.timestamp_ms <= after


def test_ids_differ_and_sort_by_time():
    ids = [uuid_create(0x1002) for _ in range(1000)]
    assert len(set(ids)) == len(ids)
    assert [i.timestamp_ms for i in ids] == sorted(i.timestamp_ms for i in ids)
