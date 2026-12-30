"""Canonical Google Photos Takeout metadata sidecar detection, parsing, and O(1) media pairing.

Single source of truth shared across all File Indexer and Dagster ingestion paths:
- `gppu.fs.gppufs` (client-side `FileIndexer` / `gppufs`)
- `CRAP/ld/api/fs_ingest.py` (`POST /ld/v1/fs/ingest`)
- `CRAP/Systems/dagster/fs/publisher.py` (SMB share scanner)
- `CRAP/Systems/dagster/fs/organize_ingest.py` (UNC archive scanner)
- `CRAP/Systems/dagster/fs/media_photos.py` (local media scanner)
- `CRAP/Systems/dagster/fs/takeout_ingest.py` (`s2` `Photos.takeouts` & `d26` reconciler)

Rules enforced unconditionally:
1. Validate JSON payload schema before treating any `.json` file as a Google Photos Takeout sidecar,
   preventing false positives on Sonix transcripts, Telegram exports, Possum detection JSONs,
   Chrome/Drive/Messages Takeout JSONs, or arbitrary config files.
2. Matched media sidecars (`*.supplemental-metadata.json`, truncated 46-char prefixes, legacy
   `<media>.json`, duplicate-numbered `photo.jpg(1).json`, `-edited` variants, Live Photo pairs)
   and folder-level album/collection sidecars (`metadata.json`, `shared_album_comments.json`,
   `user-generated-memory-titles.json`, `print-subscriptions.json`) are attached as structured
   metadata onto their target photo/video or folder record and are NOT imported as standalone files.
3. Unmatched media sidecars (when the referenced media file is missing) are NEVER dropped: they
   are preserved as clearly marked `kind='takeout_metadata_only'` (`missing_media=True`) metadata
   records carrying all parsed information about the missing file.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
import json
import os
import posixpath
import re
from typing import Any
import unicodedata

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

TAKEOUT_PHOTO_EXTS: frozenset[str] = frozenset({
    ".jpg", ".jpeg", ".jpe", ".jp2", ".png", ".gif", ".heic", ".heif",
    ".webp", ".bmp", ".tif", ".tiff", ".avif", ".mpo",
    ".dng", ".raw", ".cr2", ".cr3", ".nef", ".arw", ".orf", ".rw2",
    ".raf", ".srw", ".pef", ".nrw", ".3fr",
    ".thm", ".mp",
})

TAKEOUT_VIDEO_EXTS: frozenset[str] = frozenset({
    ".mp4", ".mov", ".m4v", ".avi", ".3gp", ".mkv", ".mts", ".m2ts",
    ".mpg", ".mpeg", ".wmv", ".webm", ".flv",
})

TAKEOUT_MEDIA_EXTS: frozenset[str] = TAKEOUT_PHOTO_EXTS | TAKEOUT_VIDEO_EXTS

TAKEOUT_SUPPLEMENTAL_MARKER: str = ".supplemental-metadata"
TAKEOUT_SUPPLEMENTAL_PREFIXES: tuple[str, ...] = tuple(
    TAKEOUT_SUPPLEMENTAL_MARKER[:i] for i in range(len(TAKEOUT_SUPPLEMENTAL_MARKER), 0, -1)
)

TAKEOUT_ALBUM_META_NAME: str = "metadata.json"
TAKEOUT_COLLECTION_JSON_NAMES: frozenset[str] = frozenset({
    "shared_album_comments.json",
    "user-generated-memory-titles.json",
    "print-subscriptions.json",
})
TAKEOUT_SPECIAL_JSON_NAMES: frozenset[str] = frozenset({
    TAKEOUT_ALBUM_META_NAME,
    *TAKEOUT_COLLECTION_JSON_NAMES,
})

TAKEOUT_METADATA_ONLY_KIND: str = "takeout_metadata_only"
TAKEOUT_MAX_JSON_BYTES: int = 4 * 1024 * 1024

_DUP_NUM_RE = re.compile(r"\((\d+)\)$")
_EDITED_SUFFIX_RE = re.compile(r"-edited(?=\(\d+\)$|$)", re.IGNORECASE)
_YEAR_FOLDER_RE = re.compile(r"^photos from \d{4}$", re.IGNORECASE)
_SANITIZE_CHARS_RE = re.compile(r'[<>:"/\\|?*\'&;+%]')
_TRUNCATED_MEDIA_EXTS: frozenset[str] = frozenset({
    ".jp", ".jpe", ".hei", ".he", ".pn", ".gi", ".mo", ".mp", ".dn",
    ".ar", ".cr", ".ti", ".web", ".av", ".m4",
})

_NON_ALBUM_FOLDERS_FOLD: frozenset[str] = frozenset({
    "", ".", "google photos", "photos", "takeout", "archive", "trash", "bin",
    "failed videos", "photos.takeouts", "260101",
})

_KNOWN_MEDIA_KEYS: frozenset[str] = frozenset({
    "title", "description", "imageViews", "creationTime", "photoTakenTime",
    "photoLastModifiedTime", "modificationTime", "geoData", "geoDataExif",
    "people", "tags", "url", "googlePhotosOrigin", "appSource",
    "favorited", "archived", "trashed", "localFolderName",
})

_KNOWN_ALBUM_KEYS: frozenset[str] = frozenset({
    "title", "description", "access", "date", "location",
    "sharedAlbumComments", "enrichments", "geoData",
})

_GOOGLE_PHOTO_URL_PREFIXES: tuple[str, ...] = (
    "https://photos.google.com/",
    "http://photos.google.com/",
    "https://lh3.googleusercontent.com/",
    "http://lh3.googleusercontent.com/",
)

_TRUNCATION_CUTS: tuple[int, ...] = (47, 46, 45, 48, 50, 51, 44)


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class TakeoutDirResult:
    """Result of processing all Google Photos Takeout sidecar JSONs in one directory."""

    media_metadata_by_name: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    folder_album_metadata: dict[str, Any] | None = None
    folder_collection_metadata: dict[str, Any] = field(default_factory=dict)
    matched_sidecar_names: set[str] = field(default_factory=set)
    unmatched_sidecars: dict[str, dict[str, Any]] = field(default_factory=dict)
    non_takeout_jsons: set[str] = field(default_factory=set)
    read_errors: list[str] = field(default_factory=list)

    @property
    def has_any_takeout(self) -> bool:
        return bool(
            self.matched_sidecar_names
            or self.unmatched_sidecars
            or self.folder_album_metadata
            or self.folder_collection_metadata
        )


# ---------------------------------------------------------------------------
# Helpers: Media Type, Timestamps, Suffix Stripping, Prefiltering
# ---------------------------------------------------------------------------


def classify_takeout_media_type(filename: str) -> str | None:
    """Classify a filename into `'photo'`, `'video'`, or `None` by extension."""
    ext = posixpath.splitext(str(filename or "").strip())[1].casefold()
    if ext in TAKEOUT_VIDEO_EXTS:
        return "video"
    if ext in TAKEOUT_PHOTO_EXTS:
        return "photo"
    return None


def infer_takeout_media_kind(uri: str, media_type: str, existing_kind: str | None = None) -> str:
    """Choose canonical `fs.files.kind` for a Takeout media file while preserving catalog kinds."""
    if existing_kind in ("lrc_photo", "lrc_video", "contact_photo"):
        return existing_kind
    low = str(uri or "").casefold()
    if "takeout" in low or "google photos" in low:
        return "gphoto_video" if media_type == "video" else "takeout_photo"
    if "icloud" in low or "photos.photoslibrary" in low:
        return "icloud_video" if media_type == "video" else "icloud_photo"
    return "personal_video" if media_type == "video" else "personal_photo"


def _parse_takeout_ts_obj(raw: Any) -> tuple[int | None, str | None]:
    """Parse Google Takeout `{timestamp: '1234567890', formatted: '...'}` into `(unix_int, iso_utc)`."""
    if not isinstance(raw, Mapping):
        return None, None
    ts_raw = raw.get("timestamp")
    if ts_raw is None:
        return None, None
    s = str(ts_raw).strip()
    if not s:
        return None, None
    try:
        ts_int = int(s)
    except ValueError:
        try:
            ts_int = int(float(s))
        except ValueError:
            return None, None
    if ts_int <= 0:
        return None, None
    try:
        iso = datetime.fromtimestamp(ts_int, tz=UTC).isoformat(timespec="seconds")
    except (OSError, OverflowError, ValueError):
        return ts_int, None
    return ts_int, iso


def _parse_geo_obj(raw: Any) -> tuple[dict[str, float] | None, bool]:
    """Parse Google Takeout `geoData` / `geoDataExif` dict; return `(clean_dict, has_valid_coords)`."""
    if not isinstance(raw, Mapping):
        return None, False
    lat = raw.get("latitude")
    lon = raw.get("longitude")
    alt = raw.get("altitude")
    lat_span = raw.get("latitudeSpan")
    lon_span = raw.get("longitudeSpan")
    if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
        return None, False
    lat_f = round(float(lat), 7)
    lon_f = round(float(lon), 7)
    has_valid = (lat_f != 0.0 or lon_f != 0.0) and (-90.0 <= lat_f <= 90.0) and (-180.0 <= lon_f <= 180.0)
    out: dict[str, float] = {"latitude": lat_f, "longitude": lon_f}
    if isinstance(alt, (int, float)):
        out["altitude"] = round(float(alt), 3)
    if isinstance(lat_span, (int, float)) and float(lat_span) != 0.0:
        out["latitude_span"] = round(float(lat_span), 7)
    if isinstance(lon_span, (int, float)) and float(lon_span) != 0.0:
        out["longitude_span"] = round(float(lon_span), 7)
    return out, has_valid


def _clean_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s or None


def _clean_album_name(folder_name: str | None) -> str | None:
    s = " ".join(str(folder_name or "").strip().split())
    if not s:
        return None
    low = s.casefold()
    if low in _NON_ALBUM_FOLDERS_FOLD or _YEAR_FOLDER_RE.fullmatch(low):
        return None
    return s


def sanitize_takeout_filename(name: str) -> str:
    """Apply Google Takeout's filename sanitization (invalid filesystem chars -> `_`)."""
    return _SANITIZE_CHARS_RE.sub("_", str(name or ""))


