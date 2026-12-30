"""Unit tests for `gppu.fs.takeout_sidecars` covering real Google Photos Takeout sidecar patterns."""

from __future__ import annotations

import json
from pathlib import Path

from gppu.fs.takeout_sidecars import (
    TAKEOUT_METADATA_ONLY_KIND,
    build_unmatched_takeout_file_fields,
    classify_takeout_media_type,
    dir_has_takeout_sidecar_candidates,
    is_takeout_album_sidecar_payload,
    is_takeout_collection_sidecar_payload,
    is_takeout_media_sidecar_payload,
    merge_takeout_metadata_into_file_data,
    process_takeout_directory_sidecars,
    read_json_file_bounded,
    strip_takeout_sidecar_suffix,
)


def _sample_photo_json(title: str, **extra) -> dict:
    base = {
        "title": title,
        "description": "Test caption",
        "imageViews": "12",
        "creationTime": {"timestamp": "1675297740", "formatted": "Feb 2, 2023, 12:29:00 AM UTC"},
        "photoTakenTime": {"timestamp": "1675200000", "formatted": "Jan 31, 2023, 9:20:00 PM UTC"},
        "geoData": {"latitude": 37.575556, "longitude": -118.750583, "altitude": 2102.0, "latitudeSpan": 0.0, "longitudeSpan": 0.0},
        "geoDataExif": {"latitude": 37.5755556, "longitude": -118.7505833, "altitude": 2102.0, "latitudeSpan": 0.0, "longitudeSpan": 0.0},
        "people": [{"name": "Alex Karelin"}, {"name": "Irina"}],
        "url": "https://photos.google.com/photo/AF1QipTest123",
        "googlePhotosOrigin": {"mobileUpload": {"deviceType": "IOS_PHONE"}},
    }
    base.update(extra)
    return base


def test_strip_takeout_sidecar_suffix_all_real_variants() -> None:
    cases = [
        ("IMG_7246.JPG.supplemental-metadata.json", ("IMG_7246.JPG", None)),
        ("IMG_4046.MOV.supplemental-metadata(1).json", ("IMG_4046.MOV", "1")),
        ("download.mp4.supplemental-metadata(5).json", ("download.mp4", "5")),
        ("Andrew Hara - Dec 2, 2008 05.tif.supplemental-.json", ("Andrew Hara - Dec 2, 2008 05.tif", None)),
        ("VID_20191214_180548_LS.mp4.supplemental-metada.json", ("VID_20191214_180548_LS.mp4", None)),
        ("70ad9dd9-2679-4eff-a9e4-6372014c096d.jpg.suppl.json", ("70ad9dd9-2679-4eff-a9e4-6372014c096d.jpg", None)),
        ("F7C0D066-3F99-4CB6-9C17-32FB489D5F82.png.suppl(1).json", ("F7C0D066-3F99-4CB6-9C17-32FB489D5F82.png", "1")),
        ("IMG_F12E50D2-6135-48F3-90B3-BD0924BFC83C.jpeg..json", ("IMG_F12E50D2-6135-48F3-90B3-BD0924BFC83C.jpeg", None)),
        ("54999F07-1596-4A55-97FF-821D0F58DB2C_raw.mov.s.json", ("54999F07-1596-4A55-97FF-821D0F58DB2C_raw.mov", None)),
        ("dmitri-and-sandra-photography-irina-179.jpg.su.json", ("dmitri-and-sandra-photography-irina-179.jpg", None)),
        ("IMG_1477.JPG(1).json", ("IMG_1477.JPG", "1")),
        ("IMG_0005.JPG.json", ("IMG_0005.JPG", None)),
        ("20250820_2134_Playful Friendship Blossoms_simp.json", ("20250820_2134_Playful Friendship Blossoms_simp", None)),
        ("20250820_2134_Playful Friendship Blossoms_simp(1).json", ("20250820_2134_Playful Friendship Blossoms_simp", "1")),
        ("00000IMG_00000_BURST20191123174727940_COVER.jp.json", ("00000IMG_00000_BURST20191123174727940_COVER.jp", None)),
        ("12_15_11 - 1.json", ("12_15_11 - 1", None)),
        ("not_json.jpg", (None, None)),
    ]
    for raw, expected in cases:
        assert strip_takeout_sidecar_suffix(raw) == expected, f"Failed for {raw!r}"


