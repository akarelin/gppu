-- gppu.ld's tables, schemas ld, fs and sessions, to Linked Data's standard 0.4.1 (_Standards/Linked Data/Linked Data.md); the tests make their database from it.

CREATE SCHEMA ld;
CREATE SCHEMA fs;
CREATE SCHEMA sessions;

-- id: RFC 9562 shard-aware UUIDv8 matching UUID.md v0.2.0 and generated/tables.sql shard_uuidv8
CREATE FUNCTION ld.uuid_create(shard int)
RETURNS uuid
LANGUAGE sql
VOLATILE
AS $$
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
    ) AS made;
$$;

-- .. system (0x02) is immutable; read-only (ro|system|deleted|archived = 23) changes only flags/status and is never deleted;
-- universal 5-state status couples 1:1 with flags (new->8, active->0, archived->16, deleted->4, rejected->4).
CREATE FUNCTION ld.record()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    old_mask smallint;
    new_mask smallint;
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF OLD.flags & 23 <> 0 THEN
            RAISE EXCEPTION '%.% % is read only (flags %): it is not deleted', TG_TABLE_SCHEMA, TG_TABLE_NAME, OLD.id, OLD.flags;
        END IF;
        RETURN OLD;
    END IF;
    IF TG_OP = 'UPDATE' THEN
        IF OLD.flags & 2 <> 0 THEN
            RAISE EXCEPTION '%.% % is system (flags %): immutable', TG_TABLE_SCHEMA, TG_TABLE_NAME, OLD.id, OLD.flags;
        END IF;
        IF OLD.flags & 23 <> 0 AND to_jsonb(NEW) - 'flags' - 'status' - 'updated' - 'title' - 'ts' IS DISTINCT FROM to_jsonb(OLD) - 'flags' - 'status' - 'updated' - 'title' - 'ts' THEN
            RAISE EXCEPTION '%.% % is read only (flags %): only its flags or status change', TG_TABLE_SCHEMA, TG_TABLE_NAME, OLD.id, OLD.flags;
        END IF;
        NEW.updated := now();
    END IF;
    IF NEW.status IS NOT NULL AND NEW.status NOT IN ('new', 'active', 'archived', 'deleted', 'rejected') THEN
        RAISE EXCEPTION 'invalid status % (expected new, active, archived, deleted, rejected)', NEW.status;
    END IF;
    IF TG_OP = 'INSERT' AND NEW.status IS NOT NULL THEN
        new_mask := CASE NEW.status WHEN 'new' THEN 8 WHEN 'archived' THEN 16 WHEN 'deleted' THEN 4 WHEN 'rejected' THEN 4 ELSE 0 END;
        NEW.flags := (NEW.flags & ~28) | new_mask;
    ELSIF TG_OP = 'UPDATE' AND NEW.status IS DISTINCT FROM OLD.status AND NEW.status IS NOT NULL THEN
        old_mask := CASE OLD.status WHEN 'new' THEN 8 WHEN 'archived' THEN 16 WHEN 'deleted' THEN 4 WHEN 'rejected' THEN 4 ELSE 0 END;
        new_mask := CASE NEW.status WHEN 'new' THEN 8 WHEN 'archived' THEN 16 WHEN 'deleted' THEN 4 WHEN 'rejected' THEN 4 ELSE 0 END;
        NEW.flags := (NEW.flags & ~old_mask) | new_mask;
    END IF;
    RETURN NEW;
END;
$$;

CREATE TABLE ld.types (
    id        uuid PRIMARY KEY DEFAULT ld.uuid_create(x'0000'::int),
    flags     smallint NOT NULL DEFAULT 0,
    type      text,
    kind      text,
    status    text,
    title     text GENERATED ALWAYS AS (meta->>'display_name') STORED,
    parent_id uuid,
    span      tstzrange,
    ts        timestamptz GENERATED ALWAYS AS (lower(span)) STORED,
    data      jsonb NOT NULL DEFAULT '{}',
    meta      jsonb NOT NULL DEFAULT '{}',
    created   timestamptz NOT NULL DEFAULT now(),
    updated   timestamptz
);
CREATE TRIGGER record BEFORE INSERT OR UPDATE OR DELETE ON ld.types FOR EACH ROW EXECUTE FUNCTION ld.record();

