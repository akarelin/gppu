"""Tests for `gppu.fs.markdown` frontmatter, OpenViking metadata, and Obsidian vault primitives."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from gppu.core import Flags
from gppu.fs.markdown import (
    build_markdown_ld_meta,
    derive_file_class,
    derive_frontmatter_span,
    derive_markdown_title,
    extract_frontmatter_wikilinks,
    extract_ov_links,
    merge_markdown_meta,
    normalize_tags,
    obsidian_open_url,
    parse_markdown_frontmatter,
    parse_ov_memory_fields,
    parse_ov_tags,
    read_markdown_frontmatter_file,
    resolve_obsidian_wikilink,
    scan_markdown_tree,
)


def test_parse_frontmatter_preserves_timestamps_nested_and_ignores_body() -> None:
    text = (
        "\ufeff---\r\n"
        "fileClass: Standard\r\n"
        "created: 2026-10-23T02:27\r\n"
        "updated: 2026-12-08\r\n"
        "tags:\r\n"
        "  - ld\r\n"
        "  - spec\r\n"
        "links:\r\n"
        "  previousVersion: \"[[_Standards/Linked Data/Superseded/Linked Data 0.3.2|Linked Data 0.3.2]]\"\r\n"
        "  related:\r\n"
        "    - \"[[Lake]]\"\r\n"
        "    - \"[[gppufs]]\"\r\n"
        "---\r\n"
        "# Body heading\r\n"
        "---\r\n"
        "::: invalid yaml in body should never be parsed :::\r\n"
        "[[BodyLinkShouldNotBeExtracted]]\r\n"
    )
    fm = parse_markdown_frontmatter(text, source="Linked Data.md")
    assert fm["fileClass"] == "Standard"
    assert fm["created"] == "2026-10-23T02:27"
    assert fm["updated"] == "2026-12-08"
    assert isinstance(fm["created"], str)
    assert isinstance(fm["updated"], str)
    assert fm["tags"] == ["ld", "spec"]
    assert fm["links"]["related"] == ["[[Lake]]", "[[gppufs]]"]


def test_parse_frontmatter_empty_missing_and_errors() -> None:
    assert parse_markdown_frontmatter("") == {}
    assert parse_markdown_frontmatter("# Just a heading\nNo frontmatter\n") == {}
    assert parse_markdown_frontmatter("---\n---\n# Empty block\n") == {}

    with pytest.raises(ValueError, match="no closing ---"):
        parse_markdown_frontmatter("---\ntitle: Unclosed\nbody text", source="bad.md")

    with pytest.raises(ValueError, match="must be a mapping"):
        parse_markdown_frontmatter("---\n- a\n- b\n---\n", source="list.md")

    with pytest.raises(yaml.YAMLError):
        parse_markdown_frontmatter("---\ntitle: [broken\n---\n", source="yaml.md")


def test_derive_span_title_tags_and_fileclass() -> None:
    fm = {
        "name": "Fallback Name",
        "title": "Primary Title",
        "tags": "single-tag",
        "created": "2026-08-27T19:42",
        "updated": "2026-09-01",
        "metadata": {"fileClass": "Document"},
    }
    assert derive_markdown_title(fm, "stem") == "Primary Title"
    assert derive_markdown_title({"name": "Only Name"}, "stem") == "Only Name"
    assert derive_markdown_title({}, "stem") == "stem"
    assert normalize_tags(fm["tags"]) == ["single-tag"]
    assert normalize_tags(["a", "b", "a", None, ""]) == ["a", "b"]
    assert derive_file_class(fm) == "Document"

    span = derive_frontmatter_span(fm)
    assert span is not None
    # 2026-08-27T19:42 America/Los_Angeles (PDT = -07:00) -> 2026-08-28T02:42:00Z
    # 2026-09-01 midnight America/Los_Angeles (PDT = -07:00) -> 2026-09-01T07:00:00Z
    assert span.start == datetime(2026, 8, 28, 2, 42, tzinfo=UTC)
    assert span.end == datetime(2026, 9, 1, 7, 0, tzinfo=UTC)

    date_only_span = derive_frontmatter_span({"date": "2026-09-01"})
    assert date_only_span is not None
    assert date_only_span.start == datetime(2026, 9, 1, 7, 0, tzinfo=UTC)
    assert date_only_span.end == datetime(2026, 9, 1, 7, 0, tzinfo=UTC)


def test_parse_ov_memory_fields_and_links() -> None:
    text = """# Experience
## Situation
Body mentions <!-- MEMORY_FIELDS --> in prose.

