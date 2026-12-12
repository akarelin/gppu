"""Zero-I/O archive content recognition from member path listings alone.

Classifies exports, Takeouts, messaging backups, email archives, LLM sessions,
health/lifelog dumps, location histories, knowledge vaults, and developer/device
backups strictly from archive member paths (never reading member bytes or
unpacking archives).
"""

from __future__ import annotations

import posixpath
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

# Canonical Google Takeout product directories -> (canonical display name, semantic category).
# Keys are normalized lowercase directory names.
GOOGLE_TAKEOUT_PRODUCTS: dict[str, tuple[str, str]] = {
    "access log activity": ("Access Log Activity", "lifelog"),
    "alerts": ("Alerts", "lifelog"),
    "android device configuration service": ("Android Device Configuration Service", "device_backup"),
    "assignments": ("Assignments", "notes"),
    "blogger": ("Blogger", "notes"),
    "bookmarks": ("Bookmarks", "browser"),
    "calendar": ("Calendar", "calendar"),
    "chrome": ("Chrome", "browser"),
    "cloud print": ("Cloud Print", "other"),
    "colab notebooks": ("Colab Notebooks", "code"),
    "contacts": ("Contacts", "contacts"),
    "discover": ("Discover", "lifelog"),
    "drive": ("Drive", "notes"),
    "fit": ("Fit", "health"),
    "g suite marketplace": ("G Suite Marketplace", "workspace"),
    "gemini": ("Gemini", "llm_sessions"),
    "gemini apps": ("Gemini Apps", "llm_sessions"),
    "google account": ("Google Account", "other"),
    "google ai studio": ("Google AI Studio", "llm_sessions"),
    "google business profile": ("Google Business Profile", "workspace"),
    "google calendar": ("Google Calendar", "calendar"),
    "google chat": ("Google Chat", "messages"),
    "google cloud": ("Google Cloud", "other"),
    "google contacts": ("Google Contacts", "contacts"),
    "google drive": ("Google Drive", "notes"),
    "google earth": ("Google Earth", "location"),
    "google fi wireless": ("Google Fi Wireless", "messages"),
    "google finance": ("Google Finance", "finance"),
    "google fit": ("Google Fit", "health"),
    "google keep": ("Google Keep", "notes"),
    "google meet": ("Google Meet", "messages"),
    "google my business": ("Google My Business", "workspace"),
    "google pay": ("Google Pay", "finance"),
    "google photos": ("Google Photos", "media"),
    "google play books": ("Google Play Books", "media"),
    "google play games services": ("Google Play Games Services", "media"),
    "google play movies & tv": ("Google Play Movies & TV", "media"),
    "google play movies _ tv": ("Google Play Movies & TV", "media"),
    "google play music": ("Google Play Music", "media"),
    "google play store": ("Google Play Store", "other"),
    "google shopping": ("Google Shopping", "finance"),
    "google store": ("Google Store", "finance"),
    "google voice": ("Google Voice", "messages"),
    "google wallet": ("Google Wallet", "finance"),
    "google workspace marketplace": ("Google Workspace Marketplace", "workspace"),
    "groups": ("Groups", "messages"),
    "hangouts": ("Hangouts", "messages"),
    "home app": ("Home App", "lifelog"),
    "keep": ("Keep", "notes"),
    "location history": ("Location History", "location"),
    "location history (timeline)": ("Location History (Timeline)", "location"),
    "mail": ("Mail", "email"),
    "maps": ("Maps", "location"),
    "maps (your places)": ("Maps (your places)", "location"),
    "messages": ("Messages", "messages"),
    "my activity": ("My Activity", "lifelog"),
    "nest": ("Nest", "lifelog"),
    "news": ("News", "lifelog"),
    "notebooklm": ("NotebookLM", "notes"),
    "profile": ("Profile", "other"),
    "recorder": ("Recorder", "media"),
    "saved": ("Saved", "location"),
    "search contributions": ("Search Contributions", "lifelog"),
    "search notifications": ("Search Notifications", "lifelog"),
    "street view": ("Street View", "location"),
    "tasks": ("Tasks", "lifelog"),
    "timeline": ("Timeline", "location"),
    "voice": ("Voice", "messages"),
    "workspace studio": ("Workspace Studio", "workspace"),
    "youtube": ("YouTube", "media"),
    "youtube and youtube music": ("YouTube and YouTube Music", "media"),
}

# Google-specific Takeout product directories that unambiguously distinguish flattened
# Google Takeouts (archived without a `Takeout/` wrapper folder) from generic archives.
GOOGLE_DISTINCTIVE_PRODUCTS: frozenset[str] = frozenset({
    "access log activity",
    "android device configuration service",
    "cloud print",
    "colab notebooks",
    "g suite marketplace",
    "google account",
    "google ai studio",
    "google business profile",
    "google chat",
    "google earth",
    "google fi wireless",
    "google finance",
    "google fit",
    "google meet",
    "google my business",
    "google pay",
    "google photos",
    "google play books",
    "google play games services",
    "google play movies & tv",
    "google play movies _ tv",
    "google play music",
    "google play store",
    "google shopping",
    "google store",
    "google voice",
    "google wallet",
    "google workspace marketplace",
    "hangouts",
    "home app",
    "location history",
    "location history (timeline)",
    "maps (your places)",
    "my activity",
    "nest",
    "notebooklm",
    "search contributions",
    "search notifications",
    "workspace studio",
    "youtube and youtube music",
})

FACEBOOK_MODERN_DIRS: frozenset[str] = frozenset({
    "ads_information",
    "apps_and_websites_off_of_facebook",
    "connections",
    "logged_information",
    "personal_information",
    "preferences",
    "security_and_login_information",
    "your_activity_across_facebook",
    "your_facebook_activity",
})

FACEBOOK_MID_ERA_DIRS: frozenset[str] = frozenset({
    "about_you",
    "ads",
    "ads_and_businesses",
    "apps",
    "apps_and_websites",
    "calls_and_messages",
    "comments",
    "events",
    "following_and_followers",
    "friends",
    "groups",
    "likes_and_reactions",
    "messages",
    "other_activity",
    "pages",
    "payment_history",
    "photos",
    "photos_and_videos",
    "posts",
    "profile_information",
    "saved_items_and_collections",
    "search_history",
    "security_and_login_information",
})

FACEBOOK_MID_ERA_DISTINCTIVE: frozenset[str] = frozenset({
    "about_you",
    "ads_and_businesses",
    "apps_and_websites",
    "calls_and_messages",
    "following_and_followers",
    "likes_and_reactions",
    "photos_and_videos",
    "profile_information",
    "saved_items_and_collections",
    "security_and_login_information",
})

FACEBOOK_LEGACY_HTMLS: frozenset[str] = frozenset({
    "ads.htm",
    "apps.htm",
    "contact_info.htm",
    "events.htm",
    "friends.htm",
    "messages.htm",
    "photos.htm",
    "places.htm",
    "security.htm",
    "timeline.htm",
    "videos.htm",
})

MOVES_NESTED_ZIPS: frozenset[str] = frozenset({
    "csv.zip",
    "geojson.zip",
    "georss.zip",
    "gpx.zip",
    "ical.zip",
    "json.zip",
    "kml.zip",
    "kml_ge.zip",
})

CHATGPT_COMPANIONS: frozenset[str] = frozenset({
    "chat.html",
    "codex.json",
    "conversation_asset_file_names.json",
    "message_feedback.json",
    "model_comparisons.json",
    "shared_conversations.json",
    "sora.json",
    "user.json",
})

CLAUDE_COMPANIONS: frozenset[str] = frozenset({
    "account.json",
    "login_history.json",
    "memories.json",
    "projects.json",
    "users.json",
})

SKYPE_AUX_FILES: frozenset[str] = frozenset({
    "bistats.db",
    "config.xml",
    "dc.db",
    "eascache.db",
    "keyval.db",
    "msn.db",
    "relays.db",
    "statistics.db",
})

LINKEDIN_CSVS: frozenset[str] = frozenset({
    "connections.csv",
    "education.csv",
    "endorsement_received_info.csv",
    "invitations.csv",
    "messages.csv",
    "positions.csv",
    "profile.csv",
    "recommendations_received.csv",
    "shares.csv",
})

GPS_TRACK_EXTS: frozenset[str] = frozenset({
    ".fit",
    ".gps",
    ".gpx",
    ".gsr",
    ".kml",
    ".kmz",
    ".nmea",
    ".tcx",
})

BINARY_EXTS: frozenset[str] = frozenset({
    ".app",
    ".deb",
    ".dll",
    ".dmg",
    ".dylib",
    ".exe",
    ".msi",
    ".pkg",
    ".rpm",
    ".so",
})

