"""Package a PyInstaller --onedir bundle into a single self-extracting cached POSIX executable.

First invocation extracts the bundle atomically to $XDG_CACHE_HOME/statusline/bin/<hash>/
(default ~/.cache/statusline/bin/<hash>/). Every subsequent invocation execs the cached
binary directly with zero /tmp/_MEI unpacking and no bootloader child process.
"""

from __future__ import annotations

import hashlib
import io
import os
import stat
import struct
import sys
import tarfile
from pathlib import Path

_PT_GNU_STACK = 0x6474E551
_PF_X = 0x1


def clear_elf_execstack(root: Path) -> list[Path]:
    """Clear executable-stack flag (PT_GNU_STACK PF_X) on ELF64 shared objects for glibc 2.41+ compatibility."""
    patched: list[Path] = []
    for path in sorted(root.rglob("*.so*")):
        if not path.is_file() or path.is_symlink():
            continue
        data = bytearray(path.read_bytes())
        if len(data) < 64 or data[:4] != b"\x7fELF" or data[4] != 2:
            continue
        endian = "<" if data[5] == 1 else ">"
        e_phoff = struct.unpack_from(f"{endian}Q", data, 32)[0]
        e_phentsize, e_phnum = struct.unpack_from(f"{endian}HH", data, 54)
        changed = False
        for i in range(e_phnum):
            off = e_phoff + i * e_phentsize
            if off + 8 > len(data):
                break
            p_type, p_flags = struct.unpack_from(f"{endian}II", data, off)
            if p_type == _PT_GNU_STACK and (p_flags & _PF_X):
                struct.pack_into(f"{endian}I", data, off + 4, p_flags & ~_PF_X)
                changed = True
        if changed:
            path.write_bytes(data)
            patched.append(path)
    return patched


def _build_tar_gz(src_dir: Path) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=6) as tf:
        for entry in sorted(src_dir.rglob("*")):
            rel = entry.relative_to(src_dir).as_posix()
            tf.add(entry, arcname=rel, recursive=False)
    return buf.getvalue()


def pack_onedir(onedir: Path, output: Path, *, binary_name: str = "statusline") -> dict[str, object]:
    """Wrap a PyInstaller --onedir folder into a single self-extracting cached POSIX executable."""
    onedir = Path(onedir)
    output = Path(output)
    if not (onedir / binary_name).is_file():
        raise FileNotFoundError(f"Missing binary {binary_name!r} inside {onedir}")

    patched = clear_elf_execstack(onedir) if sys.platform.startswith("linux") else []
    payload = _build_tar_gz(onedir)
    digest = hashlib.sha256(payload).hexdigest()[:16]

    stub_lines = [
        "#!/bin/sh",
        "set -eu",
        'export STATUSLINE_EXE="$0"',  # .. the installed path, which `statusline hook` names in the commands it injects
        f'HASH="{digest}"',
        'BASE="${XDG_CACHE_HOME:-${HOME:-/tmp}/.cache}/statusline/bin"',
        'DIR="$BASE/$HASH"',
        f'BIN="$DIR/{binary_name}"',
        'if [ -x "$BIN" ]; then',
        '  exec "$BIN" "$@"',
        "fi",
        'mkdir -p "$BASE"',
        'TMP="$BASE/.extract.$HASH.$$"',
        'rm -rf "$TMP"',
        'mkdir -p "$TMP"',
        "LC_ALL=C tail -n +__PAYLOAD_LINE__ \"$0\" | tar -xzf - -C \"$TMP\"",
        'if [ ! -d "$DIR" ]; then',
        '  mv "$TMP" "$DIR" 2>/dev/null || true',
        "fi",
        'rm -rf "$TMP" "$DIR"/.extract.* 2>/dev/null || true',
        'for OLD in "$BASE"/*; do',
        '  case "$OLD" in',
        '    "$DIR"|"$BASE"/.extract.*) continue ;;',
        "  esac",
        '  [ -d "$OLD" ] && rm -rf "$OLD" 2>/dev/null || true',
        "done",
        'exec "$BIN" "$@"',
    ]
    payload_line = len(stub_lines) + 1
    stub = ("\n".join(stub_lines) + "\n").replace("__PAYLOAD_LINE__", str(payload_line)).encode("ascii")

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(stub + payload)
    os.chmod(output, output.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return {
        "output": str(output),
        "hash": digest,
        "size_bytes": len(stub) + len(payload),
        "patched_elf": [p.name for p in patched],
    }


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        raise SystemExit("Usage: python statusline/pack_posix.py <onedir_dir> <output_executable>")
    info = pack_onedir(Path(args[0]), Path(args[1]))
    print(f"Packed {info['output']} ({info['size_bytes']} bytes, hash={info['hash']}, patched={info['patched_elf']})")


if __name__ == "__main__":
    main()