def strip_takeout_sidecar_suffix(filename: str) -> tuple[str | None, str | None]:
    """Strip `.json`, optional `(N)` duplicate counter, and full/truncated `.supplemental-metadata` suffix.

    Returns `(base_filename, dup_num)` or `(None, None)` if not a `.json` file.
    Examples:
      - `IMG_7246.JPG.supplemental-metadata.json` -> `('IMG_7246.JPG', None)`
      - `IMG_4046.MOV.supplemental-metadata(1).json` -> `('IMG_4046.MOV', '1')`
      - `Andrew Hara - Dec 2, 2008 05.tif.supplemental-.json` -> `('Andrew Hara - Dec 2, 2008 05.tif', None)`
      - `F7C0D066.png.suppl(1).json` -> `('F7C0D066.png', '1')`
      - `IMG_F12E50D2.jpeg..json` -> `('IMG_F12E50D2.jpeg', None)`
      - `IMG_1477.JPG(1).json` -> `('IMG_1477.JPG', '1')`
      - `20250820_2134_Playful Friendship Blossoms_simp(1).json` -> `('20250820_2134_Playful Friendship Blossoms_simp', '1')`
    """
    raw = str(filename or "").strip()
    if not raw.casefold().endswith(".json"):
        return None, None
    stem = raw[:-5]
    if not stem:
        return None, None

    dup: str | None = None
    m = _DUP_NUM_RE.search(stem)
    if m:
        dup = m.group(1)
        stem = stem[: m.start()]

    low = stem.casefold()
    for pref in TAKEOUT_SUPPLEMENTAL_PREFIXES:
        if low.endswith(pref):
            cand = stem[: -len(pref)]
            if not cand:
                continue
            cand_low = cand.casefold()
            cand_ext = posixpath.splitext(cand_low)[1]
            # Unambiguous `.supplemental*` prefix (>= 5 chars like `.supp`) always strips cleanly.
            # Shorter prefixes (`.sup`, `.su`, `.s`, `.`) require either a media ext before them,
            # a double-dot `..`, or a 44+ char truncated base stem.
            if (
                len(pref) >= 5
                or cand_ext in TAKEOUT_MEDIA_EXTS
                or cand.endswith(".")
                or (len(pref) >= 2 and len(stem) >= 44)
            ):
                stem = cand
                break

    # Handle rare `photo(1).jpg.supplemental-metadata.json` or `photo.jpg(1).supplemental-metadata.json`
    if dup is None:
        m2 = _DUP_NUM_RE.search(stem)
        if m2:
            dup = m2.group(1)
            stem = stem[: m2.start()]

    return (stem or None), dup