CREATE TABLE ld.nodes (
    id        uuid PRIMARY KEY DEFAULT ld.uuid_create(x'0001'::int),
    flags     smallint NOT NULL DEFAULT 0,
    type      text,
    kind      text,
    status    text,
    title     text GENERATED ALWAYS AS (meta->>'display_name') STORED,
    parent_id uuid,
    span      tstzrange,
    ts        timestamptz GENERATED ALWAYS AS (lower(span)) STORED,
    data      jsonb NOT NULL DEFAULT '{}',
    meta      jsonb NOT NULL DEFAULT '{}',
    created   timestamptz NOT NULL DEFAULT now(),
    updated   timestamptz
);
CREATE TRIGGER record BEFORE INSERT OR UPDATE OR DELETE ON ld.nodes FOR EACH ROW EXECUTE FUNCTION ld.record();

CREATE TABLE ld.entities (
    id        uuid PRIMARY KEY DEFAULT ld.uuid_create(x'0002'::int),
    flags     smallint NOT NULL DEFAULT 0,
    type      text,
    kind      text,
    status    text,
    title     text GENERATED ALWAYS AS (meta->>'display_name') STORED,
    parent_id uuid,
    span      tstzrange,
    ts        timestamptz GENERATED ALWAYS AS (lower(span)) STORED,
    data      jsonb NOT NULL DEFAULT '{}',
    meta      jsonb NOT NULL DEFAULT '{}',
    created   timestamptz NOT NULL DEFAULT now(),
    updated   timestamptz
);
CREATE TRIGGER record BEFORE INSERT OR UPDATE OR DELETE ON ld.entities FOR EACH ROW EXECUTE FUNCTION ld.record();

CREATE TABLE ld.work (
    id        uuid PRIMARY KEY DEFAULT ld.uuid_create(x'0003'::int),
    flags     smallint NOT NULL DEFAULT 0,
    type      text,
    kind      text,
    status    text,
    title     text GENERATED ALWAYS AS (meta->>'display_name') STORED,
    parent_id uuid,
    span      tstzrange,
    ts        timestamptz GENERATED ALWAYS AS (lower(span)) STORED,
    data      jsonb NOT NULL DEFAULT '{}',
    meta      jsonb NOT NULL DEFAULT '{}',
    created   timestamptz NOT NULL DEFAULT now(),
    updated   timestamptz
);
CREATE TRIGGER record BEFORE INSERT OR UPDATE OR DELETE ON ld.work FOR EACH ROW EXECUTE FUNCTION ld.record();

CREATE TABLE ld.instances (
    id        uuid PRIMARY KEY DEFAULT ld.uuid_create(x'000a'::int),
    flags     smallint NOT NULL DEFAULT 0,
    type      text,
    kind      text,
    status    text,
    title     text GENERATED ALWAYS AS (meta->>'display_name') STORED,
    parent_id uuid,
    span      tstzrange,
    ts        timestamptz GENERATED ALWAYS AS (lower(span)) STORED,
    data      jsonb NOT NULL DEFAULT '{}',
    meta      jsonb NOT NULL DEFAULT '{}',
    created   timestamptz NOT NULL DEFAULT now(),
    updated   timestamptz
);
CREATE TRIGGER record BEFORE INSERT OR UPDATE OR DELETE ON ld.instances FOR EACH ROW EXECUTE FUNCTION ld.record();

CREATE TABLE ld.links (
    id        uuid PRIMARY KEY DEFAULT ld.uuid_create(x'0010'::int),
    flags     smallint NOT NULL DEFAULT 0,
    type      text,
    kind      text,
    status    text,
    title     text GENERATED ALWAYS AS (meta->>'display_name') STORED,
    parent_id uuid,
    span      tstzrange,
    ts        timestamptz GENERATED ALWAYS AS (lower(span)) STORED,
    data      jsonb NOT NULL DEFAULT '{}',
    meta      jsonb NOT NULL DEFAULT '{}',
    created   timestamptz NOT NULL DEFAULT now(),
    updated   timestamptz,
    from_id   uuid,
    to_id     uuid
);
CREATE TRIGGER record BEFORE INSERT OR UPDATE OR DELETE ON ld.links FOR EACH ROW EXECUTE FUNCTION ld.record();

