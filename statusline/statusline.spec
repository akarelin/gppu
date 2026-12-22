# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for statusline: trimmed dependencies, zero runtime hooks, onedir (POSIX) or onefile (Windows)."""

import os
from PyInstaller.utils.hooks import collect_all, copy_metadata

mode = os.environ.get("STATUSLINE_MODE", "onedir").strip().lower()
onefile = mode == "onefile"

datas = []
binaries = []
hiddenimports = ["gppu", "gppu.gppu", "jinja2", "yaml"]
datas += copy_metadata("gppu")
j_datas, j_bins, j_hidden = collect_all("jinja2")
datas += j_datas
binaries += j_bins
hiddenimports += j_hidden

excludes = [
    "aiomqtt",
    "paho",
    "httpx",
    "httpcore",
    "dns",
    "cryptography",
    "scipy",
    "numpy",
    "PIL",
    "tkinter",
    "unittest",
    "test",
    "pydoc",
    "multiprocessing",
    "gppu.app",
    "gppu.fs",
    "gppu.tui",
    "gppu.ld",
]

a = Analysis(
    ["__main__.py"],
    pathex=[os.path.dirname(SPECPATH)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

# Drop PyInstaller auto-injected runtime hooks (e.g. pyi_rth_inspect) that eagerly import inspect/zipfile on every tick.
a.scripts = [s for s in a.scripts if not s[0].startswith("pyi_rth_")]

pyz = PYZ(a.pure)

if onefile:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        [],
        name="statusline",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=True,
        disable_windowed_traceback=False,
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="statusline",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=True,
        disable_windowed_traceback=False,
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.datas,
        strip=False,
        upx=False,
        name="statusline",
    )
