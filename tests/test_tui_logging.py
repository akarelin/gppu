"""Logging uses the TUI panel while Textual owns the terminal."""
import importlib
import io
import logging

import pytest

pytest.importorskip('textual')
pytest.importorskip('pytest_asyncio')

from gppu.gppu import Logger
from gppu.tui import LogView, TUIApp
from textual.geometry import Offset
from textual.selection import Selection


@pytest.mark.asyncio
async def test_console_retains_severity_and_class_method():
  core = importlib.import_module('gppu.gppu')

  class Operation(core.mixin_Logger):
    def fail(self):
      self.Error('operation failed')

  app = TUIApp()
  async with app.run_test():
    Operation().fail()
    message = next(line for line in app._debug_lines if 'operation failed' in line)
    assert 'Error' in message
    assert 'Operation.fail' in message
    assert 'gppu:' not in message
    app.debug('\x1b[31mError Collector.copy source failed\x1b[0m')
    assert app._debug_lines[-1] == 'Error Collector.copy source failed'


@pytest.mark.asyncio
async def test_debug_screen_copies_full_log_and_selection():
  app = TUIApp()
  async with app.run_test(size=(120, 30)) as pilot:
    app.debug('first line of output')
    app.debug('second line with error')
    await pilot.press('ctrl+o')
    await pilot.pause()

    # Pressing c with no selection copies every debug line.
    await pilot.press('c')
    await pilot.pause()
    assert 'first line of output' in app.clipboard
    assert 'second line with error' in app.clipboard

    # Selecting a span in LogView extracts only the selected slice and Ctrl+C copies it.
    log = app.screen.query_one('#debug-output', LogView)
    first_idx = next(i for i, line in enumerate(log.lines) if 'first line of output' in line.text)
    sel = Selection(Offset(0, first_idx), Offset(10, first_idx))
    extracted = log.get_selection(sel)
    assert extracted is not None
    assert extracted[0] == 'first line'
    app.screen.selections = {log: sel}
    # Rendering a selected line succeeds and preserves text.
    strip = log._render_line(first_idx, 0, 40)
    assert 'first line' in strip.text
    await pilot.press('ctrl+c')
    await pilot.pause()
    assert app.clipboard == 'first line'


@pytest.mark.asyncio
async def test_copy_to_clipboard_calls_os_clipboard_only_when_not_headless(monkeypatch):
  import gppu.tui.launcher as launcher

  written: list[str] = []
  monkeypatch.setattr(launcher, '_write_os_clipboard', written.append)

  app = TUIApp()
  async with app.run_test():
    app.copy_to_clipboard('headless text')
    assert app.clipboard == 'headless text'
    assert written == []

    monkeypatch.setattr(type(app), 'is_headless', property(lambda self: False))
    app.copy_to_clipboard('live text')
    assert app.clipboard == 'live text'
    assert written == ['live text']

