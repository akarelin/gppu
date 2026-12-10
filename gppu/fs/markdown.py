"""Markdown (.md) frontmatter, OpenViking metadata, and Obsidian vault primitives for LD 0.4.1 `d26.fs`.

Follows Alex's Markdown frontmatter contract:
- YAML frontmatter is optional; begins when line 1 strips to `---` and closes at a later line stripping to `---`.
- YAML timestamps remain exact strings (SafeLoader with implicit timestamp resolvers removed).
- Complete nested frontmatter mapping is preserved verbatim without modification.
- Markdown prose body is NEVER parsed for frontmatter extraction.
- OpenViking memory files may additionally carry a structured `<!-- MEMORY_FIELDS {...} -->` JSON envelope
  and directory/file `attrs` (`tags`, `context_type`, `abstract`).
- Obsidian vaults are always traversed strictly read-only.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import yaml

from ..core import Flags, Span

LOCAL_TZ = ZoneInfo("America/Los_Angeles")

RESERVED_META_KEYS: frozenset[str] = frozenset(
    {
        "display_name",
        "uri",
        "location_uri",
        "managed_by",
        "sources",
        "host",
        "source",
        "source_key",
        "frontmatter",
        "ov",
        "memory_fields",
        "obsidian",
        "gone_at",
    }
)

DEFAULT_MARKDOWN_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".obsidian",
        ".trash",
        ".smart-env",
        ".claude",
        ".claudian",
        ".ritemark",
        ".venv",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".SynologyWorkingDirectory",
    }
)

DEFAULT_HIDDEN_DIRS: frozenset[str] = frozenset({".slop"})

_MEMORY_FIELDS_RE = re.compile(r"<!--\s*MEMORY_FIELDS\s*(\{.*?\})\s*-->", re.DOTALL)
_WIKILINK_RE = re.compile(r"\[\[([^\[\]]+)\]\]")
_VIKING_URI_RE = re.compile(r"viking://[^\s)\"'<>]+")

_OV_SCALAR_META_KEYS: tuple[str, ...] = (
    "memory_type",
    "topic",
    "user",
    "peer_id",
    "experience_name",
    "case_name",
    "trajectory_name",
    "status",
    "version",
    "source_extraction_id",
    "source_archive_uri",
)

_RELATED_RELATION_HINTS: frozenset[str] = frozenset({"related", "links.related", "see_also", "seealso"})
_DERIVED_RELATION_HINTS: frozenset[str] = frozenset(
    {
        "derived_from",
        "source",
        "previousversion",
        "links.previousversion",
        "extends",
        "supersedes",
        "superseded_by",
    }
)


class MarkdownLoader(yaml.SafeLoader):
    """YAML SafeLoader that keeps ISO date/timestamp scalars as exact strings."""


MarkdownLoader.yaml_implicit_resolvers = {
    first: [(tag, pattern) for tag, pattern in resolvers if tag != "tag:yaml.org,2002:timestamp"]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


@dataclass(frozen=True)
class MarkdownLinkRef:
    """Link target extracted from YAML frontmatter (wikilink or explicit viking:// URI)."""

    relation: str
    target: str
    alias: str | None = None
    link_type: str = "references"
    raw: str = ""
    target_scheme: str | None = None


@dataclass(frozen=True)
class OvLinkRef:
    """Explicit link extracted from OpenViking `MEMORY_FIELDS` (`links` / `source_archive_uri`)."""

    from_uri: str
    to_uri: str
    link_type: str
    ov_link_type: str
    weight: float | None = None
    match_text: str | None = None
    description: str | None = None
    created_at: str | None = None


@dataclass(frozen=True)
class ScannedMarkdownNode:
    """One directory or `.md` file discovered during a read-only local/Obsidian scan."""

    path: Path
    rel_path: str
    parent_rel_path: str | None
    name: str
    is_dir: bool
    file_type: str
    file_kind: str | None
    flags: int
    size: int | None
    created_at: datetime | None
    modified_at: datetime | None
    span: Span | None = None
    doc_title: str | None = None
    file_class: str | None = None
    tags: tuple[str, ...] = ()
    frontmatter: dict[str, Any] = field(default_factory=dict)
    frontmatter_error: str | None = None
    wikilinks: tuple[MarkdownLinkRef, ...] = ()
    obsidian_info: dict[str, Any] | None = None


def json_safe(value: Any) -> Any:
    """Normalize YAML-loaded Python values into strictly JSON-serializable structures."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, Mapping):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [json_safe(v) for v in value]
    return str(value)


def parse_markdown_frontmatter(text: str, *, source: str = "<string>") -> dict[str, Any]:
    """Parse optional YAML frontmatter from Markdown text without reading or parsing the body.

    Returns `{}` when the document does not start with a `---` line or has an empty YAML block.
    Raises `ValueError` or `yaml.YAMLError` when frontmatter is unclosed, malformed, or not a mapping.
    """
    if not text:
        return {}
    clean = text.lstrip("\ufeff")
    lines = clean.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return {}
    fm_lines: list[str] = []
    closed = False
    for line in lines[1:]:
        if line.strip() == "---":
            closed = True
            break
        fm_lines.append(line)
    if not closed:
        raise ValueError(f"{source}: YAML frontmatter has no closing ---")
    loaded = yaml.load("".join(fm_lines), Loader=MarkdownLoader)
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ValueError(f"{source}: YAML frontmatter must be a mapping")
    return json_safe(loaded)


def read_markdown_frontmatter_file(path: str | Path) -> dict[str, Any]:
    """Read ONLY the leading YAML frontmatter block from a physical `.md` file (body untouched)."""
    target = Path(path)
    with target.open("r", encoding="utf-8-sig") as stream:
        first = stream.readline()
        if first.strip() != "---":
            return {}
        fm_lines: list[str] = []
        for line in stream:
            if line.strip() == "---":
                break
            fm_lines.append(line)
        else:
            raise ValueError(f"{target}: YAML frontmatter has no closing ---")
    loaded = yaml.load("".join(fm_lines), Loader=MarkdownLoader)
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ValueError(f"{target}: YAML frontmatter must be a mapping")
    return json_safe(loaded)


def parse_ov_memory_fields(text: str) -> dict[str, Any]:
    """Parse the trailing OpenViking `<!-- MEMORY_FIELDS {...} -->` JSON envelope if present."""
    if not text or "MEMORY_FIELDS" not in text:
        return {}
    matches = _MEMORY_FIELDS_RE.findall(text)
    if not matches:
        return {}
    raw_json = matches[-1].strip()
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise ValueError(f"malformed MEMORY_FIELDS JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("MEMORY_FIELDS JSON must be an object")
    return json_safe(parsed)


def parse_ov_tags(raw_tags: Sequence[str] | None) -> tuple[list[str], dict[str, str | list[str]]]:
    """Normalize OpenViking `attrs.tags` (`['epic=meta', 'project=ontology']`) into `(tags, tag_kv)`."""
    tags: list[str] = []
    seen: set[str] = set()
    kv: dict[str, str | list[str]] = {}
    for entry in raw_tags or ():
        if entry is None:
            continue
        s = str(entry).strip()
        if not s:
            continue
        if s not in seen:
            seen.add(s)
            tags.append(s)
        if "=" in s:
            k, v = s.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k and v:
                existing = kv.get(k)
                if existing is None:
                    kv[k] = v
                elif isinstance(existing, list):
                    if v not in existing:
                        existing.append(v)
                elif existing != v:
                    kv[k] = [existing, v]
    return tags, kv


def normalize_tags(raw: Any) -> list[str]:
    """Normalize frontmatter `tags` (YAML list or scalar) into a deduplicated list of strings."""
    if raw is None:
        return []
    items = raw if isinstance(raw, (list, tuple, set)) else [raw]
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if item is None:
            continue
        s = str(item).strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def parse_markdown_time(value: Any, *, tz: ZoneInfo = LOCAL_TZ) -> datetime | None:
    """Parse an ISO date or datetime string using Alex's rule: date-only at midnight, naive in LA tz."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=tz)
        return dt.astimezone(UTC)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=tz).astimezone(UTC)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        try:
            d = date.fromisoformat(text)
            dt = datetime(d.year, d.month, d.day)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(UTC)