def test_schema_validation_rejects_non_takeout_jsons() -> None:
    # Real Google Photos Takeout sidecars
    assert is_takeout_media_sidecar_payload(_sample_photo_json("IMG_0001.JPG")) is True
    # Legacy 2017/2018 Takeout with modificationTime
    assert is_takeout_media_sidecar_payload({
        "title": "8B94D06D-ANIMATION.gif",
        "creationTime": {"timestamp": "1493962596"},
        "modificationTime": {"timestamp": "1540066883"},
        "photoTakenTime": {"timestamp": "1493582795"},
        "geoData": {"latitude": 0.0, "longitude": 0.0},
    }) is True

    # Non-Takeout JSONs must be rejected
    assert is_takeout_media_sidecar_payload({"transcript": "hello", "speakers": []}) is False  # Sonix
    assert is_takeout_media_sidecar_payload({"id": 123, "type": "message", "date": "2017-07-07"}) is False  # Telegram
    assert is_takeout_media_sidecar_payload({"detections": [{"label": "possum", "score": 0.9}]}) is False  # Possum
    assert is_takeout_media_sidecar_payload({"Extensions": [], "App Settings": {}}) is False  # Chrome
    assert is_takeout_media_sidecar_payload({"title": "2017 Big Sur", "access": "protected"}) is False  # Album metadata

    # Album & collection JSONs (including empty `{}` and blank `{"title": ""}` inside Takeout context)
    assert is_takeout_album_sidecar_payload({"title": "Assets", "access": "protected", "date": {"timestamp": "1675297647"}}, "metadata.json") is True
    assert is_takeout_album_sidecar_payload({"title": "2017 Big Sur"}, "metadata.json", in_takeout_context=True) is True
    assert is_takeout_album_sidecar_payload({"title": "2017 Big Sur"}, "metadata.json", in_takeout_context=False) is False
    assert is_takeout_album_sidecar_payload({"title": ""}, "metadata.json", in_takeout_context=True) is True
    assert is_takeout_album_sidecar_payload({"title": ""}, "metadata.json", in_takeout_context=False) is False
    assert is_takeout_album_sidecar_payload({}, "metadata.json", in_takeout_context=True) is True
    assert is_takeout_album_sidecar_payload({}, "metadata.json", in_takeout_context=False) is False
    assert is_takeout_album_sidecar_payload({"title": [1, 2]}, "metadata.json", in_takeout_context=True) is False
    assert is_takeout_album_sidecar_payload({"name": "pkg", "version": "1.0"}, "metadata.json", in_takeout_context=True) is False
    assert is_takeout_collection_sidecar_payload({"sharedAlbumComments": []}, "shared_album_comments.json") is True
    assert is_takeout_collection_sidecar_payload({}, "shared_album_comments.json", in_takeout_context=True) is True
    assert is_takeout_collection_sidecar_payload({}, "shared_album_comments.json", in_takeout_context=False) is False
    assert is_takeout_collection_sidecar_payload({"title": ["Kyoto 2024"]}, "user-generated-memory-titles.json") is True
    assert is_takeout_collection_sidecar_payload({}, "user-generated-memory-titles.json", in_takeout_context=True) is True
    assert is_takeout_collection_sidecar_payload({}, "user-generated-memory-titles.json", in_takeout_context=False) is False
    assert is_takeout_collection_sidecar_payload({}, "print-subscriptions.json", in_takeout_context=True) is True
    assert is_takeout_collection_sidecar_payload({}, "print-subscriptions.json", in_takeout_context=False) is False