_CONVERSATIONS_SHARD_RE = re.compile(r"^conversations-\d+\.json$", re.I)
_CONVERSATIONS_ANY_RE = re.compile(r"^conversations(?:-\d+)?\.json$", re.I)
_UUID_JSON_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.json$", re.I)
_UUID_JSONL_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.jsonl$", re.I)
_E164_THREAD_RE = re.compile(
    r"^\+\d{7,15}(?:,\s*\+\d{7,15})*(?:\s*\([^)]+\))?\.(?:html|htm|txt)$",
    re.I,
)
_TG_PRESERVE_RE = re.compile(r"^(\d{6,15})_(.+)\.(db|html)$", re.I)
_TG_DOWNLOAD_RE = re.compile(r"^download_\d{9,}(?:_\d+)?(?:\.[a-z0-9]{1,6})?$", re.I)
_SKYPE_LOG_HTML_RE = re.compile(r"\.skypelog(?:\s*\(\d+\))?\.html?$", re.I)
_FB_THREAD_DIR_RE = re.compile(r"^[a-z0-9._-]+_[0-9a-f]{10}$", re.I)
_OPENAI_PRIVACY_ZIP_RE = re.compile(r"^conversations__[0-9a-f]+-chatgpt-.*\.zip$", re.I)
_MANUS_TASK_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_[a-z0-9][a-z0-9_-]*$", re.I)
_TG_TDATA_FILES: frozenset[str] = frozenset({
    "key_data",
    "key_datas",
    "settings0",
    "settings1",
    "shortcuts-default.json",
    "usertag",
})
_WA_MEDIA_RE = re.compile(
    r"^(?:\d{8}-(?:PHOTO|VIDEO|AUDIO|PTT|DOC)-\d{4}-\d{2}-\d{2}-|(?:IMG|VID|AUD|PTT)-\d{8}-WA\d+)",
    re.I,
)
_WHATSAPP_CHAT_TXT_RE = re.compile(r"^(?:_chat\.txt|whatsapp chat.*\.txt|chat de whatsapp.*\.txt)$", re.I)
_AUTOMATIC_TRIPS_RE = re.compile(r"^automatic-trips-.*\.csv$", re.I)
_RESCUETIME_CSV_RE = re.compile(r"^(?:portable_user_history-.*|rescuetime.*)\.csv$", re.I)
_TICKTICK_CSV_RE = re.compile(r"^ticktick-backup-.*\.csv$", re.I)
_TICKTICK_DB_RE = re.compile(r"^tick[_ ]?tick.*\.db$", re.I)
_OURA_FILE_RE = re.compile(r"^oura[-_].*\.(?:json|csv)$", re.I)
_AUTOSLEEP_CSV_RE = re.compile(r"^autosleep.*\.csv$", re.I)
_ZEO_DAT_RE = re.compile(r"zeo.*\.dat$", re.I)
_ECG_CSV_RE = re.compile(r"^ecg_\d{4}-\d{2}-\d{2}.*\.csv$", re.I)
_APPLE_HEALTH_EXPORT_XML_RE = re.compile(r"^(?:\d{6}\s+)?export(?:_cda)?\.xml$", re.I)
_WORKOUT_ROUTE_GPX_RE = re.compile(r"^route_\d{4}-\d{2}-\d{2}.*\.gpx$", re.I)
_NOTION_HEX_RE = re.compile(r"\s[0-9a-f]{32}\.(?:md|html|csv)$", re.I)
_CLAUDE_HOST_DIR_RE = re.compile(r"^claude-[a-z0-9._-]+$", re.I)
_CODEX_HOST_DIR_RE = re.compile(r"^codex-[a-z0-9._-]+$", re.I)
_ROLLOUT_JSONL_RE = re.compile(r"^rollout-.*\.jsonl$", re.I)
_HERMES_SESSION_RE = re.compile(r"^session_[0-9a-z_-]+\.json$", re.I)
_SLACK_INDEX_RE = re.compile(r"^slack_(?:workspace|user)_index_.*\.json$", re.I)
_SPOTIFY_STREAM_RE = re.compile(r"^(?:streaming[_ ]?history.*|endsong_\d+)\.json$", re.I)
_NOZBE_EXPORT_RE = re.compile(r"^nozbe_export.*\.(?:txt|json|csv)$", re.I)
_FIREFOX_BOOKMARKS_RE = re.compile(r"^bookmarks-\d{4}-\d{2}-\d{2}.*\.jsonlz4$", re.I)

DATASET_PRIORITY: dict[str, int] = {
    "google_takeout": 100,
    "facebook_export": 96,
    "instagram_export": 95,
    "twitter_export": 94,
    "linkedin_export": 93,
    "discord_export": 92,
    "chatgpt_export": 91,
    "claude_export": 90,
    "manus_export": 89,
    "apple_health_export": 88,
    "whatsapp_export": 87,
    "telegram_export": 86,
    "imessage_export": 85,
    "skype_export": 84,
    "slack_export": 83,
    "signal_export": 82,
    "llm_sessions": 80,
    "email_archive": 78,
    "moves_export": 76,
    "google_location_history": 75,
    "oura_export": 74,
    "autosleep_export": 73,
    "gyroscope_export": 72,
    "zeo_sleep_export": 71,
    "rescuetime_export": 70,
    "ticktick_backup": 69,
    "automatic_car_trips": 68,
    "evernote_export": 67,
    "onenote_notebook": 66,
    "obsidian_vault": 65,
    "notion_export": 64,
    "confluence_export": 63,
    "spotify_export": 62,
    "amazon_export": 61,
    "netflix_export": 60,
    "gps_tracks": 58,
    "lifelog_notes": 56,
    "contacts_export": 54,
    "calendar_export": 53,
    "iphone_backup": 52,
    "browser_profile": 50,
    "electron_app_data": 49,
    "gitlab_project_export": 48,
    "dicom_medical": 46,
    "git_repository": 44,
    "game_data": 30,
    "software_distribution": 10,
}


@dataclass(frozen=True)
class RecognizedDataset:
    """One recognized export, backup, or dataset found inside an archive listing."""

    kind: str
    category: str
    label: str
    confidence: str
    products: tuple[str, ...] = ()
    signals: tuple[str, ...] = ()
    member_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "kind": self.kind,
            "category": self.category,
            "label": self.label,
            "confidence": self.confidence,
            "member_count": self.member_count,
        }
        if self.products:
            payload["products"] = list(self.products)
        if self.signals:
            payload["signals"] = list(self.signals)
        return payload


@dataclass(frozen=True)
class ArchiveRecognition:
    """Listing-only content recognition result for an archive (zero byte reads)."""

    primary_kind: str | None = None
    primary_category: str | None = None
    summary: str = ""
    datasets: tuple[RecognizedDataset, ...] = ()
    categories: tuple[str, ...] = ()
    takeout_products: tuple[str, ...] = ()
    top_extensions: tuple[tuple[str, int], ...] = ()
    files_analyzed: int = 0
    folders_analyzed: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "primary_kind": self.primary_kind,
            "primary_category": self.primary_category,
            "summary": self.summary,
            "datasets": [d.to_dict() for d in self.datasets],
            "categories": list(self.categories),
            "takeout_products": list(self.takeout_products),
            "top_extensions": [{"ext": ext, "count": cnt} for ext, cnt in self.top_extensions],
            "files_analyzed": self.files_analyzed,
            "folders_analyzed": self.folders_analyzed,
        }


def _norm_path(raw: str) -> str:
    text = str(raw or "").replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    return text.lstrip("/").rstrip("/")


def _ext_of(base_low: str) -> str:
    if base_low.endswith(".tar.gz"):
        return ".tar.gz"
    if base_low.endswith(".tar.bz2"):
        return ".tar.bz2"
    if base_low.endswith(".tar.xz"):
        return ".tar.xz"
    _, dot, tail = base_low.rpartition(".")
    if not dot or not tail or len(tail) > 12:
        return ""
    return "." + tail


def _sample(items: Sequence[str], limit: int = 6) -> tuple[str, ...]:
    seen: list[str] = []
    seen_set: set[str] = set()
    for item in items:
        if item and item not in seen_set:
            seen_set.add(item)
            seen.append(item)
            if len(seen) >= limit:
                break
    return tuple(seen)


def _format_summary(datasets: Sequence[RecognizedDataset], top_exts: Sequence[tuple[str, int]], files_count: int) -> str:
    if not datasets:
        if files_count == 0:
            return "Empty archive"
        if top_exts:
            ext_str = ", ".join(f"{ext} ({cnt})" for ext, cnt in top_exts[:3])
            return f"Unrecognized archive ({files_count} files: {ext_str})"
        return f"Unrecognized archive ({files_count} files)"

    parts: list[str] = []
    for ds in datasets[:4]:
        if ds.products:
            if len(ds.products) <= 5:
                prod_text = ", ".join(ds.products)
            else:
                prod_text = f"{len(ds.products)} products: " + ", ".join(ds.products[:5]) + ", ..."
            parts.append(f"{ds.label} ({prod_text})")
        else:
            parts.append(ds.label)
    if len(datasets) > 4:
        parts.append(f"+{len(datasets) - 4} more")
    return " + ".join(parts)


