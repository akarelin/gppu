"""Fast entrypoint: route --agy and --codex-mcp before importing gppu/jinja2."""

from __future__ import annotations

import sys


def _dispatch() -> None:
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    args = sys.argv[1:]
    if "--codex-mcp" in args:
        from statusline.codex import run_codex_mcp
        run_codex_mcp()
        return
    if "--agy" in args:
        from statusline.agy import run_agy
        run_agy()
        return
    from statusline.status_line import main
    main(args)


if __name__ == "__main__":
    _dispatch()