def test_empty_album_and_collection_sidecars_in_takeout_context(tmp_path: Path) -> None:
    """Empty `{}` and blank `{"title": ""}` Takeout album/collection JSONs absorb cleanly into folder metadata."""
    # 1. Untitled(1)/metadata.json with `{}`
    res_untitled = process_takeout_directory_sidecars(
        ["metadata.json"],
        dir_rel_path="Photos.takeouts/Takeout/Google Photos/Untitled(1)",
        read_json=lambda fn: {} if fn == "metadata.json" else None,
    )
    assert "metadata.json" in res_untitled.matched_sidecar_names
    assert res_untitled.non_takeout_jsons == set()
    assert res_untitled.folder_album_metadata is not None
    assert res_untitled.folder_album_metadata["title"] == "Untitled(1)"
    assert res_untitled.folder_album_metadata["raw_title_empty"] is True
    assert res_untitled.folder_album_metadata["raw_payload_empty"] is True

    # 2. `, Chad/metadata.json` with `{"title": ""}`
    res_blank = process_takeout_directory_sidecars(
        ["metadata.json"],
        dir_rel_path="Photos.takeouts/Takeout/Google Photos/, Chad",
        read_json=lambda fn: {"title": ""} if fn == "metadata.json" else None,
    )
    assert "metadata.json" in res_blank.matched_sidecar_names
    assert res_blank.folder_album_metadata is not None
    assert res_blank.folder_album_metadata["title"] == ", Chad"
    assert res_blank.folder_album_metadata["raw_title_empty"] is True
    assert "raw_payload_empty" not in res_blank.folder_album_metadata

    # 3. `Google-Alex-20221113T094443Z/user-generated-memory-titles.json` with `{}`
    res_coll = process_takeout_directory_sidecars(
        ["user-generated-memory-titles.json"],
        dir_rel_path="Photos.takeouts/Google-Alex-20221113T094443Z",
        read_json=lambda fn: {} if fn == "user-generated-memory-titles.json" else None,
    )
    assert "user-generated-memory-titles.json" in res_coll.matched_sidecar_names
    assert res_coll.non_takeout_jsons == set()
    assert res_coll.folder_collection_metadata["user_generated_memory_titles"]["count"] == 0
    assert res_coll.folder_collection_metadata["user_generated_memory_titles"]["titles"] == []

    # 4. Outside Takeout context (even with media present), `{}` metadata.json MUST NOT be absorbed
    res_other = process_takeout_directory_sidecars(
        ["logo.png", "metadata.json"],
        dir_rel_path="Projects/some_app",
        read_json=lambda fn: {} if fn == "metadata.json" else None,
    )
    assert res_other.matched_sidecar_names == set()
    assert res_other.folder_album_metadata is None
    assert res_other.has_any_takeout is False


def test_prefilter_zero_reads_on_normal_directories() -> None:
    assert dir_has_takeout_sidecar_candidates(["README.md", "package.json", "tsconfig.json", "logo.png"]) is False
    assert dir_has_takeout_sidecar_candidates(["Extensions.json", "History.json"], dir_rel_path="Google/Chrome") is False
    assert dir_has_takeout_sidecar_candidates(["IMG_0001.JPG", "IMG_0001.JPG.supplemental-metadata.json"]) is True
    assert dir_has_takeout_sidecar_candidates(["foo.mp4", "foo.mp4.json"]) is True


