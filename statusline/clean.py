"""`statusline clean`: finished sessions nobody typed in, moved out of the harnesses' folders into the archive.

A session moves only when it is finished (unwritten for the keep window, or ended: the hook's SessionEnd), holds no prompt
a person typed, and nothing protects it: a name, a compacted continuation, a subagent or sidechain run, an Antigravity
session another session started. Zero arguments
report what `--run` would move. The archive keeps each harness folder's layout below the sessions_clean archive's bucket,
as `gppu.sessions.clean` lays it out. The scan is stdlib; gppu's configuration gives the roots, the archive and the window.
"""

from __future__ import annotations

import argparse
import filecmp
import json
import re
import shutil
import time
from pathlib import Path
from typing import Any

from statusline.hook import AGY_SUBAGENT_RE, USER_REQ_RE, cc_queued, cc_turn, extract_attachments, extract_text, is_codex_preamble

UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
CODEX_REQUEST = re.compile(r"\A.*?^##\s*My request for Codex:[^\S\n]*$", re.S | re.M)
REALTIME_INPUT = re.compile(r"<realtime_delegation>\s*<input>(.*?)</input>", re.I | re.S)
VOICE_INSTRUCTIONS = re.compile(r"^\s*(?:<voice_instructions\b[^>]*>.*?</voice_instructions>\s*)+", re.I | re.S)
TALKER_CONTEXT_OPEN = re.compile(r"^\s*<talker_agent_context\b[^>]*>", re.I)
TALKER_CONTEXT = re.compile(r"<talker_agent_context\b[^>]*>(.*?)(?:</talker_agent_context>|\Z)", re.I | re.S)
TALKER_LINE = re.compile(r"^\s*(?:\[[^\]]+\]\s*)?(user|talker):\s*(.*)$", re.I)
TALKER_TRUNCATED = re.compile(r"^\s*<truncated\s+\d+\s+bytes>\s*$", re.I)
SLASH_ONLY = re.compile(r"\s*/\S*\s*")
CONTINUED = "This session is being continued from a previous conversation"
AGY_SENDER = re.compile(r"\[Message\][^\n]*?\bsender=([0-9a-f-]{36})", re.I)


def config() -> dict[str, Any]:
    """Home-relative harness roots, the archive folder and the keep window, from gppu's configuration."""
    from gppu import detect_os, glob

    sc, hs = "management/sessions/sessions_clean", "management/harness/harnesses"
    return {
        "home": Path.home(),
        "roots": {
            "cc": [glob(f"{hs}/cc/sessions")],
            "cx": [glob(f"{hs}/cx/sessions")],
            "agy": [glob(f"{hs}/agy/sessions"), glob(f"{hs}/agy/cli_sessions")],
        },
        "archive": Path(glob("locations/sd-agents")[f"local/{detect_os().value}"]) / glob(f"{sc}/archive") / glob(f"{sc}/buckets")["human"],
        "keep_hours": float(glob(f"{sc}/keep_hours")),
    }


def _talker_user_text(text: str) -> str | None:
    """Extract spoken `user:` turns from a `<talker_agent_context>` wrapper, or None when not wrapped."""
    stripped = VOICE_INSTRUCTIONS.sub("", text).strip()
    if not TALKER_CONTEXT_OPEN.match(stripped):
        return None
    turns: list[str] = []
    for block in TALKER_CONTEXT.finditer(stripped):
        speaker: str | None = None
        chunks: list[str] = []

        def flush() -> None:
            if speaker == "user" and chunks:
                utterance = "\n".join(chunks).strip()
                if len(utterance) >= 2 and utterance[0] == '"' and utterance[-1] == '"':
                    utterance = utterance[1:-1].replace('\\"', '"').strip()
                elif utterance.startswith('"'):
                    utterance = utterance[1:].replace('\\"', '"').strip()
                if utterance:
                    turns.append(utterance)
            chunks.clear()

        for raw_line in block.group(1).splitlines():
            if TALKER_TRUNCATED.match(raw_line):
                flush()
                speaker = None
                continue
            if m := TALKER_LINE.match(raw_line):
                flush()
                speaker = m.group(1).lower()
                chunks.append(m.group(2))
            elif speaker == "user":
                cont = raw_line.strip()
                if cont:
                    chunks.append(cont)
        flush()
    return "\n".join(turns)


