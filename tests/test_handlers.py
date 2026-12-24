from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

import pytest
import gppu.fs.handlers as handlers_module
from gppu import Flags
from gppu.gppu import TimeSpan

from gppu.fs.handlers import (
  HANDLERS,
  CSVHandler,
  EmailHandler,
  FolderHandler,
  Handler,
  LogHandler,
  MarkdownHandler,
  Record,
  Session,
  SessionFolderHandler,
  SessionHandler,
  SessionTurn,
  SqliteHandler,
  probe,
)


CODEX = [
  {
    'type': 'session_meta',
    'timestamp': '2026-08-20T01:00:00Z',
    'payload': {'id': 'codex-one'},
  },
  {'type': 'turn_context', 'payload': {'model': 'gpt-5.6'}},
  {
    'type': 'response_item',
    'timestamp': '2026-08-20T01:01:00Z',
    'payload': {
      'type': 'message',
      'role': 'user',
      'content': [{'type': 'input_text', 'text': 'Question'}],
    },
  },
  {
    'type': 'response_item',
    'timestamp': '2026-08-20T01:02:00Z',
    'payload': {
      'type': 'message',
      'role': 'assistant',
      'content': [{'type': 'output_text', 'text': 'Answer'}],
    },
  },
]

CLAUDE = [
  {
    'type': 'user',
    'sessionId': 'claude-one',
    'uuid': 'one',
    'timestamp': '2026-08-20T02:00:00Z',
    'message': {'role': 'user', 'content': 'Question'},
  },
  {
    'type': 'assistant',
    'sessionId': 'claude-one',
    'uuid': 'two',
    'parentUuid': 'one',
    'timestamp': '2026-08-20T02:01:00Z',
    'message': {
      'role': 'assistant',
      'model': 'claude-opus-5',
      'content': [{'type': 'text', 'text': 'Answer'}],
    },
  },
]

OPENCLAW = [
  {'id': 'openclaw-one', 'modelId': 'anthropic/claude-opus-5', 'ts': 1787184000},
  {'type': 'message', 'ts': 1787184060, 'message': {'role': 'user', 'content': 'Question'}},
]

HERMES = [
  {
    'role': 'session_meta',
    'session_id': '20260512_035400_c197642b',
    'agent': 'main',
    'model': 'claude-opus-4-6',
    'platform': 'teams',
    'title': 'Testing the assistant',
    'started_at': '2026-05-12T10:54:00+00:00',
  },
  {'role': 'user', 'content': 'Question', 'timestamp': '2026-05-12T10:54:14+00:00'},
  {'role': 'assistant', 'content': 'Answer', 'timestamp': '2026-05-12T10:55:00+00:00'},
]

AGY_UID = '31053146-5556-492e-8342-872da1a8bcf9'
AGY = [
  {
    'type': 'USER_INPUT',
    'source': 'USER_EXPLICIT',
    'status': 'DONE',
    'content': 'Question',
    'created_at': '2026-08-29T14:35:31Z',
  },
  {
    'type': 'PLANNER_RESPONSE',
    'source': 'MODEL',
    'status': 'DONE',
    'content': 'Answer',
    'created_at': '2026-08-29T14:49:31Z',
  },
]


def _jsonl(path: Path, records: list[dict]) -> Path:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(
    ''.join(json.dumps(record) + '\n' for record in records),
    encoding='utf-8',
  )
  return path


def _bounds(span) -> tuple[datetime, datetime]:
  assert isinstance(span, TimeSpan)
  return span.start, span.end


def _iso(span) -> list[datetime]:
  return list(_bounds(span))


def test_session_handler_reads_a_codex_session(tmp_path: Path) -> None:
  path = _jsonl(tmp_path / 'rollout.jsonl', CODEX)

  session = SessionHandler.parse(path)

  assert isinstance(session, Session)
  assert (session.type, session.uid) == ('cx', 'codex-one')
  assert (session.data['turns'], session.data['topic'], session.name) == (2, 'Question', 'Question')
  record = probe(path)
  assert HANDLERS[record.type] is SessionHandler


def test_a_codex_session_names_no_models(tmp_path: Path) -> None:
  # .. Codex is read as Linked Data's sessions read it, and they read no model from turn_context.
  session = SessionHandler.parse(_jsonl(tmp_path / 'rollout.jsonl', CODEX))

  assert 'models' not in session.data


def test_a_codex_session_spans_its_session_messages(tmp_path: Path) -> None:
  # .. A session's span is its session messages', as Linked Data's: from the first user or agent message, not session_meta.
  session = SessionHandler.parse(_jsonl(tmp_path / 'rollout.jsonl', CODEX))

  assert _iso(session.span) == [datetime.fromisoformat(value) for value in [
    '2026-08-20T01:01:00+00:00',
    '2026-08-20T01:02:00+00:00',
  ]]


def test_session_probe_checks_extension_and_size(tmp_path: Path) -> None:
  unsupported = tmp_path / 'rollout.json'
  unsupported.write_text(json.dumps(CODEX[0]), encoding='utf-8')
  empty = tmp_path / 'empty.jsonl'
  empty.touch()
  supported = _jsonl(tmp_path / 'rollout.JSONL', CODEX)

  assert probe(unsupported).type == 'file'
  assert probe(empty).type == 'file'
  assert probe(supported).type == 'session'


def test_session_folder_probe_takes_harness_homes_by_their_path(tmp_path: Path) -> None:
  folder = tmp_path / 'sessions'
  _jsonl(folder / 'nested.jsonl', CODEX)

  assert probe(folder).type == 'folder'
  for home in ('.hermes', '.gemini/antigravity', '.gemini/antigravity-cli'):
    (tmp_path / home).mkdir(parents=True)
    assert probe(tmp_path / home).type == 'sessionfolder'


def test_a_session_folder_is_told_by_its_path_not_by_what_it_holds(tmp_path: Path) -> None:
  folder = tmp_path / 'sessions'
  _jsonl(folder / 'nested.jsonl', CODEX)
  (folder / 'state.db').touch()
  hermes = tmp_path / '.hermes'
  hermes.mkdir()

  assert probe(folder).type == 'folder'
  assert probe(hermes).type == 'sessionfolder'


def test_an_empty_folder_is_a_folder_holding_nothing(tmp_path: Path) -> None:
  record = probe(tmp_path)
  folder = FolderHandler.parse(tmp_path)

  assert HANDLERS[record.type] is FolderHandler
  assert (folder.data['files'], folder.data['folders'], folder.data['bytes'], folder.span) == (0, 0, 0, None)


def test_handlers_module_constructs_no_handler_objects() -> None:
  constructed = {
    name: value
    for name, value in vars(handlers_module).items()
    if isinstance(value, Handler)
  }

  assert constructed == {}


def test_markdown_handler_preserves_frontmatter_and_derives_standard_fields(
  tmp_path: Path,
) -> None:
  path = tmp_path / 'Fallback filename.md'
  path.write_text(
    '''---
name: Display name
tags:
  - meta
  - handlers
created: 2026-08-27T19:42
updated: 2026-09-01T05:11
unknown:
  nested: value
---
# Body
''',
    encoding='utf-8',
  )

  markdown = MarkdownHandler.parse(path)

  assert markdown.status == 'active'
  assert markdown.meta['indexed_at']
  assert markdown.data['frontmatter'] == {
    'name': 'Display name',
    'tags': ['meta', 'handlers'],
    'created': '2026-08-27T19:42',
    'updated': '2026-09-01T05:11',
    'unknown': {'nested': 'value'},
  }
  assert (markdown.data['title'], markdown.name, markdown.data['tags']) == (
    'Display name',
    'Display name',
    ['meta', 'handlers'],
  )
  assert _iso(markdown.span) == [datetime.fromisoformat(value) for value in [
    '2026-08-27T19:42:00-07:00',
    '2026-09-01T05:11:00-07:00',
  ]]
  assert markdown.meta['size'] == path.stat().st_size
  assert probe(path).type == 'markdown'