def test_process_directory_all_real_pairing_edge_cases(tmp_path: Path) -> None:
    payloads: dict[str, dict] = {
        # 1. Standard supplemental-metadata
        "IMG_7246.JPG.supplemental-metadata.json": _sample_photo_json("IMG_7246.JPG"),
        # 2. Truncated .supplemental-.json
        "Andrew Hara - Dec 2, 2008 05.tif.supplemental-.json": _sample_photo_json("Andrew Hara - Dec 2, 2008 05.tif", archived=True),
        # 3. 46-char truncated JSON stem vs 47-char media stem
        "CDC897F5-0517-4A78-8283-AF244DBEE8C4-6575-0000.json": _sample_photo_json("CDC897F5-0517-4A78-8283-AF244DBEE8C4-6575-000001C2C2E4DBD4.jpg"),
        # 4. 46-char truncated with (1) duplicate
        "20250820_2134_Playful Friendship Blossoms_simp.json": _sample_photo_json("20250820_2134_Playful Friendship Blossoms_simple_compose_01k35efg56f1.mp4"),
        "20250820_2134_Playful Friendship Blossoms_simp(1).json": _sample_photo_json("20250820_2134_Playful Friendship Blossoms_simple_compose_01k35efg4tek.mp4"),
        # 5. Legacy duplicate reordered: IMG_1477.JPG(1).json <-> IMG_1477(1).JPG
        "IMG_1477.JPG.json": _sample_photo_json("IMG_1477.JPG", description="first"),
        "IMG_1477.JPG(1).json": _sample_photo_json("IMG_1477.JPG", description="second"),
        # 6. -edited companion + RAW sibling
        "PXL_20220613_074148046.jpg.supplemental-metada.json": _sample_photo_json("PXL_20220613_074148046.jpg", description="jpg-meta"),
        "PXL_20220613_074148046.dng.supplemental-metada.json": _sample_photo_json("PXL_20220613_074148046.dng", description="dng-meta"),
        # 7. Live Photo pair where MOV has no own sidecar
        "IMG_3873.HEIC.supplemental-metadata.json": _sample_photo_json("IMG_3873.HEIC", description="live-heic"),
        # 8. Truncated extension .jp.json
        "00000IMG_00000_BURST20191123174727940_COVER.jp.json": _sample_photo_json("00000IMG_00000_BURST20191123174727940_COVER.jpg"),
        # 9. Extensionless Google Photos title (`12/15/11 - 1`) -> `12_15_11 - 1.jpg`
        "12_15_11 - 1.json": _sample_photo_json("12/15/11 - 1"),
        # 10. Album metadata.json + collection root JSON
        "metadata.json": {"title": "2019 AKIBA Big Island", "access": "protected", "date": {"timestamp": "1675297647"}},
        "shared_album_comments.json": {"sharedAlbumComments": [{"text": "Nice!", "creationTime": {"timestamp": "1671918948"}, "contentUrl": "https://photos.google.com/share/abc"}]},
        # 11. Unmatched sidecar (media file missing!) — MUST NOT BE DROPPED!
        "IMG_9999.MOV.supplemental-metadata.json": _sample_photo_json("IMG_9999.MOV", description="missing video meta"),
        # 12. Unmatched duplicate (1) when only non-(1) exists — MUST NOT steal IMG_7246.JPG!
        "IMG_7246.JPG.supplemental-metadata(1).json": _sample_photo_json("IMG_7246.JPG", description="missing dup"),
        # 13. Non-Takeout JSON sitting in same directory — MUST stay normal file!
        "sonix_recording.mp4.json": {"transcript": "meeting notes", "words": []},
    }
    media_files = [
        "IMG_7246.JPG",
        "Andrew Hara - Dec 2, 2008 05.tif",
        "CDC897F5-0517-4A78-8283-AF244DBEE8C4-6575-00000.jpg",
        "20250820_2134_Playful Friendship Blossoms_simpl.mp4",
        "20250820_2134_Playful Friendship Blossoms_simpl(1).mp4",
        "IMG_1477.JPG",
        "IMG_1477(1).JPG",
        "PXL_20220613_074148046.jpg",
        "PXL_20220613_074148046-edited.jpg",
        "PXL_20220613_074148046.dng",
        "IMG_3873.HEIC",
        "IMG_3873.MOV",
        "00000IMG_00000_BURST20191123174727940_COVER.jpg",
        "12_15_11 - 1.jpg",
        "sonix_recording.mp4",
    ]

    for fn in media_files:
        (tmp_path / fn).write_bytes(b"media")
    for jn, obj in payloads.items():
        (tmp_path / jn).write_text(json.dumps(obj), encoding="utf-8")

    all_names = sorted(p.name for p in tmp_path.iterdir())
    res = process_takeout_directory_sidecars(
        all_names,
        dir_rel_path="Takeout/Google Photos/2019 AKIBA Big Island",
        read_json=lambda fn: read_json_file_bounded(tmp_path / fn),
    )

    assert res.read_errors == []
    # Matched sidecars absorbed (12 media + 1 album + 1 collection = 14)
    assert "IMG_7246.JPG.supplemental-metadata.json" in res.matched_sidecar_names
    assert "Andrew Hara - Dec 2, 2008 05.tif.supplemental-.json" in res.matched_sidecar_names
    assert "CDC897F5-0517-4A78-8283-AF244DBEE8C4-6575-0000.json" in res.matched_sidecar_names
    assert "20250820_2134_Playful Friendship Blossoms_simp.json" in res.matched_sidecar_names
    assert "20250820_2134_Playful Friendship Blossoms_simp(1).json" in res.matched_sidecar_names
    assert "IMG_1477.JPG.json" in res.matched_sidecar_names
    assert "IMG_1477.JPG(1).json" in res.matched_sidecar_names
    assert "00000IMG_00000_BURST20191123174727940_COVER.jp.json" in res.matched_sidecar_names
    assert "12_15_11 - 1.json" in res.matched_sidecar_names
    assert "metadata.json" in res.matched_sidecar_names
    assert "shared_album_comments.json" in res.matched_sidecar_names

    # Verify exact pairings
    assert res.media_metadata_by_name["IMG_1477.JPG"][0]["description"] == "first"
    assert res.media_metadata_by_name["IMG_1477(1).JPG"][0]["description"] == "second"
    assert res.media_metadata_by_name["PXL_20220613_074148046.jpg"][0]["description"] == "jpg-meta"
    assert res.media_metadata_by_name["PXL_20220613_074148046.dng"][0]["description"] == "dng-meta"
    # -edited companion gets jpg-meta, not dng-meta!
    assert res.media_metadata_by_name["PXL_20220613_074148046-edited.jpg"][0]["description"] == "jpg-meta"
    assert res.media_metadata_by_name["PXL_20220613_074148046-edited.jpg"][0]["matched_via"] == "edited_variant"
    # Live Photo companion MOV inherits HEIC metadata
    assert res.media_metadata_by_name["IMG_3873.MOV"][0]["description"] == "live-heic"
    assert res.media_metadata_by_name["IMG_3873.MOV"][0]["matched_via"] == "live_photo_companion"
    # Album & collection metadata attached to folder
    assert res.folder_album_metadata is not None
    assert res.folder_album_metadata["title"] == "2019 AKIBA Big Island"
    assert res.folder_collection_metadata["shared_album_comments"]["count"] == 1

    # Unmatched sidecars preserved (NEVER dropped) and dup (1) did not steal IMG_7246.JPG
    assert set(res.unmatched_sidecars.keys()) == {
        "IMG_9999.MOV.supplemental-metadata.json",
        "IMG_7246.JPG.supplemental-metadata(1).json",
    }
    assert res.unmatched_sidecars["IMG_9999.MOV.supplemental-metadata.json"]["description"] == "missing video meta"

    # Non-Takeout JSON untouched
    assert "sonix_recording.mp4.json" in res.non_takeout_jsons
    assert "sonix_recording.mp4.json" not in res.matched_sidecar_names
    assert "sonix_recording.mp4.json" not in res.unmatched_sidecars


