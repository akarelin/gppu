"""Fast entrypoint: route hook, task, mcp, clean, quotas, --agy and --codex-mcp before importing gppu/jinja2."""

from __future__ import annotations

import sys


def _dispatch() -> None:
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    args = sys.argv[1:]
    if args[:1] == ["hook"]:
        from statusline.hook import main as hook
        hook(args[1:])
        return
    if args[:1] == ["task"]:
        from statusline.task import main as task
        task(args[1:])
        return
    if args[:1] == ["mcp"] or "--ld-mcp" in args:
        from statusline.mcp_server import run_ld_mcp
        run_ld_mcp(args[1:] if args[:1] == ["mcp"] else [a for a in args if a != "--ld-mcp"])
        return
    if args[:1] == ["clean"]:
        from statusline.clean import main as clean
        clean(args[1:])
        return
    if args[:1] == ["quotas"]:
        from statusline.quota_push import main as quotas
        quotas(args[1:])
        return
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