def recognize_archive_listing(
    member_paths: Iterable[str],
    *,
    archive_name: str = "",
    dir_paths: Iterable[str] | None = None,
) -> ArchiveRecognition:
    """Recognize an archive's contents strictly from its member path listing (zero byte reads).

    Parameters
    ----------
    member_paths:
        Relative POSIX paths of file members (directories may also be passed with trailing `/`
        or separately in `dir_paths`).
    archive_name:
        Optional archive filename; never sufficient on its own to assert a dataset without
        corroborating member listing structure.
    dir_paths:
        Optional explicit directory member paths.
    """
    _ = archive_name  # Retained in signature for callers; classification is member-listing driven.
    files: list[str] = []
    dirs: set[str] = set()

    if dir_paths is not None:
        for dp in dir_paths:
            norm = _norm_path(dp)
            if norm:
                dirs.add(norm)

    for raw in member_paths:
        raw_str = str(raw or "")
        is_explicit_dir = raw_str.endswith("/") or raw_str.endswith("\\")
        norm = _norm_path(raw_str)
        if not norm:
            continue
        if is_explicit_dir:
            dirs.add(norm)
            continue
        if norm in dirs:
            continue
        files.append(norm)
        # Synthesize ancestor directories
        parent = posixpath.dirname(norm)
        while parent:
            if parent in dirs:
                break
            dirs.add(parent)
            parent = posixpath.dirname(parent)

    files_count = len(files)
    folders_count = len(dirs)
    ext_counts: Counter[str] = Counter()

    # Pre-index lightweight listing structures in a single O(N) pass
    top_dirs: dict[str, str] = {}          # lower -> original casing at depth 0
    depth1_dirs: dict[str, dict[str, str]] = {}  # top_low -> {child_low: child_orig}
    all_dir_segs_low: set[str] = set()
    all_file_lows: set[str] = set()
    base_to_paths: dict[str, list[str]] = {}
    ext_to_paths: dict[str, list[str]] = {}

    # Signal buckets
    e164_threads: list[str] = []
    tg_preserve_db: dict[str, str] = {}
    tg_preserve_html: dict[str, str] = {}
    tg_downloads: list[str] = []
    wa_chat_files: list[str] = []
    wa_media_files: list[str] = []
    conv_any: list[str] = []
    conv_shards: list[str] = []
    chatgpt_comp_hits: list[str] = []
    claude_comp_hits: list[str] = []
    claude_uuid_dirs: set[str] = set()
    session_harnesses: dict[str, list[str]] = {}
    ecg_files: list[str] = []
    health_export_xmls: list[str] = []
    workout_routes: list[str] = []
    oura_files: list[str] = []
    autosleep_files: list[str] = []
    zeo_files: list[str] = []
    automatic_files: list[str] = []
    rescuetime_files: list[str] = []
    ticktick_files: list[str] = []
    moves_nested_hits: list[str] = []
    moves_zip_refs: list[str] = []
    slack_index_hits: list[str] = []
    spotify_hits: list[str] = []
    notion_hits: list[str] = []
    lifelog_note_hits: list[str] = []
    firefox_bm_hits: list[str] = []
    imessage_db_hits: list[str] = []
    hdt_hits: list[str] = []
    dicom_hits: list[str] = []
    git_markers: list[str] = []
    git_dir_markers: list[str] = []
    obsidian_dirs: list[str] = []
    obsidian_md_count = 0
    fb_legacy_html_hits: list[str] = []
    fb_legacy_msg_count = 0
    fb_modern_top_hits: set[str] = set()
    fb_mid_era_top_hits: set[str] = set()
    fb_thread_dir_hits: list[str] = []
    fb_stickers_dirs: list[str] = []
    linkedin_csv_hits: list[str] = []
    skype_aux_hits: list[str] = []
    skype_chatsync_count = 0
    skype_log_html_hits: list[str] = []
    tg_tdata_hits: list[str] = []
    openai_privacy_zips: list[str] = []
    manus_conv_hits: list[str] = []
    confluence_hits: list[str] = []
    onenote_toc_hits: list[str] = []
    onenote_section_hits: list[str] = []
    gyroscope_hits: list[str] = []
    location_history_hits: list[str] = []
    browser_chrome_hits: set[str] = set()
    browser_ff_hits: set[str] = set()
    iphone_backup_hits: set[str] = set()
    mac_appledouble_count = 0
    extensionless_exec_count = 0
    binary_file_count = 0

    for d in dirs:
        parts = d.split("/")
        for seg in parts:
            all_dir_segs_low.add(seg.casefold())
        p0_low = parts[0].casefold()
        top_dirs.setdefault(p0_low, parts[0])
        if len(parts) >= 2:
            depth1_dirs.setdefault(p0_low, {}).setdefault(parts[1].casefold(), parts[1])
        if parts[-1].casefold() == ".obsidian":
            obsidian_dirs.append(d)
        if len(parts) <= 2 and parts[-1].casefold() == ".git":
            git_dir_markers.append(d)
        if p0_low in FACEBOOK_MODERN_DIRS:
            fb_modern_top_hits.add(p0_low)
        if p0_low in FACEBOOK_MID_ERA_DIRS:
            fb_mid_era_top_hits.add(p0_low)
        if len(parts) >= 2 and parts[-2].casefold() in ("messages", "photos") and parts[-1].casefold() == "stickers_used":
            fb_stickers_dirs.append(d)
        if len(parts) >= 2 and parts[-2].casefold() == "messages" and _FB_THREAD_DIR_RE.match(parts[-1]):
            fb_thread_dir_hits.append(d)
        if len(parts) >= 2 and parts[-2].casefold() == "tdata" and parts[-1].casefold() == "d877f783d5d3ef8c":
            tg_tdata_hits.append(d)
        if any("hearthstone" in seg.casefold() or seg.casefold() in ("hearthsim", "hdt replays") for seg in parts):
            hdt_hits.append(d)

    for path in files:
        low = path.casefold()
        all_file_lows.add(low)
        parts = path.split("/")
        parts_low = [p.casefold() for p in parts]
        base = parts[-1]
        base_low = parts_low[-1]
        ext = _ext_of(base_low)
        if base_low.startswith("._"):
            mac_appledouble_count += 1
            continue
        if ext:
            ext_counts[ext] += 1
            ext_to_paths.setdefault(ext, []).append(path)
        else:
            extensionless_exec_count += 1
        if ext in BINARY_EXTS:
            binary_file_count += 1

        base_to_paths.setdefault(base_low, []).append(path)
        if ext == ".md":
            obsidian_md_count += 1

        # WhatsApp
        if _WHATSAPP_CHAT_TXT_RE.match(base):
            wa_chat_files.append(path)
        elif _WA_MEDIA_RE.match(base):
            wa_media_files.append(path)

        # iMessage
        if _E164_THREAD_RE.match(base):
            e164_threads.append(path)
        if "imessage" in low and ext == ".db":
            imessage_db_hits.append(path)

        # Telegram preservation pairs (<digits>_<name>.db/.html) & downloads
        m_tgp = _TG_PRESERVE_RE.match(base)
        if m_tgp:
            stem_key = f"{posixpath.dirname(low)}/{m_tgp.group(1)}_{m_tgp.group(2).casefold()}"
            if m_tgp.group(3).casefold() == "db":
                tg_preserve_db[stem_key] = path
            else:
                tg_preserve_html[stem_key] = path
        if _TG_DOWNLOAD_RE.match(base) and (
            (len(parts_low) >= 2 and parts_low[-2] == "downloads")
            or (len(parts_low) >= 3 and "media" in parts_low[:-1])
        ):
            tg_downloads.append(path)
        if "tdata" in parts_low[:-1] and base_low in _TG_TDATA_FILES:
            tg_tdata_hits.append(path)
        if _SKYPE_LOG_HTML_RE.search(base):
            skype_log_html_hits.append(path)
        if _OPENAI_PRIVACY_ZIP_RE.match(base):
            openai_privacy_zips.append(path)
        if base_low == "conversation.md" and len(parts) >= 2 and _MANUS_TASK_DIR_RE.match(parts[-2]):
            manus_conv_hits.append(path)

        # ChatGPT / Claude exports
        if _CONVERSATIONS_ANY_RE.match(base):
            if not any(tok in low for tok in ("slack", "teams", "imessage", "telegram", "facebook", "whatsapp", "discord")):
                conv_any.append(path)
                if _CONVERSATIONS_SHARD_RE.match(base):
                    conv_shards.append(path)
        if base_low in CHATGPT_COMPANIONS:
            chatgpt_comp_hits.append(path)
        if base_low in CLAUDE_COMPANIONS:
            claude_comp_hits.append(path)
        if len(parts_low) >= 2 and parts_low[-2] in ("projects", "design_chats") and _UUID_JSON_RE.match(base):
            claude_uuid_dirs.add(parts_low[-2])
            claude_comp_hits.append(path)

        # LLM coding sessions (including zstd-compressed .jsonl.zst / rotated .jsonl.deleted.*.zst)
        is_jsonl_like = ext == ".jsonl" or (
            ext == ".zst" and ".jsonl" in base_low
        )
        if is_jsonl_like:
            if any(seg in (".claude", "dotclaude") or _CLAUDE_HOST_DIR_RE.match(seg) for seg in parts_low[:-1]):
                session_harnesses.setdefault("cc", []).append(path)
            elif any(seg in (".codex", "dotcodex") or _CODEX_HOST_DIR_RE.match(seg) for seg in parts_low[:-1]) or _ROLLOUT_JSONL_RE.match(base) or base_low.startswith("rollout-"):
                session_harnesses.setdefault("cx", []).append(path)
            elif any(seg in (".openclaw", "openclaw") for seg in parts_low[:-1]):
                session_harnesses.setdefault("openclaw", []).append(path)
            elif any(seg in (".hermes", "hermes") for seg in parts_low[:-1]):
                session_harnesses.setdefault("hermes", []).append(path)
            elif any(seg in ("dotagy", "antigravity", "antigravity-cli") for seg in parts_low[:-1]):
                session_harnesses.setdefault("agy", []).append(path)
            elif "chats" in parts_low[:-1] and base_low.startswith("session-") and ".gemini" in parts_low[:-1]:
                session_harnesses.setdefault("gemini", []).append(path)
            elif (_UUID_JSONL_RE.match(base) or base_low.startswith("agent-")) and any(
                seg in ("projects", "sessions") for seg in parts_low[:-1]
            ):
                session_harnesses.setdefault("cc", []).append(path)
        elif ext == ".json":
            if any(seg in (".hermes", "hermes") for seg in parts_low[:-1]) and (
                _HERMES_SESSION_RE.match(base) or _UUID_JSON_RE.match(base)
            ):
                session_harnesses.setdefault("hermes", []).append(path)
            elif "chats" in parts_low[:-1] and base_low.startswith("session-") and ".gemini" in parts_low[:-1]:
                session_harnesses.setdefault("gemini", []).append(path)
        elif base_low in ("antigravity_state.pbtxt", "jetski_state.pbtxt"):
            session_harnesses.setdefault("agy", []).append(path)

        # Apple HealthKit / Oura / AutoSleep / Gyroscope / Zeo / DICOM
        if _ECG_CSV_RE.match(base):
            ecg_files.append(path)
        if _APPLE_HEALTH_EXPORT_XML_RE.match(base) and (
            "apple_health_export" in parts_low
            or "healthkit" in low
            or "export" in parts_low[:-1]
            or len(parts) <= 2
        ):
            health_export_xmls.append(path)
        if _WORKOUT_ROUTE_GPX_RE.match(base) or "workout-routes" in parts_low[:-1]:
            workout_routes.append(path)
        if _OURA_FILE_RE.match(base):
            oura_files.append(path)
        if _AUTOSLEEP_CSV_RE.match(base):
            autosleep_files.append(path)
        if _ZEO_DAT_RE.search(base):
            zeo_files.append(path)
        if "gyroscope" in parts_low[:-1]:
            gyroscope_hits.append(path)
        if base_low == "dicomdir" or ext == ".dcm":
            dicom_hits.append(path)

        # Moves / Location History / Automatic / RescueTime / TickTick
        if base_low == "about moves data export formats.pdf" or base_low in MOVES_NESTED_ZIPS:
            moves_nested_hits.append(path)
        if "moves_export" in base_low and ext == ".zip":
            moves_zip_refs.append(path)
        if base_low in ("location history.json", "location-history.json", "records.json", "timeline edits.json") or (
            "semantic location history" in parts_low[:-1] and ext == ".json"
        ):
            location_history_hits.append(path)
        if _AUTOMATIC_TRIPS_RE.match(base):
            automatic_files.append(path)
        if _RESCUETIME_CSV_RE.match(base):
            rescuetime_files.append(path)
        if _TICKTICK_CSV_RE.match(base) or _TICKTICK_DB_RE.match(base):
            ticktick_files.append(path)

        # Slack / Confluence / OneNote / Notion / Spotify / LinkedIn / Skype / Facebook legacy / Browser / Git / iPhone
        if _SLACK_INDEX_RE.match(base) or base_low in ("slack_channels.csv", "slack_users.csv", "slack_contacts.db"):
            slack_index_hits.append(path)
        if (
            base_low in ("confluence_pages_index.json", "confluence_export.zip", "exportdescriptor.properties")
            or ("confluence" in base_low and ext in (".zip", ".xml", ".json"))
        ):
            confluence_hits.append(path)
        if base_low.endswith(".onetoc2") or "onenote_recyclebin" in parts_low[:-1]:
            onenote_toc_hits.append(path)
        if ext == ".one":
            onenote_section_hits.append(path)
        if _SPOTIFY_STREAM_RE.match(base):
            spotify_hits.append(path)
        if _NOTION_HEX_RE.search(base):
            notion_hits.append(path)
        if (
            base_low in ("food log.docx", "food log.xlsx", "habits.xlsx", "rtm.xml")
            or _NOZBE_EXPORT_RE.match(base)
        ):
            lifelog_note_hits.append(path)
        if _FIREFOX_BOOKMARKS_RE.match(base):
            firefox_bm_hits.append(path)
            browser_ff_hits.add("bookmarkbackups")
        if base_low in ("places.sqlite", "prefs.js", "addons.json", "addonstartup.json.lz4", "cookies.sqlite"):
            browser_ff_hits.add(base_low)
        if base_low in ("history", "bookmarks", "preferences", "login data", "web data"):
            browser_chrome_hits.add(base_low)
        if base_low in ("manifest.db", "manifest.plist", "info.plist", "status.plist"):
            iphone_backup_hits.add(base_low)
        if len(parts_low) >= 2 and parts_low[-2] == "html" and base_low in FACEBOOK_LEGACY_HTMLS:
            fb_legacy_html_hits.append(path)
        if len(parts_low) == 2 and parts_low[0] == "messages" and base_low.endswith(".html") and base_low[:-5].isdigit():
            fb_legacy_msg_count += 1
        if base_low in LINKEDIN_CSVS:
            linkedin_csv_hits.append(path)
        if base_low in SKYPE_AUX_FILES:
            skype_aux_hits.append(path)
        if "chatsync" in parts_low[:-1] and ext == ".dat":
            skype_chatsync_count += 1
        if len(parts_low) <= 3 and ".git" in parts_low[:-1] and base_low in ("head", "config", "index"):
            git_markers.append(path)
        if "hearthstone" in base_low or ext == ".hdtreplay":
            hdt_hits.append(path)

    datasets: list[RecognizedDataset] = []
    takeout_products: tuple[str, ...] = ()
    takeout_categories: set[str] = set()
    takeout_prefix_lows: set[str] = set()  # prefixes belonging to Takeout (avoid duplicate generic flags)

    # -----------------------------------------------------------------------
    # 1. Google Takeout (wrapped `Takeout/...` OR flattened top-level products)
    # -----------------------------------------------------------------------
    takeout_root_prefix: str | None = None
    takeout_child_map: dict[str, str] = {}
    if "takeout" in top_dirs:
        takeout_root_prefix = "takeout"
        takeout_child_map = depth1_dirs.get("takeout", {})
    else:
        # Check single wrapper folder containing `Takeout/` (e.g., `<name>/Takeout/...`)
        for t_low, children in depth1_dirs.items():
            if "takeout" in children and len(top_dirs) <= 2:
                takeout_root_prefix = f"{t_low}/takeout"
                for d in dirs:
                    d_low = d.casefold()
                    if d_low.startswith(takeout_root_prefix + "/"):
                        rest = d[len(takeout_root_prefix) + 1 :]
                        seg = rest.split("/", 1)[0]
                        takeout_child_map.setdefault(seg.casefold(), seg)
                break

    if takeout_root_prefix is not None:
        has_browser_html = f"{takeout_root_prefix}/archive_browser.html" in all_file_lows
        matched_prods: list[str] = []
        matched_signals: list[str] = []
        for child_low, child_orig in sorted(takeout_child_map.items()):
            if child_low in GOOGLE_TAKEOUT_PRODUCTS:
                canon, cat = GOOGLE_TAKEOUT_PRODUCTS[child_low]
                matched_prods.append(canon)
                takeout_categories.add(cat)
                matched_signals.append(f"{takeout_root_prefix}/{child_orig}")
            else:
                # Unknown/new Google Takeout product under Takeout/
                matched_prods.append(child_orig)
        if has_browser_html:
            matched_signals.insert(0, f"{takeout_root_prefix}/archive_browser.html")
            if not matched_prods:
                matched_prods.append("archive_browser")
        # Also detect depth-2 `Takeout/My Activity/Gemini Apps/` inside My Activity
        gemini_activity_hits = [
            f for f in files
            if f.casefold().startswith(f"{takeout_root_prefix}/my activity/gemini apps/")
        ]
        if gemini_activity_hits:
            matched_prods.append("Gemini Apps")
            takeout_categories.add("llm_sessions")
            matched_signals.append(gemini_activity_hits[0])
        if matched_prods or has_browser_html:
            dedup_prods = tuple(dict.fromkeys(matched_prods))
            takeout_products = dedup_prods
            takeout_prefix_lows.add(takeout_root_prefix + "/")
            t_count = sum(1 for f in files if f.casefold().startswith(takeout_root_prefix + "/"))
            datasets.append(
                RecognizedDataset(
                    kind="google_takeout",
                    category="takeout",
                    label="Google Takeout",
                    confidence="high",
                    products=dedup_prods,
                    signals=_sample(matched_signals),
                    member_count=t_count,
                )
            )
    else:
        # Flattened Google Takeout (no `Takeout/` root, e.g. `260101 takeout (Karelin).rar`)
        matched_top = [k for k in top_dirs if k in GOOGLE_TAKEOUT_PRODUCTS]
        distinctive_top = [k for k in matched_top if k in GOOGLE_DISTINCTIVE_PRODUCTS]
        has_root_browser = "archive_browser.html" in base_to_paths
        if (len(matched_top) >= 3 and (len(distinctive_top) >= 1 or has_root_browser)) or (
            len(distinctive_top) >= 2
        ):
            dedup_prods = tuple(dict.fromkeys(GOOGLE_TAKEOUT_PRODUCTS[k][0] for k in sorted(matched_top)))
            for k in matched_top:
                takeout_categories.add(GOOGLE_TAKEOUT_PRODUCTS[k][1])
                takeout_prefix_lows.add(k + "/")
            takeout_products = dedup_prods
            t_count = sum(1 for f in files if f.split("/", 1)[0].casefold() in matched_top)
            signals = [top_dirs[k] for k in sorted(distinctive_top or matched_top)[:6]]
            datasets.append(
                RecognizedDataset(
                    kind="google_takeout",
                    category="takeout",
                    label="Google Takeout",
                    confidence="high",
                    products=dedup_prods,
                    signals=_sample(signals),
                    member_count=t_count,
                )
            )

    def _outside_takeout(paths: Sequence[str]) -> list[str]:
        if not takeout_prefix_lows:
            return list(paths)
        return [p for p in paths if not any(p.casefold().startswith(pref) for pref in takeout_prefix_lows)]

    # -----------------------------------------------------------------------
    # 2. Facebook & Instagram Exports
    # -----------------------------------------------------------------------
    has_start_here = "start_here.html" in base_to_paths
    if "your_instagram_activity" in top_dirs or "your_instagram_activity" in all_dir_segs_low:
        ig_prods = tuple(sorted(depth1_dirs.get("your_instagram_activity", {}).values()))
        datasets.append(
            RecognizedDataset(
                kind="instagram_export",
                category="social",
                label="Instagram Export",
                confidence="high",
                products=ig_prods[:12],
                signals=_sample(["your_instagram_activity", *(["start_here.html"] if has_start_here else [])]),
                member_count=files_count,
            )
        )
    elif (
        "your_facebook_activity" in top_dirs
        or "your_facebook_activity" in all_dir_segs_low
        or len(fb_modern_top_hits) >= 2
        or (has_start_here and len(fb_modern_top_hits) >= 1)
    ):
        fb_prods_list: list[str] = []
        if "your_facebook_activity" in depth1_dirs:
            fb_prods_list.extend(sorted(depth1_dirs["your_facebook_activity"].values()))
        for k in sorted(fb_modern_top_hits):
            if k != "your_facebook_activity":
                fb_prods_list.append(top_dirs[k])
        fb_sigs = [
            *(["start_here.html"] if has_start_here else []),
            *(["your_facebook_activity"] if "your_facebook_activity" in all_dir_segs_low else []),
            *(top_dirs[k] for k in sorted(fb_modern_top_hits)),
        ]
        datasets.append(
            RecognizedDataset(
                kind="facebook_export",
                category="social",
                label="Facebook Export",
                confidence="high",
                products=tuple(dict.fromkeys(fb_prods_list)),
                signals=_sample(fb_sigs),
                member_count=files_count,
            )
        )
    elif (
        (len(fb_mid_era_top_hits) >= 4 and len(fb_mid_era_top_hits & FACEBOOK_MID_ERA_DISTINCTIVE) >= 2 and ("index.html" in base_to_paths or "index.htm" in base_to_paths))
        or (bool(fb_stickers_dirs) and (bool(fb_thread_dir_hits) or "photos/photos.html" in all_file_lows or "photos/your_posts" in {d.casefold() for d in dirs}))
    ):
        fb_prods = tuple(sorted(top_dirs[k] for k in fb_mid_era_top_hits))
        datasets.append(
            RecognizedDataset(
                kind="facebook_export",
                category="social",
                label="Facebook Export (HTML)",
                confidence="high",
                products=fb_prods,
                signals=_sample([*fb_stickers_dirs[:2], *fb_thread_dir_hits[:2], *(top_dirs[k] for k in sorted(fb_mid_era_top_hits)[:4])]),
                member_count=files_count,
            )
        )
    elif len(fb_legacy_html_hits) >= 3 and ("index.htm" in base_to_paths or "index.html" in base_to_paths or fb_legacy_msg_count >= 5):
        fb_prods = tuple(sorted(posixpath.splitext(posixpath.basename(p))[0] for p in fb_legacy_html_hits))
        datasets.append(
            RecognizedDataset(
                kind="facebook_export",
                category="social",
                label="Facebook Export (Legacy HTML)",
                confidence="high",
                products=fb_prods,
                signals=_sample(["index.htm" if "index.htm" in base_to_paths else "html/messages.htm", *fb_legacy_html_hits]),
                member_count=files_count,
            )
        )

    # -----------------------------------------------------------------------
    # 3. Messaging Exports: WhatsApp, Telegram, iMessage, Skype, Slack, Discord
    # -----------------------------------------------------------------------
    if wa_chat_files:
        wa_signals = [*wa_chat_files[:3], *wa_media_files[:3]]
        datasets.append(
            RecognizedDataset(
                kind="whatsapp_export",
                category="messages",
                label="WhatsApp Chat Export",
                confidence="high",
                products=("chat_with_media",) if wa_media_files or files_count > len(wa_chat_files) else ("chat_text",),
                signals=_sample(wa_signals),
                member_count=len(wa_chat_files) + len(wa_media_files) if len(wa_chat_files) + len(wa_media_files) else files_count,
            )
        )

    # Telegram (4 distinct export formats)
    tg_subformats: list[str] = []
    tg_signals: list[str] = []
    tg_count = 0
    tg_paired = [stem for stem in tg_preserve_db if stem in tg_preserve_html]
    if len(tg_paired) >= 2:
        tg_subformats.append("preservation_db_html")
        tg_signals.extend(tg_preserve_db[s] for s in tg_paired[:2])
        tg_signals.extend(tg_preserve_html[s] for s in tg_paired[:2])
        tg_count += len(tg_preserve_db) + len(tg_preserve_html)
    tg_jsonl_roots = [
        k for k in ("all", "groups", "supergroups", "users")
        if k in depth1_dirs and ({"formatted", "json", "media"} & set(depth1_dirs[k]))
    ]
    tg_single_dump_roots = [
        k for k, sub in depth1_dirs.items()
        if ({"formatted", "json"} <= set(sub))
        or ({"formatted", "media"} <= set(sub) and f"{k}/progress.json" in all_file_lows)
        or ({"json", "media"} <= set(sub) and f"{k}/progress.json" in all_file_lows)
        or ("formatted" in sub and f"{k}/formatted/html" in {d.casefold() for d in dirs})
    ]
    if len(tg_jsonl_roots) >= 2 or tg_single_dump_roots:
        matched_tg_roots = tg_jsonl_roots if len(tg_jsonl_roots) >= 2 else tg_single_dump_roots
        tg_subformats.append("telegram_jsonl_dump")
        tg_signals.extend(f"{k}/{next(iter(depth1_dirs[k]))}" for k in matched_tg_roots[:3])
        tg_count += sum(1 for f in files if f.split("/", 1)[0].casefold() in matched_tg_roots)
    if tg_tdata_hits or ("tdata" in all_dir_segs_low and "telegram.exe" in base_to_paths):
        tg_subformats.append("telegram_desktop_tdata")
        tg_signals.extend(tg_tdata_hits[:3] or base_to_paths.get("telegram.exe", [])[:1])
        tg_count = max(tg_count, sum(1 for f in files if "tdata/" in f.casefold()) or files_count)
    has_tg_desktop_assets = (
        "style.css" in base_to_paths
        and sum(1 for n in ("media_call.png", "media_contact.png", "media_file.png", "back.png") if n in base_to_paths) >= 2
    )
    has_tg_result_json = "result.json" in base_to_paths and bool({"chats", "lists", "photos", "voice_messages", "video_files"} & all_dir_segs_low)
    if has_tg_desktop_assets or has_tg_result_json:
        tg_subformats.append("telegram_desktop_json" if has_tg_result_json else "telegram_desktop_html")
        if has_tg_result_json:
            tg_signals.extend(base_to_paths["result.json"][:2])
        if has_tg_desktop_assets:
            tg_signals.extend(base_to_paths["style.css"][:1])
            for nm in ("media_call.png", "media_contact.png", "media_file.png"):
                if nm in base_to_paths:
                    tg_signals.append(base_to_paths[nm][0])
        tg_count = max(tg_count, files_count)
    if len(tg_downloads) >= 5 and not tg_subformats:
        tg_subformats.append("telegram_downloads")
        tg_signals.extend(tg_downloads[:4])
        tg_count += len(tg_downloads)
    if tg_subformats:
        datasets.append(
            RecognizedDataset(
                kind="telegram_export",
                category="messages",
                label="Telegram Export",
                confidence="high" if tg_subformats != ["telegram_downloads"] else "medium",
                products=tuple(tg_subformats),
                signals=_sample(tg_signals),
                member_count=tg_count,
            )
        )

    # iMessage
    imsg_subformats: list[str] = []
    imsg_signals: list[str] = []
    imsg_count = 0
    if len(e164_threads) >= 3:
        has_html_t = any(p.casefold().endswith((".html", ".htm")) for p in e164_threads)
        has_txt_t = any(p.casefold().endswith(".txt") for p in e164_threads)
        if has_html_t:
            imsg_subformats.append("html_threads")
        if has_txt_t:
            imsg_subformats.append("txt_threads")
        imsg_signals.extend(e164_threads[:4])
        imsg_count += len(e164_threads)
    if imessage_db_hits or (("chat.db" in base_to_paths or "sms.db" in base_to_paths) and ("attachments" in all_dir_segs_low or any("imessage" in d for d in all_dir_segs_low))):
        imsg_subformats.append("sqlite_db")
        imsg_signals.extend(imessage_db_hits[:2] or base_to_paths.get("chat.db", [])[:2] or base_to_paths.get("sms.db", [])[:2])
        imsg_count += len(imessage_db_hits) or 1
    if imsg_subformats:
        datasets.append(
            RecognizedDataset(
                kind="imessage_export",
                category="messages",
                label="iMessage Export",
                confidence="high",
                products=tuple(imsg_subformats),
                signals=_sample(imsg_signals),
                member_count=imsg_count,
            )
        )

    # Skype
    if "main.db" in base_to_paths and (skype_chatsync_count >= 1 or len(skype_aux_hits) >= 2):
        datasets.append(
            RecognizedDataset(
                kind="skype_export",
                category="messages",
                label="Skype Backup",
                confidence="high",
                products=("classic_db", *(["chatsync"] if skype_chatsync_count else [])),
                signals=_sample([*base_to_paths["main.db"][:1], *skype_aux_hits[:3], *(["chatsync/*.dat"] if skype_chatsync_count else [])]),
                member_count=len(skype_aux_hits) + skype_chatsync_count + 1,
            )
        )
    elif skype_log_html_hits:
        datasets.append(
            RecognizedDataset(
                kind="skype_export",
                category="messages",
                label="Skype History Export",
                confidence="high",
                products=("skypelog_html",),
                signals=_sample(skype_log_html_hits),
                member_count=len(skype_log_html_hits),
            )
        )

    # Slack
    has_official_slack = "channels.json" in base_to_paths and "users.json" in base_to_paths
    if has_official_slack or len(slack_index_hits) >= 2 or "slack_contacts.db" in base_to_paths:
        sl_signals = [*(base_to_paths.get("channels.json", [])[:1]), *(base_to_paths.get("users.json", [])[:1]), *slack_index_hits[:4]]
        datasets.append(
            RecognizedDataset(
                kind="slack_export",
                category="messages",
                label="Slack Export",
                confidence="high",
                products=("official_export",) if has_official_slack else ("workspace_dump",),
                signals=_sample(sl_signals),
                member_count=len(slack_index_hits) if slack_index_hits else files_count,
            )
        )

    # Discord
    if "account/user.json" in all_file_lows and "messages/index.json" in all_file_lows:
        datasets.append(
            RecognizedDataset(
                kind="discord_export",
                category="messages",
                label="Discord Data Package",
                confidence="high",
                signals=("account/user.json", "messages/index.json"),
                member_count=files_count,
            )
        )

    # -----------------------------------------------------------------------
    # 4. ChatGPT, Claude.ai, and LLM Coding Agent Sessions
    # -----------------------------------------------------------------------
    if conv_any:
        is_chatgpt = bool(conv_shards) or bool(chatgpt_comp_hits) or "dalle-generations" in all_dir_segs_low
        is_claude = (
            ("memories.json" in base_to_paths or "projects.json" in base_to_paths or bool(claude_uuid_dirs))
            and not is_chatgpt
        )
        if is_chatgpt:
            cg_prods = []
            if conv_shards:
                cg_prods.append(f"{len(conv_shards)} conversation shards")
            if "chat.html" in base_to_paths:
                cg_prods.append("chat.html")
            if "codex.json" in base_to_paths:
                cg_prods.append("codex.json")
            datasets.append(
                RecognizedDataset(
                    kind="chatgpt_export",
                    category="llm_sessions",
                    label="ChatGPT Export",
                    confidence="high",
                    products=tuple(cg_prods),
                    signals=_sample([*conv_any[:2], *chatgpt_comp_hits[:4]]),
                    member_count=files_count,
                )
            )
        elif is_claude:
            cl_prods = ["conversations.json"]
            if "memories.json" in base_to_paths:
                cl_prods.append("memories.json")
            if "projects" in claude_uuid_dirs or "projects.json" in base_to_paths:
                cl_prods.append("projects")
            if "design_chats" in claude_uuid_dirs:
                cl_prods.append("design_chats")
            datasets.append(
                RecognizedDataset(
                    kind="claude_export",
                    category="llm_sessions",
                    label="Claude.ai Export",
                    confidence="high",
                    products=tuple(cl_prods),
                    signals=_sample([*conv_any[:1], *claude_comp_hits[:5]]),
                    member_count=files_count,
                )
            )

    elif openai_privacy_zips:
        cg_prods = ["privacy_portal_bundle", f"{len(openai_privacy_zips)} conversation zips"]
        if "report.html" in base_to_paths:
            cg_prods.append("report.html")
        datasets.append(
            RecognizedDataset(
                kind="chatgpt_export",
                category="llm_sessions",
                label="OpenAI / ChatGPT Export",
                confidence="high",
                products=tuple(cg_prods),
                signals=_sample([*openai_privacy_zips[:3], *(base_to_paths.get("report.html", [])[:1])]),
                member_count=files_count,
            )
        )
    elif "dalle-generations" in all_dir_segs_low:
        datasets.append(
            RecognizedDataset(
                kind="chatgpt_export",
                category="llm_sessions",
                label="ChatGPT Media Export",
                confidence="high",
                products=("media_shard", "dalle-generations"),
                signals=_sample(["dalle-generations", *[d for d in sorted(dirs) if d.startswith("user-")][:2]]),
                member_count=files_count,
            )
        )

    if len(manus_conv_hits) >= 2 or (len(manus_conv_hits) >= 1 and "_index.md" in base_to_paths):
        datasets.append(
            RecognizedDataset(
                kind="manus_export",
                category="llm_sessions",
                label="Manus Agent Export",
                confidence="high",
                products=(f"{len(manus_conv_hits)} tasks",),
                signals=_sample([*(base_to_paths.get("_index.md", [])[:1]), *manus_conv_hits[:4]]),
                member_count=len(manus_conv_hits),
            )
        )

    if session_harnesses:
        sess_total = sum(len(v) for v in session_harnesses.values())
        sess_signals = [p for paths in session_harnesses.values() for p in paths[:2]]
        datasets.append(
            RecognizedDataset(
                kind="llm_sessions",
                category="llm_sessions",
                label="LLM Agent Sessions",
                confidence="high",
                products=tuple(sorted(session_harnesses)),
                signals=_sample(sess_signals),
                member_count=sess_total,
            )
        )

    # -----------------------------------------------------------------------
    # 5. Email Archives (.pst, .ost, .mbox, .eml, .msg)
    # -----------------------------------------------------------------------
    pst_files = _outside_takeout(ext_to_paths.get(".pst", []) + ext_to_paths.get(".ost", []))
    mbox_files = _outside_takeout(ext_to_paths.get(".mbox", []))
    eml_files = _outside_takeout(ext_to_paths.get(".eml", []))
    msg_files = _outside_takeout(ext_to_paths.get(".msg", []))
    email_prods: list[str] = []
    email_signals: list[str] = []
    email_count = 0
    if pst_files:
        email_prods.append(f"{len(pst_files)} pst")
        email_signals.extend(pst_files[:3])
        email_count += len(pst_files)
    if mbox_files:
        email_prods.append(f"{len(mbox_files)} mbox")
        email_signals.extend(mbox_files[:2])
        email_count += len(mbox_files)
    if len(eml_files) >= 3:
        email_prods.append(f"{len(eml_files)} eml")
        email_signals.extend(eml_files[:2])
        email_count += len(eml_files)
    if len(msg_files) >= 3:
        email_prods.append(f"{len(msg_files)} msg")
        email_signals.extend(msg_files[:2])
        email_count += len(msg_files)
    if email_prods:
        datasets.append(
            RecognizedDataset(
                kind="email_archive",
                category="email",
                label="Email Archive",
                confidence="high",
                products=tuple(email_prods),
                signals=_sample(email_signals),
                member_count=email_count,
            )
        )

    # -----------------------------------------------------------------------
    # 6. Health & Quantified-Self Exports
    # -----------------------------------------------------------------------
    has_apple_health = (
        "apple_health_export" in all_dir_segs_low
        or (bool(health_export_xmls) and (bool(ecg_files) or bool(workout_routes) or any("export_cda.xml" in p.casefold() for p in health_export_xmls) or "healthkit" in all_dir_segs_low))
        or len(ecg_files) >= 3
    )
    if has_apple_health:
        ah_prods: list[str] = []
        if health_export_xmls:
            ah_prods.append("export.xml")
        if ecg_files:
            ah_prods.append(f"{len(ecg_files)} ECGs")
        if workout_routes:
            ah_prods.append(f"{len(workout_routes)} workout routes")
        datasets.append(
            RecognizedDataset(
                kind="apple_health_export",
                category="health",
                label="Apple HealthKit Export",
                confidence="high",
                products=tuple(ah_prods),
                signals=_sample([*health_export_xmls[:2], *ecg_files[:2], *workout_routes[:2]]),
                member_count=len(health_export_xmls) + len(ecg_files) + len(workout_routes),
            )
        )

    if oura_files or ("daily_sleep.csv" in base_to_paths and "daily_readiness.csv" in base_to_paths):
        datasets.append(
            RecognizedDataset(
                kind="oura_export",
                category="health",
                label="Oura Ring Export",
                confidence="high",
                signals=_sample(oura_files or [*base_to_paths.get("daily_sleep.csv", [])[:1], *base_to_paths.get("daily_readiness.csv", [])[:1]]),
                member_count=len(oura_files) or 2,
            )
        )

    if autosleep_files:
        datasets.append(
            RecognizedDataset(
                kind="autosleep_export",
                category="health",
                label="AutoSleep Export",
                confidence="high",
                signals=_sample(autosleep_files),
                member_count=len(autosleep_files),
            )
        )

    if gyroscope_hits:
        datasets.append(
            RecognizedDataset(
                kind="gyroscope_export",
                category="health",
                label="Gyroscope Lifelog Export",
                confidence="high",
                signals=_sample(gyroscope_hits),
                member_count=len(gyroscope_hits),
            )
        )

    if zeo_files:
        datasets.append(
            RecognizedDataset(
                kind="zeo_sleep_export",
                category="health",
                label="Zeo Sleep Data",
                confidence="high",
                signals=_sample(zeo_files),
                member_count=len(zeo_files),
            )
        )

    if "dicomdir" in base_to_paths or len(dicom_hits) >= 5:
        datasets.append(
            RecognizedDataset(
                kind="dicom_medical",
                category="health",
                label="DICOM Medical Imaging",
                confidence="high",
                signals=_sample([*base_to_paths.get("dicomdir", [])[:1], *dicom_hits[:4]]),
                member_count=len(dicom_hits),
            )
        )

    # -----------------------------------------------------------------------
    # 7. Location, Moves, GPS, Driving, Productivity & Lifelog Exports
    # -----------------------------------------------------------------------
    if "about moves data export formats.pdf" in base_to_paths or len(moves_nested_hits) >= 4 or moves_zip_refs:
        mv_signals = [*base_to_paths.get("about moves data export formats.pdf", [])[:1], *moves_nested_hits[:4], *moves_zip_refs[:2]]
        datasets.append(
            RecognizedDataset(
                kind="moves_export",
                category="location",
                label="Moves Location Export",
                confidence="high",
                products=("nested_archive",) if moves_zip_refs and not moves_nested_hits else ("multi_format_bundle",),
                signals=_sample(mv_signals),
                member_count=len(moves_nested_hits) + len(moves_zip_refs),
            )
        )

    standalone_loc = _outside_takeout(location_history_hits)
    if standalone_loc:
        datasets.append(
            RecognizedDataset(
                kind="google_location_history",
                category="location",
                label="Google Location History",
                confidence="high",
                signals=_sample(standalone_loc),
                member_count=len(standalone_loc),
            )
        )

    if automatic_files:
        datasets.append(
            RecognizedDataset(
                kind="automatic_car_trips",
                category="location",
                label="Automatic Car Trips Export",
                confidence="high",
                signals=_sample(automatic_files),
                member_count=len(automatic_files),
            )
        )

    gps_files = _outside_takeout([p for ext in GPS_TRACK_EXTS for p in ext_to_paths.get(ext, [])])
    # Exclude Apple Health workout routes from emitting a redundant standalone GPS dataset
    if has_apple_health and workout_routes:
        route_set = set(workout_routes)
        gps_files = [p for p in gps_files if p not in route_set]
    if len(gps_files) >= 3 or (len(gps_files) >= 1 and files_count <= 25 and not datasets):
        gps_exts = sorted({_ext_of(posixpath.basename(p).casefold()).lstrip(".") for p in gps_files})
        datasets.append(
            RecognizedDataset(
                kind="gps_tracks",
                category="location",
                label="GPS Tracks Archive",
                confidence="high" if len(gps_files) >= 3 else "medium",
                products=tuple(gps_exts),
                signals=_sample(gps_files),
                member_count=len(gps_files),
            )
        )

    if rescuetime_files:
        datasets.append(
            RecognizedDataset(
                kind="rescuetime_export",
                category="lifelog",
                label="RescueTime Activity Export",
                confidence="high",
                signals=_sample(rescuetime_files),
                member_count=len(rescuetime_files),
            )
        )

    if ticktick_files:
        tt_prods = []
        if any(p.casefold().endswith(".csv") for p in ticktick_files):
            tt_prods.append("csv_backup")
        if any(p.casefold().endswith(".db") for p in ticktick_files):
            tt_prods.append("sqlite_db")
        datasets.append(
            RecognizedDataset(
                kind="ticktick_backup",
                category="lifelog",
                label="TickTick Backup",
                confidence="high",
                products=tuple(tt_prods),
                signals=_sample(ticktick_files),
                member_count=len(ticktick_files),
            )
        )

    # -----------------------------------------------------------------------
    # 8. Notes, Knowledge Vaults, Contacts, Calendars & Workspace Exports
    # -----------------------------------------------------------------------
    enex_files = _outside_takeout(ext_to_paths.get(".enex", []))
    if enex_files:
        has_food_log = any("food log" in p.casefold() for p in enex_files)
        datasets.append(
            RecognizedDataset(
                kind="evernote_export",
                category="notes",
                label="Evernote Export",
                confidence="high",
                products=(f"{len(enex_files)} enex", *(["food_log"] if has_food_log else [])),
                signals=_sample(enex_files),
                member_count=len(enex_files),
            )
        )

    if onenote_section_hits and (onenote_toc_hits or len(onenote_section_hits) >= 2):
        datasets.append(
            RecognizedDataset(
                kind="onenote_notebook",
                category="notes",
                label="OneNote Notebook Backup",
                confidence="high",
                signals=_sample([*onenote_toc_hits[:2], *onenote_section_hits[:4]]),
                member_count=len(onenote_section_hits) + len(onenote_toc_hits),
            )
        )

    if obsidian_dirs and obsidian_md_count >= 1:
        datasets.append(
            RecognizedDataset(
                kind="obsidian_vault",
                category="notes",
                label="Obsidian Vault",
                confidence="high",
                products=(f"{obsidian_md_count} notes",),
                signals=_sample(obsidian_dirs),
                member_count=obsidian_md_count,
            )
        )

    if len(notion_hits) >= 3:
        datasets.append(
            RecognizedDataset(
                kind="notion_export",
                category="notes",
                label="Notion Export",
                confidence="high",
                signals=_sample(notion_hits),
                member_count=len(notion_hits),
            )
        )

    if confluence_hits or ("entities.xml" in base_to_paths and "exportdescriptor.properties" in base_to_paths):
        datasets.append(
            RecognizedDataset(
                kind="confluence_export",
                category="workspace",
                label="Confluence / Atlassian Export",
                confidence="high",
                signals=_sample(confluence_hits or [*base_to_paths.get("entities.xml", [])[:1], *base_to_paths.get("exportdescriptor.properties", [])[:1]]),
                member_count=len(confluence_hits) or 2,
            )
        )

    if lifelog_note_hits:
        datasets.append(
            RecognizedDataset(
                kind="lifelog_notes",
                category="lifelog",
                label="Personal Lifelog Files",
                confidence="medium",
                signals=_sample(lifelog_note_hits),
                member_count=len(lifelog_note_hits),
            )
        )

    vcf_files = _outside_takeout(ext_to_paths.get(".vcf", []))
    if vcf_files:
        datasets.append(
            RecognizedDataset(
                kind="contacts_export",
                category="contacts",
                label="Contacts Export (vCard)",
                confidence="high",
                products=(f"{len(vcf_files)} vcf",),
                signals=_sample(vcf_files),
                member_count=len(vcf_files),
            )
        )

    ics_files = _outside_takeout(ext_to_paths.get(".ics", []))
    if ics_files:
        datasets.append(
            RecognizedDataset(
                kind="calendar_export",
                category="calendar",
                label="Calendar Export (iCalendar)",
                confidence="high",
                products=(f"{len(ics_files)} ics",),
                signals=_sample(ics_files),
                member_count=len(ics_files),
            )
        )

    # -----------------------------------------------------------------------
    # 9. Other Consumer Exports, Device Backups, Browser Profiles, Code & Misc
    # -----------------------------------------------------------------------
    if "your archive.html" in base_to_paths and ("tweets.js" in base_to_paths or "tweet.js" in base_to_paths):
        datasets.append(
            RecognizedDataset(
                kind="twitter_export",
                category="social",
                label="Twitter / X Archive",
                confidence="high",
                signals=_sample([*base_to_paths["your archive.html"][:1], *(base_to_paths.get("tweets.js", []) or base_to_paths.get("tweet.js", []))[:1]]),
                member_count=files_count,
            )
        )

    if len(linkedin_csv_hits) >= 3:
        datasets.append(
            RecognizedDataset(
                kind="linkedin_export",
                category="social",
                label="LinkedIn Export",
                confidence="high",
                signals=_sample(linkedin_csv_hits),
                member_count=len(linkedin_csv_hits),
            )
        )

    if spotify_hits:
        datasets.append(
            RecognizedDataset(
                kind="spotify_export",
                category="lifelog",
                label="Spotify Data Export",
                confidence="high",
                signals=_sample(spotify_hits),
                member_count=len(spotify_hits),
            )
        )

    if any("retail.orderhistory" in f for f in all_file_lows):
        amz_hits = [f for f in files if "retail.orderhistory" in f.casefold()]
        datasets.append(
            RecognizedDataset(
                kind="amazon_export",
                category="finance",
                label="Amazon Order History Export",
                confidence="high",
                signals=_sample(amz_hits),
                member_count=len(amz_hits),
            )
        )

    if "viewingactivity.csv" in base_to_paths:
        datasets.append(
            RecognizedDataset(
                kind="netflix_export",
                category="lifelog",
                label="Netflix Viewing Activity Export",
                confidence="high",
                signals=_sample(base_to_paths["viewingactivity.csv"]),
                member_count=len(base_to_paths["viewingactivity.csv"]),
            )
        )

    if {"version", "project.bundle", "project.json"} <= set(base_to_paths):
        datasets.append(
            RecognizedDataset(
                kind="gitlab_project_export",
                category="code",
                label="GitLab Project Export",
                confidence="high",
                signals=("VERSION", "project.bundle", "project.json"),
                member_count=files_count,
            )
        )

    if len(iphone_backup_hits) >= 2 and ("manifest.db" in iphone_backup_hits or "manifest.plist" in iphone_backup_hits):
        datasets.append(
            RecognizedDataset(
                kind="iphone_backup",
                category="device_backup",
                label="iPhone / iTunes Backup",
                confidence="high",
                signals=_sample(sorted(iphone_backup_hits)),
                member_count=files_count,
            )
        )

    if len(browser_ff_hits) >= 2:
        datasets.append(
            RecognizedDataset(
                kind="browser_profile",
                category="browser",
                label="Firefox Browser Profile",
                confidence="high",
                products=("firefox",),
                signals=_sample([*firefox_bm_hits[:2], *(base_to_paths.get(k, [k])[0] for k in sorted(browser_ff_hits) if k != "bookmarkbackups")]),
                member_count=files_count,
            )
        )
    elif len(browser_chrome_hits) >= 3 and not takeout_products:
        datasets.append(
            RecognizedDataset(
                kind="browser_profile",
                category="browser",
                label="Chrome Browser Profile",
                confidence="high",
                products=("chrome",),
                signals=_sample(sorted(browser_chrome_hits)),
                member_count=files_count,
            )
        )

    elif (
        {"indexeddb", "local storage"} <= all_dir_segs_low
        and ("cookies" in base_to_paths or "quotamanager" in base_to_paths or "databases.db" in base_to_paths)
        and not takeout_products
    ):
        el_sigs = [
            "IndexedDB",
            "Local Storage",
            *(base_to_paths.get(k, [k])[0] for k in ("cookies", "quotamanager", "databases.db") if k in base_to_paths),
        ]
        datasets.append(
            RecognizedDataset(
                kind="electron_app_data",
                category="device_backup",
                label="Electron / Chromium App Profile",
                confidence="high",
                signals=_sample(el_sigs),
                member_count=files_count,
            )
        )

    if (len(git_markers) >= 2 or git_dir_markers) and not any(d.kind == "gitlab_project_export" for d in datasets):
        datasets.append(
            RecognizedDataset(
                kind="git_repository",
                category="code",
                label="Git Repository Archive",
                confidence="high",
                signals=_sample(git_markers or git_dir_markers),
                member_count=files_count,
            )
        )

    if len(hdt_hits) >= 3 and not datasets:
        datasets.append(
            RecognizedDataset(
                kind="game_data",
                category="other",
                label="Hearthstone Deck Tracker Data",
                confidence="high",
                signals=_sample(hdt_hits),
                member_count=files_count,
            )
        )

    # Software binary distribution guard (e.g. `imessage-exporter-x86_64-apple-darwin.tar.gz`)
    real_files_count = files_count - mac_appledouble_count
    if not datasets and real_files_count > 0:
        if (
            (real_files_count <= 5 and extensionless_exec_count == real_files_count)
            or (binary_file_count > 0 and binary_file_count * 2 >= real_files_count)
        ):
            datasets.append(
                RecognizedDataset(
                    kind="software_distribution",
                    category="software",
                    label="Software / Binary Distribution",
                    confidence="medium",
                    signals=_sample(files[:4]),
                    member_count=real_files_count,
                )
            )

    # Sort datasets by domain priority, then member_count descending
    datasets.sort(key=lambda d: (-DATASET_PRIORITY.get(d.kind, 20), -d.member_count, d.kind))

    # Build deduplicated semantic categories
    categories_set: set[str] = {d.category for d in datasets}
    categories_set.update(takeout_categories)
    for d in datasets:
        if d.kind == "facebook_export":
            if any("message" in p.casefold() for p in d.products):
                categories_set.add("messages")
            if any("photo" in p.casefold() or "video" in p.casefold() for p in d.products):
                categories_set.add("media")

    top_exts = tuple(ext_counts.most_common(8))
    primary = datasets[0] if datasets else None
    summary = _format_summary(datasets, top_exts, files_count)

    return ArchiveRecognition(
        primary_kind=primary.kind if primary else None,
        primary_category=primary.category if primary else None,
        summary=summary,
        datasets=tuple(datasets),
        categories=tuple(sorted(categories_set)),
        takeout_products=takeout_products,
        top_extensions=top_exts,
        files_analyzed=files_count,
        folders_analyzed=folders_count,
    )
