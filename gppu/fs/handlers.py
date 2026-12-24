"""Handlers: a universal way to get information about a file or a folder.

There is a handler for every type of data that is read, and probe, which, given a path, a file's or a folder's,
whose type is not known in advance, gives what info gives of it, its record from its stat and its name; the record's
type, a file's type in Linked Data (# fs, File), says which handler reads it:

    record = probe('D:/Dev/gppu/README.md')
    handler = HANDLERS[record.type]                          # MarkdownHandler
    record = handler.parse('D:/Dev/gppu/README.md')

Probing is probe_path, from the path's stat and its name, and nothing is read: it names a folder's handler by
its path and a file's by its name or its suffix. A link, a junction, an ignored path and an offline file are what probe gives; no
handler reads them. A handler is a class of class methods, and `parse(path)` reads the path into a Record, what Linked
Data holds of the thing, or a Session; each handler says what it returns. A handler made from another is a type made from
another, and its parse adds to its base's. probe and parse are plain
functions.

A handler reads the path it is given and nothing else: no index, no location, no fsspec. A read that fails raises.
"""
from __future__ import annotations

import csv
import fnmatch
import gzip
import html
import json
import os
import re
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from compression import zstd
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, BinaryIO, Literal
from uuid import UUID, uuid5

import yaml

from ..core import Flags, Status
from ..gppu import Path, TimeSpan
from .identify import IGNORED_DIR_NAMES, IGNORED_DIR_NAMES_FOLD, NON_PARTITION_ANCESTORS_FOLD

# .. Times tools write in place of a time: Windows FILETIME zero, Unix epoch zero, DOS zero, and the constant Android build tools stamp on every APK member. Anything at or before DOS zero is not a time either.
PLACEHOLDER_TIMES = (
    (1601, 1, 1, 0, 0, 0),
    (1970, 1, 1, 0, 0, 0),
    (1980, 1, 1, 0, 0, 0),
    (1981, 1, 1, 1, 1, 2),
)
FUTURE_TOLERANCE = timedelta(days=1)
# .. The record-level time keys of the harnesses and exporters; a Gemini CLI chat's startTime and lastUpdated among them.
TIME_KEYS = ("timestamp", "ts", "started_at", "session_start", "time", "created_at", "startTime", "lastUpdated")
LOG_BLOCK = 65536   # .. how much of a log's tail is read at a time
LOG_TIMESTAMP = re.compile(
    r"^\s*[\[(]?(?P<timestamp>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?)"
)
# .. What probe gives that counts as ignored, never counted in a folder's files, folders or bytes.
IGNORED = ("ignored", "offline", "junction", "symlink")
# .. What gppufs and FileIndexer's walk open as archives, by the end of the name (longest suffixes first).
ARCHIVES = (".rar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz", ".tar", ".zip")
# .. What a name says of its time, the first that matches: a span of two YYMMDD dates, a date and time with its GMT offset, a date and time without a zone, which is local, Unix seconds or milliseconds; else an ISO date or a YYMMDD date, which is the whole day.
NAMED_SPAN = re.compile(r"(?<![A-Za-z0-9])(\d{6})-(\d{6})(?![A-Za-z0-9])")
NAMED_GMT = re.compile(r"(?<![A-Za-z0-9])(\d{2}-\d{2}-\d{4},\s*\d{2}\.\d{2}\.\d{2})\s*GMT([+-]\d{1,2})(?!\d)", re.I)
NAMED_TIMES = (
    (re.compile(r"(?<![A-Za-z0-9])(\d{17})(?![A-Za-z0-9])"), "%Y%m%d%H%M%S%f"),
    (re.compile(r"(?<![A-Za-z0-9])(\d{14})(?![A-Za-z0-9])"), "%Y%m%d%H%M%S"),
    (re.compile(r"(?<![A-Za-z0-9])(\d{8}-\d{6})(?![A-Za-z0-9])"), "%Y%m%d-%H%M%S"),
    (re.compile(r"(?<![A-Za-z0-9])(\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2})(?![A-Za-z0-9])"), "%Y-%m-%d-%H-%M-%S"),
    (re.compile(r"(?<![A-Za-z0-9])(\d{6}\.\d{6})(?![A-Za-z0-9])"), "%y%m%d.%H%M%S"),
    (re.compile(r"(?<![A-Za-z0-9])(\d{6}-\d{4})(?![A-Za-z0-9])"), "%y%m%d-%H%M"),
)
NAMED_EPOCH = re.compile(r"(?<![A-Za-z0-9])([1-9]\d{9}(?:\d{3})?)(?![A-Za-z0-9])")
NAMED_DATES = (
    (re.compile(r"(?<![A-Za-z0-9])(\d{4}-\d{2}-\d{2})(?![A-Za-z0-9])"), "%Y-%m-%d"),
    (re.compile(r"(?<![A-Za-z0-9])(\d{6})(?![A-Za-z0-9])"), "%y%m%d"),
)
# .. The dates that lead a name, as a partitioned folder's things are named: the times and dates above, and a month, YYYY-MM.
NAMED_LEADING = NAMED_TIMES + NAMED_DATES + ((re.compile(r"(\d{4}-\d{2})(?![A-Za-z0-9-])"), "%Y-%m"),)
# .. A duration after a single time in a name, `~2h` or `(30m)`, is where its span ends.
NAMED_DURATION = re.compile(r"(?:~|\()\s*(\d+)\s*([dhms])(?![A-Za-z0-9])\)?", re.I)
SECONDS = {"d": 86400, "h": 3600, "m": 60, "s": 1}
Harness = Literal[
    "chatgpt",
    "cx",
    "claude",
    "cc",
    "gemini",
    "agy",
    "hermes",
    "openclaw",
    "manus",
]
MODEL_KEYS = ("model", "modelId", "model_slug", "default_model_slug")
ID_KEYS = ("sessionId", "session_id", "id", "remoteSessionId")
ROLES = ("user", "assistant")
SNIFF = 8
UNITS = (("d", 86400), ("h", 3600), ("m", 60), ("s", 1))
UNSAFE = '\\/:*?"<>|\r\n\t'
NAME_LIMIT = 254
PREAMBLE = ("# AGENTS.md instructions",)
NON_HUMAN = (
    re.compile(r"^\s*\*{0,2}you are a memory relevance compressor utility\b", re.I),
    re.compile(r"^\s*Apply the current project instructions to this scenario:", re.I),
    re.compile(
        r"^\s*</?(?:system-reminder|command-message|command-name|local-command-caveat|local-command-stdout|local-command-stderr|environment_context|recommended_plugins|turn_aborted|scheduled-task|ide_opened_file|ide_selection|bash-input|bash-stdout|bash-stderr|task-notification|subagent_notification|codex_delegation|codex_internal_context|user_shell_command|image)\b",
        re.I,
    ),
    # .. A slash command carrying no prompt of its own, mistypes included.
    re.compile(r"^\s*/\S*\s*$"),
    # .. The same command recorded without its slash.
    re.compile(r"^\s*(?:upgrade|login|exit|plugins|marketplace)\s*$", re.I),
    # .. An instruction file the harness prepends to the first turn.
    re.compile(r"^\s*#\s*AGENTS\.md instructions\b", re.I),
    # .. A probe that verifies a session's setup by demanding a fixed token back.
    re.compile(
        r"^\s*(?:hook diagnostic only\.?\s*)?(?:reply|respond|output|answer)"
        r"(?:\s+with)?(?:\s+the)?(?:\s+single)?(?:\s+word)?(?:\s+exactly)?\s*:?\s*"
        r"(?:ok|[A-Z][A-Z0-9_]{1,})(?:\s+only)?[.!;,]*"
        r"(?:\s*(?:do not (?:use|call) tools|without using tools)[.!]?)?\s*$",
        re.I,
    ),
    # .. Automated read-aloud summarizer and read-only connectivity probe sessions.
    re.compile(r"^\s*Your last reply to Alex is quoted below\.", re.I),
    re.compile(r"^\s*This is a read-only connectivity check\.", re.I),
    # .. The summary the harness writes in place of a turn when context runs out.
    re.compile(
        r"^\s*This session is being continued from a previous conversation\b", re.I
    ),
    # .. The harness reporting that a dispatched plan never started.
    re.compile(r"^\s*ultraplan(?:\s+terminated|:\s*session creation failed)\b", re.I),
    # .. The shell integration asking for a diagnosis of a failed command.
    re.compile(r"^\s*A command failed\. Diagnose the error\b", re.I),
    # .. A request relayed into a dispatched session, quoted rather than typed.
    re.compile(r"^\s*[Uu]ser['’]s request:"),
    # .. The harness marking a turn cut short, in place of anything typed.
    re.compile(r"^\s*\[Request interrupted by user\b"),
    # .. The link a hand-off from ChatGPT opens the session with.
    re.compile(r"^\s*Continuing from \[[^\]]*\]\(chatgpt-conversation://", re.I),
)
ENVELOPE = re.compile(r"\A.*?^##\s*My request for Codex:[^\S\n]*$", re.S | re.M)
IDE_CONTEXT = re.compile(
    r"^(?:\s*<(ide_opened_file|ide_selection)\b[^>]*>.*?</\1>\s*)+",
    re.I | re.S,
)
REALTIME_INPUT = re.compile(
    r"<realtime_delegation>\s*<input>(.*?)</input>", re.I | re.S
)
USER_REQUEST = re.compile(
    r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.I | re.S
)
VOICE_INSTRUCTIONS = re.compile(
    r"^\s*(?:<voice_instructions\b[^>]*>.*?</voice_instructions>\s*)+",
    re.I | re.S,
)
TALKER_CONTEXT_OPEN = re.compile(r"^\s*<talker_agent_context\b[^>]*>", re.I)
TALKER_CONTEXT = re.compile(
    r"<talker_agent_context\b[^>]*>(.*?)(?:</talker_agent_context>|\Z)",
    re.I | re.S,
)
TALKER_LINE = re.compile(r"^\s*(?:\[[^\]]+\]\s*)?(user|talker):\s*(.*)$", re.I)
TALKER_TRUNCATED = re.compile(r"^\s*<truncated\s+\d+\s+bytes>\s*$", re.I)
AGY_CHUNKS = ".system_generated/logs/chunks"
HOMES: dict[Harness, tuple[str, ...]] = {
    "hermes": ("state.db",),
    "agy": ("antigravity_state.pbtxt", "jetski_state.pbtxt"),
}
# .. Linked Data's sessions (RAN Projects/ld/sessions.py): a name is the first line of a text, clipped; the messages of Claude Code that name its session and the key each holds the name in; the Codex payloads that are messages and the roles of its messages; how Codex opens the AGENTS.md it reads into a session; the namespace of a Codex message's id; and the tags a prompt is wrapped in.
NAME_LEN = 120
TITLES = {"ai-title": "aiTitle", "agent-name": "agentName", "custom-title": "customTitle"}
CODEX_MESSAGES = {"message", "function_call", "custom_tool_call", "function_call_output", "custom_tool_call_output", "agent_message"}
CODEX_ROLES = {"user": "user", "assistant": "assistant", "developer": "developer"}
CODEX_INSTRUCTIONS = "# AGENTS.md instructions"
NAMESPACE = UUID("4936da84-fd80-59f2-90ef-1d5b9672ceb6")
OPENING = re.compile(r"\s*<([\w:-]+)([^>]*)>")
SUMMARY = re.compile(r'\bsummary="([^"]*)"')
ELEMENT = re.compile(r"<([\w:-]+)[^>]*>.*?</\1>", re.S)
TAGS = re.compile(r"</?[\w:-]+[^>]*>")
MESSAGE_TYPES = ("user", "assistant", "developer", "thinking", "tool_use", "tool_result")
SESSION_UID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.I,
)


