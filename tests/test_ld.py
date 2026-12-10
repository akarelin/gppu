"""gppu.ld, gppu.fs.files and gppu.ld.sessions to Linked Data 0.4.1:
- Offline unit tests verify `_Record` schema shape (writable `status`/`kind`, generated `title`/`ts`),
  5-state `Status` validation, 1:1 status<->flag coupling, `SYSTEM` immutability, `READ_ONLY` guards,
  and `OUT_OF_SIGHT` filtering without requiring Postgres.
- Full API-to-Postgres tests run when `LD_TEST_DSN` is set, building a temporary database from `tests/ld.sql`."""
import asyncio
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID, uuid4

import pytest

pytest.importorskip('fastapi')   # .. gppu's ld extra; the build's tests install gppu without it

from fastapi import APIRouter, Depends, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from gppu import Env, Flags, Shard, ShardUUID, Status, uuid_create
from gppu.core import OUT_OF_SIGHT, READ_ONLY
from gppu.data import _SQABase
from gppu.fs import catalog as locations
from gppu.fs import files
from gppu.ld import (
    Entity,
    Event,
    Instance,
    Link,
    Node,
    Page,
    Params,
    STORE,
    Table,
    Type,
    Work,
    _Record,
    _Type,
    api_at,
    serve,
    sessions,
)

# ── Offline LD 0.4.1 unit tests (run without Postgres) ───────────────────────────────────────────


class _FakeAsyncSession:
    """Minimal async session stub exercising `_Record.update` / `_Record.delete` without Postgres."""

    def __init__(self, rows: dict[UUID, _Record] | None = None):
        self.rows: dict[UUID, _Record] = dict(rows or {})
        self.flushed = 0

    async def get(self, cls, id: UUID):
        return self.rows.get(id)

    @asynccontextmanager
    async def begin_nested(self):
        yield

    def add(self, row: _Record):
        if row.id is None:
            row.id = ShardUUID.create(type(row).__shard__)
        self.rows[row.id] = row

    async def flush(self):
        self.flushed += 1


def test_ld_record_columns_match_ld_041():
    cols = {c.name: c for c in Node.__table__.columns}
    assert cols['status'].computed is None
    assert cols['kind'].computed is None
    assert cols['title'].computed is not None
    assert cols['ts'].computed is not None
    assert set(STORE) == {'id', 'title', 'ts', 'created', 'updated'}
    assert 'status' not in STORE and 'kind' not in STORE

    # Pure 13-column Record shape on Type (no LD 0.3 slug/shard columns)
    type_cols = set(Type.__table__.columns.keys())
    assert 'slug' not in type_cols and 'shard' not in type_cols
    assert {'id', 'type', 'kind', 'status', 'flags', 'title', 'parent_id', 'span', 'ts', 'data', 'meta', 'created', 'updated'} == type_cols

    # Shards match LD 0.4.1 / UUID.md v0.2.0
    assert (Type.__shard__, Node.__shard__, Entity.__shard__, Work.__shard__, Instance.__shard__, Link.__shard__, Event.__shard__, Table.__shard__) == (
        Shard.LD_TYPES, Shard.LD_NODES, Shard.LD_ENTITIES, Shard.LD_WORK, Shard.LD_INSTANCES, Shard.LD_LINKS, Shard.LD_EVENTS, Shard.LD_TABLES
    )
    assert (files.Type.__shard__, files.Location.__shard__, files.File.__shard__, files.Instance.__shard__, files.Link.__shard__) == (
        Shard.FS_TYPES, Shard.FS_LOCATIONS, Shard.FS_FILES, Shard.FS_INSTANCES, Shard.FS_LINKS
    )
    assert (sessions.Type.__shard__, sessions.Session.__shard__, sessions.Message.__shard__, sessions.Link.__shard__) == (
        Shard.SESSIONS_TYPES, Shard.SESSIONS_SESSIONS, Shard.SESSIONS_MESSAGES, Shard.SESSIONS_LINKS
    )


def test_ld_record_rejects_non_spec_statuses():
    for valid in ('new', 'active', 'archived', 'deleted', 'rejected'):
        rec = _Record.model_validate({'type': 'node', 'status': valid})
        assert rec.status == Status(valid)
    for bad in ('parsed', 'proposed', 'completed', 'planned', 'suspended', 'abandoned', 'superseded', 'candidate', 'approved'):
        with pytest.raises(ValidationError):
            _Record.model_validate({'type': 'node', 'status': bad})


