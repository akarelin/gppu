"""Single-source-of-truth visual presentation & `display_hints` resolver across GPPU & Linked Data.

Every basic list, location, hierarchy, and Level 0 API response resolves its canonical visual
rendering metadata (`display_hints` + additive top-level `display_name`, `icon`, `icon_url`,
`brand`, `subtitle`, `color`) through this module — zero DB roundtrips, zero client-side
icon/brand guessing, and every returned `icon` / `icon_url` maps to a real static SVG served
from `CRAP/ld/web/public/*.svg`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit


# Canonical set of static SVG icons present in `CRAP/ld/web/public/*.svg`.
VALID_ICON_PATHS: frozenset[str] = frozenset({
    "/account.svg",
    "/agent.svg",
    "/archive.svg",
    "/audio.svg",
    "/axis.svg",
    "/bug.svg",
    "/cloud.svg",
    "/code.svg",
    "/concept.svg",
    "/container.svg",
    "/creative.svg",
    "/dataflow.svg",
    "/datasource.svg",
    "/drive.svg",
    "/dropbox.svg",
    "/epic.svg",
    "/file.svg",
    "/folder.svg",
    "/git.svg",
    "/github.svg",
    "/googledrive.svg",
    "/idea.svg",
    "/lake.svg",
    "/lightroom.svg",
    "/machine.svg",
    "/microsoft.svg",
    "/microsoftexchange.svg",
    "/microsoftonedrive.svg",
    "/microsoftsharepoint.svg",
    "/microsoftteams.svg",
    "/network.svg",
    "/obsidian.svg",
    "/onenote.svg",
    "/openviking.svg",
    "/org.svg",
    "/pdf.svg",
    "/person.svg",
    "/photo.svg",
    "/place.svg",
    "/postgresql.svg",
    "/process.svg",
    "/product.svg",
    "/project.svg",
    "/record.svg",
    "/server.svg",
    "/service.svg",
    "/share.svg",
    "/software.svg",
    "/state.svg",
    "/suno.svg",
    "/synology.svg",
    "/system.svg",
    "/task.svg",
    "/timesheet.svg",
    "/video.svg",
})

_TENANT_LABELS: dict[str, str] = {
    "karelin": "Karelin",
    "tulaco": "TulaCo",
    "xsolla": "Xsolla",
}

_WORKSTATION_LABELS: dict[str, str] = {
    "alex-pc": "Alex-PC",
    "alex-laptop": "Alex-Laptop",
    "alex-mac": "Alex-Mac",
    "trix": "trix",
    "five": "five",
    "seven": "seven",
    "iot": "iot",
}

_SERVER_HOSTS: frozenset[str] = frozenset({"trix", "five", "seven", "iot", "s1", "s2", "s3", "s5", "s8", "s9"})

_CATALOG_GROUP_META: dict[str, dict[str, Any]] = {
    "workstation": {
        "display_name": "Workstations",
        "subtitle": "Local hosts & workstation drives",
        "kind_label": "Workstations",
        "icon": "/machine.svg",
        "brand": None,
        "color": "#60a5fa",
        "shape": "hexagon",
    },
    "workstations": {
        "display_name": "Workstations",
        "subtitle": "Local hosts & workstation drives",
        "kind_label": "Workstations",
        "icon": "/machine.svg",
        "brand": None,
        "color": "#60a5fa",
        "shape": "hexagon",
    },
    "server": {
        "display_name": "Servers",
        "subtitle": "NAS, SMB shares, Synology & OpenViking",
        "kind_label": "Servers",
        "icon": "/server.svg",
        "brand": None,
        "color": "#34d399",
        "shape": "hexagon",
    },
    "servers": {
        "display_name": "Servers",
        "subtitle": "NAS, SMB shares, Synology & OpenViking",
        "kind_label": "Servers",
        "icon": "/server.svg",
        "brand": None,
        "color": "#34d399",
        "shape": "hexagon",
    },
    "cloud": {
        "display_name": "Clouds",
        "subtitle": "M365, SharePoint, OneDrive, GitHub, Google Drive, Dropbox",
        "kind_label": "Clouds",
        "icon": "/cloud.svg",
        "brand": None,
        "color": "#a78bfa",
        "shape": "hexagon",
    },
    "clouds": {
        "display_name": "Clouds",
        "subtitle": "M365, SharePoint, OneDrive, GitHub, Google Drive, Dropbox",
        "kind_label": "Clouds",
        "icon": "/cloud.svg",
        "brand": None,
        "color": "#a78bfa",
        "shape": "hexagon",
    },
}

_ENTITY_TYPE_STYLE: dict[str, tuple[str, str, str, str]] = {
    # type -> (icon, color, shape, kind_label)
    "person": ("/person.svg", "#4f6bed", "circle", "Person"),
    "contact": ("/person.svg", "#4f6bed", "circle", "Contact"),
    "org": ("/org.svg", "#1d4ed8", "box", "Organization"),
    "organization": ("/org.svg", "#1d4ed8", "box", "Organization"),
    "place": ("/place.svg", "#b45309", "square", "Place"),
    "glossary_term": ("/concept.svg", "#0f766e", "diamond", "Glossary Term"),
    "concept": ("/concept.svg", "#7c3aed", "diamond", "Concept"),
    "software": ("/software.svg", "#226457", "hexagon", "Software"),
    "product": ("/product.svg", "#d1663f", "hexagon", "Product"),
    "process": ("/process.svg", "#10b981", "triangle", "Process"),
    "creative_work": ("/creative.svg", "#be185d", "star", "Creative Work"),
    "component": ("/software.svg", "#0284c7", "box", "Component"),
    "module": ("/software.svg", "#c2410c", "box", "Module"),
    "feature": ("/software.svg", "#ea580c", "box", "Feature"),
    "agent": ("/agent.svg", "#0d9488", "star", "Agent"),
    "account": ("/account.svg", "#0369a1", "box", "Account"),
    "data_source": ("/datasource.svg", "#0284c7", "box", "Data Source"),
    "capability_group": ("/axis.svg", "#9333ea", "hexagon", "Capability Group"),
    "neverending": ("/creative.svg", "#64748b", "star", "Neverending"),
    "note": ("/creative.svg", "#7c3aed", "square", "Note"),
    "dictionary_entry": ("/concept.svg", "#0f766e", "diamond", "Dictionary Entry"),
    "rule": ("/service.svg", "#6366f1", "box", "Rule"),
    "rule_stat": ("/service.svg", "#64748b", "circle", "Rule Stat"),
    "photo_tag": ("/photo.svg", "#0ea5e9", "circle", "Photo Tag"),
    "voiceprint": ("/audio.svg", "#db2777", "circle", "Voiceprint"),
    "vendor_space": ("/agent.svg", "#0d9488", "box", "Vendor Space"),
    "named_trip": ("/place.svg", "#d97706", "square", "Trip"),
    "recording": ("/audio.svg", "#db2777", "circle", "Recording"),
    "message": ("/microsoftexchange.svg", "#2563eb", "circle", "Message"),
    "thread": ("/microsoftexchange.svg", "#2563eb", "box", "Thread"),
    "session": ("/openviking.svg", "#7c3aed", "star", "Session"),
    "event": ("/timesheet.svg", "#0ea5e9", "circle", "Event"),
}

_WORK_TYPE_STYLE: dict[str, tuple[str, str, str, str]] = {
    "epic": ("/epic.svg", "#4f46e5", "hexagon", "Epic"),
    "project": ("/project.svg", "#0c8599", "box", "Project"),
    "task": ("/task.svg", "#226457", "circle", "Task"),
    "idea": ("/idea.svg", "#d97706", "star", "Idea"),
    "experiment": ("/idea.svg", "#7c3aed", "diamond", "Experiment"),
    "timesheet": ("/timesheet.svg", "#3b82f6", "circle", "Timesheet"),
    "goal": ("/epic.svg", "#4f46e5", "star", "Goal"),
    "axis": ("/axis.svg", "#7c3aed", "hexagon", "Axis"),
    "assignee": ("/person.svg", "#0d9488", "circle", "Assignee"),
    "state_bucket": ("/state.svg", "#64748b", "box", "State"),
}

_SYSTEM_TYPE_STYLE: dict[str, tuple[str, str, str, str]] = {
    "host": ("/server.svg", "#0d9488", "hexagon", "Host"),
    "system": ("/system.svg", "#4f46e5", "hexagon", "System"),
    "service": ("/service.svg", "#0284c7", "diamond", "Service"),
    "database": ("/postgresql.svg", "#336791", "box", "Database"),
    "schema": ("/postgresql.svg", "#336791", "box", "Schema"),
    "container": ("/container.svg", "#2563eb", "box", "Container"),
    "process": ("/process.svg", "#10b981", "triangle", "Process"),
    "dataflow": ("/dataflow.svg", "#0d9488", "diamond", "Dataflow"),
    "network": ("/network.svg", "#6366f1", "hexagon", "Network"),
    "nas_service": ("/synology.svg", "#0d9488", "box", "DSM Package"),
    "storage_share": ("/share.svg", "#7d5ba6", "box", "Storage Share"),
}

_STATUS_BADGE_TONE: dict[str, str] = {
    "active": "green",
    "healthy": "green",
    "running": "green",
    "ok": "green",
    "done": "green",
    "completed": "green",
    "enabled": "green",
    "planned": "blue",
    "scheduled": "blue",
    "new": "amber",
    "pending": "amber",
    "waiting_on": "amber",
    "degraded": "amber",
    "warning": "amber",
    "stale": "amber",
    "paused": "amber",
    "blocked": "red",
    "failed": "red",
    "error": "red",
    "down": "red",
    "unhealthy": "red",
    "critical": "red",
    "archived": "gray",
    "suspended": "gray",
    "disabled": "gray",
    "retired": "gray",
    "deleted": "gray",
    "rejected": "gray",
    "inactive": "gray",
}

_CODE_EXTS: frozenset[str] = frozenset({
    "py", "ts", "tsx", "js", "jsx", "mjs", "cjs", "json", "yaml", "yml", "toml",
    "sql", "sh", "bash", "ps1", "css", "scss", "html", "xml", "go", "rs", "c", "cpp", "h",
})
_IMAGE_EXTS: frozenset[str] = frozenset({
    "jpg", "jpeg", "png", "gif", "webp", "heic", "heif", "dng", "cr2", "cr3", "nef", "arw", "tif", "tiff", "bmp", "svg",
})
_AUDIO_EXTS: frozenset[str] = frozenset({"mp3", "wav", "flac", "m4a", "aac", "ogg", "opus", "wma", "aiff"})
_VIDEO_EXTS: frozenset[str] = frozenset({"mp4", "mov", "mkv", "avi", "webm", "m4v", "mts", "m2ts", "3gp"})
_ARCHIVE_EXTS: frozenset[str] = frozenset({"zip", "tar", "gz", "tgz", "bz2", "xz", "7z", "rar", "zst"})


def _clean_str(val: Any) -> str:
    if val is None:
        return ""
    return str(val).strip()


def _valid_icon(candidate: Any, fallback: str = "/record.svg") -> str:
    s = _clean_str(candidate)
    if s in VALID_ICON_PATHS:
        return s
    return fallback if fallback in VALID_ICON_PATHS else "/record.svg"


def _humanize_slug(raw: str) -> str:
    txt = _clean_str(raw)
    if not txt:
        return ""
    return txt.replace("_", " ").replace("-", " ").strip().title()


def _tone_for_status(status: Any) -> str | None:
    st = _clean_str(status).lower()
    if not st:
        return None
    return _STATUS_BADGE_TONE.get(st, "neutral")


def _extract_scheme(uri: str, explicit_scheme: str = "") -> str:
    if explicit_scheme:
        return explicit_scheme.lower()
    if "://" in uri:
        return uri.split("://", 1)[0].lower()
    return ""


def _human_tenant_name(slug: str) -> str:
    low = slug.strip().lower()
    if low in _TENANT_LABELS:
        return _TENANT_LABELS[low]
    return slug.strip().title() if slug.strip() else ""


def _human_host_label(raw: str) -> str:
    low = raw.strip().lower()
    if low in _WORKSTATION_LABELS:
        return _WORKSTATION_LABELS[low]
    return raw.strip()


def _is_synology_slug(raw: str) -> bool:
    low = raw.strip().lower()
    return len(low) == 2 and low.startswith("s") and low[1].isdigit()


def _format_m365_path_context(uri: str) -> str:
    """Turn `m365://karelin/sharepoint/sites/Archives/People/files/Acquaintances` into a concise location path."""
    if not uri.lower().startswith("m365://"):
        return ""
    parsed = urlsplit(uri)
    tenant = _human_tenant_name(parsed.netloc or "")
    segs = [unquote(s) for s in parsed.path.split("/") if s]
    parts: list[str] = []
    if tenant:
        parts.append(tenant)
    if "personal" in segs:
        idx = segs.index("personal")
        if idx + 1 < len(segs):
            user_seg = segs[idx + 1]
            # alex_karelin_com -> alex@karelin.com (best-effort readable form)
            u_parts = user_seg.split("_")
            if len(u_parts) >= 3:
                parts.append(f"{u_parts[0]}@{'.'.join(u_parts[1:])}")
            else:
                parts.append(user_seg)
    elif "sites" in segs or "teams" in segs:
        key = "sites" if "sites" in segs else "teams"
        idx = segs.index(key)
        site_segs: list[str] = []
        for s in segs[idx + 1 :]:
            if s.lower() == "files":
                break
            site_segs.append(s)
        if site_segs:
            parts.append(" / ".join(site_segs))
    elif len(segs) >= 2 and segs[0].lower() == "sharepoint":
        if segs[1].lower() != "files":
            parts.append(segs[1])
    return " · ".join(p for p in parts if p)


def _join_subtitle(*parts: str | None) -> str:
    out: list[str] = []
    seen: set[str] = set()
    for p in parts:
        txt = _clean_str(p)
        if not txt:
            continue
        low = txt.casefold()
        if low in seen:
            continue
        seen.add(low)
        out.append(txt)
    return " · ".join(out)


def _make_hints(
    *,
    icon: str,
    display_name: str,
    subtitle: str = "",
    kind_label: str = "",
    brand: str | None = None,
    color: str = "#64748b",
    shape: str = "circle",
    badge: str | None = None,
    badge_tone: str | None = None,
    permalink: str | None = None,
    existing_hints: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    safe_icon = _valid_icon(icon)
    hints: dict[str, Any] = dict(existing_hints) if isinstance(existing_hints, Mapping) else {}
    hints["icon"] = safe_icon
    hints["icon_url"] = safe_icon
    hints["brand"] = brand
    hints["display_name"] = _clean_str(display_name) or _clean_str(hints.get("display_name")) or "(untitled)"
    hints["subtitle"] = _clean_str(subtitle) or _clean_str(hints.get("subtitle")) or ""
    hints["kind_label"] = _clean_str(kind_label) or _clean_str(hints.get("kind_label")) or ""
    hints["color"] = _clean_str(color) or _clean_str(hints.get("color")) or "#64748b"
    hints["shape"] = _clean_str(shape) or _clean_str(hints.get("shape")) or "circle"
    hints["badge"] = badge if badge is not None else hints.get("badge")
    hints["badge_tone"] = badge_tone if badge_tone is not None else hints.get("badge_tone")
    if permalink is not None:
        hints["permalink"] = permalink
    elif "permalink" not in hints:
        hints["permalink"] = None
    return hints


def apply_display_hints(
    item: dict[str, Any],
    hints: Mapping[str, Any],
    *,
    overwrite_display_name: bool = False,
    overwrite_subtitle: bool = False,
) -> dict[str, Any]:
    """Attach canonical `display_hints` and additive top-level visual fields onto `item` in place."""
    item["display_hints"] = dict(hints)
    if overwrite_display_name or not _clean_str(item.get("display_name")):
        item["display_name"] = hints["display_name"]
    item["icon"] = hints["icon"]
    item["icon_url"] = hints["icon_url"]
    if "brand" not in item or item.get("brand") is None:
        item["brand"] = hints.get("brand")
    if overwrite_subtitle or not _clean_str(item.get("subtitle")):
        if hints.get("subtitle"):
            item["subtitle"] = hints["subtitle"]
    if "color" not in item or not _clean_str(item.get("color")):
        item["color"] = hints["color"]
    if "kind_label" not in item or not _clean_str(item.get("kind_label")):
        if hints.get("kind_label"):
            item["kind_label"] = hints["kind_label"]
    if "badge" not in item and hints.get("badge") is not None:
        item["badge"] = hints.get("badge")
    if "badge_tone" not in item and hints.get("badge_tone") is not None:
        item["badge_tone"] = hints.get("badge_tone")
    return item


# ---------------------------------------------------------------------------
# 1. File Indexer Catalog Groups, Locations, & Files (`gppu.fs.manager` + `fs.py`)
# ---------------------------------------------------------------------------

def resolve_catalog_group_display(
    group_id_or_cat: str,
    *,
    name: str = "",
    member_count: int | None = None,
    existing_hints: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    key = _clean_str(group_id_or_cat).lower().removeprefix("group:")
    meta = _CATALOG_GROUP_META.get(key) or {
        "display_name": _clean_str(name) or _humanize_slug(key) or "Locations",
        "subtitle": "Storage locations",
        "kind_label": "Location Group",
        "icon": "/folder.svg",
        "brand": None,
        "color": "#64748b",
        "shape": "hexagon",
    }
    sub = meta["subtitle"]
    if member_count is not None and member_count > 0:
        noun = "location" if member_count == 1 else "locations"
        sub = f"{sub} · {member_count} {noun}"
    return _make_hints(
        icon=meta["icon"],
        display_name=_clean_str(name) or meta["display_name"],
        subtitle=sub,
        kind_label=meta["kind_label"],
        brand=meta["brand"],
        color=meta["color"],
        shape=meta["shape"],
        badge=f"{member_count}" if member_count is not None and member_count > 0 else None,
        badge_tone="blue" if key in ("workstation", "workstations") else ("green" if key in ("server", "servers") else "purple"),
        permalink="#fs-locations-v2",
        existing_hints=existing_hints,
    )


def _resolve_sync_brand(synced_to_uri: str, sync_provider: str) -> tuple[str, str, str] | None:
    st = _clean_str(synced_to_uri).lower()
    sp = _clean_str(sync_provider).lower()
    if not st and not sp:
        return None
    if st.startswith("obsidian://") or "obsidian" in sp:
        return ("/obsidian.svg", "Obsidian", "synced → Obsidian")
    if st.startswith("smb://") or "synology" in sp:
        return ("/synology.svg", "Synology Drive", "synced → Synology Drive")
    if st.startswith("dropbox://") or "dropbox" in sp:
        return ("/dropbox.svg", "Dropbox", "synced → Dropbox")
    if st.startswith(("gd://", "gdrive://", "google://")) or "google" in sp:
        return ("/googledrive.svg", "Google Drive", "synced → Google Drive")
    if st.startswith("m365://") or "onedrive" in sp or "sharepoint" in sp:
        if "/personal/" in st or "/onedrive" in st or "onedrive" in sp:
            return ("/microsoftonedrive.svg", "OneDrive", "synced → OneDrive")
        return ("/microsoftsharepoint.svg", "SharePoint", "synced → SharePoint")
    if sp:
        return ("/folder.svg", sync_provider.strip(), f"synced → {sync_provider.strip()}")
    return ("/folder.svg", "Synced", "synced → Remote")


def resolve_location_display(
    item: Mapping[str, Any],
    *,
    humanize_bare_host_slug: bool = True,
    existing_hints: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve canonical visual metadata for any `fs.locations` / FileIndexer location record."""
    data = item.get("data") if isinstance(item.get("data"), Mapping) else {}
    meta = item.get("meta") if isinstance(item.get("meta"), Mapping) else {}

    rec_id = _clean_str(item.get("id") or item.get("record_id") or item.get("uid"))
    rtype = _clean_str(item.get("type") or item.get("node_type") or "location").lower()
    kind = _clean_str(
        item.get("kind")
        or item.get("location_kind")
        or item.get("special_kind")
        or item.get("node_subtype")
    ).lower()
    special = _clean_str(item.get("special_kind")).lower()
    uri = _clean_str(item.get("uri") or item.get("canonical") or meta.get("uri") or data.get("uri"))
    scheme = _extract_scheme(uri, _clean_str(item.get("scheme") or data.get("scheme")))
    host = _clean_str(item.get("host") or item.get("hostname") or meta.get("host") or data.get("host"))
    tenant = _clean_str(item.get("tenant") or data.get("tenant") or data.get("m365_tenant"))
    status = _clean_str(item.get("status") or "active").lower()
    raw_title = _clean_str(
        item.get("display_name")
        or item.get("title")
        or item.get("name")
        or meta.get("display_name")
        or uri
        or rec_id
    )
    synced_to_uri = _clean_str(item.get("synced_to_uri"))
    sync_provider = _clean_str(item.get("sync_provider"))
    if not synced_to_uri and isinstance(item.get("synced_to"), Mapping):
        synced_to_uri = _clean_str(item["synced_to"].get("uri"))
        if not sync_provider:
            sync_provider = _clean_str(item["synced_to"].get("provider"))

    uri_low = uri.lower()
    icon = "/folder.svg"
    brand: str | None = None
    kind_label = _humanize_slug(kind or rtype) or "Location"
    color = "#c98a2b"
    shape = "circle"
    display_name = raw_title
    subtitle_parts: list[str] = []

    if kind == "m365_tenant" or (rtype == "m365_tenant"):
        icon, brand, kind_label, color, shape = "/microsoft.svg", "Microsoft 365", "M365 Tenant", "#0078d4", "hexagon"
        t_label = _human_tenant_name(raw_title or tenant or urlsplit(uri).netloc)
        if t_label and "microsoft" not in t_label.lower() and "m365" not in t_label.lower():
            display_name = f"{t_label} (Microsoft 365)"
        subtitle_parts = ["M365 Tenant", uri]
    elif (
        kind.startswith("m365_onedrive")
        or special == "onedrive"
        or (scheme == "m365" and ("/personal/" in uri_low or "/onedrive" in uri_low))
    ):
        icon, brand, color, shape = "/microsoftonedrive.svg", "OneDrive", "#0364b8", "box"
        kind_label = (
            "OneDrive Personal"
            if kind == "m365_onedrive_personal"
            else ("OneDrive Folder" if kind == "m365_onedrive_folder" else "OneDrive")
        )
        ctx = _format_m365_path_context(uri)
        subtitle_parts = [kind_label, ctx or uri]
    elif kind == "m365_calendar_attachments":
        icon, brand, kind_label, color, shape = "/microsoftexchange.svg", "Microsoft Exchange", "Calendar Attachments", "#0078d4", "box"
        subtitle_parts = [kind_label, uri]
    elif kind.startswith("m365_") or scheme == "m365":
        icon, brand, color, shape = "/microsoftsharepoint.svg", "SharePoint", "#038387", "box"
        kind_label = (
            "SharePoint Library"
            if kind == "m365_sharepoint_drive"
            else ("SharePoint Site" if kind == "m365_site" else "SharePoint")
        )
        ctx = _format_m365_path_context(uri)
        subtitle_parts = [kind_label, ctx or uri]
    elif kind in ("google_drive", "cloudsync_gd") or special == "google_drive" or scheme in ("gd", "gdrive", "google"):
        icon, brand, kind_label, color, shape = "/googledrive.svg", "Google Drive", "Google Drive", "#1a73e8", "box"
        subtitle_parts = [kind_label, host if scheme == "file" else "", uri]
    elif kind in ("dropbox", "cloudsync_dropbox") or special == "dropbox" or scheme == "dropbox":
        icon, brand, kind_label, color, shape = "/dropbox.svg", "Dropbox", "Dropbox", "#0061ff", "box"
        subtitle_parts = [kind_label, uri]
    elif kind == "obsidian_vault" or special == "obsidian" or scheme == "obsidian" or rtype == "obsidian":
        icon, brand, kind_label, color, shape = "/obsidian.svg", "Obsidian", "Obsidian Vault", "#7c3aed", "box"
        subtitle_parts = [kind_label, host if scheme == "file" else "", uri]
    elif kind in ("onenote", "onenote_page") or scheme == "onenote":
        icon, brand, kind_label, color, shape = "/onenote.svg", "OneNote", "OneNote", "#80397b", "box"
        subtitle_parts = [kind_label, uri]
    elif kind == "lightroom_catalog" or scheme == "lrc":
        icon, brand, kind_label, color, shape = "/lightroom.svg", "Lightroom Classic", "Lightroom Classic Catalog", "#31a8ff", "box"
        subtitle_parts = [kind_label, uri]
    elif kind == "suno_account" or scheme == "suno":
        icon, brand, kind_label, color, shape = "/suno.svg", "Suno", "Suno Account", "#f97316", "circle"
        subtitle_parts = [kind_label, uri]
    elif kind.startswith("openviking") or scheme in ("viking", "openviking") or rtype == "openviking":
        icon, brand, kind_label, color, shape = "/openviking.svg", "OpenViking", "OpenViking", "#6741d9", "hexagon"
        subtitle_parts = [kind_label, uri]
    elif scheme == "github" or kind.startswith("github"):
        icon, brand, color, shape = "/github.svg", "GitHub", "#24292e", "box"
        if kind == "github_repo":
            kind_label = "GitHub Repo"
            owner = _clean_str(data.get("owner") or urlsplit(uri).netloc)
            repo_name = _clean_str(data.get("repo") or raw_title)
            if owner and repo_name and "/" not in raw_title and (len(raw_title) <= 2 or raw_title == "_"):
                display_name = f"{owner}/{repo_name}"
        elif kind == "github_org":
            kind_label = "GitHub Org"
        elif kind == "github_account":
            kind_label = "GitHub Account"
        else:
            kind_label = "GitHub"
        subtitle_parts = [kind_label, uri]
    elif kind == "synology_nas" or rtype == "synology_nas" or (scheme == "smb" and rtype == "host"):
        icon, brand, kind_label, color, shape = "/synology.svg", "Synology", "Synology NAS", "#0d9488", "hexagon"
        model = _clean_str(item.get("model") or data.get("model"))
        if humanize_bare_host_slug and _is_synology_slug(raw_title):
            display_name = f"{raw_title.upper()} ({model})" if model else f"{raw_title.upper()} (Synology NAS)"
        subtitle_parts = [f"Synology NAS ({model})" if model else "Synology NAS", uri]
    elif kind.startswith("synology_"):
        icon, brand, color, shape = "/synology.svg", "Synology Drive", "#0d9488", "box"
        kind_label = "Synology Drive Share" if kind == "synology_drive_share" else "Synology Drive Folder"
        subtitle_parts = [kind_label, uri]
    elif kind == "smb_share" or rtype == "share":
        icon, brand, kind_label, color, shape = "/share.svg", "SMB", "SMB Share", "#7d5ba6", "box"
        subtitle_parts = [kind_label, uri]
    elif kind == "smb_folder":
        icon, brand, kind_label, color, shape = "/folder.svg", "SMB", "SMB Folder", "#7d5ba6", "box"
        subtitle_parts = [kind_label, uri]
    elif kind == "host" or rtype == "host" or special == "host":
        is_srv = raw_title.lower() in _SERVER_HOSTS or host.lower() in _SERVER_HOSTS
        icon = "/server.svg" if is_srv else "/machine.svg"
        kind_label = "Server Host" if is_srv else "Workstation"
        color, shape = ("#0d9488" if is_srv else "#3b82f6"), "hexagon"
        if humanize_bare_host_slug:
            display_name = _human_host_label(raw_title)
        subtitle_parts = [kind_label, uri]
    elif kind == "repo" or rtype == "repo":
        is_gh = "github" in uri_low
        icon = "/github.svg" if is_gh else "/git.svg"
        brand = "GitHub" if is_gh else "Git"
        kind_label = "Git Repo"
        color, shape = "#d9480f", "box"
        subtitle_parts = [kind_label, host, uri]
    elif kind in ("drive", "data") or rtype == "drive":
        icon, kind_label, color, shape = "/drive.svg", "Local Drive", "#3b82f6", "box"
        subtitle_parts = [kind_label, host, uri]
    elif kind == "photos":
        icon, kind_label, color, shape = "/photo.svg", "Photo Library", "#0ea5e9", "box"
        subtitle_parts = [kind_label, host, uri]
    elif kind == "sessionfolder":
        icon, brand, kind_label, color, shape = "/openviking.svg", "Sessions", "Session Folder", "#7c3aed", "box"
        subtitle_parts = [kind_label, host, uri]
    else:
        sync_hit = _resolve_sync_brand(synced_to_uri, sync_provider)
        if sync_hit is not None:
            icon, brand, _ = sync_hit
            kind_label = f"{brand} (Synced)"
            color, shape = "#0d9488", "box"
        else:
            icon, kind_label, color, shape = "/folder.svg", _humanize_slug(kind or rtype) or "Folder", "#c98a2b", "box"
        subtitle_parts = [kind_label, host if scheme == "file" else "", uri]

    # Badge / badge_tone
    badge: str | None = None
    badge_tone: str | None = None
    sync_hit = _resolve_sync_brand(synced_to_uri, sync_provider)
    if status and status not in ("active", "ok"):
        badge = status
        badge_tone = _tone_for_status(status)
    elif item.get("is_replica") is True:
        badge = "replica"
        badge_tone = "gray"
    elif sync_hit is not None:
        badge = sync_hit[2]
        badge_tone = "blue"
    elif brand:
        badge = brand
        badge_tone = "neutral"

    permalink = f"#fs-files?record={rec_id}" if rec_id and not rec_id.startswith("group:") else "#fs-locations-v2"
    return _make_hints(
        icon=icon,
        display_name=display_name,
        subtitle=_join_subtitle(*subtitle_parts),
        kind_label=kind_label,
        brand=brand,
        color=color,
        shape=shape,
        badge=badge,
        badge_tone=badge_tone,
        permalink=permalink,
        existing_hints=existing_hints,
    )