@dataclass
class Record:
    """A record as gppu.ld holds it (_Standards/Linked Data/Linked Data.md, # Records): id, flags, type,
    kind, status, name, parent_id, span, data, meta, created and updated; ts is the start of its span. Handlers import neither
    Postgres nor gppu.ld, so this is its shape without the store; a record read from disk has no id until it is stored, so
    nothing read carries a parent_id."""

    id: UUID | None = None
    flags: int = 0
    type: str | None = None
    kind: str | None = None
    status: str | None = None
    name: str | None = None
    parent_id: UUID | None = None
    span: TimeSpan | None = None
    data: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)
    created: datetime | None = None
    updated: datetime | None = None

    @property
    def ts(self) -> datetime | None:
        return self.span.start if self.span else None


@dataclass
class Session(Record):
    """Linked Data's session (# sessions, Session): its type its harness, with uid, the harness's own id for it."""

    uid: str | None = None


class Handler:
    """The base of every handler: a handler reads a file or a folder, and its parse is what it reads.

    `type` is a file's type in Linked Data (# fs, File): the handler's own name, markdown for MarkdownHandler, unless it
    names its own.
    """

    type: str

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if "type" not in cls.__dict__:
            cls.type = cls.__name__.removesuffix("Handler").casefold()

    @classmethod
    def parse(cls, path: str | Path) -> Record:
        """The record of the path: what probe gives, with the handler's type, universal status `active`,
        `meta.indexed_at` timestamp, and what the handler reads. A handler's parse adds to its base's.

        Returns: what probe gives, with the handler's type, universal status `active`, and `meta.indexed_at`."""
        record = probe(path)
        record.type, record.status = cls.type, str(Status.ACTIVE)
        record.meta["indexed_at"] = datetime.now(timezone.utc).isoformat()
        return record

    @staticmethod
    def valid_time(value: datetime | None) -> datetime | None:
        """A recorded time, or None for a placeholder, a time at or before DOS zero, or a future time."""
        if value is None:
            return None
        fields = value.timetuple()[:6]
        utc_fields = value.astimezone(timezone.utc).timetuple()[:6] if value.tzinfo is not None else fields
        if fields in PLACEHOLDER_TIMES or utc_fields in PLACEHOLDER_TIMES or fields <= PLACEHOLDER_TIMES[2]:
            return None
        now = datetime.now(timezone.utc) if value.tzinfo is not None else datetime.now()
        return None if value > now + FUTURE_TOLERANCE else value

    @classmethod
    def time(cls, value: Any) -> datetime | None:
        """A recorded time from what a file writes: a datetime, a date, which starts at midnight, an ISO string, or Unix
        seconds above 1,000,000,000 or milliseconds above 10,000,000,000. A time without an offset is local. None for
        anything else, and for what valid_time refuses."""
        if isinstance(value, str):
            value = value.strip()
            try:
                value = float(value) if value[:1].isdigit() and value.replace(".", "", 1).isdigit() else value
            except ValueError:
                pass
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if value <= 1_000_000_000:
                return None
            try:
                value = datetime.fromtimestamp(value / 1000 if value > 10_000_000_000 else value)
            except (OSError, OverflowError, ValueError):
                return None
        elif isinstance(value, str):
            try:
                value = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
        elif isinstance(value, date) and not isinstance(value, datetime):
            value = datetime(value.year, value.month, value.day)
        elif not isinstance(value, datetime):
            return None
        return cls.valid_time(value.astimezone())

    @staticmethod
    def spanning(times: list[datetime] | tuple[datetime, ...]) -> TimeSpan | None:
        """The span from the earliest to the latest of times, or None when there are none."""
        return TimeSpan(min(times), max(times)) if times else None

    @classmethod
    def named(cls, name: str) -> TimeSpan | None:
        """The span a file's or a folder's name says, by the first of NAMED_SPAN, NAMED_GMT, NAMED_TIMES, NAMED_EPOCH and
        NAMED_DATES that matches; a date is the whole day, and a single time followed by a duration ends after it. None
        when the name says no time."""
        def read(value: str, form: str, zone: timezone | None = None) -> datetime | None:
            try:
                moment = datetime.strptime(value, form)
            except ValueError:
                return None
            if moment.timetuple()[:6] <= PLACEHOLDER_TIMES[2]:
                return None
            try:
                return cls.valid_time(moment.replace(tzinfo=zone) if zone else moment.astimezone())
            except (OSError, OverflowError, ValueError):
                return None   # .. a number shaped like a date this host cannot put a zone on is not a date

        def days(dates: list[datetime]) -> TimeSpan | None:
            return TimeSpan(min(dates), max(dates) + timedelta(days=1, microseconds=-1)) if dates else None

        if match := NAMED_SPAN.search(name):
            dates = [moment for value in match.groups() if (moment := read(value, "%y%m%d"))]
            return days(dates) if len(dates) == 2 else None
        times: list[datetime] = []
        if found := NAMED_GMT.findall(name):
            times = [moment for value, offset in found if -24 < int(offset) < 24
                     and (moment := read(value, "%m-%d-%Y, %H.%M.%S", timezone(timedelta(hours=int(offset)))))]
        else:
            for pattern, form in NAMED_TIMES:
                if times := [moment for value in pattern.findall(name) if (moment := read(value, form))]:
                    break
            else:
                times = [moment for value in NAMED_EPOCH.findall(name) if (moment := cls.time(int(value)))]
        if times:
            span = cls.spanning(times)
            if len(times) == 1 and (duration := NAMED_DURATION.search(name)):
                try:
                    end = cls.valid_time(span.start + timedelta(seconds=int(duration.group(1)) * SECONDS[duration.group(2).casefold()]))
                except OverflowError:
                    end = None
                span = TimeSpan(span.start, end) if end else span
            return span
        for pattern, form in NAMED_DATES:
            if found := pattern.findall(name):
                return days([moment for value in found if (moment := read(value, form))])
        return None


class FolderHandler(Handler):
    """A folder and what it directly holds, each probed, nothing read. A subfolder's modified time is when something
    was added to it, so the span is its files' alone; what a folder holds is listed by the file system.

    Returns: Handler's record with data.files, data.folders and data.bytes, the files, the folders and
    the bytes of the files it directly holds, what counts as ignored (IGNORED) being neither; span from its files'
    earliest updated time to their latest.
    """

    type = "folder"

    @classmethod
    def parse(cls, path: str | Path) -> Record:
        record = super().parse(path)
        held = [probe(member) for member in Path(path).absolute().iterdir()]
        files = [member for member in held if "size" in member.meta and member.type not in IGNORED]
        folders = [member for member in held if member.type in FOLDERS]
        record.data.update(files=len(files), folders=len(folders), bytes=sum(member.meta["size"] for member in files))
        record.span = cls.spanning([time for member in files if (time := cls.valid_time(member.updated))])
        return record


class PartitionedFolderHandler(FolderHandler):
    """A folder that keeps what it holds partitioned by date, as the Lake does: the folders of its first levels are its
    partitions, each named by a date in its level's form, `partitions` outermost first, and what they hold are the things
    themselves. A thing in several partitions, a task on several days, is one thing, known by its own name: its name without
    the date leading it, and an archive's, a thing's finished stage, without the archive's extension.

    Returns: FolderHandler's record.
    """

    partitions: tuple[str, ...] = ()

    @classmethod
    def partition(cls, name: str, level: int) -> bool:
        """Whether a folder named name, level partitions below this folder, is a partition."""
        if level >= len(cls.partitions):
            return False
        try:   # .. read in a leap year, as a month or a day has no year of its own and Python 3.15 asks for one
            datetime.strptime(f'2000 {name}', f'%Y {cls.partitions[level]}')
        except ValueError:
            return False
        return True

    @classmethod
    def own_name(cls, name: str, archive: bool = False) -> str:
        """A thing's own name: its name without the date leading it, an archive's without the archive's extension too."""
        for pattern, form in NAMED_LEADING:
            if found := pattern.match(name):
                try:
                    datetime.strptime(found.group(1), form)
                except ValueError:
                    continue
                name = name[found.end():].lstrip(" -_") or name
                break
        extension = next((extension for extension in ARCHIVES if name.casefold().endswith(extension)), "") if archive else ""
        return name[:len(name) - len(extension)]


class WorkFolderHandler(PartitionedFolderHandler):
    """Work: each day's tasks, `{MM}/{DD}/{task}`, the year implied."""

    type = "work"
    partitions = ("%m", "%d")


class ProjectsFolderHandler(PartitionedFolderHandler):
    """Projects: by month, `{MM}/{YYMMDD} {title}` for a project of one day and `{MM}/{YYYY-MM} {project}` for a longer one."""

    type = "projects"
    partitions = ("%m",)


class RepoHandler(FolderHandler):
    """A Git repository folder (normal clone, worktree, or submodule).

    Reads `.git/config` and `.git/HEAD` directly without invoking subprocesses, and reports
    top-level `Repositories.md` special folders alongside direct folder counts and span.

    Returns: FolderHandler's record with type `repo`; data.repo (remote_url, remote_slug, remotes,
    branch, head, is_worktree, is_submodule, special_folders), data.is_repo, data.is_project_folder,
    data.signals, and project metadata when the repo also lives inside a project hierarchy.
    """

    type = "repo"

    @classmethod
    def parse(cls, path: str | Path) -> Record:
        from .identify import identify_local_folder

        record = super().parse(path)
        identity = identify_local_folder(path)
        record.data.update(identity.to_data())
        if identity.kind:
            record.kind = identity.kind
        if identity.flags:
            record.flags |= int(identity.flags)
        return record


class ProjectFolderHandler(FolderHandler):
    """A project or work-task folder (inside `Projects`, `Projects Everlasting`, `Work`, a Git repo's
    `Projects`/`Systems`/`Processes` directory, or marked by `PLAN_*.md` / `SPEC*.md` / project files).

    Returns: FolderHandler's record with type `project_folder`; data.project_name, data.date_prefix,
    data.tags, data.project_markers, data.signals, and kind.
    """

    type = "project_folder"

    @classmethod
    def parse(cls, path: str | Path) -> Record:
        from .identify import identify_local_folder

        record = super().parse(path)
        identity = identify_local_folder(path)
        record.data.update(identity.to_data())
        if identity.kind:
            record.kind = identity.kind
        if identity.flags:
            record.flags |= int(identity.flags)
        return record


class FileHandler(Handler):
    """A file of a type no more specific handler reads.

    Returns: Handler's record.
    """

    type = "file"