def derive_frontmatter_span(
    frontmatter: Mapping[str, Any],
    *,
    tz: ZoneInfo = LOCAL_TZ,
) -> Span | None:
    """Derive a UTC `Span` from frontmatter `created`/`updated` (or single `date` if neither present)."""
    created = parse_markdown_time(frontmatter.get("created"), tz=tz)
    updated = parse_markdown_time(frontmatter.get("updated"), tz=tz)
    if created is not None and updated is not None:
        lo, hi = (created, updated) if created <= updated else (updated, created)
        return Span(lo, hi)
    if created is not None:
        return Span(created, created)
    if updated is not None:
        return Span(updated, updated)
    dt_date = parse_markdown_time(frontmatter.get("date"), tz=tz)
    if dt_date is not None:
        return Span(dt_date, dt_date)
    return None


def derive_markdown_title(frontmatter: Mapping[str, Any], stem: str) -> str:
    """Derive document title from frontmatter `title`, then `name`, then filename stem."""
    title = frontmatter.get("title")
    if title is not None and str(title).strip():
        return str(title).strip()
    name = frontmatter.get("name")
    if name is not None and str(name).strip():
        return str(name).strip()
    return stem


def derive_file_class(frontmatter: Mapping[str, Any]) -> str | None:
    """Extract Obsidian `fileClass` / `class` (including nested `metadata.fileClass`) if present."""
    for key in ("fileClass", "class"):
        val = frontmatter.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    nested_meta = frontmatter.get("metadata")
    if isinstance(nested_meta, Mapping):
        for key in ("fileClass", "class"):
            val = nested_meta.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _relation_to_link_type(relation: str) -> str:
    low = relation.strip().casefold()
    leaf = low.rsplit(".", 1)[-1]
    if low in _RELATED_RELATION_HINTS or leaf in _RELATED_RELATION_HINTS:
        return "related_to"
    if low in _DERIVED_RELATION_HINTS or leaf in _DERIVED_RELATION_HINTS:
        return "derived_from"
    return "references"