def test_ld_record_update_couples_status_flags_and_enforces_ro_and_system(monkeypatch):
    fake = _FakeAsyncSession()
    monkeypatch.setattr(_Record, 'db', lambda: fake)

    async def run():
        # Create with status='new' auto-sets HIDDEN (8)
        created = await Node.create(_Record.model_validate({'type': 'note', 'status': 'new', 'kind': 'draft'}))
        assert created.status == Status.NEW and created.flags == int(Flags.HIDDEN) and created.kind == 'draft'

        # Transition 'new' -> 'active' clears HIDDEN (8 -> 0)
        activated = await Node.update(created.id, _Record.model_validate({'status': 'active'}))
        assert activated.status == Status.ACTIVE and activated.flags == 0

        # Transition 'active' -> 'archived' sets ARCHIVED (16); read-only rejects data edits
        archived = await Node.update(created.id, _Record.model_validate({'status': 'archived'}))
        assert archived.status == Status.ARCHIVED and archived.flags == int(Flags.ARCHIVED)
        with pytest.raises(HTTPException) as exc_ro:
            await Node.update(created.id, _Record.model_validate({'data': {'x': 1}}))
        assert exc_ro.value.status_code == 422 and 'read only' in exc_ro.value.detail

        # Read-only archived record allows status transition back to 'active' (clears ARCHIVED)
        unarchived = await Node.update(created.id, _Record.model_validate({'status': 'active'}))
        assert unarchived.status == Status.ACTIVE and unarchived.flags == 0

        # Transition 'new' -> 'rejected' clears HIDDEN and sets DELETED (4)
        prop = await Node.create(_Record.model_validate({'type': 'note', 'status': 'new'}))
        rej = await Node.update(prop.id, _Record.model_validate({'status': 'rejected'}))
        assert rej.status == Status.REJECTED and rej.flags == int(Flags.DELETED)

        # SYSTEM record is immutable (even flags/status changes refused)
        sys_rec = await Node.create(_Record.model_validate({'type': 'root', 'status': 'active', 'flags': int(Flags.SYSTEM)}))
        with pytest.raises(HTTPException) as exc_sys:
            await Node.update(sys_rec.id, _Record.model_validate({'status': 'archived'}))
        assert exc_sys.value.status_code == 422

        # STORE columns refused on write
        for col, val in (('title', 'Nope'), ('ts', '2026-10-27T10:00:00Z')):
            with pytest.raises(HTTPException) as exc_store:
                await Node.create(_Record.model_validate({'type': 'node', col: val}))
            assert exc_store.value.status_code == 422 and 'the store fills them' in exc_store.value.detail

    asyncio.run(run())


# ── Postgres integration tests (require LD_TEST_DSN) ─────────────────────────────────────────────

ordered = APIRouter()


@ordered.get('/ordered/{id}/messages', response_model=Page[sessions.Message])
async def messages(id: UUID, params: Params = Depends()):
    """A session's messages in the order of their lines in its file, then of their ids, a page at a time, as Linked Data's
    service reads them."""
    return await sessions.Message.search(params, sessions.Message.parent_id == id, order=(sessions.Message.meta['line'].as_integer(),))


@pytest.fixture(scope='module')
def api():
    """The core, the fs API and the sessions API, and a session's messages in order, on a database made from gppu.ld's SQL (ld.sql)."""
    dsn = os.environ.get('LD_TEST_DSN')
    if not dsn:
        pytest.skip('LD_TEST_DSN, the Postgres these tests make their database on, is not set')
    import psycopg
    db_name = f'gppu_ld_test_{uuid4().hex[:12]}'   # .. its own, so no other database on the server is touched
    store = dsn.rsplit('/', 1)[0] + '/' + db_name
    with psycopg.connect(dsn, autocommit=True) as server:
        server.execute(f'CREATE DATABASE {db_name}')
    try:
        with psycopg.connect(store, autocommit=True) as db:
            db.execute((Path(__file__).parent / 'ld.sql').read_text(encoding='utf-8'))
        Env.data = {'db': store}   # .. the store's `db`, as the environment gives it
        apis = {'/fs': files.app, '/sessions': sessions.app, '/ordered': api_at('/ordered', 'ordered', "A session's messages in order.", ordered)}
        with TestClient(serve(apis, _SQABase()), backend_options={'loop_factory': asyncio.SelectorEventLoop}) as client:   # .. psycopg's async connections need the selector loop on Windows, as RAN's api.py runs it
            client.store_dsn = store
            yield client
    finally:
        with psycopg.connect(dsn, autocommit=True) as server:
            server.execute(f'DROP DATABASE {db_name} WITH (FORCE)')