CREATE TABLE ld.events (
    id        uuid PRIMARY KEY DEFAULT ld.uuid_create(x'0020'::int),
    flags     smallint NOT NULL DEFAULT 0,
    type      text,
    kind      text,
    status    text,
    title     text GENERATED ALWAYS AS (meta->>'display_name') STORED,
    parent_id uuid,
    span      tstzrange,
    ts        timestamptz GENERATED ALWAYS AS (lower(span)) STORED,
    data      jsonb NOT NULL DEFAULT '{}',
    meta      jsonb NOT NULL DEFAULT '{}',
    created   timestamptz NOT NULL DEFAULT now(),
    updated   timestamptz
);
CREATE TRIGGER record BEFORE INSERT OR UPDATE OR DELETE ON ld.events FOR EACH ROW EXECUTE FUNCTION ld.record();

CREATE TABLE ld.tables (
    id        uuid PRIMARY KEY DEFAULT ld.uuid_create(x'0030'::int),
    flags     smallint NOT NULL DEFAULT 0,
    type      text,
    kind      text,
    status    text,
    title     text GENERATED ALWAYS AS (meta->>'display_name') STORED,
    parent_id uuid,
    span      tstzrange,
    ts        timestamptz GENERATED ALWAYS AS (lower(span)) STORED,
    data      jsonb NOT NULL DEFAULT '{}',
    meta      jsonb NOT NULL DEFAULT '{}',
    created   timestamptz NOT NULL DEFAULT now(),
    updated   timestamptz
);
CREATE TRIGGER record BEFORE INSERT OR UPDATE OR DELETE ON ld.tables FOR EACH ROW EXECUTE FUNCTION ld.record();

CREATE TABLE fs.types (
    id        uuid PRIMARY KEY DEFAULT ld.uuid_create(x'1000'::int),
    flags     smallint NOT NULL DEFAULT 0,
    type      text,
    kind      text,
    status    text,
    title     text GENERATED ALWAYS AS (meta->>'display_name') STORED,
    parent_id uuid,
    span      tstzrange,
    ts        timestamptz GENERATED ALWAYS AS (lower(span)) STORED,
    data      jsonb NOT NULL DEFAULT '{}',
    meta      jsonb NOT NULL DEFAULT '{}',
    created   timestamptz NOT NULL DEFAULT now(),
    updated   timestamptz
);
CREATE TRIGGER record BEFORE INSERT OR UPDATE OR DELETE ON fs.types FOR EACH ROW EXECUTE FUNCTION ld.record();

CREATE TABLE fs.locations (
    id        uuid PRIMARY KEY DEFAULT ld.uuid_create(x'1001'::int),
    flags     smallint NOT NULL DEFAULT 0,
    type      text,
    kind      text,
    status    text,
    title     text GENERATED ALWAYS AS (meta->>'display_name') STORED,
    parent_id uuid,
    span      tstzrange,
    ts        timestamptz GENERATED ALWAYS AS (lower(span)) STORED,
    data      jsonb NOT NULL DEFAULT '{}',
    meta      jsonb NOT NULL DEFAULT '{}',
    created   timestamptz NOT NULL DEFAULT now(),
    updated   timestamptz
);
CREATE TRIGGER record BEFORE INSERT OR UPDATE OR DELETE ON fs.locations FOR EACH ROW EXECUTE FUNCTION ld.record();

CREATE TABLE fs.files (
    id        uuid PRIMARY KEY DEFAULT ld.uuid_create(x'1002'::int),
    flags     smallint NOT NULL DEFAULT 0,
    type      text,
    kind      text,
    status    text,
    title     text GENERATED ALWAYS AS (meta->>'display_name') STORED,
    parent_id uuid,
    span      tstzrange,
    ts        timestamptz GENERATED ALWAYS AS (lower(span)) STORED,
    data      jsonb NOT NULL DEFAULT '{}',
    meta      jsonb NOT NULL DEFAULT '{}',
    created   timestamptz NOT NULL DEFAULT now(),
    updated   timestamptz
);
CREATE TRIGGER record BEFORE INSERT OR UPDATE OR DELETE ON fs.files FOR EACH ROW EXECUTE FUNCTION ld.record();