def test_merge_preserves_existing_exif_and_unmatched_fields() -> None:
    gt = {
        "schema": "google_takeout_photo_v1",
        "title": "IMG_0001.JPG",
        "photo_taken_time": "2023-01-31T21:20:00+00:00",
        "has_valid_gps": True,
        "gps_lat": 37.5,
        "gps_lon": -118.7,
        "description": "Takeout caption",
        "people": ["Alex Karelin"],
        "album_name": "2023 Ski",
    }
    # Existing EXIF fields MUST NOT be overwritten
    d, m, ts = merge_takeout_metadata_into_file_data(
        {"capture_time": "2023-01-31T21:20:05+00:00", "gps_lat": 37.6, "gps_lon": -118.8, "caption": "EXIF caption"},
        {"display_name": "IMG_0001.JPG"},
        gt,
    )
    assert d["capture_time"] == "2023-01-31T21:20:05+00:00"
    assert d["gps_lat"] == 37.6
    assert d["caption"] == "EXIF caption"
    assert d["google_takeout"]["gps_lat"] == 37.5
    assert m["google_people"] == ["Alex Karelin"]
    assert m["collections"] == ["2023 Ski"]
    assert ts == "2023-01-31T21:20:00+00:00"

    # Unmatched sidecar builds missing-media photo/video record cleanly
    unmatched = build_unmatched_takeout_file_fields(
        {**gt, "title": "CLIP_01.MOV"},
        sidecar_name="CLIP_01.MOV.supplemental-metadata.json",
        sidecar_rel_path="260101/Assets/CLIP_01.MOV.supplemental-metadata.json",
        sidecar_size=640,
    )
    assert unmatched["file_type"] == "video"
    assert unmatched["file_kind"] == TAKEOUT_METADATA_ONLY_KIND
    assert unmatched["display_name"] == "CLIP_01.MOV"
    assert unmatched["data"]["missing_media"] is True
    assert unmatched["data"]["metadata_only"] is True
    assert unmatched["data"]["google_takeout"]["people"] == ["Alex Karelin"]
    assert classify_takeout_media_type("CLIP_01.MP") == "photo"
    assert classify_takeout_media_type("IMG_0001.JP2") == "photo"