def typed(text: str) -> bool:
    """Whether a user message is what a person typed: not a tag, an instruction file, or a bare slash command."""
    if m := REALTIME_INPUT.search(text):
        text = m.group(1)
    elif m := USER_REQ_RE.search(text):
        text = m.group(1)
    text = CODEX_REQUEST.sub("", text, count=1).strip()
    if (talker := _talker_user_text(text)) is not None:
        text = talker
    if not text:
        return False
    first = text.splitlines()[0].strip()
    return not ((first.startswith("<") and first.endswith(">")) or is_codex_preamble(first) or SLASH_ONLY.fullmatch(text))


def scan(harness: str, path: Path) -> tuple[str, str]:
    """`("human", prompt)`, `("protect", why)` or `("empty", why)` of a transcript, read up to its first typed prompt."""
    lines = 0
    mainline = sidechain = False
    if harness == "agy" and (full := path.with_name("transcript_full.jsonl")).is_file():
        path = full  # .. transcript.jsonl can leave out steps the full log keeps
    with path.open("rb") as f:
        for raw in f:
            if not raw.strip() or not raw.endswith(b"\n"):
                continue
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError:
                continue  # .. a line the harness broke tells nothing
            if not isinstance(rec, dict):
                continue
            lines += 1
            rtype = str(rec.get("type") or "")
            if harness == "cc":
                if rtype in ("custom-title", "ai-title", "agent-name"):
                    return "protect", f"named: {rec.get('customTitle') or rec.get('aiTitle') or rec.get('agentName')}"
                if rec.get("isCompactSummary"):
                    return "protect", "compacted continuation"
                mainline |= rec.get("isSidechain") is False
                sidechain |= rec.get("isSidechain") is True
                rec = cc_queued(rec)
                if rec.get("type") == "user" and cc_turn(rec).get("turn") == "prompt":
                    content = (rec.get("message") or {}).get("content")
                    text = extract_text(content)
                    if text.startswith(CONTINUED):
                        return "protect", "compacted continuation"
                    if typed(text):
                        return "human", text
                    if extract_attachments(content):
                        return "human", "[Image]"
            elif harness == "cx":
                payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
                source = payload.get("source")
                if rtype == "session_meta" and (payload.get("thread_source") == "subagent" or (isinstance(source, dict) and "subagent" in source)):
                    return "protect", "subagent run"
                text = ""
                attachments: list[dict[str, Any]] = []
                if rtype == "response_item" and payload.get("type") in (None, "message") and payload.get("role") == "user":
                    text = extract_text(payload.get("content"))
                    attachments = extract_attachments(payload.get("content"))
                elif rtype == "event_msg" and payload.get("type") == "user_message":
                    text = extract_text(payload.get("message"))
                    attachments = extract_attachments(payload.get("images") or payload.get("local_images"))
                if text and typed(text):
                    return "human", text
                if attachments and not is_codex_preamble(text):
                    return "human", "[Image]"
            elif harness == "agy":
                text = extract_text(rec.get("content") or "") if rtype.upper() == "SYSTEM_MESSAGE" else ""
                if AGY_SUBAGENT_RE.search(text):
                    return "protect", "subagent run"
                if (m := AGY_SENDER.search(text)) and m.group(1).lower() != path.parents[2].name.lower():
                    return "protect", f"started by session {m.group(1)}"
                text = extract_text(rec.get("content") or rec.get("parts") or rec.get("message") or "") if rtype.upper() == "USER_INPUT" else ""
                if text and typed(text):
                    return "human", text
                if rtype.upper() == "USER_INPUT" and extract_attachments(rec.get("media") or rec.get("attachments") or rec.get("parts")):
                    return "human", "[Image]"
    if sidechain and not mainline:
        return "protect", "sidechain transcript"
    return "empty", "no prompt a person typed" if lines else "no lines"