class SqliteHandler(FileHandler):
    """A SQLite file and its tables with their columns.

    It is opened immutable, so SQLite writes no -wal or -shm beside it, and no row is read: what is in the
    tables is the file's content, not what the file is.

    Returns: Handler's record, with data.tables, each table's name and the names of its columns in order, the
    tables in name order and SQLite's own left out.
    """

    @classmethod
    def parse(cls, path: str | Path) -> Record:
        record = super().parse(path)
        with closing(sqlite3.connect(Path(path).absolute().as_uri() + "?mode=ro&immutable=1", uri=True)) as database:
            names = [name for (name,) in database.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
            record.data["tables"] = {name: [row[1] for row in database.execute(f'PRAGMA table_info("{name}")')]
                                        for name in names}
        return record


class MarkdownHandler(FileHandler):
    """A .md file and its whole YAML frontmatter.

    Frontmatter is there when the first line is --- and a later line closes it with ---; it is an empty
    document or a mapping, and its timestamps stay as written. The body is not read. The record's name is the
    frontmatter's name, then its title, then the file's stem; data.title is its title, then its name, then the
    stem. data.tags is a list or one value. The span is created to updated, both required; a date starts at
    midnight, a time without an offset is local.

    Returns: Handler's record with name; data.title, data.tags, a list of strings, and data.frontmatter, the whole
    mapping, {} when there is none; span from created to updated, or None.
    """

    class _Loader(yaml.SafeLoader):
        """Safe YAML that keeps timestamp scalars as written."""

    _Loader.yaml_implicit_resolvers = {
        first: [(tag, pattern) for tag, pattern in resolvers if tag != "tag:yaml.org,2002:timestamp"]
        for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }

    @classmethod
    def parse(cls, path: str | Path) -> Record:
        record = super().parse(path)
        path = Path(path).absolute()
        frontmatter = cls._frontmatter(path)
        name, title = frontmatter.get("name", frontmatter.get("title")), frontmatter.get("title", frontmatter.get("name"))
        tags = frontmatter.get("tags")
        tags = [] if tags is None else tags if isinstance(tags, list) else [tags]
        record.name = path.stem if name is None else str(name)
        record.data.update(title=path.stem if title is None else str(title),
                              tags=[str(tag) for tag in tags if tag is not None], frontmatter=frontmatter)
        created, updated = cls.time(frontmatter.get("created")), cls.time(frontmatter.get("updated"))
        if created is not None and updated is not None:
            record.span = cls.spanning([created, updated])
        return record

    @classmethod
    def _frontmatter(cls, path: Path) -> dict[str, Any]:
        with path.open(encoding="utf-8-sig") as stream:
            if stream.readline().strip() != "---":
                return {}
            lines = []
            for line in stream:
                if line.strip() == "---":
                    break
                lines.append(line)
            else:
                raise ValueError(f"{path}: YAML frontmatter has no closing ---")
        frontmatter = yaml.load("".join(lines), Loader=cls._Loader)
        if frontmatter is None:
            return {}
        if not isinstance(frontmatter, dict):
            raise ValueError(f"{path}: YAML frontmatter must be a mapping")
        return frontmatter



class CSVHandler(FileHandler):
    """A .csv file: its header, how many rows it has, and the span of the times in its time columns.

    The table is read strictly in the excel dialect. A time column is one whose header, stripped and in any
    case, is one of time_keys; its values are ISO dates or times, Unix seconds above 1,000,000,000 or
    milliseconds above 10,000,000,000, or one of a subclass's time_formats for strptime. A time without an
    offset is local; placeholders and future times do not count.

    Returns: Handler's record with data.header, the first row's names, and data.rows, how many rows follow it; span
    from the earliest time in the time columns to the latest, or None.
    """

    time_keys = TIME_KEYS
    time_formats: tuple[str, ...] = ()

    @classmethod
    def parse(cls, path: str | Path) -> Record:
        from .external_data import identify_csv_external_data

        record = super().parse(path)
        target = Path(path).absolute()
        try:
            with target.open(encoding="utf-8-sig", newline="") as stream:
                rows = [tuple(row) for row in csv.reader(stream, strict=True)]
        except (UnicodeDecodeError, csv.Error):
            # Declared recovery for legacy Cyrillic / non-strict bank statement exports (e.g. AlfaBank cp1251/cp866,
            # Citibank Russia unescaped inner quotes); non-candidate malformed CSVs still raise the original error.
            candidate = identify_csv_external_data(target)
            if candidate is None:
                raise
            record.data.update(
                header=list(candidate.columns),
                rows=candidate.row_count or 0,
                external_data=candidate.to_dict(),
            )
            if candidate.span_start is not None:
                record.span = TimeSpan(candidate.span_start, candidate.span_end or candidate.span_start)
            return record
        header, rows = (rows[0], rows[1:]) if rows else ((), [])
        keys = {key.casefold() for key in cls.time_keys}
        columns = [index for index, name in enumerate(header) if name.strip().casefold() in keys]
        record.data.update(header=list(header), rows=len(rows))
        record.span = cls.spanning([time for row in rows for index in columns
                                       if index < len(row) and (time := cls._time(row[index])) is not None])
        if (candidate := identify_csv_external_data(target)) is not None:
            record.data["external_data"] = candidate.to_dict()
            if record.span is None and candidate.span_start is not None:
                record.span = TimeSpan(candidate.span_start, candidate.span_end or candidate.span_start)
        return record

    @classmethod
    def _time(cls, value: str) -> datetime | None:
        """Handler.time, else one of time_formats."""
        if (time := cls.time(value)) is not None:
            return time
        for time_format in cls.time_formats:
            try:
                return cls.valid_time(datetime.strptime(value.strip(), time_format).astimezone())
            except ValueError:
                continue
        return None


class LogHandler(FileHandler):
    """A .log file: when it starts and when it ends, from the times that begin its lines.

    A line's time comes after optional whitespace and one optional [ or (, as YYYY-MM-DD, T or a space, HH:MM:SS, an
    optional fraction after a dot or a comma, and an optional Z or offset. A time without an offset is local;
    placeholders and future times do not count. A log is written in order, so its start is the first line from its
    head that has a time and its end the first from its tail: it is read from both ends until each is found, LOG_BLOCK
    bytes at a time, and never whole unless no line has a time.

    Returns: Handler's record with span from the time of the first line that has one to the time of the last, or None.
    """

    @classmethod
    def parse(cls, path: str | Path) -> Record:
        record = super().parse(path)
        with Path(path).absolute().open("rb") as stream:
            start = next((time for line in cls._head(stream) if (time := cls._line_time(line)) is not None), None)
            end = next((time for line in cls._tail(stream) if (time := cls._line_time(line)) is not None), None)
        if start is not None and end is not None:
            record.span = TimeSpan(start, max(start, end))
        return record

    @staticmethod
    def _head(stream: BinaryIO) -> Iterator[bytes]:
        """The lines from the start of the file. They are read one by one, not with `yield from stream`, which hands the
        generator's close on to the file and leaves the tail nothing to read."""
        stream.seek(0)
        yield from iter(stream.readline, b"")

    @staticmethod
    def _tail(stream: BinaryIO) -> Iterator[bytes]:
        """The lines from the end of the file, last first, read LOG_BLOCK bytes at a time."""
        position, rest = stream.seek(0, os.SEEK_END), b""
        while position > 0:
            size = min(LOG_BLOCK, position)
            position -= size
            stream.seek(position)
            lines = (stream.read(size) + rest).split(b"\n")
            rest = lines.pop(0)
            yield from reversed(lines)
        yield rest

    @classmethod
    def _line_time(cls, line: bytes) -> datetime | None:
        match = LOG_TIMESTAMP.match(line.decode("utf-8-sig", errors="replace"))
        return None if match is None else cls.time(match.group("timestamp").replace(",", "."))


class EmailHandler(FileHandler):
    """A .msg or .eml file and what its name says: YYMMDD.HHMMSS - subject - party[ - collision].

    The message itself is not read. The time is local; splitting from the right lets the subject hold
    the separator. A name outside the convention says nothing, and the record has no timestamp, subject,
    party or collision.

    Returns: Handler's record with data.timestamp, data.subject, data.party and data.collision, each where the name
    gives it; span the timestamp, or None.
    """

    @classmethod
    def parse(cls, path: str | Path) -> Record:
        record = super().parse(path)
        stamp, separator, rest = Path(path).absolute().stem.partition(" - ")
        content, separator2, party = rest.rpartition(" - ")
        if not (separator and separator2):
            return record
        collision = None
        if party.isdecimal():
            collision = int(party)
            content, separator, party = content.rpartition(" - ")
            if not separator:
                return record
        if not content.strip() or not party.strip():
            return record
        try:
            timestamp = cls.valid_time(datetime.strptime(stamp, "%y%m%d.%H%M%S").astimezone())
        except ValueError:
            return record
        named = {"timestamp": timestamp, "subject": content.strip(), "party": party.strip(), "collision": collision}
        record.data.update({key: value for key, value in named.items() if value is not None})
        if timestamp is not None:
            record.span = cls.spanning([timestamp])
        return record


@dataclass(frozen=True)
class SessionTurn:
    """One user or assistant message of a session, and whether it was meta or on a sidechain."""

    role: str
    text: str
    timestamp: datetime | None
    meta: bool = False
    sidechain: bool = False


class SessionHandler(FileHandler):
    """A native session: a .jsonl a harness wrote, its first eight messages saying which harness.

    Probing takes a .jsonl that is not empty by its suffix; the harness is told by its messages when it is parsed, never by the
    file's name or folder:

    * Codex (cx): type is session_meta, turn_context, event_msg or response_item, with an object payload.
    * Gemini CLI: a header with sessionId, projectHash and startTime.
    * Claude Code (cc): a type and a string sessionId, uuid or parentUuid, or type teleported-from.
    * OpenClaw: a string modelId.
    * Agy: USER_INPUT from USER_EXPLICIT or PLANNER_RESPONSE from MODEL, with a string created_at.
    * Hermes: role session_meta with a string session_id.

    Its record is a session, its type the harness; a .jsonl whose messages name no harness raises. Its messages,
    every message of the file in order, are what parse_messages gives; a blank, truncated or non-object line of the
    file is skipped. A session message's type is user, agent, thinking, tool_use or tool_result as Linked Data reads
    the messages of cc and cx (parse_messages), else the type its harness gives it. For cc and cx the record has the
    uid, the name, the span from the first session message of Linked Data's message types to the last, data.title, topic,
    cwd and models, and meta.parent_uid, as Linked Data reads them. For the other harnesses it has the uid its
    harness gives, the span from the first time in its messages to the last, and the models named anywhere in them.
    data.turns counts its turns, and data.normalized_name is the file's name from its start, turns, duration and the
    first line a person typed.

    Returns: a Session, Handler's record with type the harness; uid; name; span; data.subagent,
    data.sidechain_only, data.turns, data.normalized_name and data.models, and for cc and cx data.title, data.topic and
    data.cwd where the session gives them; meta.parent_uid where it names one.
    """

    type = "session"

    RECOGNIZERS = (
        ("cx", "_is_codex"), ("gemini", "_is_gemini"), ("cc", "_is_claude_code"),
        ("openclaw", "_is_openclaw"), ("agy", "_is_agy"), ("hermes", "_is_hermes"),
    )
    UID = {"cx": "_codex_uid", "gemini": "_gemini_uid", "cc": "_claude_code_uid",
           "openclaw": "_openclaw_uid", "agy": "_agy_uid", "hermes": "_hermes_uid"}
    # .. What a file says of the conversation above it: Codex names a parent thread, Claude Code the session that spawned the subagent. The other harnesses name none.
    PARENT = {"cx": "_parent", "cc": "_claude_code_parent"}
    TURNS = {"cx": "_codex_turns", "gemini": "_gemini_turns",
             "cc": "_claude_code_turns", "openclaw": "_openclaw_turns", "agy": "_agy_turns",
             "hermes": "_hermes_turns"}
    # .. What parse reads of a Claude Code or a Codex message, the rest dropped as each line is read: a tool's input and output, a hook's parameters and a thinking block's signature are most of a long session's file, which parse never holds whole.
    KEPT = {"cc": "_kept_claude_code", "cx": "_kept_codex"}
    CLAUDE_CODE_KEYS = ("type", "sessionId", "uuid", "parentUuid", "agentId", "isSidechain", "isMeta", "cwd", *TITLES.values(),
                        *ID_KEYS, *TIME_KEYS)
    CODEX_KEYS = ("type", "role", "name", "message", "cwd", "source", "thread_source", "parent_thread_id", *ID_KEYS, *TIME_KEYS)

    @classmethod
    def parse(cls, path: str | Path) -> Session:
        record = Session(**vars(super().parse(path)))
        path = Path(path).absolute()
        harness, messages = cls._read(path)
        if harness is None:
            raise ValueError(f"{path}: its messages name no harness")
        turns = getattr(cls, cls.TURNS[harness])(messages)
        times = tuple(cls._timestamps(messages))
        uid = getattr(cls, cls.UID[harness])(messages, path)
        parent = cls.PARENT.get(harness)
        parent_uid, subagent = getattr(cls, parent)(messages) if parent else (None, False)
        mainline = any(message.get("isSidechain") is False for message in messages)
        sidechain = any(message.get("isSidechain") is True for message in messages)
        span = cls.spanning(times)
        record.type, record.uid, record.name, record.span = harness, uid, cls._topic(turns) or uid, span
        record.data.update(subagent=subagent, sidechain_only=sidechain and not mainline, turns=len(turns),
                              normalized_name=cls.normalized_name(path, uid, turns, span))
        if parent_uid:
            record.meta["parent_uid"] = parent_uid
        if harness in ("cc", "cx"):
            session, _ = cls.parse_messages(harness, messages, uid=uid)
            data = {"title": session["title"], "topic": session["topic"], "cwd": session["cwd"],
                    "models": sorted(session["models"]) or None}
            record.uid = session["uid"]
            record.name = (cls.first_line(session["title"] or "") or cls.first_line(session["name"] or "")
                              or session["uid"])
            record.span = cls.spanning(session["times"])
            record.data.update({key: value for key, value in data.items() if value is not None})
            if session["parent_uid"]:
                record.meta["parent_uid"] = session["parent_uid"]
        else:
            record.data["models"] = list(cls._models(messages))
        return record

    @classmethod
    def lines(cls, path: str | Path) -> tuple[Mapping[str, Any], ...]:
        """Every message object of a session file, in file order; a blank, truncated or non-object line is skipped."""
        return cls._messages(Path(path).absolute())

    @staticmethod
    def _is_compressed_jsonl(path: Path) -> str | None:
        low = path.name.casefold()
        if low.endswith(".zst"):
            return "zst"
        if low.endswith(".gz"):
            return "gz"
        return None

    @classmethod
    def open_binary(cls, path: Path) -> BinaryIO:
        """Open a plain, zstd-compressed (`.jsonl.zst`), or gzip-compressed JSONL file for binary line reading."""
        comp = cls._is_compressed_jsonl(path)
        if comp == "zst":
            return zstd.open(path, "rb")
        if comp == "gz":
            return gzip.open(path, "rb")
        return path.open("rb")

    @classmethod
    def open_text(cls, path: Path):
        """Open a plain, zstd-compressed (`.jsonl.zst`), or gzip-compressed JSONL file for UTF-8 line reading."""
        comp = cls._is_compressed_jsonl(path)
        if comp == "zst":
            return zstd.open(path, "rt", encoding="utf-8", errors="replace")
        if comp == "gz":
            return gzip.open(path, "rt", encoding="utf-8", errors="replace")
        return path.open("r", encoding="utf-8", errors="replace")

    @classmethod
    def sniff(cls, path: str | Path) -> Harness | None:
        """Identify a JSONL session file's harness from its first SNIFF valid JSON object lines without reading the whole file."""
        sample: list[Mapping[str, Any]] = []
        with cls.open_text(Path(path).absolute()) as stream:
            for line in stream:
                if not line.strip():
                    continue
                try:
                    value = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(value, dict):
                    sample.append(value)
                    if len(sample) >= SNIFF:
                        break
        return cls._harness(tuple(sample)) if sample else None

    @classmethod
    def read_lines(cls, path: str | Path, *, offset_bytes: int = 0) -> tuple[list[dict[str, Any]], int]:
        """Read valid JSON object lines from a JSONL session file starting at byte offset_bytes.

        Returns (lines, end_byte_offset). Incomplete trailing lines (not ending in newline and not valid JSON)
        leave end_byte_offset before them so a later incremental pass picks them up once flushed.
        """
        if offset_bytes < 0:
            raise ValueError(f"offset_bytes must be non-negative, got {offset_bytes!r}")
        fp = Path(path).absolute()
        comp = cls._is_compressed_jsonl(fp)
        lines: list[dict[str, Any]] = []
        at = int(offset_bytes)
        with cls.open_binary(fp) as stream:
            if at:
                if comp is not None:
                    raise ValueError(f"offset_bytes={at} is not supported for compressed session file {fp}")
                stream.seek(at)
            for raw in stream:
                has_nl = raw.endswith(b"\n")
                stripped = raw.strip()
                if not stripped:
                    if has_nl:
                        at += len(raw)
                    continue
                try:
                    value = json.loads(raw.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    if has_nl:
                        at += len(raw)
                        continue
                    break
                at += len(raw)
                if isinstance(value, dict):
                    lines.append(value)
        return lines, at

    @classmethod
    def turns(cls, lines: tuple[Mapping[str, Any], ...]) -> tuple[SessionTurn, ...]:
        """A session's turns from its lines, in file order, as its harness gives them; lines naming no harness raise."""
        harness = cls._harness(lines[:SNIFF])
        if harness is None:
            raise ValueError("its messages name no harness")
        return getattr(cls, cls.TURNS[harness])(lines)

    @classmethod
    def models(cls, lines: tuple[Mapping[str, Any], ...]) -> tuple[str, ...]:
        """The models a session's lines name, in the order first named."""
        return cls._models(lines)

    @classmethod
    def human_messages(cls, turns: tuple[SessionTurn, ...]) -> tuple[str, ...]:
        """What a person typed: the mainline user messages that are not meta, without their envelopes, leaving
        out generated ones."""
        return tuple(text for turn in turns if turn.role == "user" and not turn.meta and not turn.sidechain
                     and (text := cls.typed(turn.text)))

    @classmethod
    def normalized_name(cls, path: Path, uid: str | None, turns: tuple[SessionTurn, ...],
                        span: TimeSpan | None) -> str:
        """The file's name from its start, turn count, duration and topic, its uid and its suffix, within
        NAME_LIMIT: 261020-1412 42~3h - the topic.<uid>.jsonl."""
        length = ""
        if span is not None and (seconds := round((span.end - span.start).total_seconds())):
            unit, size = next(pair for pair in UNITS if seconds >= pair[1])
            length = f"~{round(seconds / size)}{unit}"
        topic = cls._topic(turns)
        label = (f"{span.start.astimezone():%y%m%d-%H%M} " if span else "") + f"{len(turns)}{length}" + (f" - {topic}" if topic else "")
        tail = (f".{uid}" if uid else "") + path.suffix
        if len(label) + len(tail) > NAME_LIMIT:
            label = label[: NAME_LIMIT - len(tail)].rstrip()
        return f"{label}{tail}"

    @classmethod
    def parse_messages(cls, harness: str, messages: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...],
                       offset: int = 0, uid: str | None = None) -> tuple[dict[str, Any], list[Record]]:
        """The session and its session messages from the messages a harness wrote: the whole file, or the messages
        after the offset ones read before, each numbered by its place in the file, counted from 1. Every message is a
        session message: user, agent, thinking, tool_use or tool_result as Linked Data reads them, else the type its
        harness gives it, such as system, attachment or ai-title. A Codex delta names no session, so its uid is given. The session's times are the first and last of its
        session messages of Linked Data's message types that have a time (a resumed session's copied messages are out of time order);
        with none, the first and last of every time its messages carry, a moment when they are one (a Codex session opened and left). Linked Data's sessions API reads
        what a session hook sends through this, as SessionHandler.parse reads its file."""
        if harness == "cc":
            session, session_messages = cls._claude_messages(messages, offset, uid)
        elif harness == "cx":
            session, session_messages = cls._codex_messages(messages, offset, uid)
        else:
            raise NotImplementedError(f"the messages of cc and cx are read into session messages, not those of {harness}")
        times = [message.ts for message in session_messages if message.type in MESSAGE_TYPES and message.ts is not None] or list(
            cls._timestamps(messages))
        session["times"] = [min(times), max(times)] if times else []
        return session, session_messages

    @staticmethod
    def first_line(text: str) -> str:
        """The first line of a text, clipped to NAME_LEN: a name."""
        return next((line.strip()[:NAME_LEN] for line in text.replace(chr(0), "").splitlines() if line.strip()), "")

    @classmethod
    def _text_of(cls, content: Any, keys: tuple[str, ...] = ("text", "thinking", "content", "output")) -> str:
        """The text a message carries: a string, or the text of its blocks, each block's under the first of keys it has."""
        if isinstance(content, str):
            return content
        if isinstance(content, dict):
            return cls._text_of(next((content[key] for key in keys if content.get(key)), ""), keys)
        if isinstance(content, list):
            return "\n".join(filter(None, (cls._text_of(item, keys) for item in content)))
        return ""

    @classmethod
    def _readable(cls, text: str) -> str:
        """A prompt as a person reads it: one opening with a tag reads as the tag's summary, else the text outside the
        tags, else the text inside them."""
        opening = OPENING.match(text)
        if not opening:
            return text
        if (summary := SUMMARY.search(opening[2])) and summary[1].strip():
            return html.unescape(summary[1])
        return cls.first_line(TAGS.sub("", ELEMENT.sub("", text))) or TAGS.sub("", text)

    @classmethod
    def _prompted(cls, session: dict[str, Any], text: str) -> None:
        """The first prompt a person typed is the session's topic, and its name as a person reads it; one opening with a
        tag gives way to the first that does not."""
        prompt = cls.first_line(text)
        if prompt and (not session["topic"] or session["topic"].startswith("<") and not prompt.startswith("<")):
            session["topic"], session["name"] = prompt, cls.first_line(cls._readable(text))

    @classmethod
    def _session_message(cls, uid: str | None, message: Mapping[str, Any], n: int, message_type: str | None,
                         text: str) -> Record:
        """A session message as Linked Data holds it (# sessions, Message): its type what the line is, its time, its name
        the first line of its text, the message as its data, and in meta its id in its harness and its place in the
        file. The data drops the NUL character, which Postgres holds in no text or JSON, as a name does."""
        return Record(type=message_type,
                      span=TimeSpan(ts=stamp) if (stamp := cls._stamp(message.get("timestamp"))) else None,
                      name=cls.first_line(text) or message_type, data=cls._without_nul(dict(message)), meta={"uid": uid, "line": n})

    @classmethod
    def _without_nul(cls, value: Any) -> Any:
        """A value with the NUL character out of every string in it, its keys' too."""
        if isinstance(value, str):
            return value.replace(chr(0), "")
        if isinstance(value, dict):
            return {cls._without_nul(key): cls._without_nul(item) for key, item in value.items()}
        if isinstance(value, list):
            return [cls._without_nul(item) for item in value]
        return value

    @classmethod
    def _claude_messages(cls, messages, offset: int, uid: str | None) -> tuple[dict[str, Any], list[Record]]:
        """A user or an assistant message has a type, its id its uuid. A subagent run's messages name the run,
        agentId, and the session that spawned it, sessionId. A message marked isMeta is not a prompt. An ai-title,
        agent-name or custom-title message names the session."""
        session = {"uid": uid, "parent_uid": None, "title": None, "topic": None, "name": None, "cwd": None, "models": set()}
        session_messages = []
        for n, message in enumerate(messages, offset + 1):
            kind = message.get("type")
            if kind in TITLES:
                session["title"] = message.get(TITLES[kind]) or session["title"]
            attachment = message.get("attachment") or {}
            if kind == "attachment" and attachment.get("type") == "queued_command" and (attachment.get("origin") or {}).get("kind") == "human":
                # .. a prompt the person sent while the session worked: the harness keeps it as an attachment, not a user line
                prompt = cls._text_of(attachment.get("prompt"), ("text",))   # .. a string, or blocks when it carries an image
                session["uid"] = message.get("sessionId") or session["uid"]
                cls._prompted(session, prompt)
                session_messages.append(cls._session_message(message.get("uuid"), message, n, "user", prompt))
                continue
            if kind not in ("user", "assistant"):
                session_messages.append(cls._session_message(message.get("uuid"), message, n, kind, ""))
                continue
            if message.get("agentId"):
                session["uid"], session["parent_uid"] = message["agentId"], message.get("sessionId")
            else:
                session["uid"] = message.get("sessionId") or session["uid"]
            session["cwd"] = message.get("cwd") or session["cwd"]
            body = message.get("message") or {}
            if body.get("model"):
                session["models"].add(body["model"])
            content = body.get("content")
            blocks = content if isinstance(content, list) else [{"type": "text", "text": content or ""}]
            types = {block.get("type") for block in blocks}
            if kind == "user" and not message.get("isMeta") and "text" in types:
                cls._prompted(session, cls._text_of(blocks, ("text",)))
            message_type = ("tool_result" if "tool_result" in types else "user" if kind == "user"
                       else "tool_use" if "tool_use" in types else "assistant" if "text" in types else "thinking")
            text = (" ".join(block.get("name", "") for block in blocks if block.get("type") == "tool_use")
                    if message_type == "tool_use" else cls._text_of(blocks))
            session_messages.append(cls._session_message(message.get("uuid"), message, n, message_type, text))
        return session, session_messages

    @classmethod
    def _codex_messages(cls, messages, offset: int, uid: str | None) -> tuple[dict[str, Any], list[Record]]:
        """The first session_meta message names the session, its folder and the session that spawned it. A
        response_item of a message, a tool call or a tool's output has a type. Codex gives a message no id, so its
        id is made from the session's uid and its place. The AGENTS.md Codex reads into a session is not a prompt."""
        session = {"uid": uid, "parent_uid": None, "title": None, "topic": None, "name": None, "cwd": None, "models": set()}
        session_messages, named = [], False
        for n, message in enumerate(messages, offset + 1):
            payload = message.get("payload") or {}
            if message.get("type") == "session_meta" and not named:
                named = True
                session["uid"] = session["uid"] or payload.get("id") or payload.get("session_id")
                session["parent_uid"], _ = cls._parent((message,))
                session["cwd"] = payload.get("cwd")
            message_uid = str(uuid5(NAMESPACE, f"{session['uid']}/{message.get('ordinal', n)}"))
            if message.get("type") != "response_item" or payload.get("type") not in CODEX_MESSAGES:
                own = payload.get("type") if message.get("type") == "response_item" else message.get("type")
                session_messages.append(cls._session_message(message_uid, message, n, own, ""))
                continue
            if payload["type"] == "message":
                message_type, text = CODEX_ROLES[payload["role"]], cls._text_of(payload.get("content"))
                if payload["role"] == "user" and not text.startswith(CODEX_INSTRUCTIONS):
                    cls._prompted(session, cls._text_of(payload.get("content"), ("text",)))
            elif payload["type"].endswith("_output"):
                message_type, text = "tool_result", cls._text_of(payload.get("output"))
            elif payload["type"] == "agent_message":
                message_type, text = "assistant", cls._text_of(payload.get("content") or payload.get("text"))
            else:
                message_type, text = "tool_use", payload.get("name") or ""
            session_messages.append(cls._session_message(message_uid, message, n, message_type, text))
        return session, session_messages

    @classmethod
    def _harness(cls, messages: tuple[Mapping[str, Any], ...]) -> Harness | None:
        return next((harness for harness, recognize in cls.RECOGNIZERS if getattr(cls, recognize)(messages)), None)

    @staticmethod
    def _is_codex(messages: tuple[Mapping[str, Any], ...]) -> bool:
        """Recognize Codex lifecycle and response messages."""

        return any(
            message.get("type")
            in ("session_meta", "turn_context", "event_msg", "response_item")
            and isinstance(message.get("payload"), Mapping)
            for message in messages
        )

    @staticmethod
    def _is_claude_code(messages: tuple[Mapping[str, Any], ...]) -> bool:
        """Recognize Claude Code session messages: each has a type, and a sessionId, a uuid or a parentUuid, or is
        teleported-from. Claude Code's prompt history, history.jsonl, has a sessionId and no type."""

        return any(
            message.get("type") == "teleported-from"
            or isinstance(message.get("type"), str)
            and (isinstance(message.get("sessionId"), str)
                 or isinstance(message.get("uuid"), str)
                 or isinstance(message.get("parentUuid"), str))
            for message in messages
        )

    @staticmethod
    def _is_gemini(messages: tuple[Mapping[str, Any], ...]) -> bool:
        """Recognize a Gemini CLI chat log by the header it opens with.

        Its first message is the chat's own header — a session id, the hash of the project it was
        opened in, when it started and what kind it is — and its turns arrive as one ``$set`` of
        messages. Claude Code is recognized by a ``sessionId`` alone, so without this the Gemini CLI
        is read as Claude Code, its turns are not found and every chat of one service shares that
        service's id.
        """

        return any(
            isinstance(message.get("sessionId"), str)
            and isinstance(message.get("projectHash"), str)
            and isinstance(message.get("startTime"), str)
            for message in messages
        )

    @staticmethod
    def _is_openclaw(messages: tuple[Mapping[str, Any], ...]) -> bool:
        """Recognize OpenClaw messages from their model identifier."""

        return any(isinstance(message.get("modelId"), str) for message in messages)

    @staticmethod
    def _is_agy(messages: tuple[Mapping[str, Any], ...]) -> bool:
        """Recognize Agy user and planner transcript messages."""

        return any(
            message.get("type") in ("USER_INPUT", "PLANNER_RESPONSE")
            and message.get("source") in ("USER_EXPLICIT", "MODEL")
            and isinstance(message.get("created_at"), str)
            for message in messages
        )

    @staticmethod
    def _is_hermes(messages: tuple[Mapping[str, Any], ...]) -> bool:
        """Recognize a Hermes session metadata message."""

        return any(
            message.get("role") == "session_meta"
            and isinstance(message.get("session_id"), str)
            for message in messages
        )

    @staticmethod
    def _codex_uid(messages: tuple[Mapping[str, Any], ...], path: Path) -> str | None:
        """Return the immutable id from Codex session metadata."""

        for message in messages:
            if message.get("type") != "session_meta" or not isinstance(
                payload := message.get("payload"), Mapping
            ):
                continue
            value = payload.get("id") or payload.get("session_id")
            return value.strip() if isinstance(value, str) and value.strip() else None
        return None

    @staticmethod
    def _agy_uid(messages: tuple[Mapping[str, Any], ...], path: Path) -> str | None:
        """Return the UUID-named Agy session folder beneath ``brain``."""

        return next(
            (
                parent.name
                for parent in path.parents
                if parent.parent.name == "brain" and SESSION_UID.fullmatch(parent.name)
            ),
            None,
        )

    @classmethod
    def _claude_code_uid(
        cls, messages: tuple[Mapping[str, Any], ...], path: Path
    ) -> str | None:
        """Return the identifier of the conversation this file holds.

        A subagent transcript carries its parent's ``sessionId`` on every message and its own
        ``agentId``, which is also what the file is named after. The agent id identifies the
        conversation in the file; the session id identifies its parent.
        """

        return cls._message_uid(messages, ("agentId",)) or cls._message_uid(messages, ID_KEYS)

    @classmethod
    def _gemini_uid(
        cls, messages: tuple[Mapping[str, Any], ...], path: Path
    ) -> str | None:
        """Return the identifier of the chat this file holds: its session id and when it started.

        The Gemini CLI reuses one session id for a service it runs — every chat of its a2a server is
        logged under ``a2a-server`` — so the id alone names the service and not the conversation. The
        start moment is in the header of every chat and is what tells one from another.
        """

        header = next(
            (
                message
                for message in messages
                if isinstance(message.get("sessionId"), str)
                and isinstance(message.get("startTime"), str)
            ),
            None,
        )
        if header is None:
            return cls._message_uid(messages, ID_KEYS)
        return f"{header['sessionId']}/{header['startTime']}"

    @classmethod
    def _gemini_turns(
        cls, messages: tuple[Mapping[str, Any], ...]
    ) -> tuple[SessionTurn, ...]:
        """Read the messages a Gemini CLI chat sets, in the order it sets them.

        Its content blocks carry the text and no label, where the shared reader wants a block that
        says it is text, so the text is joined here and handed over as one string.
        """

        return tuple(
            item
            for message in messages
            for changed in [message.get("$set")]
            if isinstance(changed, Mapping)
            for body in changed.get("messages") or ()
            if isinstance(body, Mapping)
            for item in [
                cls._turn(
                    body.get("type"),
                    cls._gemini_text(body.get("content")),
                    body.get("timestamp"),
                )
            ]
            if item is not None
        )

    @staticmethod
    def _gemini_text(content: Any) -> str:
        """Join the text of a Gemini CLI message's blocks."""

        if isinstance(content, str):
            return content
        if not isinstance(content, list):
            return ""
        return "\n\n".join(
            part["text"]
            for part in content
            if isinstance(part, Mapping)
            and isinstance(part.get("text"), str)
            and part["text"].strip()
        )

    @classmethod
    def _openclaw_uid(
        cls, messages: tuple[Mapping[str, Any], ...], path: Path
    ) -> str | None:
        """Return the first OpenClaw session identifier."""

        return cls._message_uid(messages, ("id", "session_id"))

    @classmethod
    def _hermes_uid(
        cls, messages: tuple[Mapping[str, Any], ...], path: Path
    ) -> str | None:
        """Return the first Hermes session identifier."""

        return cls._message_uid(messages, ID_KEYS)

    @staticmethod
    def _message_uid(
        messages: tuple[Mapping[str, Any], ...], keys: tuple[str]
    ) -> str | None:
        """Find the first non-empty identifier in supported message scopes."""

        for message in messages:
            scopes = [message]
            scopes += [
                value
                for key in ("payload", "message", "data")
                if isinstance(value := message.get(key), Mapping)
            ]
            for key in keys:
                for scope in scopes:
                    value = scope.get(key)
                    if isinstance(value, str) and value.strip():
                        return value.strip()
        return None

    @classmethod
    def _codex_turns(
        cls, messages: tuple[Mapping[str, Any], ...]
    ) -> tuple[SessionTurn, ...]:
        """Extract Codex response messages, or legacy event messages when absent."""

        response = tuple(
            item
            for message in messages
            if message.get("type") == "response_item"
            and isinstance(payload := message.get("payload"), Mapping)
            and payload.get("type") == "message"
            for item in [
                cls._turn(
                    payload.get("role"), payload.get("content"), message.get("timestamp")
                )
            ]
            if item is not None
        )
        if response:
            return response
        roles = {"user_message": "user", "agent_message": "assistant"}
        return tuple(
            item
            for message in messages
            if message.get("type") == "event_msg"
            and isinstance(payload := message.get("payload"), Mapping)
            for item in [
                cls._turn(
                    roles.get(payload.get("type")),
                    payload.get("message"),
                    message.get("timestamp"),
                )
            ]
            if item is not None
        )

    @classmethod
    def _claude_code_turns(
        cls, messages: tuple[Mapping[str, Any], ...]
    ) -> tuple[SessionTurn, ...]:
        """Extract Claude Code user and assistant turns with message flags."""

        return tuple(
            item
            for message in messages
            if message.get("type") in ROLES
            and isinstance(body := message.get("message"), Mapping)
            for item in [
                cls._turn(
                    body.get("role", message.get("type")),
                    body.get("content"),
                    message.get("timestamp"),
                    message.get("isMeta") is True,
                    message.get("isSidechain") is True,
                )
            ]
            if item is not None
        )

    @classmethod
    def _openclaw_turns(
        cls, messages: tuple[Mapping[str, Any], ...]
    ) -> tuple[SessionTurn, ...]:
        """Extract OpenClaw turns from nested message messages."""

        return tuple(
            item
            for message in messages
            if isinstance(body := message.get("message"), Mapping)
            for item in [
                cls._turn(
                    body.get("role"),
                    body.get("content"),
                    message.get("timestamp", message.get("ts")),
                )
            ]
            if item is not None
        )

    @classmethod
    def _agy_turns(
        cls, messages: tuple[Mapping[str, Any], ...]
    ) -> tuple[SessionTurn, ...]:
        """Map Agy user input and planner responses to canonical turns."""

        roles = {"USER_INPUT": "user", "PLANNER_RESPONSE": "assistant"}
        return tuple(
            item
            for message in messages
            for item in [
                cls._turn(
                    roles.get(message.get("type")),
                    message.get("content"),
                    message.get("created_at"),
                )
            ]
            if item is not None
        )

    @classmethod
    def _hermes_turns(
        cls, messages: tuple[Mapping[str, Any], ...]
    ) -> tuple[SessionTurn, ...]:
        """Extract Hermes turns from flat role and content messages."""

        return tuple(
            item
            for message in messages
            for item in [
                cls._turn(
                    message.get("role"), message.get("content"), message.get("timestamp")
                )
            ]
            if item is not None
        )

    @classmethod
    def _messages(cls, path: Path) -> tuple[Mapping[str, Any], ...]:
        """Read valid JSON objects from a JSONL session file."""

        # ^^ a writer crash or interrupted flush can leave one line truncated mid-message; skip that line rather than losing every message in the file over it.
        messages: list[Mapping[str, Any]] = []
        with cls.open_text(path) as stream:
            for line in stream:
                if not line.strip():
                    continue
                try:
                    value = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(value, dict):
                    messages.append(value)
        if not messages:
            raise ValueError(f"{path}: session file is empty")
        return tuple(messages)

    @classmethod
    def _read(cls, path: Path) -> tuple[Harness | None, tuple[Mapping[str, Any], ...]]:
        """A session file as parse reads it, a line at a time: its harness, told by its first SNIFF messages, and its messages
        as _messages reads them, a Claude Code or a Codex message keeping only what parse reads of it (KEPT)."""
        messages, harness, kept = [], None, None
        with cls.open_text(path) as stream:
            for line in stream:
                if not line.strip():
                    continue
                try:
                    value = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(value, dict):
                    continue
                if kept is None and len(messages) == SNIFF:
                    harness = cls._harness(tuple(messages))
                    kept = getattr(cls, cls.KEPT[harness]) if harness in cls.KEPT else (lambda message: message)
                    messages = [kept(message) for message in messages]
                messages.append(kept(value) if kept else value)
        if not messages:
            raise ValueError(f"{path}: session file is empty")
        return (harness if kept else cls._harness(tuple(messages))), tuple(messages)

    @staticmethod
    def _kept_blocks(content: Any) -> Any:
        """A message's content as parse reads it: each block's type and name, and a text block's text."""
        if not isinstance(content, list):
            return content
        return [{key: block[key] for key in ("type", "name") if key in block}
                | ({"text": block["text"]} if block.get("type") in ("text", "input_text", "output_text") and "text" in block else {})
                if isinstance(block, Mapping) else block for block in content]

    @classmethod
    def _kept_claude_code(cls, message: Mapping[str, Any]) -> dict[str, Any]:
        """What parse reads of a Claude Code message: its own keys, its message's role, model, ids, times and content, a queued
        prompt's attachment, and the ids and times of its payload and data."""
        kept = {key: message[key] for key in cls.CLAUDE_CODE_KEYS if key in message}
        if isinstance(body := message.get("message"), Mapping):
            kept["message"] = {key: body[key] for key in ("role", "model", *ID_KEYS, *TIME_KEYS) if key in body} | (
                {"content": cls._kept_blocks(body["content"])} if "content" in body else {})
        elif "message" in message:
            kept["message"] = message["message"]
        if isinstance(attachment := message.get("attachment"), Mapping):
            kept["attachment"] = attachment if attachment.get("type") == "queued_command" else {"type": attachment.get("type")}
        for scope in ("payload", "data"):
            if isinstance(value := message.get(scope), Mapping):
                kept[scope] = {key: value[key] for key in (*ID_KEYS, *TIME_KEYS) if key in value}
        return kept

    @classmethod
    def _kept_codex(cls, message: Mapping[str, Any]) -> dict[str, Any]:
        """What parse reads of a Codex message: its type, place, ids and times, and of its payload what names the session, its
        role, a tool call's name, a message's text and content."""
        kept = {key: message[key] for key in ("type", "ordinal", *ID_KEYS, *TIME_KEYS) if key in message}
        if isinstance(payload := message.get("payload"), Mapping):
            kept["payload"] = {key: payload[key] for key in cls.CODEX_KEYS if key in payload} | (
                {"content": cls._kept_blocks(payload["content"])} if "content" in payload else {})
        elif "payload" in message:
            kept["payload"] = message["payload"]
        for scope in ("message", "data"):
            if isinstance(value := message.get(scope), Mapping):
                kept[scope] = {key: value[key] for key in (*ID_KEYS, *TIME_KEYS) if key in value}
        return kept

    @classmethod
    def _walk_values(cls, value: Any) -> Iterator[tuple[str, Any]]:
        """Yield every mapping key and value recursively."""

        if isinstance(value, Mapping):
            for key, nested in value.items():
                yield str(key), nested
                yield from cls._walk_values(nested)
        elif isinstance(value, list):
            for nested in value:
                yield from cls._walk_values(nested)

    @staticmethod
    def _stamp(value: Any) -> datetime | None:
        """A harness's time, as Handler.time reads it, but for an ISO string without an offset, which a harness writes
        in UTC."""
        if isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            except ValueError:
                return None
            if parsed.tzinfo is None:
                return Handler.valid_time(parsed.replace(tzinfo=timezone.utc).astimezone())
        return Handler.time(value)

    @classmethod
    def _timestamps(cls, messages: tuple[Mapping[str, Any], ...]) -> Iterator[datetime]:
        """Record times only: the message, its payload, or its message. Values quoted deeper inside content are not the session's time."""

        for message in messages:
            for scope in (message, message.get("payload"), message.get("message")):
                if not isinstance(scope, Mapping):
                    continue
                for key in TIME_KEYS:
                    if (stamp := Handler.valid_time(cls._stamp(scope.get(key)))) is not None:
                        yield stamp

    @classmethod
    def _models(cls, messages: tuple[Mapping[str, Any], ...]) -> tuple[str, ...]:
        """Return unique model names found anywhere in the messages."""

        return cls._uniq(
            value
            for message in messages
            for key, value in cls._walk_values(message)
            if key in MODEL_KEYS
        )

    @classmethod
    def _claude_code_parent(
        cls, messages: tuple[Mapping[str, Any], ...]
    ) -> tuple[str | None, bool]:
        """Return a Claude Code parent session id and whether the file is a subagent's.

        A file carrying an ``agentId`` is a subagent's transcript, and the ``sessionId`` every
        message carries is the session that spawned it.
        """

        if cls._message_uid(messages, ("agentId",)) is None:
            return None, False
        return cls._message_uid(messages, ID_KEYS), True

    @staticmethod
    def _parent(messages: tuple[Mapping[str, Any], ...]) -> tuple[str | None, bool]:
        """Return a Codex parent session id and whether the session is a subagent."""

        for message in messages:
            if message.get("type") != "session_meta":
                continue
            payload = message.get("payload")
            if not isinstance(payload, Mapping):
                return None, False
            source = payload.get("source")
            subagent = payload.get("thread_source") == "subagent" or (
                isinstance(source, Mapping) and "subagent" in source
            )
            parent = payload.get("parent_thread_id")
            if not parent and isinstance(source, Mapping):
                nested = source.get("subagent")
                spawn = (
                    nested.get("thread_spawn") if isinstance(nested, Mapping) else None
                )
                parent = (
                    spawn.get("parent_thread_id")
                    if isinstance(spawn, Mapping)
                    else None
                )
            if subagent and not parent:
                parent = payload.get("forked_from_id")
            return (str(parent) if parent else None), subagent
        return None, False

    @staticmethod
    def _content_text(content: Any) -> str:
        """Join supported string and structured text content blocks."""

        if isinstance(content, str):
            return content
        if not isinstance(content, list):
            return ""
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                text = part
            elif (
                isinstance(part, Mapping)
                and part.get("type") in ("text", "input_text", "output_text")
                and isinstance(part.get("text"), str)
            ):
                text = part["text"]
            else:
                continue
            if text.strip():
                parts.append(text)
        return "\n\n".join(parts)

    @classmethod
    def _turn(
        cls,
        role: Any,
        content: Any,
        timestamp: Any,
        meta: bool = False,
        sidechain: bool = False,
    ) -> SessionTurn | None:
        """Normalize one supported role and non-empty content into a turn."""

        if isinstance(role, str) and role.casefold() == "human":
            role = "user"
        if not isinstance(role, str) or role.casefold() not in ROLES:
            return None
        text = cls._content_text(content)
        if not text.strip():
            return None
        return SessionTurn(
            role.casefold(), text, Handler.valid_time(cls._stamp(timestamp)), meta, sidechain
        )

    @staticmethod
    def _topic(turns: tuple[SessionTurn, ...]) -> str:
        """The first line a person typed."""
        for turn in turns:
            if turn.role != "user" or turn.meta or turn.sidechain:
                continue
            if text := SessionHandler.typed(turn.text):
                for raw_line in text.splitlines():
                    clean = " ".join(
                        "".join(" " if char in UNSAFE else char for char in raw_line).split()
                    )
                    if clean:
                        return clean
        return ""

    @staticmethod
    def _uniq(values) -> tuple[str, ...]:
        """Return non-empty strings once, preserving their first order."""

        return tuple(
            dict.fromkeys(
                value.strip()
                for value in values
                if isinstance(value, str) and value.strip()
            )
        )

    @staticmethod
    def _home_harness(path: Path) -> Harness | None:
        """Identify a harness home directory from its required marker file, and an Agy session folder, the UUID-named
        folder beneath ``brain``, by its place, a transcript in it or not."""

        if path.parent.name == "brain" and SESSION_UID.fullmatch(path.name):
            return "agy"
        return next(
            (
                harness
                for harness, markers in HOMES.items()
                if any((path / marker).exists() for marker in markers)
            ),
            None,
        )

    @staticmethod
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
                if match := TALKER_LINE.match(raw_line):
                    flush()
                    speaker = match.group(1).lower()
                    chunks.append(match.group(2))
                elif speaker == "user":
                    cont = raw_line.strip()
                    if cont:
                        chunks.append(cont)
            flush()
        return "\n".join(turns)

    @staticmethod
    def typed(text: str) -> str:
        """The text a person typed in a user message: the envelope stripped, '' when the message was generated."""
        if match := REALTIME_INPUT.search(text):
            text = match.group(1)
        elif match := USER_REQUEST.search(text):
            text = match.group(1)
        text = ENVELOPE.sub("", text, count=1).strip()
        text = IDE_CONTEXT.sub("", text).strip()
        if (talker := SessionHandler._talker_user_text(text)) is not None:
            text = talker
        if not text or any(pattern.search(text) for pattern in NON_HUMAN):
            return ""
        first = text.splitlines()[0].strip()
        if (
            first.startswith("<")
            and first.endswith(">")
            or any(first.startswith(preamble) for preamble in PREAMBLE)
        ):
            return ""
        return text



class ExportHandler(FileHandler):
    """A ChatGPT or Anthropic export's conversations, which probe tells by the file's name: conversations.json, or a
    ChatGPT export's conversations-000.json and on. The file is a list of conversations, each a session, and the harness
    is told by them, never by the file's name or what is beside it: ChatGPT's (chatgpt) have a mapping and a
    current_node, and are read along the chain from current_node through each node's parent, of the messages whose
    content is text or multimodal_text; Anthropic's (claude) have a uuid and chat_messages, and are read in order. A
    list of anything else, or of both, raises.

    sessions(path) gives each conversation as a Session: type the harness; uid its id; name its title, else its
    topic, else its uid; created and updated its own times; span from the first of its times and its messages' to the
    last; data.title, data.topic, data.turns, data.models and data.normalized_name, as SessionHandler names a session.

    Returns: Handler's record with type export; data.harness and data.sessions, how many
    conversations; span from the first of its sessions to the last.
    """

    type = "export"

    # .. harness -> what its conversations have, the keys of a conversation's id and its own times
    SHAPES = {"chatgpt": (("mapping", Mapping), ("current_node", str)), "claude": (("chat_messages", list), ("uuid", str))}
    IDS = {"chatgpt": ("id", "conversation_id"), "claude": ("uuid", "id")}
    TIMES = {"chatgpt": ("create_time", "update_time"), "claude": ("created_at", "updated_at")}

    @classmethod
    def parse(cls, path: str | Path) -> Record:
        record = super().parse(path)
        sessions = list(cls.sessions(path))
        record.data.update(harness=sessions[0].type, sessions=len(sessions))
        record.span = cls.spanning([time for session in sessions if session.span for time in (session.span.start, session.span.end)])
        return record

    @classmethod
    def sessions(cls, path: str | Path) -> Iterator[Session]:
        path = Path(path).absolute()
        with path.open("r", encoding="utf-8") as stream:
            conversations = json.load(stream, strict=False)
        if not isinstance(conversations, list) or not conversations:
            raise ValueError(f"{path}: an export is a list of conversations")
        harnesses = {cls._harness_of(conversation) for conversation in conversations}
        if len(harnesses) != 1 or None in harnesses:
            raise ValueError(f"{path}: the conversations are not all ChatGPT's or all Anthropic's")
        harness = harnesses.pop()
        for conversation in conversations:
            uid = next((value.strip() for key in cls.IDS[harness] if isinstance(value := conversation.get(key), str) and value.strip()), None)
            if uid is None:
                raise ValueError(f"{path}: a conversation has no id")
            turns = tuple(turn for role, content, time in cls._messages_of(harness, conversation)
                          if (turn := SessionHandler._turn(role, content, time)) is not None)
            created, updated = (SessionHandler._stamp(conversation.get(key)) for key in cls.TIMES[harness])
            span = cls.spanning([time for time in (created, updated, *(turn.timestamp for turn in turns)) if time is not None])
            title = SessionHandler.first_line(str(conversation.get("title") or conversation.get("name") or ""))
            topic = SessionHandler._topic(turns)
            data = {"title": title or None, "topic": topic or None, "turns": len(turns),
                    "models": list(SessionHandler._models((conversation,))) or None,
                    "normalized_name": SessionHandler.normalized_name(path, uid, turns, span)}
            yield Session(type=harness, uid=uid, name=title or topic or uid, span=span,
                          created=created, updated=updated, data={key: value for key, value in data.items() if value is not None})

    @classmethod
    def _harness_of(cls, conversation: Any) -> Harness | None:
        """The harness whose shape a conversation has, or None."""
        return next((harness for harness, keys in cls.SHAPES.items()
                     if isinstance(conversation, Mapping) and all(isinstance(conversation.get(key), kind) for key, kind in keys)), None)

    @staticmethod
    def _messages_of(harness: str, conversation: Mapping[str, Any]) -> Iterator[tuple[Any, Any, Any]]:
        """A conversation's messages as (role, content, time) in reading order."""
        if harness == "claude":
            for message in conversation["chat_messages"]:
                if isinstance(message, Mapping):
                    yield message.get("sender"), message.get("content") or message.get("text"), message.get("created_at")
            return
        mapping, current, chain = conversation["mapping"], conversation["current_node"], []
        while current is not None:
            if not isinstance(current, str) or current not in mapping or current in chain or not isinstance(mapping[current], Mapping):
                raise ValueError("a ChatGPT conversation's chain from current_node is broken")
            chain.append(current)
            current = mapping[current].get("parent")
        for node in reversed(chain):
            message = mapping[node].get("message")
            if (isinstance(message, Mapping) and isinstance(author := message.get("author"), Mapping)
                    and isinstance(content := message.get("content"), Mapping)
                    and content.get("content_type") in ("text", "multimodal_text")):
                yield author.get("role"), content.get("parts"), message.get("create_time")


class SessionFolderHandler(FolderHandler):
    """A harness's session folder, which probe tells by its path: a Hermes home, .hermes; an Agy home,
    .gemini/antigravity or .gemini/antigravity-cli, with antigravity_state.pbtxt or jetski_state.pbtxt; or an Agy
    session folder in .gemini/antigravity-cli/brain. Its sessions are the session files below it at any depth, all of
    one harness: their harness, their uid when they agree on one, how many there are and their span are its data.

    Returns: FolderHandler's record, with type sessionfolder; data.harness, data.sessions, how many, and data.uid
    where they agree on one; span from the first of its sessions to the last.
    """

    @classmethod
    def parse(cls, path: str | Path) -> Record:
        record = super().parse(path)
        path = Path(path).absolute()
        sessions = list(cls._sessions(path))
        harnesses = SessionHandler._uniq([session.type for session in sessions] + [SessionHandler._home_harness(path)])
        if len(harnesses) != 1:
            raise ValueError(f"{path}: a session folder holds one harness, not {harnesses}")
        uids = {session.uid for session in sessions if session.uid}
        record.data.update(harness=harnesses[0], sessions=len(sessions))
        if len(uids) == 1:
            record.data["uid"] = uids.pop()
        record.span = cls.spanning([time for session in sessions if session.span for time in (session.span.start, session.span.end)])
        return record

    @classmethod
    def _sessions(cls, path: Path) -> Iterator[Session]:
        """The sessions below a folder at any depth: each folder probed and descended, each session file parsed. Agy's
        .system_generated/logs/chunks holds pieces of the transcripts beside it, cut mid-message, and is not entered."""
        for member in sorted(path.iterdir()):
            found = probe(member)
            if (found.type in FOLDERS or (member.is_dir() and member.name == ".system_generated")) and not member.match(AGY_CHUNKS):
                yield from cls._sessions(member)
            elif found.type == "session":
                yield SessionHandler.parse(member)


# .. The handler that reads a file of a type; a link, a junction, an offline file or an ignored path has none.
HANDLERS: dict[str, type[Handler]] = {
    handler.type: handler
    for handler in (FolderHandler, FileHandler, SqliteHandler, MarkdownHandler, CSVHandler, LogHandler, EmailHandler,
                    SessionHandler, ExportHandler, SessionFolderHandler, WorkFolderHandler, ProjectsFolderHandler,
                    RepoHandler, ProjectFolderHandler)
}
# .. The types of the handlers that read a folder.
FOLDERS = tuple(handler.type for handler in HANDLERS.values() if issubclass(handler, FolderHandler))


_PROBE_CONFIG = {
  "ignored_suffixes": (
    ".tmp", ".temp", ".bak", ".backup", ".swp", ".swo", ".swn", ".orig", ".old",
    ".part", ".crdownload", ".partial", ".dmp", ".log1", ".log2", ".blf",
    ".regtrans-ms", ".sys", ".pyc", ".pyo", ".lck", ".lock", ".pid",
    ".sqlite-shm", ".sqlite-wal", ".sqlite-journal",
    ".sqlite3-shm", ".sqlite3-wal", ".sqlite3-journal",
    ".db-shm", ".db-wal", ".db-journal",
    ".lrcat-shm", ".lrcat-wal", ".lrcat-journal",
  ),
  "ignored_prefixes": ("~$", ".~"),
  "ignored_names": (
    "Thumbs.db", "ehthumbs.db", ".DS_Store", "desktop.ini",
    ".dropbox", ".dropbox.attr",
    "NTUSER.DAT", "ntuser.ini", "pagefile.sys", "hiberfil.sys", "swapfile.sys",
    "DumpStack.log", "DumpStack.log.tmp",
  ),
  "ignored_folders": tuple(sorted(IGNORED_DIR_NAMES)),
  "session_folders": (".hermes", ".gemini/antigravity", ".gemini/antigravity-cli", ".gemini/antigravity/brain/*", ".gemini/antigravity-cli/brain/*"),
  "partitioned_folders": {"Work": "WorkFolderHandler", "Projects": "ProjectsFolderHandler", "Projects Everlasting": "ProjectsFolderHandler"},
  "suffix_handlers": {
    ".sqlite": "SqliteHandler", ".sqlite3": "SqliteHandler", ".db": "SqliteHandler",
    ".md": "MarkdownHandler", ".csv": "CSVHandler", ".log": "LogHandler",
    ".eml": "EmailHandler", ".msg": "EmailHandler", ".jsonl": "SessionHandler",
  },
  "named_handlers": {"conversations.json": "ExportHandler", "conversations-*.json": "ExportHandler"},
}
_IGNORED_NAMES_FOLD = frozenset(name.casefold() for name in _PROBE_CONFIG["ignored_names"])
_IGNORED_SUFFIXES_FOLD = frozenset(suf.casefold() for suf in _PROBE_CONFIG["ignored_suffixes"])
_NON_EMAIL_MSG_DIRS_FOLD = frozenset(
    {"msgs", "_tcl_data", "_tk_data", "locale", "locales", "i18n", "l10n", "_internal"}
)
_LOCALE_MSG_STEM_RE = re.compile(r"^[a-z]{2,3}(?:_[a-z]{2,4})?$", re.I)
_NON_SESSION_JSONL_NAMES_FOLD = frozenset(
    {
        "history.jsonl",
        "journal.jsonl",
        "tool-history.jsonl",
        "relations.jsonl",
        "metrics.jsonl",
        "events.jsonl",
        "test-data.jsonl",
        "tokensgenerated.jsonl",
    }
)
_DATED_CONVERSATIONS_RE = re.compile(r"^(?:\d{6,8}[ _-]+)?conversations(?:-\d+)?\.json$", re.I)
_NON_SESSION_JSONL_DIRS_FOLD = frozenset(
    {"telegram", "whatsapp", "imessage", "sms", "_communication", "communication", "chat_exports"}
)
_YEAR_DIR_RE = re.compile(r"^20\d{2}$")


def is_ignored_folder(name: str, *, include_dot_dirs: bool = True) -> bool:
    """Whether a directory name matches probe's ignored-folder rules (dot-folders + named noise dirs)."""
    if not name:
        return False
    if include_dot_dirs and name.startswith(".") and name not in (".", ".."):
        return True
    return name.casefold() in IGNORED_DIR_NAMES_FOLD


def is_ignored_file(name: str) -> bool:
    """Whether a file name matches probe's ignored-file rules (temp, backup, lock, OS system/registry files)."""
    if not name:
        return False
    low = name.casefold()
    if low in _IGNORED_NAMES_FOLD or low.startswith("ntuser.dat"):
        return True
    if low.endswith("~") or any(name.startswith(p) for p in _PROBE_CONFIG["ignored_prefixes"]):
        return True
    if ".bak." in low or ".tmp." in low:
        return True
    dot_pos = low.rfind(".")
    if dot_pos > 0 and low[dot_pos:] in _IGNORED_SUFFIXES_FOLD:
        return True
    return False


def is_non_email_msg(parts: Sequence[str], name: str) -> bool:
    """Whether a `.msg` file is a software localization message catalog (e.g. Tcl `msgs/en_gb.msg`) rather than Outlook email."""
    low = str(name or "").casefold()
    if not low.endswith(".msg"):
        return False
    stem = low[:-4]
    if _LOCALE_MSG_STEM_RE.fullmatch(stem):
        return True
    for seg in parts[:-1]:
        s = str(seg).casefold()
        if s in _NON_EMAIL_MSG_DIRS_FOLD or s.startswith(("tcl", "tk")):
            return True
    return False


def is_session_jsonl_name(name: str) -> bool:
    """Whether a filename is a plain or compressed (`.jsonl.zst` / rotated `.jsonl.deleted.*.zst`) JSONL file."""
    low = str(name or "").casefold()
    return low.endswith(".jsonl") or (low.endswith(".zst") and ".jsonl" in low)


def is_non_session_jsonl(parts: Sequence[str], name: str) -> bool:
    """Whether a `.jsonl` (or `.jsonl.zst`) file is a non-session log/history/chat-export file rather than an AI coding session transcript."""
    low = str(name or "").casefold()
    if low.endswith(".zst") and ".jsonl" in low:
        low = low[: low.index(".jsonl") + 6]
    if not low.endswith(".jsonl"):
        return False
    if low in _NON_SESSION_JSONL_NAMES_FOLD:
        return True
    if low.startswith(("log_", "log-", "test-", "test_")) or low.endswith(
        ("_log.jsonl", "-log.jsonl", "_history.jsonl", "-history.jsonl")
    ):
        return True
    for seg in parts[:-1]:
        if str(seg).casefold() in _NON_SESSION_JSONL_DIRS_FOLD:
            return True
    return False


def _is_partitioned_root_path(parts: Sequence[str], name: str, *, parent_path: Path | None = None) -> bool:
    """Guard `Work` / `Projects` / `Projects Everlasting` against false hits inside archives, tools, notebooks, or Obsidian vaults."""
    if name not in _PROBE_CONFIG["partitioned_folders"]:
        return False
    ancestors = [str(p).strip("/\\") for p in parts[:-1] if str(p).strip("/\\")]
    if ancestors and (ancestors[-1].startswith(".") or _YEAR_DIR_RE.fullmatch(ancestors[-1])):
        return False
    if any(a.casefold() in NON_PARTITION_ANCESTORS_FOLD for a in ancestors):
        return False
    if parent_path is not None and os.path.isdir(parent_path / ".obsidian"):
        return False
    return True


def probe_path(path: str | Path) -> dict:
  """ Known and approved to be a hack
  Filesystem attributes and content handler without reading contents."""
  _CONFIG = _PROBE_CONFIG

  path = Path(path) # type: ignore
  info = path.info
  stat = path.stat(follow_symlinks=False)
  attributes = getattr(stat, "st_file_attributes", 0)

  result = {
    "symlink": info.is_symlink(),
    "junction": path.is_junction(),
    "folder": info.is_dir(follow_symlinks=False),
    "file": info.is_file(follow_symlinks=False),
    "offline": bool(attributes & 0x5000),
    "created": datetime.fromtimestamp(stat.st_birthtime, timezone.utc)
               if getattr(stat, "st_birthtime", None) is not None else None,
    "modified": datetime.fromtimestamp(stat.st_mtime, timezone.utc),
  }

  is_session_folder = result["folder"] and any(path.match(p) for p in _CONFIG["session_folders"])
  result["ignored"] = bool(path.name) and not is_session_folder and (
    bool(attributes & 0x4)
    or (is_ignored_folder(path.name) if result["folder"] else is_ignored_file(path.name))
  )

  result["type"] = next(
    (k for k in ("symlink", "junction", "folder", "file") if result[k]),
    "other",
  )
  result["status"] = next(
    (k for k in ("symlink", "junction", "offline", "ignored") if result[k]),
    "normal",
  )

  handler = None
  if result["status"] == "normal":
    if result["folder"]:
      if any(path.match(p) for p in _CONFIG["session_folders"]):
        handler = "SessionFolderHandler"
      elif os.path.lexists(path / ".git"):
        handler = "RepoHandler"
      elif _is_partitioned_root_path(path.parts, path.name, parent_path=path.parent):
        handler = _CONFIG["partitioned_folders"][path.name]
      else:
        from .identify import identify_folder
        repo_root = next((a.parts for a in path.parents if os.path.lexists(a / ".git")), None)
        ident = identify_folder(path.parts, (), repo_root_parts=repo_root)
        handler = "ProjectFolderHandler" if ident.type == "project_folder" else "FolderHandler"
    elif result["file"]:
      if stat.st_size:
        suf = path.suffix.casefold()
        handler = next((h for name, h in _CONFIG["named_handlers"].items() if path.match(name)), None)
        if handler is None and _DATED_CONVERSATIONS_RE.match(path.name):
          handler = "ExportHandler"
        if handler is None:
          if is_session_jsonl_name(path.name):
            handler = "FileHandler" if is_non_session_jsonl(path.parts, path.name) else "SessionHandler"
          elif suf == ".msg" and is_non_email_msg(path.parts, path.name):
            handler = "FileHandler"
          else:
            handler = _CONFIG["suffix_handlers"].get(suf, "FileHandler")
      else:
        handler = "FileHandler"

  result.update(
    handler=handler,
    size=stat.st_size if result["file"] else None,
    target=path.readlink() if result["symlink"] or result["junction"] else None,
    attributes=getattr(stat, "st_file_attributes", None),
  )
  return result



def probe(path: str | Path) -> Record:
    """probe_path as a Record: nothing read. A path probe_path gives a handler is that handler's type; a link, a
    junction, an offline file and an ignored path are that type, and no handler reads them.

    Returns: type; name the path's name; updated, and created where the stat has a birth time, each a time valid_time takes, in local
    time; meta.size a file's size; data.target a link's or a junction's target."""
    path = Path(path).absolute()
    probed = probe_path(path)
    record = Record(name=path.name or str(path), updated=Handler.valid_time(probed["modified"].astimezone()))
    if probed["created"]:
        record.created = Handler.valid_time(probed["created"].astimezone())
    if probed["size"] is not None:
        record.meta["size"] = probed["size"]
    if probed["target"] is not None:
        record.data["target"] = str(probed["target"])
    if probed["handler"]:
        handler = next(handler for handler in HANDLERS.values() if handler.__name__ == probed["handler"])
        record.type = handler.type
    else:
        record.type = probed["status"]
        if record.type == "ignored":
            record.flags |= int(Flags.HIDDEN)
    return record


def probe_name(
    name: str,
    directory: bool,
    size: int | None = None,
    *,
    parent_parts: Sequence[str] = (),
    ignore_dot_dirs: bool = True,
) -> Record:
    """In-memory equivalent of `probe()` for an entry known only by name, kind, and size (zero disk I/O)."""
    cfg = _PROBE_CONFIG
    entry_name = str(name or "").strip() or "entry"
    dot_pos = entry_name.rfind(".")
    suffix = entry_name[dot_pos:].casefold() if dot_pos > 0 else ""
    parts = (*parent_parts, entry_name)
    is_session_folder = directory and (
        any(fnmatch.fnmatch(entry_name.casefold(), pat.casefold()) for pat in cfg["session_folders"] if "/" not in pat)
        or (bool(parent_parts) and any(
            fnmatch.fnmatch("/".join(p.casefold() for p in parts[-len(pat.split("/")):]), pat.casefold())
            for pat in cfg["session_folders"]
            if "/" in pat and len(parts) >= len(pat.split("/"))
        ))
    )
    ignored = bool(entry_name) and not is_session_folder and (
        is_ignored_folder(entry_name, include_dot_dirs=ignore_dot_dirs)
        if directory
        else is_ignored_file(entry_name)
    )
    record = Record(name=entry_name)
    if not directory:
        record.meta["size"] = int(size or 0)
    if ignored:
        record.type = "ignored"
        record.flags |= int(Flags.HIDDEN)
        return record
    handler_name: str
    if directory:
        if is_session_folder:
            handler_name = "SessionFolderHandler"
        elif parent_parts and _is_partitioned_root_path(parts, entry_name):
            handler_name = cfg["partitioned_folders"][entry_name]
        else:
            from .identify import identify_folder
            ident = identify_folder(parts, ())
            handler_name = "ProjectFolderHandler" if ident.type == "project_folder" else "FolderHandler"
    else:
        if size:
            low_name = entry_name.casefold()
            matched = next(
                (h for pat, h in cfg["named_handlers"].items() if fnmatch.fnmatch(low_name, pat.casefold())),
                None,
            )
            if matched is None and _DATED_CONVERSATIONS_RE.match(entry_name):
                matched = "ExportHandler"
            if matched is not None:
                handler_name = matched
            elif is_session_jsonl_name(entry_name):
                handler_name = "FileHandler" if is_non_session_jsonl(parts, entry_name) else "SessionHandler"
            elif suffix == ".msg" and is_non_email_msg(parts, entry_name):
                handler_name = "FileHandler"
            else:
                handler_name = cfg["suffix_handlers"].get(suffix, "FileHandler")
        else:
            handler_name = "FileHandler"
    handler = next(h for h in HANDLERS.values() if h.__name__ == handler_name)
    record.type = handler.type
    return record