def ok(r, status=200):
    assert r.status_code == status, r.text
    return r.json() if r.content else None


def links_of(record) -> str:
    """The filter of a record's links, from it and to it."""
    return json.dumps({'$or': [{'from_id': {'$eq': record['id']}}, {'to_id': {'$eq': record['id']}}]})


def header(record) -> bytes:
    """An id's first three bytes: shard1, shard2, and format version 1 (RFC 9562 UUIDv8)."""
    parsed = ShardUUID.parse(record['id'])
    return parsed.bytes[:3]


def pages(api, path: str, **params) -> list[dict]:
    """Every record a search finds, read a page at a time, each page after the cursor of the one before."""
    read, cursor = [], None
    while True:
        page = ok(api.get(path, params=params | ({'cursor': cursor} if cursor else {})))
        read += page['items']
        if not (cursor := page['next']):
            return read


def test_a_record_is_made_in_the_table_of_its_path(api):
    node = ok(api.post('/nodes', json={'type': 'node', 'data': {'x': 1}}))
    entity = ok(api.post('/entities', json={'type': 'person'}))
    work = ok(api.post('/work', json={'type': 'task'}))
    activity = ok(api.post('/events', json={'type': 'activity', 'span': {'start': '2026-10-27T10:00:00Z', 'end': '2026-10-27T11:00:00Z'}}))
    assert header(node) == bytes([0x00, 0x01, 1])
    assert header(entity) == bytes([0x00, 0x02, 1])
    assert header(work) == bytes([0x00, 0x03, 1])
    assert header(activity) == bytes([0x00, 0x20, 1])
    assert node['flags'] == 0 and node['status'] is None and node['kind'] is None
    assert activity['ts'].startswith('2026-10-27T10:00:00')


def test_the_store_fills_its_own_columns(api):
    for column, value in (('ts', '2026-10-27T10:00:00Z'), ('title', 'A title')):
        assert 'the store fills them' in ok(api.post('/nodes', json={'type': 'node', column: value}), 422)['detail']
    assert ok(api.post('/nodes', json={'type': 'node', 'name': 'A name'}), 422)['detail'][0]['loc'] == ['body', 'name']


def test_a_records_status_and_kind_are_core_columns(api):
    task = ok(api.post('/work', json={'type': 'task', 'status': 'new', 'kind': 'chore', 'meta': {'display_name': 'A chore'}}))
    assert (task['status'], task['kind'], task['flags'], task['title']) == ('new', 'chore', int(Flags.HIDDEN), 'A chore')
    changed = ok(api.put(f"/work/{task['id']}", json={'status': 'active', 'kind': 'problem'}))
    assert (changed['status'], changed['kind'], changed['flags'], changed['title']) == ('active', 'problem', 0, 'A chore')
    found = ok(api.get('/work', params={'filters': json.dumps({'kind': {'$eq': 'problem'}, 'status': {'$eq': 'active'}})}))['items']
    assert [x['id'] for x in found] == [task['id']]
    assert ok(api.put(f"/work/{task['id']}", json={'kind': None}))['kind'] is None