def is_takeout_path_context(dir_rel_path: str | None = None) -> bool:
    """True when the directory path strongly signals a Google Photos Takeout hierarchy."""
    if not dir_rel_path:
        return False
    low = str(dir_rel_path).replace("\\", "/").casefold()
    segs = [s for s in low.split("/") if s]
    for seg in segs:
        if seg in ("google photos", "photos.takeouts", "takeout") or _YEAR_FOLDER_RE.fullmatch(seg):
            return True
        if seg.startswith(("google-alex-", "takeout-")):
            return True
    return "photos.takeouts" in low or "google photos" in low


def _has_strong_takeout_filename_signal(filename: str) -> bool:
    """True when a `.json` filename unmistakably looks like a Google Takeout photo sidecar."""
    low = filename.casefold()
    if not low.endswith(".json"):
        return False
    if ".supplemental-" in low or ".supplemental." in low or ".supplemental(" in low:
        return True
    base, _dup = strip_takeout_sidecar_suffix(filename)
    if not base:
        return False
    base_ext = posixpath.splitext(base.casefold())[1]
    if base_ext in TAKEOUT_MEDIA_EXTS:
        return True
    if base_ext in _TRUNCATED_MEDIA_EXTS and len(base) >= 40:
        return True
    return False


def dir_has_takeout_sidecar_candidates(
    filenames: Sequence[str],
    *,
    dir_rel_path: str | None = None,
) -> bool:
    """Fast O(N) zero-I/O check: should this directory be scanned for Google Takeout photo sidecars?

    Returns False on 99.9% of regular directories (code repos, docs, Chrome Takeout, etc.) so
    normal directory walks perform ZERO extra `.json` file reads.
    """
    json_names: list[str] = []
    media_stems: set[str] = set()
    has_media = False
    for name in filenames:
        low = name.casefold()
        if low.endswith(".json"):
            json_names.append(name)
        else:
            ext = posixpath.splitext(low)[1]
            if ext in TAKEOUT_MEDIA_EXTS:
                has_media = True
                media_stems.add(low[: -len(ext)])
    if not json_names:
        return False

    in_ctx = is_takeout_path_context(dir_rel_path)
    for jn in json_names:
        jlow = jn.casefold()
        if jlow in TAKEOUT_SPECIAL_JSON_NAMES and (in_ctx or has_media):
            return True
        if _has_strong_takeout_filename_signal(jn):
            return True
        if has_media:
            stem = jlow[:-5]
            m = _DUP_NUM_RE.search(stem)
            stem_nodup = stem[: m.start()] if m else stem
            if stem_nodup in media_stems:
                return True
            # 46-char truncated JSON stem alongside media files
            if len(stem_nodup) >= 44:
                return True
    if in_ctx:
        # Takeout directory whose media files might be missing (e.g. split-zip orphan folder)
        for jn in json_names:
            jlow = jn.casefold()
            if jlow in TAKEOUT_SPECIAL_JSON_NAMES or _has_strong_takeout_filename_signal(jn):
                return True
            stem = jlow[:-5]
            m = _DUP_NUM_RE.search(stem)
            stem_nodup = stem[: m.start()] if m else stem
            if len(stem_nodup) >= 44:
                return True
    return False


# ---------------------------------------------------------------------------
# Schema Validators & Parsers
# ---------------------------------------------------------------------------


def is_takeout_media_sidecar_payload(obj: Any) -> bool:
    """Strictly validate that a parsed JSON object is a Google Photos Takeout media metadata sidecar.

    Rejects Sonix transcripts, Telegram exports, Possum detection JSONs, Chrome/Drive/Messages
    Takeout JSONs, and arbitrary app config JSONs.
    """
    if not isinstance(obj, Mapping) or not obj:
        return False
    # Reject explicit album/collection JSONs
    if "sharedAlbumComments" in obj and "photoTakenTime" not in obj:
        return False
    # Canonical signal #1: `photoTakenTime` dict with `timestamp`
    ptt = obj.get("photoTakenTime")
    if isinstance(ptt, Mapping) and "timestamp" in ptt:
        return True
    # Canonical signal #2: `creationTime` dict with `timestamp` + at least one Google Photos key
    ct = obj.get("creationTime")
    if isinstance(ct, Mapping) and "timestamp" in ct:
        if any(k in obj for k in ("googlePhotosOrigin", "geoDataExif", "photoLastModifiedTime", "imageViews")):
            return True
        if isinstance(obj.get("geoData"), Mapping) and "latitude" in obj["geoData"] and "longitude" in obj["geoData"]:
            return True
        url = str(obj.get("url") or "").strip().casefold()
        if url.startswith(_GOOGLE_PHOTO_URL_PREFIXES):
            return True
    return False


def is_takeout_album_sidecar_payload(
    obj: Any,
    filename: str,
    *,
    in_takeout_context: bool = False,
) -> bool:
    """Strictly validate a Google Photos Takeout album folder `metadata.json` payload."""
    if str(filename or "").casefold() != TAKEOUT_ALBUM_META_NAME:
        return False
    if not isinstance(obj, Mapping):
        return False
    # Untitled Takeout albums (e.g. `Untitled(1)/metadata.json`) commonly serialize as `{}`
    if not obj:
        return bool(in_takeout_context)
    keys = set(obj.keys())
    if not keys.issubset(_KNOWN_ALBUM_KEYS):
        return False
    # Enforce scalar string types on standard text fields when present (allow empty `""` titles such as `, Chad`)
    for text_key in ("title", "description", "access", "location"):
        if text_key in obj and obj[text_key] is not None and not isinstance(obj[text_key], str):
            return False
    # Strong album markers: `access` / `enrichments` / `date.timestamp`
    if "access" in obj or "enrichments" in obj:
        return True
    date_obj = obj.get("date")
    if isinstance(date_obj, Mapping) and "timestamp" in date_obj:
        return True
    # Minimal `{"title": "2017 Big Sur"}` or `{"title": ""}` is valid only inside Takeout/Photos context
    return bool(in_takeout_context)


def is_takeout_collection_sidecar_payload(
    obj: Any,
    filename: str,
    *,
    in_takeout_context: bool = False,
) -> bool:
    """Validate Takeout root-level Google Photos collection metadata JSONs."""
    low = str(filename or "").casefold()
    if low not in TAKEOUT_COLLECTION_JSON_NAMES:
        return False
    if not isinstance(obj, Mapping):
        return False
    # Empty `{}` collection JSONs (`user-generated-memory-titles.json`, `print-subscriptions.json`,
    # `shared_album_comments.json`) are valid Takeout root sidecars inside Takeout context.
    if not obj:
        return bool(in_takeout_context)
    if low == "shared_album_comments.json":
        return isinstance(obj.get("sharedAlbumComments"), list)
    if low == "user-generated-memory-titles.json":
        return isinstance(obj.get("title"), list)
    if low == "print-subscriptions.json":
        return isinstance(obj.get("printSubscriptions"), list)
    return False