def extract_frontmatter_wikilinks(frontmatter: Mapping[str, Any]) -> list[MarkdownLinkRef]:
    """Extract `[[wikilink]]` and `viking://...` references from YAML frontmatter values only."""
    found: list[MarkdownLinkRef] = []
    seen: set[tuple[str, str, str]] = set()

    def _walk(val: Any, path_key: str) -> None:
        if isinstance(val, str):
            ltype = _relation_to_link_type(path_key)
            for match in _WIKILINK_RE.finditer(val):
                inner = match.group(1).strip()
                if not inner:
                    continue
                target_part, _, alias_part = inner.partition("|")
                target_clean = target_part.strip()
                if not target_clean:
                    continue
                alias = alias_part.strip() or None
                key = (path_key, target_clean, ltype)
                if key not in seen:
                    seen.add(key)
                    found.append(
                        MarkdownLinkRef(
                            relation=path_key or "frontmatter",
                            target=target_clean,
                            alias=alias,
                            link_type=ltype,
                            raw=match.group(0),
                            target_scheme=None,
                        )
                    )
            for match in _VIKING_URI_RE.finditer(val):
                uri = match.group(0).rstrip(".,;:")
                key = (path_key, uri, ltype)
                if key not in seen:
                    seen.add(key)
                    found.append(
                        MarkdownLinkRef(
                            relation=path_key or "frontmatter",
                            target=uri,
                            alias=None,
                            link_type=ltype,
                            raw=uri,
                            target_scheme="viking",
                        )
                    )
        elif isinstance(val, Mapping):
            for k, v in val.items():
                ks = str(k)
                _walk(v, f"{path_key}.{ks}" if path_key else ks)
        elif isinstance(val, Sequence) and not isinstance(val, (bytes, bytearray)):
            for item in val:
                _walk(item, path_key)

    _walk(frontmatter, "")
    return found