def test_gppufs_reconcile_parse_and_walk_takeout_sidecars_end_to_end(tmp_path: Path) -> None:
    """End-to-end GppuFileSystem test covering `_reconcile` (`ls`), `_parse` (`refresh=True`), and `_walking` (`ls(recurse=True)`)."""
    from gppu.fs.gppufs import GppuFileSystem, _INDEXES

    GppuFileSystem.clear_instance_cache()
    _INDEXES.clear()

    takeout_root = tmp_path / "Takeout" / "Google Photos"
    album_dir = takeout_root / "2019 AKIBA Big Island"
    album_dir.mkdir(parents=True)

    # Media files
    media_files = [
        "IMG_7246.JPG",
        "70ad9dd9-2679-4eff-a9e4-6372014c096d.jpg",
        "IMG_1477.JPG",
        "IMG_1477(1).JPG",
        "PXL_20220613_074148046.jpg",
        "PXL_20220613_074148046-edited.jpg",
        "IMG_3873.HEIC",
        "IMG_3873.MOV",
        "sonix.mp4",
    ]
    for fn in media_files:
        (album_dir / fn).write_bytes(b"media-bytes")

    # Sidecars + non-Takeout JSONs
    jsons = {
        "IMG_7246.JPG.supplemental-metadata.json": _sample_photo_json("IMG_7246.JPG", description="Main shot"),
        "70ad9dd9-2679-4eff-a9e4-6372014c096d.jpg.suppl.json": _sample_photo_json("70ad9dd9-2679-4eff-a9e4-6372014c096d.jpg", description="Truncated suppl"),
        "IMG_1477.JPG.json": _sample_photo_json("IMG_1477.JPG", description="First dup"),
        "IMG_1477.JPG(1).json": _sample_photo_json("IMG_1477.JPG", description="Second dup"),
        "PXL_20220613_074148046.jpg.supplemental-metada.json": _sample_photo_json("PXL_20220613_074148046.jpg", description="Pixel shot"),
        "IMG_3873.HEIC.supplemental-metadata.json": _sample_photo_json("IMG_3873.HEIC", description="Live photo"),
        "metadata.json": {"title": "2019 AKIBA Big Island", "access": "protected", "date": {"timestamp": "1675297647"}},
        "shared_album_comments.json": {"sharedAlbumComments": [{"text": "Great trip!", "creationTime": {"timestamp": "1671918948"}}]},
        "missing.MOV.supplemental-metadata.json": _sample_photo_json("missing.MOV", description="Lost video clip"),
        "sonix.mp4.json": {"transcript": "hello world", "speakers": []},
        "config.json": {"theme": "dark", "version": 2},
    }
    for jn, payload in jsons.items():
        (album_dir / jn).write_text(json.dumps(payload), encoding="utf-8")

    matched_sidecars = {
        "IMG_7246.JPG.supplemental-metadata.json",
        "70ad9dd9-2679-4eff-a9e4-6372014c096d.jpg.suppl.json",
        "IMG_1477.JPG.json",
        "IMG_1477.JPG(1).json",
        "PXL_20220613_074148046.jpg.supplemental-metada.json",
        "IMG_3873.HEIC.supplemental-metadata.json",
        "metadata.json",
        "shared_album_comments.json",
    }

    def _assert_rows(rows: list[dict], folder_info: dict, *, phase: str) -> None:
        by_name = {r["gppu"]["name"]: r for r in rows}
        # 1. Matched sidecars MUST NOT appear as standalone entries
        assert matched_sidecars.isdisjoint(by_name), f"{phase}: matched sidecars leaked: {matched_sidecars & set(by_name)}"

        # 2. Target media rows carry attached Takeout metadata, people, album collection, type, and span
        img = by_name["IMG_7246.JPG"]
        assert img["gppu"]["record"]["type"] == "photo"
        assert img["gppu"]["handlers"] == ["photo"]
        assert img["gppu"]["record"]["data"]["google_takeout"]["description"] == "Main shot"
        assert img["gppu"]["record"]["meta"]["google_people"] == ["Alex Karelin", "Irina"]
        assert img["gppu"]["record"]["meta"]["collections"] == ["2019 AKIBA Big Island"]
        assert img["gppu"]["record"]["span"] is not None

        assert by_name["70ad9dd9-2679-4eff-a9e4-6372014c096d.jpg"]["gppu"]["record"]["data"]["google_takeout"]["description"] == "Truncated suppl"
        assert by_name["IMG_1477.JPG"]["gppu"]["record"]["data"]["google_takeout"]["description"] == "First dup"
        assert by_name["IMG_1477(1).JPG"]["gppu"]["record"]["data"]["google_takeout"]["description"] == "Second dup"
        assert by_name["PXL_20220613_074148046-edited.jpg"]["gppu"]["record"]["data"]["google_takeout"]["description"] == "Pixel shot"
        assert by_name["IMG_3873.MOV"]["gppu"]["record"]["type"] == "video"
        assert by_name["IMG_3873.MOV"]["gppu"]["record"]["data"]["google_takeout"]["description"] == "Live photo"

        # 3. Folder carries album & collection metadata
        fdata = folder_info["gppu"]["record"]["data"]
        assert fdata["google_takeout_album"]["title"] == "2019 AKIBA Big Island"
        assert fdata["google_takeout_collection"]["shared_album_comments"]["count"] == 1

        # 4. Unmatched sidecar preserved with takeout_metadata_only (NEVER dropped)
        missing = by_name["missing.MOV.supplemental-metadata.json"]
        mrec = missing["gppu"]["record"]
        assert mrec["type"] == "video"
        assert mrec["kind"] == TAKEOUT_METADATA_ONLY_KIND
        assert mrec["data"]["missing_media"] is True
        assert mrec["data"]["metadata_only"] is True
        assert mrec["data"]["sidecar_only"] is True
        assert mrec["data"]["target_filename"] == "missing.MOV"
        assert mrec["data"]["sidecar_filename"] == "missing.MOV.supplemental-metadata.json"
        assert mrec["data"]["google_takeout"]["description"] == "Lost video clip"
        assert mrec["meta"]["display_name"] == "missing.MOV"
        assert mrec["meta"]["google_people"] == ["Alex Karelin", "Irina"]

        # 5. Non-Takeout JSONs remain normal plain files untouched
        for normal_json in ("sonix.mp4.json", "config.json"):
            jrec = by_name[normal_json]["gppu"]["record"]
            assert jrec["type"] == "file"
            assert jrec["kind"] is None
            assert "google_takeout" not in jrec["data"]
            assert "missing_media" not in jrec["data"]

    fs = GppuFileSystem()
    # Path A: `_reconcile` (`fs.ls(dir)`)
    listed = fs.ls(album_dir)
    _assert_rows(listed, fs.info(album_dir), phase="reconcile")

    # Path B: `_parse` (`fs.info(dir, refresh=True)`)
    refreshed_folder = fs.info(album_dir, refresh=True)
    assert refreshed_folder["gppu"]["probed"] is True
    assert refreshed_folder["gppu"]["files"] == len(media_files) + 3  # 9 media + 1 unmatched + 2 non-Takeout JSONs
    _assert_rows(fs.ls(album_dir, live=False), refreshed_folder, phase="parse")

    # Path C: `_walking` (`fs.ls(root, recurse=True)`) on a fresh directory
    GppuFileSystem.clear_instance_cache()
    _INDEXES.clear()
    idx_file = album_dir / f".{album_dir.name}.gppufs.sqlite"
    if idx_file.exists():
        idx_file.unlink()
    fs2 = GppuFileSystem()
    walked = fs2.ls(takeout_root, recurse=True)
    album_children = [r for r in walked if r["gppu"]["parent"] == fs2._key(album_dir)]
    _assert_rows(album_children, fs2.info(album_dir), phase="walking")