def parse_takeout_media_sidecar(
    raw: Mapping[str, Any],
    *,
    sidecar_name: str,
    sidecar_rel_path: str | None = None,
    sidecar_size: int | None = None,
    album_folder_name: str | None = None,
) -> dict[str, Any]:
    """Extract normalized structured Google Photos Takeout metadata from a validated sidecar payload."""
    base_from_name, dup_num = strip_takeout_sidecar_suffix(sidecar_name)
    title = _clean_str(raw.get("title")) or base_from_name
    description = _clean_str(raw.get("description"))

    taken_ts, taken_iso = _parse_takeout_ts_obj(raw.get("photoTakenTime"))
    created_ts, created_iso = _parse_takeout_ts_obj(raw.get("creationTime"))
    mod_ts, mod_iso = _parse_takeout_ts_obj(raw.get("photoLastModifiedTime") or raw.get("modificationTime"))

    geo_data, geo_valid = _parse_geo_obj(raw.get("geoData"))
    geo_exif, exif_valid = _parse_geo_obj(raw.get("geoDataExif"))
    gps_lat: float | None = None
    gps_lon: float | None = None
    gps_alt: float | None = None
    gps_source: str | None = None
    if geo_valid and geo_data is not None:
        gps_lat = geo_data["latitude"]
        gps_lon = geo_data["longitude"]
        gps_alt = geo_data.get("altitude")
        gps_source = "geoData"
    elif exif_valid and geo_exif is not None:
        gps_lat = geo_exif["latitude"]
        gps_lon = geo_exif["longitude"]
        gps_alt = geo_exif.get("altitude")
        gps_source = "geoDataExif"

    people: list[str] = []
    for p in raw.get("people") or ():
        if isinstance(p, Mapping):
            nm = _clean_str(p.get("name"))
            if nm and nm not in people:
                people.append(nm)
        elif isinstance(p, str):
            nm = _clean_str(p)
            if nm and nm not in people:
                people.append(nm)

    tags: list[str] = []
    for t in raw.get("tags") or ():
        if isinstance(t, Mapping):
            nm = _clean_str(t.get("name") or t.get("tag"))
            if nm and nm not in tags:
                tags.append(nm)
        elif isinstance(t, str):
            nm = _clean_str(t)
            if nm and nm not in tags:
                tags.append(nm)

    origin_raw = raw.get("googlePhotosOrigin") if isinstance(raw.get("googlePhotosOrigin"), Mapping) else None
    origin_keys = sorted(str(k) for k in origin_raw.keys()) if origin_raw else []
    is_partner_shared = "fromPartnerSharing" in origin_keys
    mobile_info = origin_raw.get("mobileUpload") if (origin_raw and isinstance(origin_raw.get("mobileUpload"), Mapping)) else {}
    device_type = _clean_str(mobile_info.get("deviceType")) if isinstance(mobile_info, Mapping) else None

    image_views_raw = raw.get("imageViews")
    image_views: int | None = None
    if image_views_raw is not None:
        try:
            image_views = int(str(image_views_raw).strip())
        except ValueError:
            image_views = None

    app_source = dict(raw["appSource"]) if isinstance(raw.get("appSource"), Mapping) else None
    album_name = _clean_album_name(album_folder_name)
    url = _clean_str(raw.get("url"))
    local_folder_name = _clean_str(raw.get("localFolderName"))

    extra = {k: v for k, v in raw.items() if k not in _KNOWN_MEDIA_KEYS and v not in (None, "", [], {})}

    out: dict[str, Any] = {
        "schema": "google_takeout_photo_v1",
        "title": title,
        "sidecar_name": sidecar_name,
    }
    if sidecar_rel_path:
        out["sidecar_rel_path"] = sidecar_rel_path
    if sidecar_size is not None:
        out["sidecar_size"] = int(sidecar_size)
    if dup_num is not None:
        out["duplicate_index"] = int(dup_num)
    if description:
        out["description"] = description
    if taken_ts is not None:
        out["photo_taken_ts"] = taken_ts
    if taken_iso:
        out["photo_taken_time"] = taken_iso
    if created_ts is not None:
        out["creation_ts"] = created_ts
    if created_iso:
        out["creation_time"] = created_iso
    if mod_ts is not None:
        out["photo_last_modified_ts"] = mod_ts
    if mod_iso:
        out["photo_last_modified_time"] = mod_iso
    if geo_data is not None and geo_valid:
        out["geo_data"] = geo_data
    if geo_exif is not None and exif_valid:
        out["geo_data_exif"] = geo_exif
    if gps_lat is not None and gps_lon is not None:
        out["has_valid_gps"] = True
        out["gps_lat"] = gps_lat
        out["gps_lon"] = gps_lon
        if gps_alt is not None:
            out["gps_alt"] = gps_alt
        if gps_source:
            out["gps_source"] = gps_source
    if people:
        out["people"] = people
    if tags:
        out["tags"] = tags
    if url:
        out["url"] = url
    if image_views is not None:
        out["image_views"] = image_views
    if raw.get("favorited") is True:
        out["favorited"] = True
    if raw.get("archived") is True:
        out["archived"] = True
    if raw.get("trashed") is True:
        out["trashed"] = True
    if origin_raw:
        out["google_photos_origin"] = dict(origin_raw)
        out["origin_keys"] = origin_keys
    if is_partner_shared:
        out["is_partner_shared"] = True
    if device_type:
        out["device_type"] = device_type
    if app_source:
        out["app_source"] = app_source
    if album_name:
        out["album_name"] = album_name
    if local_folder_name:
        out["local_folder_name"] = local_folder_name
    if extra:
        out["extra"] = extra
    return out


