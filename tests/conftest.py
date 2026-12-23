"""Shared fixtures for gppu tests."""
import asyncio
import os
import sys
from pathlib import Path
from uuid import uuid4

# .. Add repo root to path for direct execution (without pip install -e)
sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest

_READ_ONLY_OPTION = '-c default_transaction_read_only=on'


def _install_readonly_postgres_guard() -> None:
    """Enforce read-only Postgres sessions across tests so no test can ever write into a live database."""
    try:
        import psycopg
        from psycopg.conninfo import conninfo_to_dict
    except Exception:
        return
    if getattr(psycopg.connect, '_gppu_readonly_guard', False):
        return
    original_connect = psycopg.connect

    def guarded_connect(conninfo: str = '', **kwargs):
        params = conninfo_to_dict(conninfo) if conninfo else {}
        params.update({k: v for k, v in kwargs.items() if v is not None})
        kwargs['options'] = f"{params.get('options') or ''} {_READ_ONLY_OPTION}".strip()
        return original_connect(conninfo, **kwargs)

    guarded_connect._gppu_readonly_guard = True
    psycopg.connect = guarded_connect


_install_readonly_postgres_guard()


@pytest.fixture(autouse=True)
def no_command_line(monkeypatch):
    """An app takes the command line by default; a test's apps take pytest's none, only the argv a test gives."""
    monkeypatch.setattr(sys, 'argv', sys.argv[:1])


@pytest.fixture(autouse=True)
def one_gppufs_per_test():
    """gppufs is one object in a process; each test starts with its own, as a new process does."""
    from gppu.fs.gppufs import GppuFileSystem, _INDEXES
    GppuFileSystem.clear_instance_cache()
    _INDEXES.clear()
    yield


@pytest.fixture
def ran(tmp_path, monkeypatch):
    """The RAN environment a test gives: its configuration, a mapping or YAML text, is RAN's config.yaml in a temporary
    folder, and Env gets it as new configuration arrives: one YAML load of the file, then its Jinja filled."""
    import yaml
    from gppu import Env, dict_from_yml, jinja
    def load(configuration: dict | str) -> None:
        folder = tmp_path / 'RAN' / '_config'
        folder.mkdir(parents=True, exist_ok=True)
        text = configuration if isinstance(configuration, str) else yaml.safe_dump(configuration)
        (folder / 'config.yaml').write_text(text, encoding='utf-8')
        Env.data = dict_from_yml(folder / 'config.yaml')
        Env.data = jinja.configuration(Env.data)   # .. its Jinja reads glob, which reads what was loaded
    return load


@pytest.fixture(scope='module')
def ld():
    """Linked Data's fs API, the catalog's database, on a database made for a module's tests from gppu.ld's SQL (ld.sql) on the
    Postgres server LD_TEST_DSN names, and dropped after them, as test_ld.py makes its own; the tests that need it are skipped
    without it."""
    dsn = os.environ.get('LD_TEST_DSN')
    if not dsn:
        pytest.skip('LD_TEST_DSN, the Postgres the catalog tests make their database on, is not set')
    import psycopg
    from fastapi.testclient import TestClient
    from gppu import Env
    from gppu.data import _SQABase
    from gppu.fs import files
    from gppu.ld import serve
    db = f'gppu_catalog_test_{uuid4().hex[:12]}'   # .. its own, so no other database on the server is touched
    with psycopg.connect(dsn, autocommit=True) as server:
        server.execute(f'CREATE DATABASE {db}')
    try:
        store = dsn.rsplit('/', 1)[0] + '/' + db
        with psycopg.connect(store, autocommit=True) as made:
            made.execute((Path(__file__).parent / 'ld.sql').read_text(encoding='utf-8'))
        Env.data = {'db': store}   # .. the store's `db`, as the environment gives it
        with TestClient(serve({'/fs': files.app}, _SQABase()), backend_options={'loop_factory': asyncio.SelectorEventLoop}) as client:
            yield client
    finally:
        with psycopg.connect(dsn, autocommit=True) as server:
            server.execute(f'DROP DATABASE {db} WITH (FORCE)')


@pytest.fixture(autouse=True)
def no_background_statusline(monkeypatch):
    """A render starts `statusline quotas` detached; a test never starts one, the calls are recorded."""
    from statusline import quota_push
    started: list[list[str]] = []
    monkeypatch.setattr(quota_push, '_spawn', started.append)
    return started