def test_markdown_handler_uses_filename_without_frontmatter(tmp_path: Path) -> None:
  path = tmp_path / 'Plain file.md'
  path.write_text('# Plain file\n', encoding='utf-8')

  markdown = MarkdownHandler.parse(path)

  assert markdown.data['frontmatter'] == {}
  assert (markdown.data['title'], markdown.name, markdown.data['tags'], markdown.span) == (
    'Plain file',
    'Plain file',
    [],
    None,
  )


def test_markdown_handler_rejects_invalid_frontmatter_mapping(tmp_path: Path) -> None:
  path = tmp_path / 'invalid.md'
  path.write_text('---\n- not\n- a mapping\n---\n', encoding='utf-8')

  with pytest.raises(ValueError, match='frontmatter must be a mapping'):
    MarkdownHandler.parse(path)


def test_csv_handler_reads_header_and_every_row(tmp_path: Path) -> None:
  path = tmp_path / 'table.csv'
  path.write_text('title,tags\nOne,"a,b"\nTwo,c\n', encoding='utf-8')

  table = CSVHandler.parse(path)

  assert table.status == 'active'
  assert table.meta['indexed_at']
  assert table.data['header'] == ['title', 'tags']
  assert table.data['rows'] == 2
  assert (table.meta['size'], table.span) == (path.stat().st_size, None)
  assert probe(path).type == 'csv'


def test_csv_handler_derives_span_and_allows_subclass_time_format(
  tmp_path: Path,
) -> None:
  class BillingCSVHandler(CSVHandler):
    time_keys = (*CSVHandler.time_keys, 'billed_at')
    time_formats = (*CSVHandler.time_formats, '%m/%d/%Y %H:%M')

  path = tmp_path / 'billing.csv'
  path.write_text(
    'title,billed_at,timestamp\n'
    'First,08/27/2026 19:42,\n'
    'Second,,2026-09-01T05:11:00-07:00\n',
    encoding='utf-8',
  )

  table = BillingCSVHandler.parse(path)

  assert _iso(table.span) == [datetime.fromisoformat(value) for value in [
    '2026-08-27T19:42:00-07:00',
    '2026-09-01T05:11:00-07:00',
  ]]


def test_a_log_is_probed_as_a_log(tmp_path: Path) -> None:
  path = tmp_path / 'service.log'
  path.write_text('[2026-09-04T08:00:00-07:00] started\n', encoding='utf-8')

  assert HANDLERS[probe(path).type] is LogHandler


def test_log_handler_uses_timestamped_rows_for_span(tmp_path: Path) -> None:
  path = tmp_path / 'service.log'
  path.write_text(
    '[2026-09-04T08:00:00-07:00] started\n'
    'continuation without a timestamp\n'
    '2026-09-04 09:15:30,500 finished\n',
    encoding='utf-8',
  )

  log = LogHandler.parse(path)

  assert _iso(log.span) == [datetime.fromisoformat(value) for value in [
    '2026-09-04T08:00:00-07:00',
    '2026-09-04T09:15:30.500000-07:00',
  ]]
  assert log.meta['size'] == path.stat().st_size


@pytest.mark.parametrize(
  ('filename', 'timestamp', 'subject', 'party', 'collision'),
  (
    (
      '110628.155519 - Fertilize Invoice - Alon Sahar.msg',
      '2011-06-28T15:55:19-07:00',
      'Fertilize Invoice',
      'Alon Sahar',
      None,
    ),
    (
      '110628.155519 - Fertilize Invoice - Alon Sahar - 1.msg',
      '2011-06-28T15:55:19-07:00',
      'Fertilize Invoice',
      'Alon Sahar',
      1,
    ),
    (
      "110628.211159 - Guests' flight schedule - Kimberly Ramos.eml",
      '2011-06-28T21:11:59-07:00',
      "Guests' flight schedule",
      'Kimberly Ramos',
      None,
    ),
    (
      '110629.191106 - Re- International SIM card - Eric Wong.msg',
      '2011-06-29T19:11:06-07:00',
      'Re- International SIM card',
      'Eric Wong',
      None,
    ),
  ),
)
def test_email_handler_derives_filename_metadata_without_parsing_message(
  tmp_path: Path,
  filename: str,
  timestamp: str,
  subject: str,
  party: str,
  collision: int | None,
) -> None:
  path = tmp_path / filename
  path.write_bytes(b'email payload is intentionally not parsed')

  email = EmailHandler.parse(path)

  assert email.status == 'active'
  assert email.meta['indexed_at']
  assert email.data['subject'] == subject
  assert email.data['party'] == party
  assert email.data.get('collision') == collision
  assert email.data['timestamp'].isoformat() == timestamp
  assert _bounds(email.span) == (email.data['timestamp'], email.data['timestamp'])
  assert probe(path).type == 'email'


def test_email_handler_accepts_a_filename_without_declared_metadata(
  tmp_path: Path,
) -> None:
  path = tmp_path / 'message.EML'
  path.write_bytes(b'payload')

  email = EmailHandler.parse(path)

  assert probe(path).type == 'email'
  assert email.data == {}
  assert email.span is None


def test_ignored_paths_are_probed_and_no_handler_reads_them(tmp_path: Path) -> None:
  git_folder = tmp_path / '.git'
  cache_folder = tmp_path / '.cache'
  git_folder.mkdir()
  cache_folder.mkdir()
  (git_folder / 'config').write_text('not a repository', encoding='utf-8')
  (cache_folder / 'cached.txt').write_text('cached', encoding='utf-8')
  ignored_file = tmp_path / 'scratch.tmp'
  retained_file = tmp_path / 'retained.txt'
  ignored_file.write_text('scratch', encoding='utf-8')
  retained_file.write_text('retained', encoding='utf-8')

  assert {path.name: probe(path).type for path in tmp_path.iterdir()} == {
    '.git': 'ignored',
    '.cache': 'ignored',
    'scratch.tmp': 'ignored',
    'retained.txt': 'file',
  }
  assert 'ignored' not in HANDLERS


def _topic_session(tmp_path: Path) -> Path:
  preamble = {
    **CLAUDE[0],
    'message': {'role': 'user', 'content': '<environment_context>machine</environment_context>'},
  }
  sidechain = {
    **CLAUDE[0],
    'uuid': 'sidechain',
    'isSidechain': True,
    'message': {'role': 'user', 'content': 'tool instruction'},
  }
  human = {
    **CLAUDE[0],
    'uuid': 'human',
    'message': {'role': 'user', 'content': 'Fix RDF: resizing'},
  }
  return _jsonl(tmp_path / 'claude.jsonl', [preamble, sidechain, human, CLAUDE[1]])


def test_session_name_skips_machine_preamble_and_internal_turns(tmp_path: Path) -> None:
  session = SessionHandler.parse(_topic_session(tmp_path))

  assert session.data['turns'] == 4
  assert session.data['normalized_name'].endswith(' - Fix RDF resizing.claude-one.jsonl')


def test_a_claude_code_topic_is_its_first_prompt(tmp_path: Path) -> None:
  # .. data.topic is Linked Data's: the first line of the first prompt, a sidechain's among them; the name a person typed is normalized_name's.
  session = SessionHandler.parse(_topic_session(tmp_path))

  assert session.data['topic'] == 'tool instruction'