def parse_takeout_album_sidecar(
    raw: Mapping[str, Any],
    *,
    sidecar_name: str = TAKEOUT_ALBUM_META_NAME,
    sidecar_rel_path: str | None = None,
    album_folder_name: str | None = None,
) -> dict[str, Any]:
    """Parse album-level `metadata.json` for attachment onto the parent album folder record."""
    date_ts, date_iso = _parse_takeout_ts_obj(raw.get("date"))
    geo_data, geo_valid = _parse_geo_obj(raw.get("geoData"))
    raw_title = _clean_str(raw.get("title"))
    fallback_title = _clean_album_name(album_folder_name) if album_folder_name else None
    out: dict[str, Any] = {
        "schema": "google_takeout_album_v1",
        "title": raw_title if raw_title is not None else (fallback_title or ""),
        "sidecar_name": sidecar_name,
    }
    if raw_title is None:
        out["raw_title_empty"] = True
    if not raw:
        out["raw_payload_empty"] = True
    if sidecar_rel_path:
        out["sidecar_rel_path"] = sidecar_rel_path
    if _clean_str(raw.get("description")):
        out["description"] = _clean_str(raw.get("description"))
    if _clean_str(raw.get("access")):
        out["access"] = _clean_str(raw.get("access"))
    if date_ts is not None:
        out["date_ts"] = date_ts
    if date_iso:
        out["date"] = date_iso
    if _clean_str(raw.get("location")):
        out["location"] = _clean_str(raw.get("location"))
    if geo_valid and geo_data is not None:
        out["geo_data"] = geo_data
    if raw.get("enrichments"):
        out["enrichments"] = raw["enrichments"]
    if raw.get("sharedAlbumComments"):
        out["shared_album_comments"] = raw["sharedAlbumComments"]
    return out


def parse_takeout_collection_sidecar(
    raw: Mapping[str, Any],
    *,
    sidecar_name: str,
    sidecar_rel_path: str | None = None,
) -> tuple[str, Any]:
    """Parse a root-level Google Photos Takeout collection JSON into `(key, payload)` for the root folder."""
    low = sidecar_name.casefold()
    if low == "shared_album_comments.json":
        comments = []
        for item in raw.get("sharedAlbumComments") or ():
            if not isinstance(item, Mapping):
                continue
            cts, ciso = _parse_takeout_ts_obj(item.get("creationTime"))
            comments.append({
                "text": _clean_str(item.get("text")),
                "creation_ts": cts,
                "creation_time": ciso,
                "content_url": _clean_str(item.get("contentUrl")),
            })
        return "shared_album_comments", {
            "sidecar_name": sidecar_name,
            **({"sidecar_rel_path": sidecar_rel_path} if sidecar_rel_path else {}),
            "count": len(comments),
            "items": comments,
        }
    if low == "user-generated-memory-titles.json":
        titles = [t for t in (_clean_str(x) for x in (raw.get("title") or ())) if t]
        return "user_generated_memory_titles", {
            "sidecar_name": sidecar_name,
            **({"sidecar_rel_path": sidecar_rel_path} if sidecar_rel_path else {}),
            "count": len(titles),
            "titles": titles,
        }
    subs = list(raw.get("printSubscriptions") or ())
    return "print_subscriptions", {
        "sidecar_name": sidecar_name,
        **({"sidecar_rel_path": sidecar_rel_path} if sidecar_rel_path else {}),
        "count": len(subs),
        "items": subs,
    }


# ---------------------------------------------------------------------------
# O(1) Directory Sidecar Matcher
# ---------------------------------------------------------------------------


def _build_media_index(media_names: Sequence[str]) -> dict[str, Any]:
    """Build O(1) lookup tables over a directory's media filenames."""
    by_lower: dict[str, str] = {}
    by_stem: dict[str, list[str]] = {}
    by_prefix16: dict[str, list[tuple[str, str]]] = {}
    edited_by_base_key: dict[tuple[str, str | None], list[str]] = {}

    for fname in media_names:
        low = fname.casefold()
        nfc = unicodedata.normalize("NFC", low)
        by_lower[low] = fname
        if nfc != low:
            by_lower[nfc] = fname
        stem, ext = posixpath.splitext(low)
        by_stem.setdefault(stem, []).append(fname)
        nfc_stem = unicodedata.normalize("NFC", stem)
        if nfc_stem != stem:
            by_stem.setdefault(nfc_stem, []).append(fname)
        if len(low) >= 16:
            by_prefix16.setdefault(low[:16], []).append((low, fname))
            if nfc != low and len(nfc) >= 16:
                by_prefix16.setdefault(nfc[:16], []).append((nfc, fname))

        # Index `-edited` variants by `(base_stem_without_edited_and_dup, dup_num)`
        m_dup = _DUP_NUM_RE.search(stem)
        stem_nodup = stem[: m_dup.start()] if m_dup else stem
        dup_val = m_dup.group(1) if m_dup else None
        if stem_nodup.endswith("-edited"):
            base_stem = stem_nodup[:-7]
            edited_by_base_key.setdefault((base_stem, dup_val), []).append(fname)
            nfc_base = unicodedata.normalize("NFC", base_stem)
            if nfc_base != base_stem:
                edited_by_base_key.setdefault((nfc_base, dup_val), []).append(fname)

    return {
        "by_lower": by_lower,
        "by_stem": by_stem,
        "by_prefix16": by_prefix16,
        "edited_by_base_key": edited_by_base_key,
    }


