"""Tests for gppu.tui.tree and gppu.tui.tree_table: TreeEntry, and TreeTable over an adapter."""
from __future__ import annotations

import asyncio

from textual.app import App, ComposeResult
from textual.widgets import DataTable

from gppu.tui.tree import TreeAdapter, TreeEntry
from gppu.tui.tree_table import TreeTable, TreeTableColumn

# .. ── TreeEntry ────────────────────────────────────────────────────────────

class TestTreeEntry:
    def test_defaults(self):
        e = TreeEntry(id='/a', label='a')
        assert e.is_container is False
        assert e.meta == {}

    def test_meta_is_own_dict(self):
        a = TreeEntry(id='a', label='a')
        b = TreeEntry(id='b', label='b')
        a.meta['x'] = 1
        assert 'x' not in b.meta  # .. no shared default


# .. ── FilesystemAdapter ────────────────────────────────────────────────────

# .. ── GDriveAdapter (stubbed service) ──────────────────────────────────────

# .. ── TreeTable ────────────────────────────────────────────────────────────

class _TableAdapter:
    def __init__(self):
        self.folder = TreeEntry(
            id='folder',
            label='Folder',
            is_container=True,
            meta={'state': 'Not indexed'},
        )

    def root(self):
        return TreeEntry(id='root', label='Locations', is_container=True)

    def children(self, entry):
        if entry.id == 'root':
            return [TreeEntry(id='host', label='alex-pc', is_container=True)]
        if entry.id == 'host':
            return [self.folder]
        return []


class _TableApp(App):
    def __init__(self, adapter):
        super().__init__()
        self.adapter = adapter

    def compose(self) -> ComposeResult:
        yield TreeTable(
            self.adapter,
            columns=(TreeTableColumn('state', 'State', 100),),
            id='tree-table',
        )


def test_tree_table_expands_without_empty_rows_and_preserves_selection():
    async def exercise():
        adapter = _TableAdapter()
        app = _TableApp(adapter)
        async with app.run_test() as pilot:
            tree = app.query_one('#tree-table', TreeTable)
            table = tree.query_one(DataTable)
            assert table.row_count == 2

            table.focus()
            tree.select('host')
            await pilot.press('right')
            await pilot.pause()
            assert table.row_count == 3

            tree.select('folder')
            await pilot.pause()
            assert tree.selected_entry.id == 'folder'

            await pilot.press('right')
            await pilot.pause()
            assert table.row_count == 3
            assert tree.selected_entry.id == 'folder'

            await pilot.press('left')
            assert 'folder' not in tree.expanded_ids
            await pilot.press('right')
            assert 'folder' in tree.expanded_ids

            adapter.folder = TreeEntry(
                id='folder',
                label='Folder',
                is_container=True,
                meta={'state': 'Indexed'},
            )
            tree.refresh_entry('host')
            await pilot.pause()
            assert tree.selected_entry.id == 'folder'
            assert {'root', 'host', 'folder'} <= tree.expanded_ids

    asyncio.run(exercise())


def test_tree_table_rebuild_suppresses_spurious_highlights_and_preserves_scroll():
    class _ManyAdapter:
        def root(self):
            return TreeEntry(id='root', label='Root', is_container=True)

        def children(self, entry):
            if entry.id == 'root':
                return [
                    TreeEntry(id=f'item-{i}', label=f'Item {i}', is_container=True)
                    for i in range(60)
                ]
            if entry.id.startswith('item-'):
                return [TreeEntry(id=f'{entry.id}-child-{j}', label=f'Child {j}') for j in range(5)]
            return []

    highlights: list[str] = []

    class _TrackingApp(_TableApp):
        def on_tree_table_entry_highlighted(self, event: TreeTable.EntryHighlighted) -> None:
            highlights.append(event.entry.id)

    async def exercise():
        app = _TrackingApp(_ManyAdapter())
        async with app.run_test(size=(80, 20)) as pilot:
            tree = app.query_one('#tree-table', TreeTable)
            table = tree.query_one(DataTable)
            tree.select('item-30')
            await pilot.pause()
            table.scroll_to(0, 20, animate=False, immediate=True)
            await pilot.pause()
            scroll_before = table.scroll_y
            highlights.clear()

            tree.expand('item-30')
            await pilot.pause()
            assert tree.selected_entry.id == 'item-30'
            assert table.scroll_y == scroll_before
            assert highlights == [], f'spurious highlights during expand: {highlights}'

            tree.refresh_entry('item-30')
            await pilot.pause()
            assert tree.selected_entry.id == 'item-30'
            assert table.scroll_y == scroll_before
            assert highlights == [], f'spurious highlights during refresh: {highlights}'

            tree.collapse('item-30')
            await pilot.pause()
            assert tree.selected_entry.id == 'item-30'
            assert table.scroll_y == scroll_before
            assert highlights == [], f'spurious highlights during collapse: {highlights}'

    asyncio.run(exercise())


def test_tree_table_expanded_sections_have_distinct_backgrounds():
    class _SectionAdapter:
        def root(self):
            return TreeEntry(id='root', label='Locations', is_container=True)

        def children(self, entry):
            if entry.id == 'root':
                return [
                    TreeEntry(id='data', label='data', is_container=True),
                    TreeEntry(id='drive-e', label='E:', is_container=True),
                    TreeEntry(id='home', label='home', is_container=True),
                ]
            return [
                TreeEntry(id=f'{entry.id}-a', label='a'),
                TreeEntry(id=f'{entry.id}-b', label='b'),
            ]

    async def exercise():
        app = _TableApp(_SectionAdapter())
        async with app.run_test(size=(80, 24)) as pilot:
            tree = app.query_one('#tree-table', TreeTable)
            table = tree.query_one(DataTable)

            # Collapsed sections stay on default background
            assert table._row_bg == [None, None, None, None]

            tree.expand('data')
            tree.expand('drive-e')
            tree.expand('home')
            await pilot.pause()

            bg_by_id = {
                node.entry.id: table._row_bg[idx]
                for idx, node in enumerate(tree._visible)
            }
            assert bg_by_id['root'] is None
            assert bg_by_id['data'] and bg_by_id['drive-e'] and bg_by_id['home']
            assert len({bg_by_id['data'], bg_by_id['drive-e'], bg_by_id['home']}) == 3
            assert len({bg_by_id['data-a'], bg_by_id['drive-e-a'], bg_by_id['home-a']}) == 3
            # Zebra contrast inside an expanded section
            assert bg_by_id['data-a'] != bg_by_id['data-b']

    asyncio.run(exercise())