def extract_ov_links(memory_fields: Mapping[str, Any], *, source_uri: str) -> list[OvLinkRef]:
    """Extract explicit directed links from OpenViking `MEMORY_FIELDS` metadata."""
    out: list[OvLinkRef] = []
    seen: set[tuple[str, str, str]] = set()
    clean_src = source_uri.rstrip("/")

    raw_links = memory_fields.get("links")
    if isinstance(raw_links, list):
        for entry in raw_links:
            if not isinstance(entry, Mapping):
                continue
            from_u = str(entry.get("from_uri") or clean_src).rstrip("/")
            to_u = str(entry.get("to_uri") or "").rstrip("/")
            if not from_u or not to_u or from_u == to_u:
                continue
            raw_type = str(entry.get("link_type") or "related_to").strip().casefold()
            if raw_type == "derived_from":
                ld_type = "derived_from"
            elif raw_type == "related_to":
                ld_type = "related_to"
            else:
                ld_type = "references"
            key = (from_u, to_u, ld_type)
            if key in seen:
                continue
            seen.add(key)
            weight_raw = entry.get("weight")
            weight = float(weight_raw) if isinstance(weight_raw, (int, float)) else None
            out.append(
                OvLinkRef(
                    from_uri=from_u,
                    to_uri=to_u,
                    link_type=ld_type,
                    ov_link_type=raw_type,
                    weight=weight,
                    match_text=str(entry["match_text"]) if entry.get("match_text") is not None else None,
                    description=str(entry["description"]) if entry.get("description") else None,
                    created_at=str(entry["created_at"]) if entry.get("created_at") else None,
                )
            )

    archive_uri = memory_fields.get("source_archive_uri")
    if isinstance(archive_uri, str) and archive_uri.strip().startswith("viking://"):
        to_u = archive_uri.strip().rstrip("/")
        key = (clean_src, to_u, "derived_from")
        if to_u != clean_src and key not in seen:
            seen.add(key)
            out.append(
                OvLinkRef(
                    from_uri=clean_src,
                    to_uri=to_u,
                    link_type="derived_from",
                    ov_link_type="source_archive_uri",
                )
            )

    return out


def resolve_obsidian_wikilink(
    target: str,
    *,
    note_uri_by_rel_ci: Mapping[str, str],
    note_uris_by_stem_ci: Mapping[str, Sequence[str]],
) -> str | None:
    """Resolve an Obsidian wikilink target (`[[Note]]` or `[[Dir/Note#Heading]]`) strictly without guessing."""
    base = target.split("#", 1)[0].split("^", 1)[0].replace("\\", "/").strip().lstrip("/")
    if not base:
        return None
    low = base.casefold()
    if low in note_uri_by_rel_ci:
        return note_uri_by_rel_ci[low]
    if not low.endswith(".md") and f"{low}.md" in note_uri_by_rel_ci:
        return note_uri_by_rel_ci[f"{low}.md"]
    if "/" not in base:
        stem = low[:-3] if low.endswith(".md") else low
        matches = note_uris_by_stem_ci.get(stem) or ()
        if len(matches) == 1:
            return matches[0]
    return None


def build_markdown_ld_meta(
    frontmatter: Mapping[str, Any],
    *,
    base_meta: Mapping[str, Any],
    memory_fields: Mapping[str, Any] | None = None,
    ov_info: Mapping[str, Any] | None = None,
    obsidian_info: Mapping[str, Any] | None = None,
    extra_tags: Sequence[str] = (),
    include_frontmatter_key: bool = True,
) -> dict[str, Any]:
    """Assemble LD 0.4.1 `fs.files.meta` with complete frontmatter + direct top-level query keys.

    - `meta["frontmatter"]` always preserves the exact, complete frontmatter mapping verbatim.
    - Non-reserved frontmatter keys (plus OV `tag_kv` and scalar `memory_fields` identity keys) are
      also surfaced at top level so `/ld/v1/records?filters={"meta.<key>": ...}` works natively.
    - Reserved system keys in `base_meta` (`display_name`, `uri`, `location_uri`, `managed_by`,
      `sources`, `host`) are applied last and can never be overwritten by frontmatter.
    """
    fm_clean = json_safe(dict(frontmatter)) if frontmatter else {}
    meta: dict[str, Any] = {}

    # 1. Surface non-reserved frontmatter keys directly on `meta`
    for k, v in fm_clean.items():
        if k and k not in RESERVED_META_KEYS:
            meta[k] = v

    # 2. Surface OpenViking tag key=value pairs (e.g. epic=meta, project=ontology) if not set by frontmatter
    if ov_info:
        tag_kv = ov_info.get("tag_kv")
        if isinstance(tag_kv, Mapping):
            for k, v in tag_kv.items():
                ks = str(k).strip()
                if ks and ks not in RESERVED_META_KEYS and ks not in meta:
                    meta[ks] = json_safe(v)

    # 3. Surface scalar OpenViking MEMORY_FIELDS identity attributes if not set by frontmatter
    if memory_fields:
        for k in _OV_SCALAR_META_KEYS:
            if k in memory_fields and memory_fields[k] is not None and k not in RESERVED_META_KEYS and k not in meta:
                meta[k] = json_safe(memory_fields[k])

    # 4. Unified deduplicated tags list (frontmatter tags + OV tags / extra tags)
    merged_tags = normalize_tags(fm_clean.get("tags"))
    seen_tags = set(merged_tags)
    for t in extra_tags:
        ts = str(t).strip()
        if ts and ts not in seen_tags:
            seen_tags.add(ts)
            merged_tags.append(ts)
    if merged_tags:
        meta["tags"] = merged_tags

    # 5. Structured envelopes
    if include_frontmatter_key:
        meta["frontmatter"] = fm_clean
    if memory_fields:
        meta["memory_fields"] = json_safe(dict(memory_fields))
    if ov_info:
        meta["ov"] = json_safe(dict(ov_info))
    if obsidian_info:
        meta["obsidian"] = json_safe(dict(obsidian_info))

    # 6. Authoritative LD system keys last
    for k, v in base_meta.items():
        if v is not None:
            meta[k] = json_safe(v)

    return meta