def test_claude_subagent_is_identified_by_its_agent_id(tmp_path: Path) -> None:
  # .. A subagent transcript carries its parent's sessionId on every record and its own agentId, which is what the file is named after. Without the agent id every subagent in a session answers with the parent's id and denies being one.
  subagent = [
    {**record, 'agentId': 'a067dda7f881a582d', 'isSidechain': True} for record in CLAUDE
  ]
  path = _jsonl(tmp_path / 'agent-a067dda7f881a582d.jsonl', subagent)

  session = SessionHandler.parse(path)

  assert isinstance(session, Session)
  assert (session.uid, session.meta.get('parent_uid'), session.data['subagent']) == (
    'a067dda7f881a582d', 'claude-one', True
  )

  plain = SessionHandler.parse(_jsonl(tmp_path / 'claude.jsonl', CLAUDE))
  assert (plain.uid, plain.meta.get('parent_uid'), plain.data['subagent']) == ('claude-one', None, False)


def test_session_folder_supports_nested_codex_logs_and_state_markers(tmp_path: Path) -> None:
  codex = tmp_path / 'codex'
  _jsonl(codex / '2026' / '08' / '20' / 'rollout.jsonl', CODEX)
  sessions = SessionFolderHandler.parse(codex)

  assert sessions.status == 'active'
  assert sessions.meta['indexed_at']
  assert probe(codex).type == 'folder'
  assert (sessions.type, sessions.data['harness'], sessions.data['sessions'], sessions.data['uid']) == (
    'sessionfolder', 'cx', 1, 'codex-one'
  )

  hermes = tmp_path / 'hermes'
  hermes.mkdir()
  (hermes / 'state.db').write_bytes(b'SQLite format 3\x00')
  sessions = SessionFolderHandler.parse(hermes)

  assert (sessions.data['harness'], sessions.data['sessions']) == ('hermes', 0)

  agy = tmp_path / 'agy'
  agy.mkdir()
  (agy / 'antigravity_state.pbtxt').write_text('installation {}', encoding='utf-8')
  sessions = SessionFolderHandler.parse(agy)

  assert (sessions.data['harness'], sessions.data['sessions']) == ('agy', 0)

  agy_cli = tmp_path / 'agy-cli'
  agy_cli.mkdir()
  (agy_cli / 'jetski_state.pbtxt').write_text('installation {}', encoding='utf-8')
  sessions = SessionFolderHandler.parse(agy_cli)

  assert (sessions.data['harness'], sessions.data['sessions']) == ('agy', 0)


def _teleported(tmp_path: Path) -> Path:
  return _jsonl(tmp_path / 'teleported.jsonl', [{
    'type': 'teleported-from',
    'remoteSessionId': 'claude-remote',
    'timestamp': '2026-08-20T02:00:00Z',
  }])


def test_openclaw_and_teleported_claude_are_identified_from_content(tmp_path: Path) -> None:
  openclaw_session = SessionHandler.parse(_jsonl(tmp_path / 'openclaw.jsonl', OPENCLAW))
  claude_session = SessionHandler.parse(_teleported(tmp_path))

  assert (openclaw_session.type, openclaw_session.uid) == ('openclaw', 'openclaw-one')
  assert (openclaw_session.data['turns'], openclaw_session.data['models']) == (1, ['anthropic/claude-opus-5'])
  assert claude_session.type == 'cc'


def test_a_teleported_claude_session_is_its_remote_session(tmp_path: Path) -> None:
  assert SessionHandler.parse(_teleported(tmp_path)).uid == 'claude-remote'


def test_malformed_line_is_skipped_rather_than_failing_the_session(tmp_path: Path) -> None:
  clean = SessionHandler.parse(_jsonl(tmp_path / 'clean.jsonl', CODEX))
  path = _jsonl(tmp_path / 'rollout.jsonl', CODEX)
  path.write_text(path.read_text(encoding='utf-8') + 'not-json\n', encoding='utf-8')

  session = SessionHandler.parse(path)

  assert isinstance(session, Session)
  assert (session.type, session.uid, session.data) == ('cx', 'codex-one', clean.data)
  assert _bounds(session.span) == _bounds(clean.span)


def test_codex_log_without_session_meta_remains_identifiable_but_has_no_uid(tmp_path: Path) -> None:
  path = _jsonl(tmp_path / 'orphan.jsonl', CODEX[1:])

  session = SessionHandler.parse(path)

  assert isinstance(session, Session)
  assert (session.type, session.uid) == ('cx', None)


def _first_and_second(tmp_path: Path) -> tuple[Path, Path, float, float]:
  first = tmp_path / 'first.txt'
  second = tmp_path / 'nested' / 'second.txt'
  first.write_text('one', encoding='utf-8')
  second.parent.mkdir()
  second.write_text('two', encoding='utf-8')
  first_time = datetime(2026, 8, 1, 12, tzinfo=timezone.utc).timestamp()
  second_time = datetime(2026, 9, 1, 12, tzinfo=timezone.utc).timestamp()
  os.utime(first, (first_time, first_time))
  os.utime(second, (second_time, second_time))
  return first, second, first_time, second_time


def test_file_records_have_their_modified_time(tmp_path: Path) -> None:
  first, second, first_time, second_time = _first_and_second(tmp_path)

  assert probe(first).updated.timestamp() == first_time
  assert probe(second).updated.timestamp() == second_time


def test_a_folder_counts_and_spans_what_it_directly_holds(tmp_path: Path) -> None:
  _first_and_second(tmp_path)

  folder = FolderHandler.parse(tmp_path)

  assert _iso(folder.span) == [datetime.fromisoformat(value) for value in [
    '2026-08-01T12:00:00+00:00',
    '2026-08-01T12:00:00+00:00',
  ]]
  assert (folder.data['files'], folder.data['folders'], folder.data['bytes']) == (1, 1, 3)


def test_a_folder_counts_nothing_ignored(tmp_path: Path) -> None:
  (tmp_path / 'kept.txt').write_text('kept', encoding='utf-8')
  for name in ('scratch.tmp', 'Thumbs.db', '~$doc.docx'):
    (tmp_path / name).write_text('ignored', encoding='utf-8')
  (tmp_path / '.git').mkdir()

  folder = FolderHandler.parse(tmp_path)

  assert (folder.data['files'], folder.data['folders'], folder.data['bytes']) == (1, 0, 4)


def test_session_span_uses_record_times_not_values_quoted_inside_content(tmp_path: Path) -> None:
  quoting = {
    **CODEX[3],
    'timestamp': '2026-08-20T01:03:00Z',
    'payload': {
      **CODEX[3]['payload'],
      'content': [{'type': 'output_text', 'text': 'old row', 'created_at': '2025-01-01T00:00:00Z'}],
    },
  }
  path = _jsonl(tmp_path / 'codex.jsonl', [*CODEX, quoting])

  session = SessionHandler.parse(path)

  assert _iso(session.span) == [datetime.fromisoformat(value) for value in ['2026-08-20T01:01:00+00:00', '2026-08-20T01:03:00+00:00']]


def test_session_topic_skips_the_injected_agents_preamble(tmp_path: Path) -> None:
  preamble = {
    **CODEX[2],
    'payload': {
      **CODEX[2]['payload'],
      'content': [{'type': 'input_text', 'text': '# AGENTS.md instructions for D:\\_\n\n<INSTRUCTIONS>\nrules\n</INSTRUCTIONS>'}],
    },
  }
  path = _jsonl(tmp_path / 'codex.jsonl', [CODEX[0], CODEX[1], preamble, CODEX[2], CODEX[3]])

  session = SessionHandler.parse(path)

  assert session.data['topic'] == 'Question'