def transcripts(harness: str, root: Path):
    """The session transcripts below a harness root."""
    if harness == "cc":
        yield from (p for p in sorted(root.glob("*/*.jsonl")) if UUID.fullmatch(p.stem))
    elif harness == "cx":
        yield from sorted(root.rglob("rollout-*.jsonl"))
    else:
        for brain in sorted((root / "brain").glob("*")):
            logs = brain / ".system_generated" / "logs"
            found = next((t for t in (logs / "transcript_full.jsonl", logs / "transcript.jsonl") if t.is_file()), None)
            if UUID.fullmatch(brain.name) and found:
                yield found


def unit(harness: str, transcript: Path, root: Path) -> tuple[list[Path], list[Path]]:
    """The files that move with a transcript, and the folders pruned after: a Claude Code session's own folder (tool
    results, subagents), an Antigravity session's brain folder and its conversation files."""
    if harness == "agy":
        brain = transcript.parents[2]
        return [p for p in brain.rglob("*") if p.is_file()] + sorted((root / "conversations").glob(f"{brain.name}.*")), [brain]
    folder = transcript.with_suffix("")
    dirs = [folder] if harness == "cc" and folder.is_dir() else []
    return [transcript] + [p for d in dirs for p in d.rglob("*") if p.is_file()], dirs


def move(files: list[Path], dirs: list[Path], root: Path, rel: str, archive: Path) -> None:
    """Into `archive/<rel>/<path below root>`: an identical copy already there leaves the source removed, a different one
    is kept beside with a number."""
    for src in files:
        dst = archive / rel / src.relative_to(root)
        if dst.exists():
            if filecmp.cmp(src, dst, shallow=False):
                src.unlink()
                continue
            n = 1
            while (alt := dst.with_name(f"{dst.stem}.{n}{dst.suffix}")).exists():
                n += 1
            dst = alt
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(src, dst)
    for d in dirs:
        for p in sorted(d.rglob("*"), reverse=True):
            if p.is_dir() and not any(p.iterdir()):
                p.rmdir()
        if d.is_dir() and not any(d.iterdir()):
            d.rmdir()


def locate(cfg: dict[str, Any], harness: str, transcript: Path) -> tuple[Path, str]:
    for rel in cfg["roots"][harness]:
        root = cfg["home"] / rel
        if transcript.is_relative_to(root):
            return root, rel
    raise ValueError(f"{transcript} is under no configured {harness} sessions root")


def archive_ended(harness: str, transcript: Path) -> bool:
    """The hook's SessionEnd: an ended transcript nobody typed in, moved to the archive; whether it moved."""
    if scan(harness, transcript)[0] != "empty":
        return False
    cfg = config()
    root, rel = locate(cfg, harness, transcript)
    move(*unit(harness, transcript, root), root, rel, cfg["archive"])
    return True


def age(hours: float) -> str:
    return f"{hours:.0f}h" if hours < 48 else f"{hours / 24:.0f}d"


def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(prog="statusline clean", description="Report, or with --run move to the archive, finished "
                                 "local sessions with no prompt a person typed.")
    ap.add_argument("--run", action="store_true", help="Move the sessions (default: report what would move)")
    ap.add_argument("--min-age-hours", type=float, help="Unwritten this long is finished (default: the configured keep_hours)")
    ap.add_argument("--archive", help="Archive folder (default: the configured sessions_clean archive's bucket)")
    args = ap.parse_args(argv)
    cfg = config()
    keep = cfg["keep_hours"] if args.min_age_hours is None else args.min_age_hours
    archive = Path(args.archive) if args.archive else cfg["archive"]
    now = time.time()
    found = 0
    for harness, rels in cfg["roots"].items():
        for rel in rels:
            root = cfg["home"] / rel
            for transcript in transcripts(harness, root):
                files, dirs = unit(harness, transcript, root)
                hours = (now - max(p.stat().st_mtime for p in files)) / 3600
                if hours < keep:
                    continue
                category, reason = scan(harness, transcript)
                if category != "empty":
                    continue
                found += 1
                if args.run:
                    move(files, dirs, root, rel, archive)
                print(f"{'moved' if args.run else 'would move'}  {harness}  {age(hours):>4}  {transcript}  ({reason})")
    print(f"{found} finished session(s) with no human prompt {'moved to' if args.run else 'would move to'} {archive}"
          + ("" if args.run else " (dry run; --run moves them)"))