def merge_markdown_meta(prev_meta: Mapping[str, Any], new_meta: Mapping[str, Any]) -> dict[str, Any]:
    """Merge freshly ingested markdown `meta` onto existing LD `meta` without keeping stale frontmatter keys.

    Any key previously projected from `prev_meta["frontmatter"]`, `prev_meta["ov"]["tag_kv"]`, or
    `prev_meta["memory_fields"]` that is absent from `new_meta` is cleanly removed, while manual user
    annotations in `prev_meta` outside those projected keys are preserved.
    """
    projected_prev: set[str] = set()
    prev_fm = prev_meta.get("frontmatter")
    if isinstance(prev_fm, Mapping):
        projected_prev.update(str(k) for k in prev_fm if str(k) not in RESERVED_META_KEYS)
    prev_ov = prev_meta.get("ov")
    if isinstance(prev_ov, Mapping) and isinstance(prev_ov.get("tag_kv"), Mapping):
        projected_prev.update(str(k) for k in prev_ov["tag_kv"] if str(k) not in RESERVED_META_KEYS)
    prev_mf = prev_meta.get("memory_fields")
    if isinstance(prev_mf, Mapping):
        projected_prev.update(k for k in _OV_SCALAR_META_KEYS if k in prev_mf)
    if "tags" in prev_meta and ("tags" in projected_prev or (isinstance(prev_ov, Mapping) and prev_ov.get("tags"))):
        projected_prev.add("tags")

    merged = {k: v for k, v in prev_meta.items() if k not in projected_prev}
    merged.update(new_meta)
    prev_sources = prev_meta.get("sources")
    new_sources = new_meta.get("sources")
    if isinstance(prev_sources, list) or isinstance(new_sources, list):
        merged["sources"] = sorted(
            set([*(prev_sources if isinstance(prev_sources, list) else []), *(new_sources if isinstance(new_sources, list) else [])])
        )
    return merged


def obsidian_open_url(vault: str, rel_path: str) -> str:
    """Build an `obsidian://open?vault=...&file=...` link matching Alex's vault convention."""
    clean_rel = rel_path.replace("\\", "/").strip("/")
    no_ext = clean_rel[:-3] if clean_rel.casefold().endswith(".md") else clean_rel
    return f"obsidian://open?vault={quote(vault, safe='')}&file={quote(no_ext, safe='')}"