def test_a_key_of_meta_is_filtered_sorted_and_searched_as_a_column_is(api):
    parent = ok(api.post('/nodes', json={'type': 'project', 'meta': {'display_name': 'Named things'}}))
    for name in ('beta', 'Alpha', None, 'gamma'):
        ok(api.post('/nodes', json={'type': 'task', 'parent_id': parent['id']} | ({'meta': {'display_name': name}} if name else {})))
    under = {'parent_id': {'$eq': parent['id']}}
    named = lambda **params: [t['meta'].get('display_name') for t in pages(api, '/nodes', **params)]
    assert named(filters=json.dumps(under), sort='meta.display_name:asc', limit=1) == [None, 'Alpha', 'beta', 'gamma']   # .. one without a name is least
    assert named(filters=json.dumps(under), sort='meta.display_name:desc', limit=1) == ['gamma', 'beta', 'Alpha', None]
    assert named(filters=json.dumps(under | {'meta.display_name': {'$startswith': 'g'}})) == ['gamma']
    assert named(filters=json.dumps({'$or': [{'meta.display_name': {'$eq': 'alpha'}}, {'meta.display_name': {'$eq': 'Beta'}}]})) == ['beta', 'Alpha']
    assert named(search='named thing') == ['Named things']
    ranked = ok(api.post('/nodes', json={'type': 'project', 'meta': {'display_name': 'Ranked things'}}))
    for rank in (10, 9, 2, None):
        ok(api.post('/nodes', json={'type': 'task', 'parent_id': ranked['id'], 'meta': {'display_name': f'rank {rank}'} | ({'rank': rank} if rank else {})}))
    of = json.dumps({'parent_id': {'$eq': ranked['id']}})
    ranks = lambda **params: [t['meta'].get('rank') for t in pages(api, '/nodes', **params)]
    assert ranks(filters=of, sort='meta.rank:asc', limit=1) == [None, 2, 9, 10]   # .. numbers as numbers, one without least
    assert ranks(filters=json.dumps({'$and': [json.loads(of), {'meta.rank': {'$gt': 5}}]}), sort='meta.rank:desc') == [10, 9]
    assert 'no column' in ok(api.get('/nodes', params={'filters': json.dumps({'name': {'$eq': 'x'}})}), 400)['detail']


def test_universal_five_status_couples_one_to_one_with_flags(api):
    work = ok(api.post('/work', json={'type': 'task', 'status': 'new'}))
    assert (work['status'], work['flags']) == ('new', int(Flags.HIDDEN))
    archived = ok(api.put(f"/work/{work['id']}", json={'status': 'archived'}))
    assert (archived['status'], archived['flags']) == ('archived', int(Flags.ARCHIVED))
    active = ok(api.put(f"/work/{work['id']}", json={'status': 'active'}))
    assert (active['status'], active['flags']) == ('active', 0)
    rejected = ok(api.post('/work', json={'type': 'task', 'status': 'rejected'}))
    assert (rejected['status'], rejected['flags']) == ('rejected', int(Flags.DELETED))
    ok(api.post('/work', json={'type': 'task', 'status': 'completed'}), 422)


def test_an_update_merges_data_and_a_null_removes_a_key(api):
    node = ok(api.post('/nodes', json={'type': 'node', 'data': {'a': 1, 'b': 2}}))
    updated = ok(api.put(f"/nodes/{node['id']}", json={'data': {'b': None, 'c': 3}}))
    assert updated['data'] == {'a': 1, 'c': 3} and updated['updated']


def test_an_id_the_store_made_twice_is_made_again(api):
    import psycopg
    taken = ok(api.post('/nodes', json={'type': 'node'}))['id']
    with psycopg.connect(api.store_dsn, autocommit=True) as db:   # .. the store's next id one already taken, as two writes in one millisecond can draw
        db.execute('CREATE SEQUENCE ld.drawn')
        db.execute(f"""ALTER TABLE ld.nodes ALTER COLUMN id SET DEFAULT CASE nextval('ld.drawn') WHEN 1 THEN '{taken}'::uuid ELSE ld.uuid_create(x'0001'::int) END""")
        try:
            made = ok(api.post('/nodes', json={'type': 'node', 'data': {'drawn': 'again'}}))
        finally:
            db.execute("ALTER TABLE ld.nodes ALTER COLUMN id SET DEFAULT ld.uuid_create(x'0001'::int)")
            db.execute('DROP SEQUENCE ld.drawn')
    assert made['id'] != taken and ok(api.get(f'/nodes/{taken}'))['data'] == {} and made['data'] == {'drawn': 'again'}


def test_a_put_of_an_id_not_there_creates_it(api):
    id = uuid_create(Shard.LD_NODES)   # .. made offline as the store makes them
    assert ok(api.put(f'/nodes/{id}', json={'type': 'node'}))['id'] == str(id)
    assert ok(api.get(f'/nodes/{id}'))['type'] == 'node'
    assert 'no record' in ok(api.put(f'/nodes/{uuid_create(Shard.LD_EVENTS)}', json={'type': 'node'}), 422)['detail']   # .. an id of another table