def test_placeholder_and_future_times_are_not_times(tmp_path: Path) -> None:
  android = datetime(1981, 1, 1, 1, 1, 2).astimezone()
  assert Handler.valid_time(android) is None
  assert Handler.valid_time(datetime(1980, 1, 1).astimezone()) is None
  assert Handler.valid_time(datetime(1970, 1, 1, tzinfo=timezone.utc)) is None
  assert Handler.valid_time(datetime.now(timezone.utc) + timedelta(days=2)) is None
  real = datetime(1994, 10, 7, 3, 0, 54, tzinfo=timezone.utc)
  assert Handler.valid_time(real) == real

  assert Handler.time(datetime(1981, 1, 1, 1, 1, 2)) is None
  assert Handler.time((datetime.now(timezone.utc) + timedelta(days=2)).isoformat()) is None
  assert Handler.time(real.isoformat()) == real

  stale = tmp_path / 'zero.txt'
  stale.write_text('x', encoding='utf-8')
  os.utime(stale, (0, 0))
  assert FolderHandler.parse(tmp_path).span is None


def test_a_file_stamped_at_epoch_zero_has_no_modified_time(tmp_path: Path) -> None:
  stale = tmp_path / 'zero.txt'
  stale.write_text('x', encoding='utf-8')
  os.utime(stale, (0, 0))

  assert probe(stale).updated is None


PONG = 'Reply with exactly PONG'
REMINDER = '<system-reminder>context</system-reminder>'
ENVELOPE = 'Page: stuff\n\n## My request for Codex:\nSummarize the page'
GENERATED = 'A command failed. Diagnose the error and fix it.'


def _human_session(tmp_path: Path) -> Path:
  pong = {**CLAUDE[0], 'uuid': 'probe', 'message': {'role': 'user', 'content': PONG}}
  reminder = {**CLAUDE[0], 'uuid': 'reminder', 'message': {'role': 'user', 'content': REMINDER}}
  envelope = {**CLAUDE[0], 'uuid': 'envelope', 'message': {'role': 'user', 'content': ENVELOPE}}
  return _jsonl(tmp_path / 'claude.jsonl', [pong, reminder, envelope, CLAUDE[1]])


def test_human_messages_leave_out_generated_text_and_envelopes(tmp_path: Path) -> None:
  session = SessionHandler.parse(_human_session(tmp_path))
  turns = (*(SessionTurn('user', text, None) for text in (PONG, REMINDER, ENVELOPE)), SessionTurn('assistant', 'Answer', None))

  assert isinstance(session, Session)
  assert session.data['turns'] == 4
  assert session.data['normalized_name'].endswith(' - Summarize the page.claude-one.jsonl')
  assert SessionHandler.human_messages(turns) == ('Summarize the page',)
  assert SessionHandler.typed('/clear') == ''
  assert SessionHandler.typed('<realtime_delegation><input>Fix the light</input></realtime_delegation>') == 'Fix the light'
  assert SessionHandler.typed('<ide_opened_file>Opened AGENTS.md</ide_opened_file>\n\nHarmonize preamble') == 'Harmonize preamble'
  assert SessionHandler.typed('<ide_selection>line 1\nline 2</ide_selection>\n\nFix regex') == 'Fix regex'
  assert SessionHandler.typed('<ide_opened_file>Opened AGENTS.md</ide_opened_file>') == ''
  assert SessionHandler.typed('reply ok') == ''
  assert SessionHandler.typed('Reply with the word ok.') == ''
  assert SessionHandler.typed('reply with exactly: PONG') == ''
  assert SessionHandler.typed('Reply with exactly CODEX_OK. Do not use tools.') == ''
  assert SessionHandler.typed('Hook diagnostic only. Reply OK without using tools.') == ''
  assert SessionHandler.typed('Your last reply to Alex is quoted below. He will hear it read aloud.') == ''
  assert SessionHandler._topic((SessionTurn('user', '\\', None), SessionTurn('user', 'Real second prompt', None))) == 'Real second prompt'


def test_a_claude_code_topic_keeps_generated_text(tmp_path: Path) -> None:
  # .. Linked Data's topic is the first prompt as written; leaving out generated text and envelopes is normalized_name's.
  session = SessionHandler.parse(_human_session(tmp_path))

  assert session.data['topic'] == PONG


def test_session_of_generated_text_only_has_no_topic_in_its_name(tmp_path: Path) -> None:
  generated = {**CLAUDE[0], 'message': {'role': 'user', 'content': GENERATED}}
  session = SessionHandler.parse(_jsonl(tmp_path / 'claude.jsonl', [generated, CLAUDE[1]]))

  assert SessionHandler.human_messages((SessionTurn('user', GENERATED, None),)) == ()
  assert ' - ' not in session.data['normalized_name']


def test_a_session_of_generated_text_only_has_it_as_its_topic(tmp_path: Path) -> None:
  generated = {**CLAUDE[0], 'message': {'role': 'user', 'content': GENERATED}}
  session = SessionHandler.parse(_jsonl(tmp_path / 'claude.jsonl', [generated, CLAUDE[1]]))

  assert session.data['topic'] == GENERATED


@pytest.mark.parametrize('junction', [False, True])
@pytest.mark.parametrize('dangling', [False, True])
def test_links_keep_their_physical_name_and_target_without_descent(tmp_path: Path, junction: bool, dangling: bool) -> None:
  root, target = tmp_path / 'listing', tmp_path / 'different-target-name'
  root.mkdir()
  link = root / 'link-name'
  (root / 'ordinary.txt').write_text('ordinary', encoding='utf-8')
  target.mkdir()
  (target / 'target-only.txt').write_text('not below the link', encoding='utf-8')
  if junction:
    if os.name != 'nt':
      pytest.skip('a junction is a Windows link')
    import _winapi
    _winapi.CreateJunction(str(target), str(link))
  else:
    try:
      link.symlink_to(target, target_is_directory=True)
    except OSError as error:
      pytest.skip(f'this host creates no symbolic link: {error}')
  if dangling:
    shutil.rmtree(target)

  record = probe(link)
  folder = FolderHandler.parse(root)

  assert (record.type, record.name) == ('junction' if junction else 'symlink', 'link-name')
  assert Path(record.data['target']).name == 'different-target-name'
  assert record.type not in HANDLERS
  assert (folder.data['files'], folder.data['folders'], folder.data['bytes']) == (1, 0, len('ordinary'))


def test_a_hermes_log_on_its_own_is_identified_from_its_content(tmp_path: Path) -> None:
  path = _jsonl(tmp_path / '2026-05-12_main_20260512_035400_c197642b.jsonl', HERMES)

  assert probe(path).type == 'session'
  session = SessionHandler.parse(path)
  assert (session.type, session.uid) == ('hermes', '20260512_035400_c197642b')
  assert (session.data['turns'], session.name) == (2, 'Question')
  assert _iso(session.span) == [datetime.fromisoformat(value) for value in ['2026-05-12T10:54:00+00:00', '2026-05-12T10:55:00+00:00']]


def test_an_agy_transcript_and_its_session_folder_are_identified(tmp_path: Path) -> None:
  path = _jsonl(tmp_path / 'brain' / AGY_UID / '.system_generated' / 'logs' / 'transcript_full.jsonl', AGY)

  session = SessionHandler.parse(path)

  assert (session.type, session.uid) == ('agy', AGY_UID)
  assert (session.data['turns'], session.name) == (2, 'Question')
  assert _iso(session.span) == [datetime.fromisoformat(value) for value in ['2026-08-29T14:35:31+00:00', '2026-08-29T14:49:31+00:00']]

  folder = SessionFolderHandler.parse(path.parents[2])
  assert folder.status == 'active'
  assert folder.meta['indexed_at']
  assert (folder.data['harness'], folder.data['uid'], folder.data['sessions']) == ('agy', AGY_UID, 1)


def test_an_agy_session_folder_without_a_transcript_is_agy_by_its_place(tmp_path: Path) -> None:
  folder = tmp_path / '.gemini' / 'antigravity-cli' / 'brain' / AGY_UID
  (folder / '.system_generated').mkdir(parents=True)

  sessions = SessionFolderHandler.parse(folder)
  assert (sessions.data['harness'], sessions.data['sessions']) == ('agy', 0)