CREATE TABLE fs.instances (
    id        uuid PRIMARY KEY DEFAULT ld.uuid_create(x'100a'::int),
    flags     smallint NOT NULL DEFAULT 0,
    type      text,
    kind      text,
    status    text,
    title     text GENERATED ALWAYS AS (meta->>'display_name') STORED,
    parent_id uuid,
    span      tstzrange,
    ts        timestamptz GENERATED ALWAYS AS (lower(span)) STORED,
    data      jsonb NOT NULL DEFAULT '{}',
    meta      jsonb NOT NULL DEFAULT '{}',
    created   timestamptz NOT NULL DEFAULT now(),
    updated   timestamptz
);
CREATE TRIGGER record BEFORE INSERT OR UPDATE OR DELETE ON fs.instances FOR EACH ROW EXECUTE FUNCTION ld.record();

CREATE TABLE fs.links (
    id        uuid PRIMARY KEY DEFAULT ld.uuid_create(x'1010'::int),
    flags     smallint NOT NULL DEFAULT 0,
    type      text,
    kind      text,
    status    text,
    title     text GENERATED ALWAYS AS (meta->>'display_name') STORED,
    parent_id uuid,
    span      tstzrange,
    ts        timestamptz GENERATED ALWAYS AS (lower(span)) STORED,
    data      jsonb NOT NULL DEFAULT '{}',
    meta      jsonb NOT NULL DEFAULT '{}',
    created   timestamptz NOT NULL DEFAULT now(),
    updated   timestamptz,
    from_id   uuid,
    to_id     uuid
);
CREATE TRIGGER record BEFORE INSERT OR UPDATE OR DELETE ON fs.links FOR EACH ROW EXECUTE FUNCTION ld.record();

CREATE TABLE sessions.types (
    id        uuid PRIMARY KEY DEFAULT ld.uuid_create(x'2000'::int),
    flags     smallint NOT NULL DEFAULT 0,
    type      text,
    kind      text,
    status    text,
    title     text GENERATED ALWAYS AS (meta->>'display_name') STORED,
    parent_id uuid,
    span      tstzrange,
    ts        timestamptz GENERATED ALWAYS AS (lower(span)) STORED,
    data      jsonb NOT NULL DEFAULT '{}',
    meta      jsonb NOT NULL DEFAULT '{}',
    created   timestamptz NOT NULL DEFAULT now(),
    updated   timestamptz
);
CREATE TRIGGER record BEFORE INSERT OR UPDATE OR DELETE ON sessions.types FOR EACH ROW EXECUTE FUNCTION ld.record();

-- a session is known by its harness and the id its harness gives it
CREATE TABLE sessions.sessions (
    id        uuid PRIMARY KEY DEFAULT ld.uuid_create(x'2001'::int),
    flags     smallint NOT NULL DEFAULT 0,
    type      text,
    kind      text,
    status    text,
    title     text GENERATED ALWAYS AS (meta->>'display_name') STORED,
    parent_id uuid,
    span      tstzrange,
    ts        timestamptz GENERATED ALWAYS AS (lower(span)) STORED,
    data      jsonb NOT NULL DEFAULT '{}',
    meta      jsonb NOT NULL DEFAULT '{}',
    created   timestamptz NOT NULL DEFAULT now(),
    updated   timestamptz
);
CREATE UNIQUE INDEX sessions_harness_uid ON sessions.sessions ((meta->>'harness'), (meta->>'uid'));
CREATE TRIGGER record BEFORE INSERT OR UPDATE OR DELETE ON sessions.sessions FOR EACH ROW EXECUTE FUNCTION ld.record();

CREATE TABLE sessions.messages (
    id        uuid PRIMARY KEY DEFAULT ld.uuid_create(x'2002'::int),
    flags     smallint NOT NULL DEFAULT 0,
    type      text,
    kind      text,
    status    text,
    title     text GENERATED ALWAYS AS (meta->>'display_name') STORED,
    parent_id uuid,
    span      tstzrange,
    ts        timestamptz GENERATED ALWAYS AS (lower(span)) STORED,
    data      jsonb NOT NULL DEFAULT '{}',
    meta      jsonb NOT NULL DEFAULT '{}',
    created   timestamptz NOT NULL DEFAULT now(),
    updated   timestamptz
);
CREATE INDEX ON sessions.messages (parent_id);
CREATE TRIGGER record BEFORE INSERT OR UPDATE OR DELETE ON sessions.messages FOR EACH ROW EXECUTE FUNCTION ld.record();