def resolve_file_display(
    item: Mapping[str, Any],
    *,
    existing_hints: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve canonical visual metadata for any `fs.files` file, folder, archive, or repo entry."""
    data = item.get("data") if isinstance(item.get("data"), Mapping) else {}
    meta = item.get("meta") if isinstance(item.get("meta"), Mapping) else {}

    rec_id = _clean_str(item.get("id") or item.get("record_id") or item.get("uid"))
    rtype = _clean_str(item.get("type") or item.get("node_type") or "file").lower()
    fkind = _clean_str(item.get("kind") or item.get("node_subtype") or data.get("archive_format")).lower()
    uri = _clean_str(item.get("uri") or meta.get("uri") or data.get("uri"))
    status = _clean_str(item.get("status") or "active").lower()
    title = _clean_str(item.get("display_name") or item.get("title") or item.get("name") or uri or rec_id)
    ext = PurePosixPath(title).suffix.lstrip(".").lower() if title else ""
    is_archive = bool(item.get("is_archive") or data.get("is_archive") or rtype == "archive" or fkind == "archive" or ext in _ARCHIVE_EXTS)
    is_folder = (not is_archive) and bool(
        item.get("is_folder")
        or data.get("is_folder")
        or rtype in ("folder", "repo", "project_folder", "projects", "work", "sessionfolder")
    )

    is_takeout_meta_only = fkind == "takeout_metadata_only" or data.get("missing_media") is True
    if is_takeout_meta_only:
        gt = data.get("google_takeout") if isinstance(data.get("google_takeout"), Mapping) else {}
        target_name = _clean_str(data.get("target_filename"))
        display_name = (
            _clean_str(item.get("display_name") or item.get("title") or item.get("name"))
            or target_name
            or _clean_str(meta.get("display_name"))
            or title
            or "(untitled)"
        )
        ext_source = target_name or display_name
        meta_ext = PurePosixPath(ext_source).suffix.lstrip(".").lower() if ext_source else ""
        icon = "/video.svg" if (rtype == "video" or meta_ext in _VIDEO_EXTS) else "/photo.svg"
        if icon not in VALID_ICON_PATHS:
            icon = "/file.svg"
        capture_raw = _clean_str(data.get("capture_time") or gt.get("photo_taken_time") or gt.get("creation_time"))
        capture_date = capture_raw[:10] if len(capture_raw) >= 10 else capture_raw
        album = _clean_str(gt.get("album_name"))
        if not album and isinstance(meta.get("collections"), list) and meta["collections"]:
            album = _clean_str(meta["collections"][0])
        sub_parts = ["Missing media", "Google Takeout metadata"]
        if capture_date:
            sub_parts.append(f"Taken {capture_date}")
        if album:
            sub_parts.append(f"Album: {album}")
        permalink = f"#fs-files?record={rec_id}" if rec_id else None
        return _make_hints(
            icon=icon,
            display_name=display_name,
            subtitle=" · ".join(sub_parts),
            kind_label="Takeout Metadata (Missing Media)",
            brand="Google Takeout",
            color="#d97706",
            shape="diamond",
            badge="Metadata Only",
            badge_tone="amber",
            permalink=permalink,
            existing_hints=existing_hints,
        )

    brand: str | None = None
    if rtype == "repo" or data.get("is_repo"):
        is_gh = "github" in uri.lower()
        icon, brand, color, shape, kind_label = (
            "/github.svg" if is_gh else "/git.svg",
            "GitHub" if is_gh else "Git",
            "#d9480f",
            "box",
            "Git Repo",
        )
    elif is_archive:
        icon, color, shape, kind_label = "/archive.svg", "#d97706", "hexagon", "Archive"
    elif is_folder:
        icon, color, shape, kind_label = "/folder.svg", "#c98a2b", "box", "Folder"
    elif rtype == "markdown" or ext == "md" or bool(item.get("is_markdown")):
        is_obs = uri.lower().startswith("obsidian://") or fkind == "obsidian_note"
        icon = "/obsidian.svg" if is_obs else "/file.svg"
        brand = "Obsidian" if is_obs else None
        color, shape, kind_label = "#7c3aed", "square", "Obsidian Note" if is_obs else "Markdown"
    elif rtype == "photo" or fkind == "image" or ext in _IMAGE_EXTS:
        icon, color, shape, kind_label = "/photo.svg", "#0ea5e9", "diamond", "Photo" if rtype == "photo" else "Image"
    elif fkind == "pdf" or ext == "pdf":
        icon, color, shape, kind_label = "/pdf.svg", "#dc2626", "square", "PDF"
    elif rtype == "video" or fkind in ("video", "lrc_video") or ext in _VIDEO_EXTS:
        icon, color, shape, kind_label = "/video.svg", "#db2777", "triangle", "Video"
    elif rtype == "audio" or fkind == "audio" or ext in _AUDIO_EXTS:
        icon, color, shape, kind_label = "/audio.svg", "#ec4899", "triangle", "Audio"
    elif rtype == "session":
        icon, brand, color, shape, kind_label = "/openviking.svg", "Sessions", "#7c3aed", "star", "Session"
    elif rtype in ("code", "config") or ext in _CODE_EXTS:
        icon, color, shape, kind_label = "/code.svg", "#10b981", "square", "Code"
    else:
        icon, color, shape, kind_label = "/file.svg", "#64748b", "circle", _humanize_slug(fkind or ext or rtype) or "File"

    badge = status if status and status not in ("active", "ok") else (fkind or (ext.upper() if ext else None))
    badge_tone = _tone_for_status(status) if (status and status not in ("active", "ok")) else ("blue" if is_folder else "neutral")
    sub = _join_subtitle(kind_label, uri or _clean_str(item.get("display_path")))
    permalink = f"#fs-files?record={rec_id}" if rec_id else None
    return _make_hints(
        icon=icon,
        display_name=title,
        subtitle=sub,
        kind_label=kind_label,
        brand=brand,
        color=color,
        shape=shape,
        badge=badge,
        badge_tone=badge_tone,
        permalink=permalink,
        existing_hints=existing_hints,
    )


# ---------------------------------------------------------------------------
# 2. Work Items (`ld.work`, `/pm/work`, work hierarchies)
# ---------------------------------------------------------------------------

def resolve_work_display(
    item: Mapping[str, Any],
    *,
    existing_hints: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    data = item.get("data") if isinstance(item.get("data"), Mapping) else {}
    rec_id = _clean_str(item.get("id") or item.get("record_id"))
    wtype = _clean_str(item.get("type") or item.get("node_type") or "task").lower()
    wkind = _clean_str(item.get("kind") or item.get("node_subtype")).lower()
    wstate = _clean_str(
        item.get("work_state")
        or data.get("state")
        or item.get("status")
        or "active"
    ).lower()
    code = _clean_str(item.get("code") or data.get("code"))
    assignee = _clean_str(item.get("assignee_label") or item.get("assignee") or data.get("assignee"))
    parent_title = _clean_str(item.get("parent_title") or item.get("project_title") or item.get("container_path"))
    title = _clean_str(item.get("display_name") or item.get("title") or code or rec_id)

    icon, color, shape, kind_label = _WORK_TYPE_STYLE.get(wtype, ("/task.svg", "#226457", "circle", _humanize_slug(wtype) or "Work"))
    if wtype == "task":
        if wkind in ("problem", "breakfix", "bug"):
            icon, color, kind_label = "/bug.svg", "#dc2626", f"Task ({_humanize_slug(wkind)})"
        elif wkind in ("idea", "experiment"):
            icon, color, kind_label = "/idea.svg", "#d97706", f"Task ({_humanize_slug(wkind)})"
        elif wkind:
            kind_label = f"Task ({_humanize_slug(wkind)})"
    elif wtype == "assignee":
        if wkind == "agent":
            icon, color, shape, kind_label = "/agent.svg", "#0d9488", "star", "AI Agent"
        else:
            icon, color, shape, kind_label = "/person.svg", "#4f6bed", "circle", "Assignee"
    elif wtype == "state_bucket":
        tone = _tone_for_status(wkind or wstate)
        color_map = {"red": "#dc2626", "blue": "#2563eb", "amber": "#d97706", "green": "#10b981", "gray": "#64748b"}
        color = color_map.get(tone or "", "#64748b")
        kind_label = f"State · {_humanize_slug(wkind or title)}"

    subtitle = _join_subtitle(code, kind_label, parent_title, assignee, wstate if wstate != "active" else "")
    badge = wstate or None
    badge_tone = _tone_for_status(wstate)
    permalink = f"#pm-work?record={rec_id}" if rec_id and wtype in ("epic", "project", "task", "idea", "experiment", "timesheet", "goal") else None
    return _make_hints(
        icon=icon,
        display_name=title,
        subtitle=subtitle,
        kind_label=kind_label,
        brand=None,
        color=_clean_str(item.get("theme_color")) or color,
        shape=shape,
        badge=badge,
        badge_tone=badge_tone,
        permalink=permalink,
        existing_hints=existing_hints,
    )


# ---------------------------------------------------------------------------
# 3. Named Entities & Contacts (`ld.entities`, `/named-entities`, `/contacts`, `/workspace/contacts/by-axis`)
# ---------------------------------------------------------------------------

def resolve_entity_display(
    item: Mapping[str, Any],
    *,
    existing_hints: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    rec_id = _clean_str(item.get("id") or item.get("record_id"))
    etype = _clean_str(item.get("type") or item.get("entity_type") or item.get("node_type") or "entity").lower()
    ekind = _clean_str(item.get("kind") or item.get("node_subtype")).lower()
    status = _clean_str(item.get("status") or "active").lower()
    title = _clean_str(item.get("display_name") or item.get("title") or item.get("name") or rec_id)
    class_label = _clean_str(item.get("class_label"))
    class_color = _clean_str(item.get("class_color"))

    if etype == "class":
        sub_style = _ENTITY_TYPE_STYLE.get(ekind)
        if sub_style:
            icon, color, shape, kind_label = sub_style[0], sub_style[1], "box", f"{sub_style[3]} Class"
        else:
            icon, color, shape, kind_label = "/axis.svg", "#64748b", "box", _humanize_slug(ekind) or "Class"
    elif etype == "axis":
        icon, color, shape, kind_label = "/axis.svg", "#7c3aed", "hexagon", "Axis"
    else:
        icon, color, shape, kind_label = _ENTITY_TYPE_STYLE.get(
            etype,
            ("/record.svg", "#64748b", "circle", _humanize_slug(etype) or "Entity"),
        )
    if class_label:
        kind_label = class_label
    if class_color:
        color = class_color

    axes_raw = item.get("axes")
    axis_str = ""
    if isinstance(axes_raw, Sequence) and not isinstance(axes_raw, (str, bytes)) and axes_raw:
        axis_str = ", ".join(_clean_str(a) for a in axes_raw[:2] if _clean_str(a))
    elif isinstance(axes_raw, str):
        axis_str = axes_raw.strip()

    subtitle = _join_subtitle(
        kind_label,
        _humanize_slug(ekind) if ekind and ekind not in ("level2_ner_candidate", etype) else "",
        axis_str,
        _clean_str(item.get("company_name") or item.get("current_company")),
    )
    badge = status if status and status not in ("active",) else (ekind if ekind and ekind != etype else None)
    badge_tone = _tone_for_status(status) if (status and status != "active") else "neutral"
    permalink = f"#named-entities?record={rec_id}" if rec_id and etype not in ("axis", "class") else None
    return _make_hints(
        icon=icon,
        display_name=title,
        subtitle=subtitle,
        kind_label=kind_label,
        brand=None,
        color=color,
        shape=shape,
        badge=badge,
        badge_tone=badge_tone,
        permalink=permalink,
        existing_hints=existing_hints,
    )


def resolve_contact_display(
    item: Mapping[str, Any],
    *,
    existing_hints: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    rec_id = _clean_str(item.get("id") or item.get("entity_id"))
    title = _clean_str(item.get("display_name") or item.get("entity_title") or item.get("title") or rec_id)
    company = _clean_str(item.get("current_company") or item.get("company_name"))
    emails = item.get("email_addresses")
    primary_email = ""
    if isinstance(emails, Sequence) and not isinstance(emails, (str, bytes)) and emails:
        first_em = emails[0]
        primary_email = _clean_str(first_em.get("address") if isinstance(first_em, Mapping) else first_em)
    axes_raw = item.get("axes")
    axis_str = ""
    if isinstance(axes_raw, Sequence) and not isinstance(axes_raw, (str, bytes)) and axes_raw:
        axis_str = ", ".join(_clean_str(a) for a in axes_raw[:2] if _clean_str(a))
    status = _clean_str(item.get("entity_status") or item.get("status") or "active").lower()

    subtitle = _join_subtitle(company, primary_email, axis_str) or "Contact"
    badge = status if status and status != "active" else (axis_str.split(",")[0].strip() if axis_str else None)
    badge_tone = _tone_for_status(status) if (status and status != "active") else "blue"
    permalink = f"#contacts?record={rec_id}" if rec_id else None
    return _make_hints(
        icon="/person.svg",
        display_name=title,
        subtitle=subtitle,
        kind_label="Person",
        brand=None,
        color="#4f6bed",
        shape="circle",
        badge=badge,
        badge_tone=badge_tone,
        permalink=permalink,
        existing_hints=existing_hints,
    )


# ---------------------------------------------------------------------------
# 4. Systems, Hosts, Processes, & Dataflows (`systems.py`)
# ---------------------------------------------------------------------------

def resolve_system_display(
    item: Mapping[str, Any],
    *,
    default_type: str = "system",
    existing_hints: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    rec_id = _clean_str(item.get("id") or item.get("slug"))
    stype = _clean_str(item.get("type") or default_type).lower()
    skind = _clean_str(item.get("kind") or item.get("system_category")).lower()
    title = _clean_str(item.get("display_name") or item.get("title") or item.get("name") or item.get("slug") or rec_id)
    host = _clean_str(item.get("host"))
    health = _clean_str(item.get("health") or item.get("status") or item.get("lifecycle")).lower()
    title_low = title.lower()

    icon, color, shape, kind_label = _SYSTEM_TYPE_STYLE.get(
        stype,
        ("/system.svg", "#4f46e5", "hexagon", _humanize_slug(stype) or "System"),
    )
    brand: str | None = None
    if "postgres" in title_low or "d26" in title_low or skind in ("database", "database_server", "postgres"):
        icon, brand, color = "/postgresql.svg", "PostgreSQL", "#336791"
    elif "synology" in title_low or "dsm" in skind or _is_synology_slug(title):
        icon, brand, color = "/synology.svg", "Synology", "#0d9488"
    elif "openviking" in title_low:
        icon, brand, color = "/openviking.svg", "OpenViking", "#6741d9"
    elif "obsidian" in title_low:
        icon, brand, color = "/obsidian.svg", "Obsidian", "#7c3aed"
    elif "github" in title_low:
        icon, brand, color = "/github.svg", "GitHub", "#24292e"
    elif "docker" in skind or stype == "container":
        icon, brand, color = "/container.svg", "Docker", "#2563eb"
    elif "dagster" in title_low or "dagster" in skind:
        icon, brand, color = "/process.svg", "Dagster", "#10b981"
    elif stype == "host":
        if title_low in ("alex-pc", "alex-laptop", "alex-mac"):
            icon, kind_label, color = "/machine.svg", "Workstation", "#3b82f6"
        else:
            icon, kind_label, color = "/server.svg", "Server Host", "#0d9488"
    elif skind in ("llm_process", "agent"):
        icon, kind_label, color = "/agent.svg", "LLM Process", "#0d9488"

    subtitle = _join_subtitle(
        _humanize_slug(skind) if skind and skind != stype else kind_label,
        host,
        _clean_str(item.get("canonical_url") or item.get("url")),
    )
    badge = health or None
    badge_tone = _tone_for_status(health)
    permalink = _clean_str(item.get("permalink_path")) or (f"#systems?record={rec_id}" if rec_id else None)
    return _make_hints(
        icon=icon,
        display_name=title,
        subtitle=subtitle,
        kind_label=kind_label,
        brand=brand,
        color=color,
        shape=shape,
        badge=badge,
        badge_tone=badge_tone,
        permalink=permalink,
        existing_hints=existing_hints,
    )


def resolve_dataflow_display(
    item: Mapping[str, Any],
    *,
    existing_hints: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    rec_id = _clean_str(item.get("id") or item.get("job_name"))
    title = _clean_str(item.get("display_name") or item.get("title") or item.get("job_name") or rec_id)
    flow_kind = _clean_str(item.get("flow_kind") or item.get("kind") or "dataflow").lower()
    health = _clean_str(item.get("health") or item.get("status")).lower()
    enabled = item.get("enabled")
    dag_loc = _clean_str(item.get("dagster_location"))
    d26_tbl = _clean_str(item.get("d26_table"))

    brand: str | None = None
    if "dagster" in flow_kind or dag_loc:
        icon, brand, color, shape, kind_label = "/process.svg", "Dagster", "#10b981", "triangle", "Dagster Job"
    elif "llm" in flow_kind:
        icon, brand, color, shape, kind_label = "/agent.svg", "LLM Process", "#7c3aed", "star", "LLM Process"
    elif "file_indexer" in flow_kind or item.get("is_file_indexer"):
        icon, brand, color, shape, kind_label = "/folder.svg", "File Indexer", "#c98a2b", "box", "File Indexer"
    elif "d26_bridge" in flow_kind or item.get("is_d26_bridge"):
        icon, brand, color, shape, kind_label = "/postgresql.svg", "PostgreSQL", "#336791", "diamond", "d26 Bridge"
    else:
        icon, color, shape, kind_label = "/dataflow.svg", "#0d9488", "diamond", _humanize_slug(flow_kind) or "Dataflow"

    subtitle = _join_subtitle(kind_label, dag_loc, d26_tbl)
    badge = health or ("disabled" if enabled is False else ("scheduled" if item.get("is_scheduled") else None))
    badge_tone = _tone_for_status(badge)
    permalink = f"#systems?record={rec_id}" if rec_id else "#systems"
    return _make_hints(
        icon=icon,
        display_name=title,
        subtitle=subtitle,
        kind_label=kind_label,
        brand=brand,
        color=color,
        shape=shape,
        badge=badge,
        badge_tone=badge_tone,
        permalink=permalink,
        existing_hints=existing_hints,
    )


# ---------------------------------------------------------------------------
# 5. Hierarchy Nodes (`hierarchies.py` — ALL `cache.hier_*` views)
# ---------------------------------------------------------------------------

def enrich_hierarchy_node(
    node: dict[str, Any],
    *,
    hierarchy_name: str = "",
) -> dict[str, Any]:
    """Ensure every `/hierarchies/*` node has complete, non-null `display_hints` + top-level visual fields."""
    existing = node.get("display_hints") if isinstance(node.get("display_hints"), Mapping) else {}
    cols = existing.get("columns") if isinstance(existing.get("columns"), Mapping) else {}
    hname = _clean_str(hierarchy_name).lower()
    ntype = _clean_str(node.get("node_type")).lower()
    nsub = _clean_str(node.get("node_subtype")).lower()
    title = _clean_str(node.get("title") or node.get("display_name") or node.get("id"))
    uri = _clean_str(cols.get("uri"))
    status = _clean_str(node.get("status") or cols.get("status") or "active")

    is_fs_hier = hname == "fs_locations" or ntype in (
        "bucket", "synology_nas", "m365_tenant", "m365_site", "m365_sharepoint_drive", "m365_onedrive",
        "m365_onedrive_personal", "m365_onedrive_folder", "m365_sharepoint_folder", "m365_onedrive_service",
        "google_drive", "dropbox", "github", "github_repo", "github_org", "github_account",
        "obsidian_vault", "onenote", "lightroom_catalog", "suno_account", "openviking", "openviking_root",
        "smb_share", "smb_folder", "synology_drive_share", "synology_drive_folder", "location", "drive",
        "site", "share", "folder", "file", "repo", "archive", "markdown", "photo", "code", "config",
    )
    is_work_hier = hname in ("parent_default", "work_axes", "work_by_assignee") or ntype in _WORK_TYPE_STYLE
    is_entity_hier = hname in ("named_entities", "entities_by_axis") or ntype in _ENTITY_TYPE_STYLE or ntype == "class"

    if ntype == "bucket":
        hints = resolve_catalog_group_display(
            nsub or title,
            name=title,
            existing_hints=existing,
        )
    elif is_fs_hier:
        if ntype in ("file", "folder", "repo", "archive", "markdown", "photo", "code", "config", "session", "audio", "video"):
            hints = resolve_file_display(
                {
                    "id": node.get("record_id") or node.get("id"),
                    "type": ntype,
                    "kind": nsub,
                    "title": title,
                    "uri": uri,
                    "status": status,
                },
                existing_hints=existing,
            )
        else:
            hints = resolve_location_display(
                {
                    "id": node.get("record_id") or node.get("id"),
                    "type": ntype,
                    "kind": nsub or ntype,
                    "title": title,
                    "uri": uri,
                    "status": status,
                },
                humanize_bare_host_slug=True,
                existing_hints=existing,
            )
    elif is_work_hier:
        hints = resolve_work_display(
            {
                "id": node.get("record_id") or node.get("id"),
                "type": ntype,
                "kind": nsub,
                "title": title,
                "status": status,
                "work_state": status,
                "assignee": cols.get("assignee"),
                "parent_title": cols.get("parent"),
            },
            existing_hints=existing,
        )
    elif is_entity_hier:
        hints = resolve_entity_display(
            {
                "id": node.get("record_id") or node.get("id"),
                "type": ntype,
                "kind": nsub,
                "title": title,
                "status": status,
                "axes": [cols.get("axis")] if cols.get("axis") else None,
            },
            existing_hints=existing,
        )
    else:
        # Generic / benchmark hierarchy nodes: map cleanly to deterministic non-null static SVGs
        bench_icon = {
            "domain": "/axis.svg",
            "cluster": "/system.svg",
            "group": "/folder.svg",
            "bucket": "/archive.svg",
            "node": "/service.svg",
            "item": "/record.svg",
            "leaf": "/file.svg",
        }.get(ntype, "/record.svg")
        hints = _make_hints(
            icon=_valid_icon(existing.get("icon"), bench_icon),
            display_name=title,
            subtitle=_clean_str(node.get("subtitle")) or _humanize_slug(nsub or ntype),
            kind_label=_humanize_slug(ntype) or "Node",
            brand=None,
            color=_clean_str(existing.get("color")) or "#64748b",
            shape=_clean_str(existing.get("shape")) or "circle",
            badge=existing.get("badge"),
            badge_tone=existing.get("badge_tone") or _tone_for_status(status),
            existing_hints=existing,
        )

    if nsub == "takeout_metadata_only" or (isinstance(node.get("data"), Mapping) and node["data"].get("missing_media") is True):
        hints = resolve_file_display(node, existing_hints=existing)
        apply_display_hints(node, hints, overwrite_display_name=False, overwrite_subtitle=True)
        node["brand"] = hints["brand"]
        node["color"] = hints["color"]
        node["kind_label"] = hints["kind_label"]
        node["badge"] = hints["badge"]
        node["badge_tone"] = hints["badge_tone"]
        return node

    # Preserve existing non-empty MV badge / color / shape / columns / subtitle where richer
    if existing.get("columns") is not None:
        hints["columns"] = dict(existing["columns"])
    if existing.get("layer") is not None:
        hints["layer"] = existing["layer"]
    if existing.get("badge") is not None:
        hints["badge"] = existing["badge"]
    if existing.get("badge_tone") is not None:
        hints["badge_tone"] = existing["badge_tone"]
    if _clean_str(node.get("subtitle")):
        hints["subtitle"] = _clean_str(node["subtitle"])

    apply_display_hints(node, hints, overwrite_display_name=True, overwrite_subtitle=False)
    return node


# ---------------------------------------------------------------------------
# 6. Generic / Level 0 Records, PG Rows, & Gallery (`level0.py` + `ui_templates.py`)
# ---------------------------------------------------------------------------

def resolve_record_display(
    item: Mapping[str, Any],
    *,
    table: str = "",
    existing_hints: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Universal resolver dispatching any LD record, Level 0 row, or `/ui/query` row to its domain style."""
    tbl = _clean_str(table or item.get("table") or item.get("_table") or item.get("fq_table")).lower()
    rtype = _clean_str(item.get("type") or item.get("entity_type")).lower()
    rkind = _clean_str(item.get("kind") or item.get("location_kind") or item.get("special_kind")).lower()

    if rtype == "group" and (_clean_str(item.get("id")).startswith("group:") or item.get("group_id")):
        return resolve_catalog_group_display(
            _clean_str(item.get("group_id") or item.get("id") or rkind),
            name=_clean_str(item.get("display_name") or item.get("name") or item.get("title")),
            member_count=int(item["member_count"]) if isinstance(item.get("member_count"), int) else None,
            existing_hints=existing_hints,
        )

    if tbl.endswith(".locations") or tbl == "fs.locations" or tbl == "fs.locations_view" or item.get("is_location") is True:
        return resolve_location_display(item, existing_hints=existing_hints)
    if rtype == "location" or rkind in (
        "m365_tenant", "m365_site", "m365_sharepoint_drive", "m365_onedrive", "m365_onedrive_personal",
        "m365_onedrive_folder", "m365_sharepoint_folder", "m365_onedrive_service", "synology_nas",
        "synology_drive_share", "synology_drive_folder", "smb_share", "smb_folder", "github_repo",
        "github_org", "github_account", "google_drive", "dropbox", "obsidian_vault", "onenote",
        "lightroom_catalog", "suno_account", "openviking", "openviking_root",
    ):
        return resolve_location_display(item, existing_hints=existing_hints)

    if tbl.startswith("fs.") or rtype in ("file", "folder", "repo", "archive", "markdown", "photo", "video", "audio"):
        return resolve_file_display(item, existing_hints=existing_hints)

    if tbl.endswith(".work") or tbl == "ld.work" or rtype in _WORK_TYPE_STYLE:
        return resolve_work_display(item, existing_hints=existing_hints)

    if rtype == "contact" or tbl.endswith(".contacts") or "contact_owners" in item or "email_addresses" in item:
        return resolve_contact_display(item, existing_hints=existing_hints)

    if rtype == "dataflow" or "flow_kind" in item or "dagster_location" in item:
        return resolve_dataflow_display(item, existing_hints=existing_hints)

    if rtype in _SYSTEM_TYPE_STYLE or "system_category" in item or "canonical_url" in item:
        return resolve_system_display(item, default_type=rtype or "system", existing_hints=existing_hints)

    if tbl.endswith(".entities") or rtype in _ENTITY_TYPE_STYLE:
        return resolve_entity_display(item, existing_hints=existing_hints)

    # Generic fallback (always valid icon + display_name, never None)
    rec_id = _clean_str(item.get("id") or item.get("record_id") or item.get("slug"))
    title = _clean_str(
        item.get("display_name")
        or item.get("title")
        or item.get("name")
        or item.get("subject")
        or item.get("label")
        or item.get("uri")
        or rec_id
        or "(untitled)"
    )
    status = _clean_str(item.get("status"))
    kind_label = _humanize_slug(rkind or rtype or (tbl.split(".", 1)[-1] if tbl else "record")) or "Record"
    subtitle = _join_subtitle(kind_label, tbl, _clean_str(item.get("uri")), status if status and status != "active" else "")
    return _make_hints(
        icon="/record.svg",
        display_name=title,
        subtitle=subtitle,
        kind_label=kind_label,
        brand=None,
        color="#64748b",
        shape="circle",
        badge=status if status and status != "active" else None,
        badge_tone=_tone_for_status(status),
        permalink=f"#landing?record={rec_id}" if rec_id else None,
        existing_hints=existing_hints,
    )


def resolve_pg_row_display(
    columns: Sequence[Mapping[str, Any]],
    row: Sequence[Any],
    *,
    table: str = "",
) -> dict[str, Any]:
    """Compute canonical `display_hints` for one positional Postgres row `(columns, row)` with zero DB calls."""
    obj: dict[str, Any] = {}
    for idx, col in enumerate(columns):
        if idx >= len(row):
            break
        cname = str(col.get("name") if isinstance(col, Mapping) else col)
        val = row[idx]
        if val is not None:
            obj[cname] = val
    # If row already carries a rich `display_hints` JSON object (e.g. querying `cache.hier_*` directly in Level 0!),
    # enrich it via `enrich_hierarchy_node` so even raw SQL on `cache.hier_*` gets real icons.
    if "node_type" in obj and "display_hints" in obj:
        hname = table.split(".", 1)[-1].removeprefix("hier_") if table else ""
        node_copy = dict(obj)
        enrich_hierarchy_node(node_copy, hierarchy_name=hname)
        return dict(node_copy["display_hints"])
    return resolve_record_display(obj, table=table)


def resolve_gallery_item_display(item: Mapping[str, Any]) -> dict[str, Any]:
    """Resolve canonical `display_hints` for a Level 0 Gallery entry."""
    title = _clean_str(item.get("title") or item.get("id"))
    qkind = _clean_str(item.get("query_kind") or item.get("entry_kind") or "query").lower()
    domain = _clean_str(item.get("domain") or item.get("category") or "ld").lower()
    endpoint = _clean_str(item.get("endpoint"))
    table = _clean_str(item.get("table"))

    if qkind in ("pg_view", "pg_matview", "sql"):
        icon, color, shape, kind_label = "/postgresql.svg", "#336791", "box", "Postgres View" if qkind == "pg_view" else ("Postgres Matview" if qkind == "pg_matview" else "SQL Query")
    elif qkind == "graph_links":
        icon, color, shape, kind_label = "/network.svg", "#6366f1", "hexagon", "Graph Query"
    elif qkind == "pivot_aggregate":
        icon, color, shape, kind_label = "/axis.svg", "#7c3aed", "diamond", "Pivot / Aggregate"
    elif "indexer" in endpoint or "fs" in domain or table.startswith("fs."):
        icon, color, shape, kind_label = "/folder.svg", "#c98a2b", "box", "Files API View"
    elif "systems" in domain or "systems" in endpoint:
        icon, color, shape, kind_label = "/system.svg", "#4f46e5", "hexagon", "Systems API View"
    elif "work" in domain or "pm" in endpoint:
        icon, color, shape, kind_label = "/task.svg", "#226457", "circle", "Work API View"
    elif "contact" in endpoint or "people" in domain:
        icon, color, shape, kind_label = "/person.svg", "#4f6bed", "circle", "People API View"
    else:
        icon, color, shape, kind_label = "/service.svg", "#0284c7", "diamond", _humanize_slug(qkind) or "API View"

    subtitle = _join_subtitle(
        _clean_str(item.get("dashboard_title")),
        endpoint or table,
        kind_label,
    )
    return _make_hints(
        icon=icon,
        display_name=title,
        subtitle=subtitle,
        kind_label=kind_label,
        brand="PostgreSQL" if icon == "/postgresql.svg" else None,
        color=color,
        shape=shape,
        badge=qkind or None,
        badge_tone="blue" if qkind == "api_view" else ("purple" if qkind in ("pg_view", "pg_matview") else "neutral"),
        permalink=_clean_str(item.get("dashboard_href")) or None,
    )