def test_an_agy_session_folder_is_probed_by_its_path(tmp_path: Path) -> None:
  brain = tmp_path / '.gemini' / 'antigravity-cli' / 'brain'
  path = _jsonl(brain / AGY_UID / '.system_generated' / 'logs' / 'transcript_full.jsonl', AGY)

  assert probe(path.parents[2]).type == 'sessionfolder'


def test_an_agy_session_folder_is_told_by_its_path(tmp_path: Path) -> None:
  outside = _jsonl(tmp_path / 'brain' / AGY_UID / '.system_generated' / 'logs' / 'transcript_full.jsonl', AGY)
  inside = _jsonl(tmp_path / '.gemini' / 'antigravity-cli' / 'brain' / AGY_UID / '.system_generated' / 'logs' / 'transcript_full.jsonl', AGY)

  assert probe(outside.parents[2]).type == 'folder'
  assert probe(inside.parents[2]).type == 'sessionfolder'


def test_a_filesystem_root_is_never_ignored(tmp_path: Path) -> None:
  root = Path(tmp_path.anchor)

  assert probe(root).type == 'folder'


def test_a_dot_folder_is_walked_and_venv_and_git_are_not(tmp_path: Path) -> None:
  """Alex, 2026-12-10: dot folders (e.g. home dot-directories) and temp/backup/system extensions
  (.tmp, .bak, *.bak.*, .backup, NTUSER.DAT*, etc.) are ignored, while dot files (.env, .bashrc)
  and explicit session_folders (.hermes, .gemini/antigravity*) are preserved."""

  store = tmp_path / '.claude' / 'projects'
  store.mkdir(parents=True)
  (store / 'session.jsonl').write_text('{}', encoding='utf-8')
  secrets = tmp_path / '.ssh'
  secrets.mkdir()
  (secrets / 'id_ed25519').write_text('key', encoding='utf-8')
  dot_env = tmp_path / '.env'
  dot_env.write_text('SECRET=1\n', encoding='utf-8')
  if os.name == 'nt':
    subprocess.run(['attrib', '+H', str(secrets)], check=True)
  for name in ('.git', 'venv', '.venv', '.aws', '.cargo', '.azure'):
    folder = tmp_path / name
    folder.mkdir(exist_ok=True)
    (folder / 'inside.txt').write_text('inside', encoding='utf-8')

  assert probe(tmp_path / '.claude').type == 'ignored'
  assert probe(store).type == 'folder'
  assert probe(store / 'session.jsonl').type == 'session'
  assert probe(secrets).type == 'ignored'
  assert probe(secrets / 'id_ed25519').type == 'file'
  assert probe(dot_env).type == 'file'
  for name in ('.git', 'venv', '.venv', '.aws', '.cargo', '.azure'):
    assert probe(tmp_path / name).type == 'ignored'
  assert 'ignored' not in HANDLERS


def test_a_gemini_cli_chat_is_read_as_itself(tmp_path: Path) -> None:
  """Its header carries a sessionId, which is the whole Claude Code test, so without a reader of its
  own it is read as Claude Code: no turns, and every chat of one service under the service's id."""

  def chat(name: str, started: str, said: str) -> Path:
    path = tmp_path / name
    path.write_text('\n'.join(json.dumps(row) for row in (
      {'sessionId': 'a2a-server', 'projectHash': 'abc123', 'startTime': started,
       'lastUpdated': started, 'kind': 'main'},
      {'$set': {'messages': [{'id': 'm1', 'timestamp': started, 'type': 'user',
                              'content': [{'text': said}]}]}},
    )), encoding='utf-8')
    return path

  first = chat('session-2026-08-24T13-51-a2a-serv.jsonl', '2026-08-24T13:51:09.797Z', 'first')
  second = chat('session-2026-08-24T13-52-a2a-serv.jsonl', '2026-08-24T13:52:06.188Z', 'second')

  readings = [SessionHandler.parse(path) for path in (first, second)]
  assert [one.type for one in readings] == ['gemini', 'gemini']
  assert readings[0].uid != readings[1].uid, 'one service id must not fold two chats into one'
  assert readings[0].uid == 'a2a-server/2026-08-24T13:51:09.797Z'
  assert [one.data['turns'] for one in readings] == [1, 1]
  assert readings[0].name == 'first'
  assert all(one.span is not None for one in readings)


def test_a_sqlite_file_is_read_as_material(tmp_path: Path) -> None:
  """Alex's rule for an old location index: it is discovered material, read like a .rar file and
  never written, read once via handler and never reopened. So an index standing beside files now
  sealed in an archive is still known: what it indexed and what it recorded, without opening it."""
  database = tmp_path / 'old-index.sqlite'
  connection = sqlite3.connect(database)
  with connection:
    connection.execute('CREATE TABLE records (uid TEXT PRIMARY KEY, path TEXT, size INTEGER)')
    connection.execute('CREATE TABLE spans (uid TEXT, first TEXT, last TEXT)')
    connection.execute("INSERT INTO records VALUES ('a', 'x.md', 10)")
  connection.close()
  (tmp_path / 'note.md').write_text('not a database', encoding='utf-8')

  assert HANDLERS[probe(database).type] is SqliteHandler
  assert probe(tmp_path / 'note.md').type != 'sqlite'

  read = SqliteHandler.parse(database)
  assert list(read.data['tables']) == ['records', 'spans']
  assert read.data['tables']['records'] == ['uid', 'path', 'size']
  assert read.meta['size'] == database.stat().st_size
  # .. Opened immutable, so SQLite writes neither companion beside a file in a synced folder.
  assert sorted(path.name for path in tmp_path.iterdir()) == ['note.md', 'old-index.sqlite']


def test_ten_digits_that_are_not_a_time_do_not_stop_a_walk(tmp_path: Path) -> None:
  """A ten-digit number in a name is as likely to be an account number as a timestamp."""
  for name in ('order 9999999999.pdf', 'statement 1600000000.pdf', 'acct 4111111111.csv'):
    (tmp_path / name).write_text('x', encoding='utf-8')

  assert FolderHandler.parse(tmp_path).data['files'] == 3
  assert Handler.named('order 9999999999.pdf') is None, 'a year-2286 number is not a time'
  assert Handler.named('statement 1600000000.pdf') is not None, 'a real epoch still reads'


def test_a_name_spelling_a_date_this_host_cannot_place_does_not_stop_a_walk(tmp_path: Path) -> None:
  """A far date in a name is a number shaped like a date; a hierarchy walk does not stop for it."""
  for name in ('scan 2999-12-31.jpg', 'scan 9999-12-31.jpg', 'note 2024-03-05.md'):
    (tmp_path / name).write_text('x', encoding='utf-8')

  assert FolderHandler.parse(tmp_path).data['files'] == 3
  assert Handler.named('scan 9999-12-31.jpg') is None
  assert Handler.named('note 2024-03-05.md') is not None, 'a real date still reads'


def test_parse_messages_reads_claude_code_messages() -> None:
  session, messages = SessionHandler.parse_messages('cc', CLAUDE)

  assert {key: session[key] for key in ('uid', 'parent_uid', 'topic', 'name', 'models')} == {
    'uid': 'claude-one', 'parent_uid': None, 'topic': 'Question', 'name': 'Question', 'models': {'claude-opus-5'},
  }
  assert session['times'] == [datetime.fromisoformat(value) for value in ['2026-08-20T02:00:00+00:00', '2026-08-20T02:01:00+00:00']]
  assert all(isinstance(message, Record) for message in messages)
  assert [(message.type, message.name, message.meta) for message in messages] == [
    ('user', 'Question', {'uid': 'one', 'line': 1}),
    ('assistant', 'Answer', {'uid': 'two', 'line': 2}),
  ]
  assert (messages[0].ts, messages[0].data) == (datetime.fromisoformat('2026-08-20T02:00:00+00:00'), CLAUDE[0])