def test_gppufs_reconcile_cleans_up_legacy_standalone_sidecar_and_updates_photo(tmp_path: Path) -> None:
    """Re-reconciling a folder whose SQLite previously held a standalone `.supplemental-metadata.json`
    removes the standalone sidecar row and attaches Takeout metadata onto the target photo while keeping its `gppu.id`."""
    import sqlite3
    from contextlib import closing
    from gppu.fs.gppufs import GppuFileSystem, _INDEXES

    GppuFileSystem.clear_instance_cache()
    _INDEXES.clear()

    album_dir = tmp_path / "Takeout" / "Google Photos" / "2023 Ski"
    album_dir.mkdir(parents=True)
    photo_path = album_dir / "IMG_7246.JPG"
    sidecar_path = album_dir / "IMG_7246.JPG.supplemental-metadata.json"
    album_meta_path = album_dir / "metadata.json"
    photo_path.write_bytes(b"jpeg-data")

    # First index the folder BEFORE sidecars exist so SQLite holds a plain 'file' row for IMG_7246.JPG
    fs = GppuFileSystem()
    initial = fs.ls(album_dir)
    assert [r["gppu"]["name"] for r in initial] == ["IMG_7246.JPG"]
    orig_id = initial[0]["gppu"]["id"]
    assert initial[0]["gppu"]["record"]["type"] == "file"
    assert "google_takeout" not in initial[0]["gppu"]["record"]["data"]

    # Inject a legacy standalone sidecar row directly into SQLite (simulating pre-LD-652 index state)
    sidecar_path.write_text(json.dumps(_sample_photo_json("IMG_7246.JPG", description="Initial desc")), encoding="utf-8")
    album_meta_path.write_text(json.dumps({"title": "2023 Ski", "access": "protected"}), encoding="utf-8")
    [index_path] = fs.indexes(album_dir)
    legacy_row = {
        **initial[0],
        "name": sidecar_path.name,
        "gppu": {
            **initial[0]["gppu"],
            "id": "100a0101-0000-0000-0000-000000000099",
            "path": sidecar_path.name,
            "record": {"type": "file", "kind": None, "name": sidecar_path.name, "data": {}, "meta": {"size": 100}},
        },
    }
    legacy_children = [
        {"path": "IMG_7246.JPG", "type": "file", "ino": initial[0].get("ino")},
        {"path": sidecar_path.name, "type": "file", "ino": None},
    ]
    with closing(sqlite3.connect(index_path)) as db, db:
        db.execute("INSERT INTO gppufs_entries VALUES (?, ?, NULL)", (sidecar_path.name, json.dumps(legacy_row)))
        db.execute("UPDATE gppufs_entries SET children=? WHERE path='.'", (json.dumps(legacy_children),))

    # Re-open fresh GppuFileSystem and run `_reconcile` (`fs.ls`)
    GppuFileSystem.clear_instance_cache()
    _INDEXES.clear()
    fs_re = GppuFileSystem()
    assert fs_re.stored(sidecar_path) is not None

    after = fs_re.ls(album_dir)
    assert [r["gppu"]["name"] for r in after] == ["IMG_7246.JPG"]
    assert fs_re.stored(sidecar_path) is None
    photo_row = after[0]
    assert photo_row["gppu"]["id"] == orig_id
    assert photo_row["gppu"]["record"]["type"] == "photo"
    assert photo_row["gppu"]["record"]["data"]["google_takeout"]["description"] == "Initial desc"
    assert fs_re.info(album_dir)["gppu"]["record"]["data"]["google_takeout_album"]["title"] == "2023 Ski"

    # Editing the sidecar updates stored metadata on the next `ls`, and single-file `info(..., refresh=True)` keeps it
    sidecar_path.write_text(json.dumps(_sample_photo_json("IMG_7246.JPG", description="Updated desc")), encoding="utf-8")
    updated = fs_re.ls(album_dir)
    assert updated[0]["gppu"]["record"]["data"]["google_takeout"]["description"] == "Updated desc"
    refreshed_single = fs_re.info(photo_path, refresh=True)
    assert refreshed_single["gppu"]["record"]["data"]["google_takeout"]["description"] == "Updated desc"