def match_takeout_sidecar_to_media(
    sidecar_name: str,
    media_index: Mapping[str, Any],
    *,
    parsed_title: str | None = None,
) -> tuple[str | None, str | None]:
    """Match a single Takeout media sidecar filename against an O(1) directory media index.

    Returns `(matched_media_filename, match_method)` or `(None, None)` if media is missing.
    """
    base, dup = strip_takeout_sidecar_suffix(sidecar_name)
    if not base:
        return None, None

    by_lower: Mapping[str, str] = media_index["by_lower"]
    by_stem: Mapping[str, list[str]] = media_index["by_stem"]
    by_prefix16: Mapping[str, list[tuple[str, str]]] = media_index["by_prefix16"]

    def _lookup_exact(cand: str) -> str | None:
        cl = cand.casefold()
        hit = by_lower.get(cl)
        if hit is not None:
            return hit
        return by_lower.get(unicodedata.normalize("NFC", cl))

    b_root, b_ext = posixpath.splitext(base)
    b_ext_low = b_ext.casefold()

    # 1. Exact filename candidates (including duplicate-numbered `(N)` before extension and `-edited` fallback)
    exact_cands: list[tuple[str, str]] = []
    if dup:
        if b_ext_low in TAKEOUT_MEDIA_EXTS:
            exact_cands.append((f"{b_root}({dup}){b_ext}", "dup_reordered"))
            exact_cands.append((f"{b_root}({dup})-edited{b_ext}", "edited_only"))
            exact_cands.append((f"{b_root}-edited({dup}){b_ext}", "edited_only"))
        exact_cands.append((f"{base}({dup})", "exact_dup"))
    else:
        exact_cands.append((base, "exact"))
        if b_ext_low in TAKEOUT_MEDIA_EXTS:
            exact_cands.append((f"{b_root}-edited{b_ext}", "edited_only"))

    for cand, method in exact_cands:
        hit = _lookup_exact(cand)
        if hit is not None:
            return hit, method

    # 2. Candidates derived from JSON `title` (handles sanitized chars & 46/47-char truncation!)
    if parsed_title:
        t_clean = str(parsed_title).strip()
        t_san = sanitize_takeout_filename(t_clean)
        t_root, t_ext = posixpath.splitext(t_clean)
        t_san_root, t_san_ext = posixpath.splitext(t_san)
        title_cands: list[tuple[str, str]] = []
        if dup:
            if t_ext:
                title_cands.append((f"{t_root}({dup}){t_ext}", "title_dup"))
                title_cands.append((f"{t_san_root}({dup}){t_san_ext}", "title_sanitized_dup"))
                title_cands.append((f"{t_root}({dup})-edited{t_ext}", "title_edited_dup"))
                for cut in _TRUNCATION_CUTS:
                    if len(t_root) > cut:
                        title_cands.append((f"{t_root[:cut]}({dup}){t_ext}", "title_truncated_dup"))
                        title_cands.append((f"{t_san_root[:cut]}({dup}){t_san_ext}", "title_truncated_dup"))
            title_cands.append((f"{t_clean}({dup})", "title_dup"))
        else:
            title_cands.append((t_clean, "title_exact"))
            title_cands.append((t_san, "title_sanitized"))
            if t_ext:
                title_cands.append((f"{t_root}-edited{t_ext}", "title_edited"))
                title_cands.append((f"{t_san_root}-edited{t_san_ext}", "title_edited"))
                for cut in _TRUNCATION_CUTS:
                    if len(t_root) > cut:
                        title_cands.append((f"{t_root[:cut]}{t_ext}", "title_truncated"))
                        title_cands.append((f"{t_san_root[:cut]}{t_san_ext}", "title_truncated"))
        for cand, method in title_cands:
            hit = _lookup_exact(cand)
            if hit is not None:
                return hit, method

    # 3. O(1) prefix-bucket lookup for 46/47-char truncated filenames & truncated extensions (`.jp`, `.he`, etc.)
    bl = base.casefold()
    bl_nfc = unicodedata.normalize("NFC", bl)
    if len(bl) >= 30:
        bucket = by_prefix16.get(bl[:16]) or by_prefix16.get(bl_nfc[:16]) or ()
        matches: list[str] = []
        b_root_low = b_root.casefold()
        for fn_low, fn_orig in bucket:
            f_root, _f_ext = posixpath.splitext(fn_low)
            m_fdup = _DUP_NUM_RE.search(f_root)
            if dup:
                if not m_fdup or m_fdup.group(1) != dup:
                    continue
                f_root_nodup = f_root[: m_fdup.start()]
                if f_root_nodup.startswith(bl) or bl.startswith(f_root_nodup):
                    matches.append(fn_orig)
            else:
                if m_fdup:
                    continue
                if fn_low.startswith(bl) or (len(b_root_low) >= 30 and f_root.startswith(b_root_low)):
                    matches.append(fn_orig)
        if len(matches) == 1:
            return matches[0], "prefix_truncated"
        if len(matches) > 1:
            # Disambiguate by JSON `title` extension first
            if parsed_title:
                t_ext_low = posixpath.splitext(parsed_title)[1].casefold()
                ext_hits = [m for m in matches if posixpath.splitext(m)[1].casefold() == t_ext_low]
                if len(ext_hits) == 1:
                    return ext_hits[0], "prefix_truncated_ext"
                if ext_hits:
                    return sorted(ext_hits)[0], "prefix_truncated_ext"
            # Disambiguate non-edited over `-edited`
            non_edited = [m for m in matches if "-edited." not in m.casefold()]
            if len(non_edited) == 1:
                return non_edited[0], "prefix_truncated"
            return sorted(non_edited or matches)[0], "prefix_truncated"

    # 4. Stem match: handles extensionless Google Photos titles (`12_15_11 - 1.json` -> `12_15_11 - 1.jpg`)
    #    and extension conversions (e.g. `.HEIC` sidecar where file was exported as `.JPG` or `.JP2` -> `.PNG`).
    stem_keys: list[str] = []
    if b_ext_low in TAKEOUT_MEDIA_EXTS:
        stem_keys.append((f"{b_root}({dup})" if dup else b_root).casefold())
    else:
        stem_keys.append((f"{base}({dup})" if dup else base).casefold())
    if parsed_title:
        t_san = sanitize_takeout_filename(parsed_title)
        tr, te = posixpath.splitext(t_san)
        t_stem = tr if te.casefold() in TAKEOUT_MEDIA_EXTS else t_san
        stem_keys.append((f"{t_stem}({dup})" if dup else t_stem).casefold())

    for sk in dict.fromkeys(stem_keys):
        same_stem = by_stem.get(sk) or by_stem.get(unicodedata.normalize("NFC", sk))
        if same_stem:
            # Prefer photo over video if sidecar was for a photo (or vice versa)
            want_type = classify_takeout_media_type(parsed_title or base)
            if want_type:
                typed = [f for f in same_stem if classify_takeout_media_type(f) == want_type]
                if typed:
                    return sorted(typed)[0], "stem_match"
            return sorted(same_stem)[0], "stem_match"

    return None, None