def test_parse_messages_reads_a_prompt_sent_while_the_session_worked() -> None:
  """Claude Code keeps a prompt the person sends mid-turn as a queued_command attachment marked human: it is a user message."""
  sent = {'type': 'attachment', 'uuid': 'three', 'sessionId': 'claude-one', 'timestamp': '2026-08-20T02:02:00Z',
          'attachment': {'type': 'queued_command', 'prompt': 'And the epics too', 'origin': {'kind': 'human'}, 'humanTurn': True}}
  other = {'type': 'attachment', 'uuid': 'four', 'sessionId': 'claude-one', 'timestamp': '2026-08-20T02:03:00Z',
           'attachment': {'type': 'queued_command', 'prompt': '<task-notification>done</task-notification>', 'origin': {'kind': 'task-notification'}}}

  session, messages = SessionHandler.parse_messages('cc', CLAUDE + [sent, other])

  assert [(message.type, message.name, message.meta) for message in messages[2:]] == [
    ('user', 'And the epics too', {'uid': 'three', 'line': 3}),
    ('attachment', 'attachment', {'uid': 'four', 'line': 4}),
  ]
  assert session['topic'] == 'Question', 'the first prompt stays the topic'


def test_parse_messages_reads_a_prompt_sent_while_the_session_worked_as_blocks() -> None:
  """A prompt sent mid-turn with an image is its blocks: its text is the text blocks'."""
  sent = {'type': 'attachment', 'uuid': 'three', 'sessionId': 'claude-one', 'timestamp': '2026-08-20T02:02:00Z',
          'attachment': {'type': 'queued_command', 'origin': {'kind': 'human'}, 'humanTurn': True,
                         'prompt': [{'type': 'text', 'text': 'Look at this'}, {'type': 'image', 'source': {'type': 'base64', 'data': ''}}]}}

  _, messages = SessionHandler.parse_messages('cc', CLAUDE + [sent])

  assert (messages[2].type, messages[2].name) == ('user', 'Look at this')


def test_parse_messages_reads_codex_messages() -> None:
  session, messages = SessionHandler.parse_messages('cx', CODEX)

  assert (session['uid'], session['topic'], session['name']) == ('codex-one', 'Question', 'Question')
  assert [message.type for message in messages] == ['session_meta', 'turn_context', 'user', 'assistant']
  assert [message.meta['line'] for message in messages] == [1, 2, 3, 4]
  assert all(UUID(message.meta['uid']) for message in messages)


def test_parse_messages_numbers_messages_after_an_offset() -> None:
  _, whole = SessionHandler.parse_messages('cx', CODEX)

  session, messages = SessionHandler.parse_messages('cx', CODEX[2:], offset=2, uid='codex-one')

  assert session['uid'] == 'codex-one'
  assert [(message.type, message.meta) for message in messages] == [(message.type, message.meta) for message in whole[2:]]


def test_parse_messages_drops_the_nul_postgres_cannot_hold() -> None:
  line = {**CLAUDE[0], 'toolUseResult': {'stdout': 'SQLite format 3\x00', 'lines': ['w\x00s\x00l']}}

  _, [message] = SessionHandler.parse_messages('cc', [line])

  assert message.data['toolUseResult'] == {'stdout': 'SQLite format 3', 'lines': ['wsl']}
  assert '\\u0000' not in json.dumps(message.data)


def test_parse_messages_reads_only_claude_code_and_codex() -> None:
  with pytest.raises(NotImplementedError):
    SessionHandler.parse_messages('hermes', HERMES)


def test_session_handler_sniff_and_incremental_read_lines(tmp_path: Path) -> None:
    path = _jsonl(tmp_path / 'session.jsonl', CLAUDE)
    assert SessionHandler.sniff(path) == 'cc'

    lines1, end1 = SessionHandler.read_lines(path)
    assert len(lines1) == 2
    assert end1 == path.stat().st_size

    # Simulate an active writer flushing a partial trailing line without newline.
    partial = json.dumps({
        'type': 'user',
        'sessionId': 'claude-one',
        'uuid': 'three',
        'timestamp': '2026-08-20T02:02:00Z',
        'message': {'role': 'user', 'content': 'Follow up'},
    })
    with path.open('ab') as f:
        f.write(partial[:20].encode('utf-8'))

    lines2, end2 = SessionHandler.read_lines(path, offset_bytes=end1)
    assert lines2 == []
    assert end2 == end1

    # Complete the line and verify only the newly completed line is read.
    with path.open('ab') as f:
        f.write((partial[20:] + '\n').encode('utf-8'))

    lines3, end3 = SessionHandler.read_lines(path, offset_bytes=end2)
    assert len(lines3) == 1
    assert lines3[0]['uuid'] == 'three'
    assert end3 == path.stat().st_size

    # Unrecognized JSONL returns None from sniff.
    other = _jsonl(tmp_path / 'other.jsonl', [{'foo': 'bar'}])
    assert SessionHandler.sniff(other) is None


def _chatgpt(uid: str, question: str = 'Question') -> dict:
  return {
    'id': uid, 'title': question, 'create_time': 1785585600, 'update_time': 1785585720,
    'current_node': 'answer', 'default_model_slug': 'gpt-5.6',
    'mapping': {
      'root': {'id': 'root', 'parent': None, 'message': None},
      'question': {'id': 'question', 'parent': 'root', 'message': {
        'author': {'role': 'user'}, 'create_time': 1785585660, 'content': {'content_type': 'text', 'parts': [question]}}},
      'answer': {'id': 'answer', 'parent': 'question', 'message': {
        'author': {'role': 'assistant'}, 'create_time': 1785585720, 'content': {'content_type': 'text', 'parts': ['Answer']},
        'metadata': {'model_slug': 'gpt-5.6'}}},
      'branch': {'id': 'branch', 'parent': 'question', 'message': {
        'author': {'role': 'assistant'}, 'create_time': 1785585700, 'content': {'content_type': 'text', 'parts': ['Not on the chain']}}},
    },
  }


def _claude(uid: str) -> dict:
  return {
    'uuid': uid, 'name': 'Question', 'created_at': '2026-08-01T12:00:00Z', 'updated_at': '2026-08-01T12:02:00Z',
    'chat_messages': [
      {'sender': 'human', 'created_at': '2026-08-01T12:01:00Z',
       'content': [{'type': 'text', 'text': 'Question'}, {'type': 'tool_use', 'name': 'ignored'}]},
      {'sender': 'assistant', 'created_at': '2026-08-01T12:02:00Z', 'content': [{'type': 'text', 'text': 'Answer'}]},
    ],
  }


def test_probe_tells_an_export_by_its_name(tmp_path: Path) -> None:
  for name in ('conversations.json', 'conversations-000.json', 'other.json'):
    (tmp_path / name).write_text('[]', encoding='utf-8')
  assert [probe(tmp_path / name).type for name in ('conversations.json', 'conversations-000.json', 'other.json')] == \
    ['export', 'export', 'file']
  assert HANDLERS['export'] is handlers_module.ExportHandler


def test_a_chatgpt_export_is_its_conversations_along_their_chains(tmp_path: Path) -> None:
  path = tmp_path / 'conversations-000.json'
  path.write_text(json.dumps([_chatgpt('one'), _chatgpt('two', 'Second')]), encoding='utf-8')

  record = handlers_module.ExportHandler.parse(path)
  first, second = handlers_module.ExportHandler.sessions(path)

  assert (record.type, record.data['harness'], record.data['sessions']) == ('export', 'chatgpt', 2)
  assert (record.span.start, record.span.end) == (datetime.fromtimestamp(1785585600).astimezone(), datetime.fromtimestamp(1785585720).astimezone())
  assert isinstance(first, Session) and (first.type, first.uid, first.name) == ('chatgpt', 'one', 'Question')
  assert (first.data['turns'], first.data['topic'], first.data['models']) == (2, 'Question', ['gpt-5.6'])
  assert first.created == datetime.fromtimestamp(1785585600).astimezone()
  assert first.data['normalized_name'].endswith(' 2~2m - Question.one.json')
  assert second.name == 'Second'