def test_a_link_joins_two_records(api):
    a, b = (ok(api.post('/nodes', json={'type': 'node'})) for _ in range(2))
    link = ok(api.post('/links', json={'type': 'link', 'from_id': a['id'], 'to_id': b['id']}))
    assert header(link)[:2] == bytes([0x00, 0x10])
    assert [l['id'] for l in ok(api.get('/links', params={'filters': links_of(a)}))['items']] == [link['id']]


def test_a_read_only_record_changes_only_its_flags_or_status(api):
    node = ok(api.post('/nodes', json={'type': 'node', 'flags': int(Flags.RO)}))
    assert 'read only' in ok(api.put(f"/nodes/{node['id']}", json={'data': {'a': 1}}), 422)['detail']
    assert ok(api.put(f"/nodes/{node['id']}", json={'flags': 0}))['flags'] == 0
    assert ok(api.put(f"/nodes/{node['id']}", json={'data': {'a': 1}}))['data'] == {'a': 1}


def test_a_read_only_type_is_neither_changed_nor_deleted_by_the_api_or_in_the_database(api):
    import psycopg
    kept = ok(api.post('/types', json={'type': 'type', 'status': 'active', 'meta': {'display_name': 'Kept', 'stored_as': 'ld.nodes'}}))
    assert ok(api.put(f"/types/{kept['id']}", json={'flags': int(Flags.RO)}))['flags'] == int(Flags.RO)   # .. toggle ro
    assert 'read only' in ok(api.put(f"/types/{kept['id']}", json={'data': {'a': 1}}), 422)['detail']
    assert 'change only by toggle ro' in ok(api.delete(f"/types/{kept['id']}"), 422)['detail']
    with psycopg.connect(api.store_dsn, autocommit=True) as db:
        with pytest.raises(psycopg.errors.RaiseException, match='only its flags or status change'):
            db.execute("UPDATE ld.types SET data = '{\"a\": 1}' WHERE id = %s", (kept['id'],))
        with pytest.raises(psycopg.errors.RaiseException, match='it is not deleted'):
            db.execute('DELETE FROM ld.types WHERE id = %s', (kept['id'],))
    assert ok(api.put(f"/types/{kept['id']}", json={'flags': 0}))['flags'] == 0   # .. toggle ro, and it changes again
    assert ok(api.put(f"/types/{kept['id']}", json={'data': {'a': 1}}))['data'] == {'a': 1}


def test_a_deleted_record_is_out_of_sight_and_read_by_its_id(api):
    parent = ok(api.post('/nodes', json={'type': 'node'}))
    child = ok(api.post('/nodes', json={'type': 'node', 'parent_id': parent['id']}))
    hidden = ok(api.post('/nodes', json={'type': 'node', 'parent_id': parent['id'], 'status': 'new'}))
    ok(api.delete(f"/nodes/{child['id']}"), 204)
    assert ok(api.get(f"/nodes/{child['id']}"))['flags'] == int(Flags.DELETED)
    assert ok(api.get('/nodes', params={'filters': json.dumps({'parent_id': {'$eq': parent['id']}})}))['total'] == 0
    assert ok(api.get(f"/nodes/{hidden['id']}"))['flags'] == int(Flags.HIDDEN)
    assert 'read only' in ok(api.put(f"/nodes/{child['id']}", json={'data': {'a': 1}}), 422)['detail']
    under = {'parent_id': {'$eq': parent['id']}}
    asked = lambda *more: sorted(r['id'] for r in ok(api.get('/nodes', params={'filters': json.dumps({'$and': [under, *more]})}))['items'])
    assert asked({'flags': {'$gte': 0}}) == sorted([child['id'], hidden['id']])   # .. out of sight when the filters ask for flags
    assert asked({'$or': [{'flags': {'$eq': int(Flags.DELETED)}}]}) == [child['id']]