def test_gppufs_parse_listed_zip_archive_takeout_sidecars(tmp_path: Path) -> None:
    """`_parse_listed` on a Takeout ZIP archive absorbs matched sidecars and preserves unmatched ones."""
    import zipfile
    from gppu.fs.gppufs import GppuFileSystem, _INDEXES

    GppuFileSystem.clear_instance_cache()
    _INDEXES.clear()

    archive_path = tmp_path / "takeout-2026.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("Takeout/Google Photos/Trip/IMG_0001.JPG", b"jpg")
        zf.writestr(
            "Takeout/Google Photos/Trip/IMG_0001.JPG.supplemental-metadata.json",
            json.dumps(_sample_photo_json("IMG_0001.JPG", description="Zip photo")),
        )
        zf.writestr(
            "Takeout/Google Photos/Trip/metadata.json",
            json.dumps({"title": "Trip", "access": "protected"}),
        )
        zf.writestr(
            "Takeout/Google Photos/Trip/LOST.MOV.supplemental-metadata.json",
            json.dumps(_sample_photo_json("LOST.MOV", description="Zip missing video")),
        )
        zf.writestr("Takeout/Google Photos/Trip/notes.json", json.dumps({"note": "keep me"}))

    fs = GppuFileSystem()
    members = fs.ls(archive_path, recurse=True, refresh=True)
    by_name = {r["gppu"]["name"]: r for r in members}
    assert "IMG_0001.JPG.supplemental-metadata.json" not in by_name
    assert "metadata.json" not in by_name
    assert by_name["IMG_0001.JPG"]["gppu"]["record"]["type"] == "photo"
    assert by_name["IMG_0001.JPG"]["gppu"]["record"]["data"]["google_takeout"]["description"] == "Zip photo"
    assert by_name["Trip"]["gppu"]["record"]["data"]["google_takeout_album"]["title"] == "Trip"
    lost = by_name["LOST.MOV.supplemental-metadata.json"]
    assert lost["gppu"]["record"]["type"] == "video"
    assert lost["gppu"]["record"]["kind"] == TAKEOUT_METADATA_ONLY_KIND
    assert lost["gppu"]["record"]["data"]["missing_media"] is True
    assert by_name["notes.json"]["gppu"]["record"]["type"] == "file"