def process_takeout_directory_sidecars(
    filenames: Sequence[str],
    *,
    dir_rel_path: str = "",
    read_json: Callable[[str], Mapping[str, Any] | None],
    sidecar_sizes: Mapping[str, int] | None = None,
) -> TakeoutDirResult:
    """Inspect all candidate `.json` files in one directory, validate Google Takeout payloads, and pair to media.

    - Matched media sidecars are attached to `result.media_metadata_by_name[target_media]` (plus
      `-edited` companions and Live Photo video companions that lack their own sidecar) and added
      to `result.matched_sidecar_names`.
    - Album `metadata.json` and root collection JSONs are attached to `result.folder_album_metadata`
      / `result.folder_collection_metadata` and added to `result.matched_sidecar_names`.
    - Unmatched validated Takeout media sidecars are preserved in `result.unmatched_sidecars` (NEVER dropped).
    - Non-Takeout `.json` files are left untouched in `result.non_takeout_jsons`.
    """
    result = TakeoutDirResult()
    if not dir_has_takeout_sidecar_candidates(filenames, dir_rel_path=dir_rel_path):
        return result

    media_names: list[str] = []
    json_names: list[str] = []
    media_stems: set[str] = set()
    for name in filenames:
        low = name.casefold()
        if low.endswith(".json"):
            json_names.append(name)
        elif classify_takeout_media_type(name) is not None:
            media_names.append(name)
            media_stems.add(posixpath.splitext(low)[0])

    if not json_names:
        return result

    # Determine whether this folder is an authentic Takeout folder context
    in_ctx = is_takeout_path_context(dir_rel_path) or any(
        _has_strong_takeout_filename_signal(jn) for jn in json_names
    )
    has_media = bool(media_names)
    media_index = _build_media_index(media_names)
    clean_dir_rel = str(dir_rel_path or "").replace("\\", "/").strip("/")
    album_folder_name = clean_dir_rel.rsplit("/", 1)[-1] if clean_dir_rel else ""

    primary_matches: dict[str, list[dict[str, Any]]] = {}

    for jname in sorted(json_names, key=str.casefold):
        jlow = jname.casefold()
        stem = jlow[:-5]
        m_dup = _DUP_NUM_RE.search(stem)
        stem_nodup = stem[: m_dup.start()] if m_dup else stem

        # Prefilter which JSONs to read inside mixed directories
        should_read = (
            in_ctx
            or jlow in TAKEOUT_SPECIAL_JSON_NAMES
            or _has_strong_takeout_filename_signal(jname)
            or (has_media and (stem_nodup in media_stems or len(stem_nodup) >= 44))
        )
        if not should_read:
            result.non_takeout_jsons.add(jname)
            continue

        size_hint = sidecar_sizes.get(jname) if sidecar_sizes is not None else None
        if size_hint is not None and size_hint > TAKEOUT_MAX_JSON_BYTES:
            result.non_takeout_jsons.add(jname)
            continue

        try:
            raw_obj = read_json(jname)
        except Exception as exc:  # noqa: BLE001
            result.read_errors.append(f"{jname}: {type(exc).__name__}: {exc}")
            result.non_takeout_jsons.add(jname)
            continue

        if raw_obj is None:
            result.non_takeout_jsons.add(jname)
            continue

        rel_jpath = f"{clean_dir_rel}/{jname}" if clean_dir_rel else jname

        # 1. Album folder `metadata.json`
        if is_takeout_album_sidecar_payload(raw_obj, jname, in_takeout_context=in_ctx):
            result.folder_album_metadata = parse_takeout_album_sidecar(
                raw_obj,
                sidecar_name=jname,
                sidecar_rel_path=rel_jpath,
                album_folder_name=album_folder_name,
            )
            result.matched_sidecar_names.add(jname)
            continue

        # 2. Root-level Takeout collection JSONs (`shared_album_comments.json`, etc.)
        if is_takeout_collection_sidecar_payload(raw_obj, jname, in_takeout_context=in_ctx):
            ckey, cval = parse_takeout_collection_sidecar(
                raw_obj, sidecar_name=jname, sidecar_rel_path=rel_jpath
            )
            result.folder_collection_metadata[ckey] = cval
            result.matched_sidecar_names.add(jname)
            continue

        # 3. Media metadata sidecar
        if not is_takeout_media_sidecar_payload(raw_obj):
            result.non_takeout_jsons.add(jname)
            continue

        parsed = parse_takeout_media_sidecar(
            raw_obj,
            sidecar_name=jname,
            sidecar_rel_path=rel_jpath,
            sidecar_size=size_hint,
            album_folder_name=album_folder_name,
        )
        target_name, match_method = match_takeout_sidecar_to_media(
            jname,
            media_index,
            parsed_title=parsed.get("title"),
        )
        if target_name is not None:
            entry = {**parsed, "matched_via": match_method}
            primary_matches.setdefault(target_name, []).append(entry)
            result.matched_sidecar_names.add(jname)
        else:
            result.unmatched_sidecars[jname] = parsed

    # Copy primary matches into result
    for mname, metas in primary_matches.items():
        result.media_metadata_by_name[mname] = list(metas)

    # Propagate matched metadata to `-edited` variants & Live Photo companions lacking their own sidecar
    if primary_matches:
        edited_by_base: Mapping[tuple[str, str | None], list[str]] = media_index["edited_by_base_key"]
        by_stem: Mapping[str, list[str]] = media_index["by_stem"]

        for mname, metas in primary_matches.items():
            m_low = mname.casefold()
            m_stem, m_ext = posixpath.splitext(m_low)
            m_dup_match = _DUP_NUM_RE.search(m_stem)
            m_base_nodup = m_stem[: m_dup_match.start()] if m_dup_match else m_stem
            m_dup = m_dup_match.group(1) if m_dup_match else None
            m_type = classify_takeout_media_type(mname)

            # A. `-edited` companions (e.g. `IMG_1234.JPG` -> `IMG_1234-edited.jpg`)
            if not m_base_nodup.endswith("-edited"):
                edited_cands = edited_by_base.get((m_base_nodup, m_dup)) or ()
                for ed_name in edited_cands:
                    if ed_name in result.media_metadata_by_name:
                        continue
                    # Prefer matching media type (and same ext if multiple formats like .dng + .jpg exist)
                    if classify_takeout_media_type(ed_name) != m_type:
                        continue
                    ed_ext = posixpath.splitext(ed_name.casefold())[1]
                    # If both `.dng` and `.jpg` exist for this stem, let `.jpg` propagate to `-edited.jpg`
                    if m_ext in (".dng", ".arw", ".cr2", ".cr3", ".nef", ".raw") and ed_ext in (".jpg", ".jpeg", ".png", ".heic"):
                        if any(
                            posixpath.splitext(k.casefold())[0] == m_stem
                            and posixpath.splitext(k.casefold())[1] in (".jpg", ".jpeg", ".png", ".heic")
                            for k in primary_matches
                        ):
                            continue
                    result.media_metadata_by_name[ed_name] = [
                        {**meta, "matched_via": "edited_variant", "primary_media_name": mname}
                        for meta in metas
                    ]

            # B. Live Photo companions (e.g. `IMG_3873.HEIC` <-> `IMG_3873.MOV` when companion has no own sidecar)
            same_stem_files = by_stem.get(m_stem) or ()
            for sib in same_stem_files:
                if sib == mname or sib in result.media_metadata_by_name:
                    continue
                sib_type = classify_takeout_media_type(sib)
                if sib_type is not None and sib_type != m_type:
                    result.media_metadata_by_name[sib] = [
                        {**meta, "matched_via": "live_photo_companion", "primary_media_name": mname}
                        for meta in metas
                    ]

    return result


# ---------------------------------------------------------------------------
# Non-Destructive Merge Helpers for `fs.files`
# ---------------------------------------------------------------------------