def test_an_anthropic_export_is_read_by_its_conversations_not_by_what_is_beside_it(tmp_path: Path) -> None:
  (tmp_path / 'chat.html').write_text('<html></html>', encoding='utf-8')
  path = tmp_path / 'conversations.json'
  path.write_text(json.dumps([_claude('c-one')]), encoding='utf-8')

  session, = handlers_module.ExportHandler.sessions(path)

  assert handlers_module.ExportHandler.parse(path).data == {'harness': 'claude', 'sessions': 1}
  assert (session.type, session.uid, session.name, session.data['turns']) == ('claude', 'c-one', 'Question', 2)
  assert (session.span.start, session.span.end) == (datetime(2026, 8, 1, 12, tzinfo=timezone.utc), datetime(2026, 8, 1, 12, 2, tzinfo=timezone.utc))


def test_an_export_of_anything_else_raises(tmp_path: Path) -> None:
  path = tmp_path / 'conversations.json'
  for body in ([{'id': 'x'}], [_chatgpt('one'), _claude('two')], {'conversations': []}, []):
    path.write_text(json.dumps(body), encoding='utf-8')
    with pytest.raises(ValueError):
      handlers_module.ExportHandler.parse(path)


def test_gppufs_reads_an_export_inside_a_zip(tmp_path: Path) -> None:
  import zipfile
  from gppu.fs.gppufs import GppuFileSystem
  with zipfile.ZipFile(tmp_path / 'chatgpt.zip', 'w') as archive:
    archive.writestr('conversations.json', json.dumps([_chatgpt('one')]))
    archive.writestr('chat.html', '<html></html>')
  fs = GppuFileSystem()
  assert fs.info(tmp_path / 'chatgpt.zip' / 'conversations.json')['gppu']['handlers'] == ['export']
  assert fs.info(tmp_path / 'chatgpt.zip' / 'conversations.json', refresh=True)['gppu']['record']['data'] == {'harness': 'chatgpt', 'sessions': 1}


def test_repo_and_project_folder_handlers_probe_and_parse(tmp_path: Path) -> None:
    repo = tmp_path / 'Dev' / 'demo-repo'
    (repo / '.git').mkdir(parents=True)
    (repo / '.git' / 'HEAD').write_text('ref: refs/heads/master\n', encoding='utf-8')
    (repo / '.git' / 'config').write_text(
        '[remote "origin"]\n\turl = git@github.com:akarelin/demo-repo.git\n',
        encoding='utf-8',
    )
    (repo / 'Projects' / 'SubApp').mkdir(parents=True)
    (repo / 'Projects' / 'SubApp' / 'PLAN_SUBAPP.md').write_text('# Plan\n', encoding='utf-8')

    proj = tmp_path / 'Projects' / '12' / '261208 #AI Lattice Run'
    proj.mkdir(parents=True)
    (proj / 'notes.md').write_text('hello', encoding='utf-8')

    assert 'repo' in HANDLERS and 'project_folder' in HANDLERS
    assert probe(repo).type == 'repo'
    assert probe(proj).type == 'project_folder'
    assert probe(tmp_path / 'Projects').type == 'projects'

    repo_rec = handlers_module.RepoHandler.parse(repo)
    assert repo_rec.type == 'repo'
    assert repo_rec.data['repo']['remote_slug'] == 'github.com/akarelin/demo-repo'
    assert repo_rec.data['repo']['branch'] == 'master'
    assert 'Projects' in repo_rec.data['repo']['special_folders']

    proj_rec = handlers_module.ProjectFolderHandler.parse(proj)
    assert proj_rec.type == 'project_folder'
    assert proj_rec.kind == 'dated_project'
    assert proj_rec.status == 'active'
    assert proj_rec.meta['indexed_at']
    assert proj_rec.data['tags'] == ['ai']
    assert proj_rec.data['date_prefix'] == '261208'


def test_agy_user_request_envelope_and_antigravity_brain_folder(tmp_path: Path) -> None:
    text = '<USER_REQUEST>\nIdentify sessions\n</USER_REQUEST>\n<ADDITIONAL_METADATA>2026-12-08</ADDITIONAL_METADATA>'
    assert SessionHandler.typed(text) == 'Identify sessions'
    brain = tmp_path / '.gemini' / 'antigravity' / 'brain' / AGY_UID
    (brain / '.system_generated').mkdir(parents=True)
    assert probe(brain).type == 'sessionfolder'


def test_talker_agent_context_extracts_only_user_turns() -> None:
    # 1. Single timestamped user turn interleaved with talker lines (real cc6a12c8 shape)
    single = (
        '<talker_agent_context>\n'
        '[2026-12-24T11:57:32-08:00] talker: "query and run it."\n'
        '[2026-12-24T11:57:34-08:00] user: "in the linked data query. Update the query and run it."\n'
        '[2026-12-24T11:57:42-08:00] talker: "I\'ll check the task configuration to verify"\n'
        '</talker_agent_context>'
    )
    assert SessionHandler.typed(single) == 'in the linked data query. Update the query and run it.'

    # 2. Multi-turn with timestamps + untimestamped user line + interleaved talker lines (real cc6a12c8 shape)
    multi = (
        '<talker_agent_context>\n'
        '[2026-12-24T11:58:12-08:00] talker: "this session is properly linked."\n'
        '[2026-12-24T11:58:19-08:00] user: "Okay, so"\n'
        'user: "Confirm both the session and task links have opened correctly."\n'
        '[2026-12-24T11:58:31-08:00] talker: "I\'ll verify the tab"\n'
        '[2026-12-24T11:58:41-08:00] user: "Comment on the work hierarchy."\n'
        '</talker_agent_context>'
    )
    assert SessionHandler.typed(multi) == (
        'Okay, so\n'
        'Confirm both the session and task links have opened correctly.\n'
        'Comment on the work hierarchy.'
    )

    # 3. Combined with <USER_REQUEST> + <voice_instructions> (which mentions <talker_agent_context> in prose) + <ADDITIONAL_METADATA>
    combined = (
        '<USER_REQUEST>\n'
        '<voice_instructions>\n'
        'With <talker_agent_context>, a live voice handles casual chat.\n'
        '<talker_agent_context> lists timestamped user and talker lines oldest first.\n'
        '</voice_instructions>\n'
        '<talker_agent_context>\n'
        '[2026-12-12T21:26:28-08:00] user: "So"\n'
        '[2026-12-12T21:26:42-08:00] talker: "To separate spam-"\n'
        '[2026-12-12T21:26:42-08:00] user: "I need a better way to classify spam and ignore."\n'
        '</talker_agent_context>\n'
        '</USER_REQUEST>\n'
        '<ADDITIONAL_METADATA>\nThe user has uploaded 1 audio file(s).\n</ADDITIONAL_METADATA>'
    )
    assert SessionHandler.typed(combined) == 'So\nI need a better way to classify spam and ignore.'

    # 4. Unquoted user line and multiline user turn
    unquoted_multi = (
        '<talker_agent_context>\n'
        '[2026-12-24T12:00:00-08:00] user: Open admin.karel.in\n'
        'and check the inbox tab\n'
        '[2026-12-24T12:00:05-08:00] talker: "Opening it now."\n'
        'user: "Line one\n'
        'Line two"\n'
        '</talker_agent_context>'
    )
    assert SessionHandler.typed(unquoted_multi) == 'Open admin.karel.in\nand check the inbox tab\nLine one\nLine two'

    # 5. Truncated mid-block (<truncated N bytes>) must not bleed resumed talker tail into user turn
    truncated = (
        '<talker_agent_context>\n'
        '[2026-12-17T19:29:22-08:00] user: "I like the routing layer idea\n'
        '<truncated 1173 bytes>\n'
        'talker tail that must not bleed.-"\n'
        '[2026-12-17T19:30:32-08:00] user: "Is the entry point a session?"\n'
        '</talker_agent_context>'
    )
    assert SessionHandler.typed(truncated) == 'I like the routing layer idea\nIs the entry point a session?'

    # 6. Empty or talker-only blocks return ""
    assert SessionHandler.typed('<talker_agent_context>\n</talker_agent_context>') == ''
    talker_only = (
        '<talker_agent_context>\n'
        '[2026-12-24T11:57:32-08:00] talker: "Still working on it."\n'
        'talker: "Done."\n'
        '</talker_agent_context>'
    )
    assert SessionHandler.typed(talker_only) == ''

    # 7. Ordinary prose mentioning <talker_agent_context> is preserved intact
    prose = 'Fix SessionHandler.typed() to parse <talker_agent_context> blocks cleanly.'
    assert SessionHandler.typed(prose) == prose