def scan_markdown_tree(
    root: str | Path,
    *,
    max_depth: int = 16,
    skip_dirs: Collection[str] = DEFAULT_MARKDOWN_SKIP_DIRS,
    hidden_dirs: Collection[str] = DEFAULT_HIDDEN_DIRS,
    vault_name: str | None = None,
    include_empty_folders: bool = True,
    max_files: int = 0,
) -> list[ScannedMarkdownNode]:
    """Walk a local directory or Obsidian vault strictly read-only, returning folders and `.md` files.

    Parent folders always appear before their children. Malformed YAML frontmatter never crashes
    the scan: it is captured in `frontmatter_error` so the file is still cataloged and surfaced visibly.
    """
    base = Path(root).resolve()
    if not base.is_dir():
        raise FileNotFoundError(f"markdown root directory does not exist: {base}")

    skip_ci = {s.casefold() for s in skip_dirs}
    hidden_ci = {h.casefold() for h in hidden_dirs}
    nodes: list[ScannedMarkdownNode] = []
    md_count = 0

    for dirpath, dirnames, filenames in os.walk(base, topdown=True, followlinks=False):
        cur = Path(dirpath)
        rel = "" if cur == base else cur.relative_to(base).as_posix()
        depth = 0 if not rel else rel.count("/") + 1

        # Filter skipped directories in-place before descending
        dirnames[:] = sorted(
            [
                d
                for d in dirnames
                if d.casefold() not in skip_ci and (max_depth <= 0 or depth < max_depth)
            ],
            key=str.casefold,
        )

        rel_parts = rel.split("/") if rel else []
        in_hidden = any(part.casefold() in hidden_ci for part in rel_parts)
        dir_flags = int(Flags.HIDDEN) if in_hidden else 0

        md_files = sorted([fn for fn in filenames if fn.casefold().endswith(".md")], key=str.casefold)

        if rel and (include_empty_folders or md_files or dirnames):
            st = cur.stat()
            parent_rel = rel.rsplit("/", 1)[0] if "/" in rel else ""
            mtime = datetime.fromtimestamp(st.st_mtime, tz=UTC)
            ctime = datetime.fromtimestamp(st.st_ctime, tz=UTC)
            nodes.append(
                ScannedMarkdownNode(
                    path=cur,
                    rel_path=rel,
                    parent_rel_path=parent_rel,
                    name=cur.name,
                    is_dir=True,
                    file_type="folder",
                    file_kind="obsidian_folder" if vault_name else None,
                    flags=dir_flags,
                    size=None,
                    created_at=ctime,
                    modified_at=mtime,
                    span=Span(min(ctime, mtime), max(ctime, mtime)),
                    obsidian_info=(
                        {"vault": vault_name, "folder_path": rel}
                        if vault_name
                        else None
                    ),
                )
            )

        for fn in md_files:
            if max_files > 0 and md_count >= max_files:
                return nodes
            fp = cur / fn
            file_rel = f"{rel}/{fn}" if rel else fn
            st = fp.stat()
            mtime = datetime.fromtimestamp(st.st_mtime, tz=UTC)
            ctime = datetime.fromtimestamp(st.st_ctime, tz=UTC)
            fm: dict[str, Any] = {}
            fm_err: str | None = None
            try:
                fm = read_markdown_frontmatter_file(fp)
            except (ValueError, yaml.YAMLError, UnicodeDecodeError, OSError) as exc:
                fm_err = str(exc)

            tags = tuple(normalize_tags(fm.get("tags")))
            doc_title = derive_markdown_title(fm, fp.stem)
            file_class = derive_file_class(fm)
            span = derive_frontmatter_span(fm) or Span(min(ctime, mtime), max(ctime, mtime))
            wikilinks = tuple(extract_frontmatter_wikilinks(fm)) if fm else ()

            if vault_name:
                fkind = "obsidian_fileclass" if (file_class or "").casefold() == "fileclass" else "obsidian_note"
                obs_info: dict[str, Any] | None = {
                    "vault": vault_name,
                    "note_path": file_rel,
                    "open_url": obsidian_open_url(vault_name, file_rel),
                }
                if file_class:
                    obs_info["file_class"] = file_class
            else:
                fkind = "markdown"
                obs_info = None

            nodes.append(
                ScannedMarkdownNode(
                    path=fp,
                    rel_path=file_rel,
                    parent_rel_path=rel,
                    name=fn,
                    is_dir=False,
                    file_type="markdown",
                    file_kind=fkind,
                    flags=dir_flags,
                    size=int(st.st_size),
                    created_at=ctime,
                    modified_at=mtime,
                    span=span,
                    doc_title=doc_title,
                    file_class=file_class,
                    tags=tags,
                    frontmatter=fm,
                    frontmatter_error=fm_err,
                    wikilinks=wikilinks,
                    obsidian_info=obs_info,
                )
            )
            md_count += 1

    return nodes