def test_flags_change_only_by_their_transitions(api):
    node = ok(api.post('/nodes', json={'type': 'node'}))
    assert 'change only by delete, archive, toggle hidden, toggle ro' in ok(api.put(f"/nodes/{node['id']}", json={'flags': 3}), 422)['detail']
    assert ok(api.put(f"/nodes/{node['id']}", json={'flags': int(Flags.ARCHIVED)}))['flags'] == int(Flags.ARCHIVED)   # .. archive
    assert 'change only by un-archive' in ok(api.put(f"/nodes/{node['id']}", json={'flags': 20}), 422)['detail']
    assert 'change only by un-archive' in ok(api.delete(f"/nodes/{node['id']}"), 422)['detail']
    assert ok(api.put(f"/nodes/{node['id']}", json={'flags': 0}))['flags'] == 0   # .. un-archive
    hidden = ok(api.post('/nodes', json={'type': 'node', 'flags': int(Flags.HIDDEN)}))
    assert 'change only by toggle hidden' in ok(api.delete(f"/nodes/{hidden['id']}"), 422)['detail']
    system = ok(api.post('/nodes', json={'type': 'node', 'flags': int(Flags.SYSTEM)}))
    assert 'no transition' in ok(api.put(f"/nodes/{system['id']}", json={'flags': 0}), 422)['detail']
    ok(api.delete(f"/nodes/{node['id']}"), 204)
    assert ok(api.put(f"/nodes/{node['id']}", json={'flags': 0}))['flags'] == 0   # .. un-delete


def test_seeded_types_hold_only_five_universal_statuses(api):
    status_rows = ok(api.get('/types', params={'filters': json.dumps({'type': {'$eq': 'status'}})}))['items']
    assert {r['title'].lower() for r in status_rows} == {'new', 'active', 'archived', 'deleted', 'rejected'}


def test_the_file_system_is_in_its_own_schema(api):
    host = ok(api.post('/fs/locations', json={'type': 'host', 'status': 'active', 'meta': {'uri': 'file:///root'}}))
    file = ok(api.post('/fs/files', json={'type': 'markdown', 'status': 'active', 'parent_id': host['id'], 'meta': {'display_name': 'a.md'}, 'data': {'extension': 'md'}}))
    instance = ok(api.post('/fs/instances', json={'type': 'instance', 'kind': 'symlink', 'status': 'active', 'parent_id': file['id'], 'data': {'source': 'test', 'size': 3}}))
    node = ok(api.post('/nodes', json={'type': 'entity'}))
    link = ok(api.post('/fs/links', json={'type': 'link', 'from_id': host['id'], 'to_id': node['id']}))
    assert [header(r) for r in (host, file, instance, link)] == [bytes([0x10, s, 1]) for s in (0x01, 0x02, 0x0A, 0x10)]
    assert ok(api.get(f"/fs/files/{file['id']}"))['type'] == 'markdown' and instance['kind'] == 'symlink' and host['status'] == 'active'
    assert [l['id'] for l in ok(api.get('/fs/links', params={'filters': links_of(node)}))['items']] == [link['id']]
    assert ok(api.get('/links', params={'filters': links_of(node)}))['items'] == []   # .. each schema's links are its own
    assert ok(api.post('/fs/locations', json={'type': 'location', 'provider': 'file_system'}), 422)['detail'][0]['loc'] == ['body', 'provider']


def test_a_session_is_known_by_its_harness_and_uid(api):
    session = ok(api.post('/sessions', json={'type': 'session', 'status': 'active', 'meta': {'harness': 'cc', 'uid': 'u1'}, 'data': {'cwd': '/a'},
                                             'span': {'start': '2026-10-28T10:00:00Z', 'end': '2026-10-28T10:05:00Z'}}))
    again = ok(api.post('/sessions', json={'type': 'session', 'status': 'active', 'meta': {'harness': 'cc', 'uid': 'u1'}, 'data': {'turns': 2, 'state': 'completed'}}))
    other = ok(api.post('/sessions', json={'type': 'session', 'status': 'active', 'meta': {'harness': 'cx', 'uid': 'u1'}}))
    assert header(session) == bytes([0x20, 0x01, 1])
    assert again['id'] == session['id'] and again['status'] == 'active' and again['data'] == {'cwd': '/a', 'turns': 2, 'state': 'completed'}
    assert other['id'] != session['id'] and ok(api.get(f"/sessions/{session['id']}"))['meta']['uid'] == 'u1'
    message = ok(api.post('/sessions/messages', json={'type': 'message', 'kind': 'user', 'status': 'active', 'parent_id': session['id'], 'meta': {'uid': 'm1', 'line': 1}}))
    assert header(message)[:2] == bytes([0x20, 0x02]) and message['kind'] == 'user'
    children = {'filters': json.dumps({'parent_id': {'$eq': session['id']}})}
    assert [m['id'] for m in ok(api.get('/sessions/messages', params=children))['items']] == [message['id']]
    nxt = ok(api.post('/sessions/links', json={'type': 'next', 'status': 'new', 'from_id': session['id'], 'to_id': other['id']}))
    assert header(nxt)[:2] == bytes([0x20, 0x10]) and nxt['status'] == 'new' and nxt['flags'] == int(Flags.HIDDEN)
    by = lambda **keys: [s['id'] for s in ok(api.get('/sessions', params={'filters': json.dumps({f'meta.{k}': {'$eq': v} for k, v in keys.items()})}))['items']]
    assert by(harness='cx', uid='u1') == [other['id']] and session['id'] in by(harness='cc')