def merge_takeout_metadata_into_file_data(
    data: Mapping[str, Any] | None,
    meta: Mapping[str, Any] | None,
    takeout_entries: Mapping[str, Any] | Sequence[Mapping[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any], str | None]:
    """Non-destructively merge parsed Google Takeout metadata into `fs.files` `(data, meta)`.

    Never overwrites existing EXIF/Lightroom fields (`capture_time`, `gps_lat`/`gps_lon`, `caption`).
    Returns `(new_data, new_meta, best_takeout_timestamp_iso)` where `best_takeout_timestamp_iso`
    can be used as a fallback `span` when the file lacks an EXIF capture timestamp.
    """
    if isinstance(takeout_entries, Mapping):
        entries = [dict(takeout_entries)]
    else:
        entries = [dict(e) for e in takeout_entries if isinstance(e, Mapping)]

    new_data = dict(data or {})
    new_meta = dict(meta or {})
    if not entries:
        return new_data, new_meta, None

    primary = entries[0]
    existing_gt = new_data.get("google_takeout")
    if isinstance(existing_gt, Mapping) and existing_gt:
        # Preserve existing fields and fill in any richer fields from incoming
        merged_gt = dict(existing_gt)
        for k, v in primary.items():
            if v is not None and (k not in merged_gt or merged_gt[k] in (None, "", [], {})):
                merged_gt[k] = v
        # Union people & tags
        if primary.get("people"):
            merged_gt["people"] = list(dict.fromkeys([*(existing_gt.get("people") or ()), *primary["people"]]))
        if primary.get("tags"):
            merged_gt["tags"] = list(dict.fromkeys([*(existing_gt.get("tags") or ()), *primary["tags"]]))
        new_data["google_takeout"] = merged_gt
    else:
        new_data["google_takeout"] = primary

    if len(entries) > 1:
        prev_extra = list(new_data.get("google_takeout_extra") or ())
        seen_names = {str(e.get("sidecar_name") or "") for e in prev_extra if isinstance(e, Mapping)}
        seen_names.add(str(new_data["google_takeout"].get("sidecar_name") or ""))
        for ex in entries[1:]:
            sn = str(ex.get("sidecar_name") or "")
            if sn not in seen_names:
                prev_extra.append(ex)
                seen_names.add(sn)
        if prev_extra:
            new_data["google_takeout_extra"] = prev_extra

    gt = new_data["google_takeout"]

    # Non-destructive promotion of missing convenience fields
    best_ts = gt.get("photo_taken_time") or gt.get("creation_time")
    if best_ts and not new_data.get("capture_time"):
        new_data["capture_time"] = best_ts
        new_data.setdefault("capture_time_source", "google_takeout")

    if gt.get("has_valid_gps") and new_data.get("gps_lat") is None and new_data.get("gps_lon") is None:
        new_data["gps_lat"] = gt["gps_lat"]
        new_data["gps_lon"] = gt["gps_lon"]
        if gt.get("gps_alt") is not None and new_data.get("gps_alt") is None:
            new_data["gps_alt"] = gt["gps_alt"]
        new_data["has_gps"] = True
        new_data.setdefault("gps_source", "google_takeout")

    if gt.get("description") and not new_data.get("caption"):
        new_data["caption"] = gt["description"]

    # Promote people into `meta.google_people` (unioning with any existing values)
    all_people: list[str] = []
    for src_e in [gt, *(new_data.get("google_takeout_extra") or ())]:
        if isinstance(src_e, Mapping):
            for person in src_e.get("people") or ():
                if person and person not in all_people:
                    all_people.append(person)
    if all_people:
        prev_gp = list(new_meta.get("google_people") or ()) if isinstance(new_meta.get("google_people"), list) else []
        merged_gp = list(dict.fromkeys([*prev_gp, *all_people]))
        new_meta["google_people"] = merged_gp

    # Promote album name into `meta.collections` cleanly
    album_name = gt.get("album_name")
    if album_name:
        prev_cols = list(new_meta.get("collections") or ()) if isinstance(new_meta.get("collections"), list) else []
        if album_name not in prev_cols:
            new_meta["collections"] = [*prev_cols, album_name]

    return new_data, new_meta, best_ts


def build_unmatched_takeout_file_fields(
    takeout_meta: Mapping[str, Any],
    *,
    sidecar_name: str,
    sidecar_rel_path: str,
    sidecar_size: int | None = None,
    modified_at: str | None = None,
    created_at: str | None = None,
) -> dict[str, Any]:
    """Build canonical `fs.files` fields for an unmatched Google Takeout sidecar whose media file is missing.

    Never drops metadata: stores the parsed Takeout metadata as a clearly marked `takeout_metadata_only`
    record (`missing_media=True`, `metadata_only=True`) typed to the referenced photo/video.
    """
    base_from_name, _dup = strip_takeout_sidecar_suffix(sidecar_name)
    target_filename = str(takeout_meta.get("title") or base_from_name or sidecar_name).strip()
    media_type = (
        classify_takeout_media_type(target_filename)
        or classify_takeout_media_type(base_from_name or "")
        or "photo"
    )
    target_ext = posixpath.splitext(target_filename)[1].casefold() or None

    base_data: dict[str, Any] = {
        "is_folder": False,
        "is_container": False,
        "missing_media": True,
        "metadata_only": True,
        "sidecar_only": True,
        "target_filename": target_filename,
        "sidecar_filename": sidecar_name,
        "rel_path": sidecar_rel_path,
        "extension": target_ext,
    }
    if sidecar_size is not None:
        base_data["size"] = int(sidecar_size)
    if modified_at:
        base_data["modified_at"] = modified_at
    if created_at:
        base_data["created_at"] = created_at

    base_meta: dict[str, Any] = {
        "display_name": target_filename,
    }
    merged_data, merged_meta, best_ts = merge_takeout_metadata_into_file_data(
        base_data, base_meta, takeout_meta
    )
    return {
        "file_type": media_type,
        "file_kind": TAKEOUT_METADATA_ONLY_KIND,
        "display_name": target_filename,
        "data": merged_data,
        "meta_extra": merged_meta,
        "span_iso": best_ts or modified_at or created_at,
    }


def read_json_file_bounded(path: str | os.PathLike[str], *, max_bytes: int = TAKEOUT_MAX_JSON_BYTES) -> dict[str, Any] | None:
    """Safely read a local UTF-8 JSON object up to `max_bytes`; returns `None` if non-dict or oversized."""
    st_size = os.path.getsize(path)
    if st_size <= 0 or st_size > max_bytes:
        return None
    with open(path, "rb") as fh:
        raw_bytes = fh.read(max_bytes + 1)
    if len(raw_bytes) > max_bytes:
        return None
    obj = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    return obj if isinstance(obj, dict) else None