<!-- MEMORY_FIELDS
{
  "experience_name": "markdown_frontmatter_with_metadata_property",
  "status": "draft",
  "version": 2,
  "source_archive_uri": "viking://user/alex/sessions/s1/history/archive_001",
  "links": [
    {
      "from_uri": "viking://user/alex/memories/experiences/markdown_frontmatter_with_metadata_property.md",
      "to_uri": "viking://user/alex/memories/trajectories/traj1.md",
      "link_type": "derived_from",
      "weight": 1.0,
      "description": "Derived from trajectory"
    },
    {
      "from_uri": "viking://user/alex/memories/experiences/markdown_frontmatter_with_metadata_property.md",
      "to_uri": "viking://user/alex/memories/cases/case1.md",
      "link_type": "related_to",
      "weight": 0.4
    }
  ]
}
-->
"""
    mf = parse_ov_memory_fields(text)
    assert mf["experience_name"] == "markdown_frontmatter_with_metadata_property"
    assert mf["version"] == 2

    links = extract_ov_links(
        mf,
        source_uri="viking://user/alex/memories/experiences/markdown_frontmatter_with_metadata_property.md",
    )
    assert [(l.to_uri, l.link_type, l.ov_link_type) for l in links] == [
        ("viking://user/alex/memories/trajectories/traj1.md", "derived_from", "derived_from"),
        ("viking://user/alex/memories/cases/case1.md", "related_to", "related_to"),
        ("viking://user/alex/sessions/s1/history/archive_001", "derived_from", "source_archive_uri"),
    ]


def test_parse_ov_tags() -> None:
    tags, kv = parse_ov_tags(["epic=meta", "project=ontology", "project=lake", "standalone", "epic=meta"])
    assert tags == ["epic=meta", "project=ontology", "project=lake", "standalone"]
    assert kv == {"epic": "meta", "project": ["ontology", "lake"]}


def test_extract_frontmatter_wikilinks_and_obsidian_resolution() -> None:
    fm = {
        "project": "[[KG/Grouping/Suntrust]]",
        "links": {
            "previousVersion": "[[_Standards/Linked Data/Superseded/Linked Data 0.3.2|v0.3.2]]",
            "related": ["[[Lake]]", "[[Duplicate]]", "[[_Standards/Linked Data/Time#Span|Time]]"],
        },
        "ov_ref": "viking://resources/projects/lake",
    }
    refs = extract_frontmatter_wikilinks(fm)
    by_target = {r.target: r for r in refs}
    assert by_target["KG/Grouping/Suntrust"].link_type == "references"
    assert by_target["_Standards/Linked Data/Superseded/Linked Data 0.3.2"].link_type == "derived_from"
    assert by_target["_Standards/Linked Data/Superseded/Linked Data 0.3.2"].alias == "v0.3.2"
    assert by_target["Lake"].link_type == "related_to"
    assert by_target["viking://resources/projects/lake"].target_scheme == "viking"

    rel_map = {
        "kg/grouping/suntrust.md": "obsidian://_/KG/Grouping/Suntrust.md",
        "_standards/linked data/time.md": "obsidian://_/_Standards/Linked Data/Time.md",
        "projects/lake.md": "obsidian://_/Projects/Lake.md",
        "a/duplicate.md": "obsidian://_/a/Duplicate.md",
        "b/duplicate.md": "obsidian://_/b/Duplicate.md",
    }
    stem_map = {
        "suntrust": ["obsidian://_/KG/Grouping/Suntrust.md"],
        "time": ["obsidian://_/_Standards/Linked Data/Time.md"],
        "lake": ["obsidian://_/Projects/Lake.md"],
        "duplicate": ["obsidian://_/a/Duplicate.md", "obsidian://_/b/Duplicate.md"],
    }
    assert resolve_obsidian_wikilink("KG/Grouping/Suntrust", note_uri_by_rel_ci=rel_map, note_uris_by_stem_ci=stem_map) == "obsidian://_/KG/Grouping/Suntrust.md"
    assert resolve_obsidian_wikilink("_Standards/Linked Data/Time#Span", note_uri_by_rel_ci=rel_map, note_uris_by_stem_ci=stem_map) == "obsidian://_/_Standards/Linked Data/Time.md"
    assert resolve_obsidian_wikilink("Lake", note_uri_by_rel_ci=rel_map, note_uris_by_stem_ci=stem_map) == "obsidian://_/Projects/Lake.md"
    # Ambiguous stem must NOT guess
    assert resolve_obsidian_wikilink("Duplicate", note_uri_by_rel_ci=rel_map, note_uris_by_stem_ci=stem_map) is None


def test_build_and_merge_markdown_ld_meta_protects_reserved_and_cleans_stale() -> None:
    fm1 = {
        "uri": "https://evil-override.example/should-stay-inside-frontmatter-only",
        "display_name": "Evil Display",
        "fileClass": "Concept",
        "status": "draft",
        "old_prop": "v1",
        "tags": ["alpha"],
    }
    meta1 = build_markdown_ld_meta(
        fm1,
        base_meta={
            "display_name": "Note.md",
            "uri": "obsidian://_/KG/Note.md",
            "location_uri": "obsidian://_",
            "managed_by": "dagster26_fs_md",
            "sources": ["obsidian"],
        },
        obsidian_info={"vault": "_", "note_path": "KG/Note.md", "open_url": obsidian_open_url("_", "KG/Note.md")},
    )
    assert meta1["display_name"] == "Note.md"
    assert meta1["uri"] == "obsidian://_/KG/Note.md"
    assert meta1["frontmatter"]["uri"] == "https://evil-override.example/should-stay-inside-frontmatter-only"
    assert meta1["fileClass"] == "Concept"
    assert meta1["old_prop"] == "v1"
    assert meta1["tags"] == ["alpha"]

    # Simulate user adding a manual LD annotation in meta, and frontmatter dropping `old_prop`
    prev_with_user = {**meta1, "user_note": "keep me"}
    fm2 = {"fileClass": "Concept", "new_prop": "v2", "tags": ["beta"]}
    meta2 = build_markdown_ld_meta(
        fm2,
        base_meta={
            "display_name": "Note.md",
            "uri": "obsidian://_/KG/Note.md",
            "location_uri": "obsidian://_",
            "managed_by": "dagster26_fs_md",
            "sources": ["obsidian"],
        },
    )
    merged = merge_markdown_meta(prev_with_user, meta2)
    assert "old_prop" not in merged
    assert merged["new_prop"] == "v2"
    assert merged["user_note"] == "keep me"
    assert merged["tags"] == ["beta"]


def test_scan_markdown_tree_read_only_handles_obsidian_slop_and_bad_yaml(tmp_path: Path) -> None:
    (tmp_path / ".obsidian").mkdir()
    (tmp_path / ".obsidian" / "ignored.md").write_text("---\ntitle: Ignored\n---\n", encoding="utf-8")
    (tmp_path / "Projects").mkdir()
    (tmp_path / "Projects" / "Alpha.md").write_text(
        "---\nfileClass: Tasks/Project\ntitle: Alpha Project\ntags: [work, active]\nrelated: \"[[Beta]]\"\n---\n# Alpha\n",
        encoding="utf-8",
    )
    (tmp_path / "Projects" / "Broken.md").write_text(
        "---\nunclosed: true\nno closing delimiter\n",
        encoding="utf-8",
    )
    (tmp_path / "Projects" / ".slop").mkdir()
    (tmp_path / "Projects" / ".slop" / "Old.md").write_text("---\nfileClass: fileClass\n---\n", encoding="utf-8")

    nodes = scan_markdown_tree(tmp_path, vault_name="_")
    by_rel = {n.rel_path: n for n in nodes}

    assert ".obsidian/ignored.md" not in by_rel
    assert "Projects" in by_rel and by_rel["Projects"].is_dir
    assert "Projects/Alpha.md" in by_rel
    alpha = by_rel["Projects/Alpha.md"]
    assert alpha.file_type == "markdown"
    assert alpha.file_kind == "obsidian_note"
    assert alpha.file_class == "Tasks/Project"
    assert alpha.doc_title == "Alpha Project"
    assert alpha.frontmatter_error is None
    assert alpha.tags == ("work", "active")
    assert alpha.obsidian_info is not None
    assert alpha.obsidian_info["open_url"] == "obsidian://open?vault=_&file=Projects%2FAlpha"
    assert len(alpha.wikilinks) == 1 and alpha.wikilinks[0].target == "Beta"

    # Malformed YAML does NOT crash scan; records visible error
    broken = by_rel["Projects/Broken.md"]
    assert broken.frontmatter == {}
    assert broken.frontmatter_error is not None and "no closing ---" in broken.frontmatter_error

    # `.slop` folder & notes get Flags.HIDDEN
    assert by_rel["Projects/.slop"].flags & int(Flags.HIDDEN)
    old = by_rel["Projects/.slop/Old.md"]
    assert old.flags & int(Flags.HIDDEN)
    assert old.file_kind == "obsidian_fileclass"

    # File-based reader works directly
    assert read_markdown_frontmatter_file(tmp_path / "Projects" / "Alpha.md")["fileClass"] == "Tasks/Project"