def test_a_sessions_messages_are_read_in_the_order_of_their_lines_a_page_at_a_time(api):
    session = ok(api.post('/sessions', json={'type': 'session', 'status': 'active', 'meta': {'harness': 'cx', 'uid': 'ordered'}}))
    ids = sorted(uuid_create(Shard.SESSIONS_MESSAGES) for _ in range(5))
    for id, line in zip(ids, (11, 10, 9, 2, 1)):   # .. the ids sort against the lines, and 10 and 11 sort before 9 and 2 as text
        ok(api.put(f'/sessions/messages/{id}', json={'type': 'message', 'kind': 'assistant', 'status': 'active', 'parent_id': session['id'], 'meta': {'line': line}}))
    lineless = ok(api.post('/sessions/messages', json={'type': 'message', 'kind': 'user', 'status': 'active', 'parent_id': session['id']}))   # .. read as line 0
    read, cursor = [], None
    while True:
        page = ok(api.get(f"/ordered/{session['id']}/messages", params={'limit': 2} | ({'cursor': cursor} if cursor else {})))
        assert len(page['items']) <= 2 and page['total'] == 6
        read += [m['id'] for m in page['items']]
        if not (cursor := page['next']):
            break
    assert read == [lineless['id'], *map(str, reversed(ids))]


def test_a_search_sorts_by_span_a_page_at_a_time_an_empty_span_least(api):
    parent = ok(api.post('/sessions', json={'type': 'session', 'status': 'active', 'meta': {'harness': 'gemini', 'uid': 'spans'}}))
    starts = {'s1': '2026-10-28T10:00:00Z', 's2': '2026-10-28T12:00:00Z', 's3': None, 's4': '2026-10-28T11:00:00Z'}
    for uid, start in starts.items():
        ok(api.post('/sessions', json={'type': 'session', 'status': 'active', 'parent_id': parent['id'], 'meta': {'harness': 'gemini', 'uid': uid}} | ({'span': {'ts': start}} if start else {})))
    under = json.dumps({'parent_id': {'$eq': parent['id']}})
    assert [s['meta']['uid'] for s in pages(api, '/sessions', filters=under, sort='span:asc', limit=1)] == ['s3', 's1', 's4', 's2']
    assert [s['meta']['uid'] for s in pages(api, '/sessions', filters=under, sort='span:desc', limit=1)] == ['s2', 's4', 's1', 's3']


def test_a_link_is_written_with_its_relation_as_its_type(api):
    a, b = (ok(api.post('/nodes', json={'type': 'node'})) for _ in range(2))
    link = ok(api.post('/links', json={'type': 'implements', 'from_id': a['id'], 'to_id': b['id']}))
    assert ok(api.get(f"/links/{link['id']}"))['type'] == 'implements'


def test_gppufs_makes_its_catalog_from_the_locations(api):
    root = ok(api.post('/fs/locations', json={'type': 'host', 'status': 'active', 'meta': {'display_name': 'Root', 'uri': 'file:///cat-root'}}))
    inner = ok(api.post('/fs/locations', json={'type': 'location', 'status': 'active', 'parent_id': root['id'], 'meta': {'display_name': 'Inner', 'uri': 'file:///cat-root/inner'},
                                               'data': {'tags': ['x']}}))
    archived = ok(api.post('/fs/locations', json={'type': 'location', 'status': 'archived', 'parent_id': root['id'],
                                                  'meta': {'uri': 'file:///cat-root/archived'}}))
    catalog = locations.catalog(ok(api.get('/fs/locations'))['items'])
    assert {root['id'], inner['id']} <= catalog.locations.keys() and archived['id'] not in catalog.locations
    assert catalog.locations[inner['id']]['parent'] == root['id'] and catalog.locations[inner['id']]['tags'] == ['x']