CREATE TABLE sessions.links (
    id        uuid PRIMARY KEY DEFAULT ld.uuid_create(x'2010'::int),
    flags     smallint NOT NULL DEFAULT 0,
    type      text,
    kind      text,
    status    text,
    title     text GENERATED ALWAYS AS (meta->>'display_name') STORED,
    parent_id uuid,
    span      tstzrange,
    ts        timestamptz GENERATED ALWAYS AS (lower(span)) STORED,
    data      jsonb NOT NULL DEFAULT '{}',
    meta      jsonb NOT NULL DEFAULT '{}',
    created   timestamptz NOT NULL DEFAULT now(),
    updated   timestamptz,
    from_id   uuid,
    to_id     uuid
);
CREATE TRIGGER record BEFORE INSERT OR UPDATE OR DELETE ON sessions.links FOR EACH ROW EXECUTE FUNCTION ld.record();

-- Seed core LD 0.4.1 types and the five universal lifecycle statuses
CREATE PROCEDURE ld.type_create(
    schema_name text,
    rec_type text,
    name text,
    parent_slug text DEFAULT NULL,
    rec_kind text DEFAULT NULL,
    iri text DEFAULT NULL,
    stored_as text DEFAULT NULL,
    flag text DEFAULT NULL
)
LANGUAGE plpgsql
AS $$
BEGIN
    EXECUTE format(
        'INSERT INTO %I.types (type, kind, status, parent_id, meta) VALUES ($1, $2, ''active'', $3, $4)',
        schema_name
    )
    USING rec_type, rec_kind,
          (SELECT t.id FROM (
              SELECT id, regexp_replace(lower(title), '[^0-9a-z_-]+', '_', 'g') AS slug FROM ld.types
              UNION ALL
              SELECT id, regexp_replace(lower(title), '[^0-9a-z_-]+', '_', 'g') AS slug FROM fs.types
              UNION ALL
              SELECT id, regexp_replace(lower(title), '[^0-9a-z_-]+', '_', 'g') AS slug FROM sessions.types
          ) t WHERE t.slug = parent_slug LIMIT 1),
          jsonb_strip_nulls(jsonb_build_object(
              'display_name', name,
              'iri', iri,
              'stored_as', stored_as,
              'flag', flag
          ));
END;
$$;

CALL ld.type_create('ld', 'type', 'Record', NULL, NULL, 'record:Record');
CALL ld.type_create('ld', 'type', 'Type', 'record', NULL, 'record:Type', 'ld.types');
CALL ld.type_create('ld', 'type', 'Node', 'record', NULL, 'record:Node', 'ld.nodes');
CALL ld.type_create('ld', 'type', 'Entity', 'node', NULL, 'record:Entity', 'ld.entities');
CALL ld.type_create('ld', 'type', 'Event', 'node', NULL, 'record:Event', 'ld.events');
CALL ld.type_create('ld', 'type', 'Activity', 'event', NULL, 'record:Activity', 'ld.work');
CALL ld.type_create('ld', 'type', 'Link', 'record', NULL, 'record:Link', 'ld.links');
CALL ld.type_create('ld', 'type', 'Table', 'record', NULL, 'record:Table', 'ld.tables');
CALL ld.type_create('ld', 'type', 'Status', 'type', NULL, 'record:Status');
CALL ld.type_create('ld', 'status', 'New', 'status', 'record', 'uo:StatusNew', NULL, 'hidden');
CALL ld.type_create('ld', 'status', 'Active', 'status', 'record', 'uo:StatusActive', NULL, NULL);
CALL ld.type_create('ld', 'status', 'Archived', 'status', 'record', 'uo:StatusArchived', NULL, 'archived');
CALL ld.type_create('ld', 'status', 'Deleted', 'status', 'record', 'uo:StatusDeleted', NULL, 'deleted');
CALL ld.type_create('ld', 'status', 'Rejected', 'status', 'record', 'uo:StatusRejected', NULL, 'deleted');

CALL ld.type_create('fs', 'type', 'Location', 'node', NULL, 'uo:Location', 'fs.locations');
CALL ld.type_create('fs', 'type', 'File', 'node', NULL, 'uo:File', 'fs.files');
CALL ld.type_create('fs', 'type', 'Instance', 'node', NULL, 'uo:Instance', 'fs.instances');

CALL ld.type_create('sessions', 'type', 'Session', 'activity', NULL, 'record:Session', 'sessions.sessions');
CALL ld.type_create('sessions', 'type', 'Message', 'record', NULL, 'record:Message', 'sessions.messages');