def test_probe_path_and_probe_name_share_case_insensitive_ignored_folders(tmp_path: Path) -> None:
    """probe_path and probe_name ignore dot-folders (except explicit session_folders like .hermes) and
    named noise dirs, plus temp/backup/system file extensions, while preserving regular dot-files."""
    for name in ('cache', 'Node_Modules', '__MACOSX', 'site-packages', '.bun', '.pytest_cache', '.ruff_cache', '.claude', '.codex', '.aws', '.obsidian', '.ssh'):
        folder = tmp_path / name
        folder.mkdir()
        assert handlers_module.is_ignored_folder(name)
        probed_dir = probe(folder)
        assert probed_dir.type == 'ignored' and probed_dir.flags & int(Flags.HIDDEN)
        probed_mem = handlers_module.probe_name(name, True)
        assert probed_mem.type == 'ignored' and probed_mem.flags & int(Flags.HIDDEN)

    hermes = tmp_path / '.hermes'
    hermes.mkdir()
    assert probe(hermes).type == 'sessionfolder'
    assert handlers_module.probe_name('.hermes', True).type == 'sessionfolder'

    for ign_file in ('DumpStack.log.tmp', '.bashrc.bak.20261028-144310.40e4694a', '.claude.json.backup', 'NTUSER.DAT', 'ntuser.dat.LOG1', 'pagefile.sys', 'note.swp', 'file.part'):
        f = tmp_path / ign_file
        f.write_text('x', encoding='utf-8')
        assert handlers_module.is_ignored_file(ign_file), ign_file
        assert probe(f).type == 'ignored', ign_file
        assert handlers_module.probe_name(ign_file, False, 10).type == 'ignored', ign_file

    for kept_file in ('.bashrc', '.gitconfig', '.env', '.claude.json', 'package.json'):
        f = tmp_path / kept_file
        f.write_text('x', encoding='utf-8')
        assert not handlers_module.is_ignored_file(kept_file), kept_file
        assert probe(f).type == 'file', kept_file


def test_probe_avoids_false_positive_sessions_emails_and_partitioned_roots(tmp_path: Path) -> None:
    """Guard probe_path and probe_name against common false positives:
    - non-session `.jsonl` logs/history/chat exports must not become `session`
    - Tcl/locale `.msg` files must not become `email`
    - `Work`/`Projects` inside Archive, Tools, Notebooks, or Obsidian vaults must not become `work`/`projects`.
    """
    # Non-session .jsonl files -> file
    for rel in (
        'Work/LOG_mouse-device-watch.codex.jsonl',
        '.claude/history.jsonl',
        '.claude-server-commander/tool-history.jsonl',
        'Y/test-data.jsonl',
        '_Communication/Telegram/groups/json/team_chat.jsonl',
    ):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('{"x": 1}\n', encoding='utf-8')
        assert probe(p).type == 'file', rel
        assert handlers_module.probe_name(p.name, False, 10, parent_parts=p.parent.parts).type == 'file', rel

    # Tcl locale .msg -> file; real Outlook .msg -> email
    tcl_msg = tmp_path / 'Tools' / '_tcl_data' / 'msgs' / 'en_gb.msg'
    tcl_msg.parent.mkdir(parents=True)
    tcl_msg.write_text('mcset en_gb ok OK\n', encoding='utf-8')
    assert probe(tcl_msg).type == 'file'
    assert handlers_module.probe_name('af.msg', False, 100).type == 'file'
    outlook_msg = tmp_path / 'Downloads' / '170907.125255 - IM - Alex Karelin.msg'
    outlook_msg.parent.mkdir(parents=True)
    outlook_msg.write_bytes(b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1outlook')
    assert probe(outlook_msg).type == 'email'

    # False Work/Projects folders inside Archive, Tools, Obsidian vault -> folder
    arc_work = tmp_path / 'Archive' / '_Alex' / 'Work'
    arc_work.mkdir(parents=True)
    assert probe(arc_work).type == 'folder'
    assert handlers_module.probe_name('Work', True, parent_parts=('Archive', '_Alex')).type == 'folder'

    tools_proj = tmp_path / 'Tools' / 'OWLGrEd-1.6.11' / 'Projects'
    tools_proj.mkdir(parents=True)
    assert probe(tools_proj).type == 'folder'

    vault = tmp_path / '_'
    (vault / '.obsidian').mkdir(parents=True)
    (vault / 'Projects').mkdir()
    assert probe(vault / 'Projects').type == 'folder'


def test_sqlite_and_lrcat_wal_shm_journal_files_are_ignored(tmp_path):
    """SQLite / Lightroom transient `-shm`, `-wal`, and `-journal` lock files must be ignored."""
    for fname in (
        'TextLake.sqlite-shm',
        'TextLake.sqlite-wal',
        'TextLake.sqlite-journal',
        'cache.db-wal',
        'cache.db-shm',
        'Catalog.lrcat-wal',
    ):
        p = tmp_path / fname
        p.write_bytes(b'\x00' * 32)
        assert handlers_module.is_ignored_file(fname) is True
        assert probe(p).type == 'ignored'
        assert handlers_module.probe_name(fname, False, 32).type == 'ignored'

    real_db = tmp_path / 'TextLake.sqlite'
    real_db.write_bytes(b'SQLite format 3\x00' + b'\x00' * 100)
    assert handlers_module.is_ignored_file('TextLake.sqlite') is False
    assert probe(real_db).type == 'sqlite'


def test_synology_recycle_and_snapshot_folders_ignored_and_named_duration_never_overflows(tmp_path):
    """Synology `#recycle`, `#snapshot`, `@eaDir`, `@tmp` folders are ignored by default, and filenames like
    `(20260303 Design ...)` must not overflow `Handler.named()`."""
    for dname in ('#recycle', '#snapshot', '@eaDir', '@tmp'):
        d = tmp_path / dname
        d.mkdir()
        assert handlers_module.is_ignored_folder(dname) is True
        assert probe(d).type == 'ignored'
        assert handlers_module.probe_name(dname, True).type == 'ignored'

    sonix = '260304.072326 - Hooray! Your transcript is ready (20260303 Design Dev Ai - 2026 03 03 19 56 MSK - Recording.mp4) - Sonix.md'
    span = handlers_module.Handler.named(sonix)
    assert span is not None and span.start == span.end
    huge = '260304.072326 (~999999999d).md'
    span2 = handlers_module.Handler.named(huge)
    assert span2 is not None and span2.start == span2.end
