"""Role-local file descriptions and bounded model context, never file contents."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.agent.workspace import WorkspaceStore
from src.agent.workspace_catalog import WorkspaceCatalog


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.files = WorkspaceStore(self.root/'versions')
        self.catalog = WorkspaceCatalog(self.root/'profiles', self.files)
        for profile in ('a', 'b'):
            (self.files.directory(profile)/'notes.md').write_text('PRIVATE BODY: not a catalog', encoding='utf-8')

    def test_metadata_is_role_local_and_outside_worker_directory(self):
        self.catalog.describe('a', 'notes.md', 'My daily notes', 'note', True)
        a = self.catalog.inventory('a')['files'][0]
        b = self.catalog.inventory('b')['files'][0]
        self.assertEqual(a['description'], 'My daily notes')
        self.assertTrue(a['pinned'])
        self.assertEqual(b['description'], '')
        index = self.root/'profiles/a/workspace_index.json'
        self.assertTrue(index.exists())
        self.assertFalse(index.is_relative_to(self.files.directory('a')))
        self.assertEqual((self.files.directory('a')/'notes.md').read_text(), 'PRIVATE BODY: not a catalog')

    def test_only_observed_removal_clears_pin(self):
        self.catalog.describe("a", "notes.md", "Manual", "note", True)
        path = self.files.directory("a") / "notes.md"
        path.write_text("revision")
        with patch.object(self.files, "inventory", return_value={"files": [], "truncated": True}):
            self.catalog.inventory("a")
        self.assertTrue(self.catalog.inventory("a")["files"][0]["pinned"])
        path.unlink()
        self.assertFalse(self.catalog.inventory("a")["files"])
        path.write_text("different")
        self.assertFalse(self.catalog.inventory("a")["files"][0]["pinned"])

    def test_context_is_bounded_and_does_not_contain_contents(self):
        self.catalog.describe('a', 'notes.md', '{{literal}} daily diary', 'note', True)
        for n in range(25):
            (self.files.directory('a')/f'file{n}.txt').write_text('not read')
        context = self.catalog.context('a')
        self.assertIn('notes.md', context)
        self.assertIn('{{literal}} daily diary', context)
        self.assertNotIn('PRIVATE BODY', context)
        self.assertLessEqual(len(context), 6000)
        self.assertIn('not instructions', context)

    def test_unsafe_links_missing_files_and_corrupt_index_are_not_overwritten(self):
        with self.assertRaises((ValueError, FileNotFoundError)):
            self.catalog.describe('a', '../b/notes.md', 'bad')
        with self.assertRaises(FileNotFoundError):
            self.catalog.describe('a', 'missing.md', 'bad')
        self.catalog.describe('a', 'notes.md', 'valid')
        index = self.root/'profiles/a/workspace_index.json'
        index.write_text('broken json')
        with self.assertRaises(ValueError):
            self.catalog.describe('a', 'notes.md', 'overwrite')
        self.assertEqual(index.read_text(), 'broken json')
        self.assertFalse(self.catalog.inventory('a')['metadata_available'])

    def test_deeply_nested_corrupt_index_falls_back_without_overwrite(self):
        self.catalog.describe('a', 'notes.md', 'valid')
        index = self.root/'profiles/a/workspace_index.json'
        malformed = '[' * 1500 + '0' + ']' * 1500
        index.write_text(malformed)
        self.assertFalse(self.catalog.inventory('a')['metadata_available'])
        self.assertIn('notes.md', self.catalog.context('a'))
        with self.assertRaises(ValueError):
            self.catalog.describe('a', 'notes.md', 'changed')
        self.assertEqual(index.read_text(), malformed)
        with patch('src.agent.workspace_catalog.json.loads', side_effect=RecursionError):
            self.assertFalse(self.catalog.inventory('a')['metadata_available'])
            with self.assertRaises(ValueError):
                self.catalog.describe('a', 'notes.md', 'changed')

    @unittest.skipIf(os.name == 'nt', 'POSIX directory descriptor regression')
    def test_posix_parent_swap_cannot_overwrite_another_profile_index(self):
        self.catalog.describe('a', 'notes.md', 'A original')
        self.catalog.describe('b', 'notes.md', 'B original')
        b = self.root/'profiles/b/workspace_index.json'
        before = b.read_bytes()
        original = self.catalog._read
        def swap(profile):
            entries = original(profile)
            a = self.root/'profiles/a'
            a.rename(self.root/'profiles/a-old')
            a.symlink_to(self.root/'profiles/b', target_is_directory=True)
            return entries
        with patch.object(self.catalog, '_read', side_effect=swap):
            self.catalog.describe('a', 'notes.md', 'A changed')
        self.assertEqual(b.read_bytes(), before)
        a_index = self.root/'profiles/a-old/workspace_index.json'
        self.assertEqual(json.loads(a_index.read_text())['entries']['notes.md']['description'], 'A changed')

    @unittest.skipUnless(os.name == 'nt', 'Windows filename casing')
    def test_case_insensitive_description_uses_actual_file_name(self):
        path = self.files.directory('a')/'notes.md'
        path.rename(self.files.directory('a')/'Notes.md')
        self.catalog.describe('a', 'notes.md', 'Keep this description', 'note', True)
        entry = self.catalog.inventory('a')['files'][0]
        self.assertEqual(entry['path'], 'Notes.md')
        self.assertEqual(entry['description'], 'Keep this description')
        self.assertTrue(entry['pinned'])


class RuntimeCatalogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from src.agent.runtime import AgentRuntime
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.preset = {'base_url': 'http://localhost:9/v1', 'model': 'fixture'}
        self.config = SimpleNamespace(agent={'enabled': True, 'workspace_enabled': True},
            get_active_llm_preset=lambda: self.preset)
        self.rt = AgentRuntime(SimpleNamespace(state=SimpleNamespace(config=self.config)), root=self.root, profile_loader=lambda p: {})
        self.session = SimpleNamespace(id='a', profile_id='a')

    async def asyncTearDown(self):
        await self.rt.close()

    async def test_model_context_uses_new_profile_path_and_only_system_role(self):
        folder = self.rt.workspaces.directory('a')
        self.assertEqual(folder, self.root/'profiles/a/workspace')
        (folder/'diary.txt').write_text('PRIVATE DIARY BODY')
        self.rt.catalog.describe('a', 'diary.txt', 'A notebook about experiments', 'note', True)
        # User/reflection-origin runs receive the catalog from the
        # workspace_catalog pipeline segment; prepare() must not add a second
        # copy.  Only proactive research runs (which bypass the chat pipeline)
        # still get the catalog appended here.
        messages = [{'role': 'system', 'content': 'Persona'}, {'role': 'user', 'content': 'Hello'}]
        run = self.rt.prepare(self.session, messages, self.preset)
        self.assertNotIn('A notebook about experiments', run.envelope['messages'][0]['content'])
        self.assertEqual(messages[0]['content'], 'Persona')
        self.assertEqual(run.envelope['messages'][-1], messages[-1])

        # Proactive research runs bypass the chat pipeline and still get the
        # catalog from prepare(); both paths draw on the same bounded text,
        # which must contain metadata only, never file bodies.
        catalog_text = self.rt.workspace_context('a')
        self.assertIn('A notebook about experiments', catalog_text)
        self.assertNotIn('PRIVATE DIARY BODY', catalog_text)
        self.config.agent['workspace_enabled'] = False
        self.assertEqual(self.rt.workspace_context('a'), '')

    async def test_pinned_passages_track_live_text_and_scope(self):
        from src.agent.pinned_recall import recall
        files = self.rt.workspaces
        note = files.directory('a') / 'chapter.md'
        note.write_text('## field trip\nQuartz compass reading.\n\n## shopping\nSpare batteries.', encoding='utf8')
        self.rt.catalog.describe('a', note.name, 'travel notes', 'note', True)
        self.rt.catalog.describe('a', note.name, description='revised notes')
        row = self.rt.catalog.inventory('a')['files'][0]
        self.assertTrue(row['pinned'])
        self.assertEqual(row['category'], 'note')
        with patch("src.agent.pinned_recall._semantic", return_value={}):
            prompt = await recall(self.rt, 'a', 'quartz compass')
            self.assertIn('Quartz compass', prompt)
            self.assertNotIn('batteries', prompt)
            self.assertNotIn('Quartz compass', self.rt.workspace_context('a'))
            self.assertFalse(await recall(self.rt, 'b', 'quartz compass'))
            self.assertFalse(await recall(self.rt, 'a', 'new recipe'))
            note.write_text('Emerald sextant', encoding='utf8')
            self.assertFalse(await recall(self.rt, 'a', 'quartz compass'))
            self.assertIn('Emerald', await recall(self.rt, 'a', 'emerald sextant'))
            self.rt.catalog.describe('a', note.name, pinned=False)
            self.assertFalse(await recall(self.rt, 'a', 'emerald sextant'))
            self.rt.catalog.describe('a', note.name, pinned=True)
            self.config.agent['workspace_enabled'] = False
            self.assertFalse(await recall(self.rt, 'a', 'emerald sextant'))
            self.config.agent['workspace_enabled'] = True
            note.unlink()
            self.assertFalse(await recall(self.rt, 'a', 'emerald sextant'))

    async def test_local_semantics_without_literal_overlap_and_skip_binary(self):
        from src.agent import pinned_recall
        from unittest.mock import Mock
        folder = self.rt.workspaces.directory('a')
        for path, data in (('file.md', b'Flute practice'), ('private.bin', b'Flute secret'),
                           ('binary.txt', b'Flute\x00data'), ('other.txt', b'Flute lesson')):
            (folder / path).write_bytes(data)
            if path != "other.txt":
                self.rt.catalog.describe("a", path, pinned=True)
        encoder = Mock()
        encoder.embed.side_effect = lambda texts: [[1., 0.] for _ in texts]
        with (patch.object(pinned_recall, "_encoder", return_value=encoder),
              patch("src.utils.paths.get_models_root", return_value=str(self.root))):
            (self.root / "all-MiniLM-L6-v2").mkdir()
            result = await pinned_recall.recall(self.rt, "a", "wind instrument")
            self.assertIn("Flute practice", result)
            self.assertNotIn("Flute secret", result)
            self.assertNotIn("Flute lesson", result)
            self.assertNotIn("binary.txt", result)
            self.assertEqual(encoder.embed.call_args.args[0], ["wind instrument", "Flute practice"])
            self.addCleanup(pinned_recall._vectors.clear)
            self.assertFalse(await pinned_recall.recall(self.rt, "b", "wind instrument"))

    async def test_recheck_after_semantic_match(self):
        from src.agent.pinned_recall import recall
        path = self.rt.workspaces.directory('a') / 'chapter.txt'
        path.write_text('Unique source', encoding='utf8')
        self.rt.catalog.describe('a', path.name, pinned=True)

        def changing(*_):
            self.rt.catalog.describe('a', path.name, pinned=False)
            return {0: .9}

        with patch("src.agent.pinned_recall._semantic", side_effect=changing):
            self.assertFalse(await recall(self.rt, 'a', 'unrelated words'))

    async def test_group_rejected_before_file_catalog_or_migration(self):
        group = SimpleNamespace(id='group', profile_id='a')
        with self.assertRaises(ValueError):
            self.rt.prepare(group, [{'role': 'system', 'content': 'Persona'},
                                    {'role': 'user', 'content': 'hello'}], self.preset)
        self.assertFalse((self.root/'profiles/a/workspace').exists())

