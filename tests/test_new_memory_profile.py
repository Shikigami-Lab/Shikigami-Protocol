import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.api import profiles_import, settings_ext
from src.api.new_profile import create_card
from src.memory.engine import EngineRegistry
from src.memory.v3.store import V3Store


class NewProfiles(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "profiles"
        self.root.mkdir()
        self.enterContext(patch.object(settings_ext, "_PROFILES_DIR", str(self.root)))
        self.enterContext(patch.object(settings_ext, "_ensure_bg_loops"))
        self.request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            session_manager=Mock(_sessions={}))))

    def check_store(self, pid):
        reg = EngineRegistry(self.root / pid, pid)
        version = reg.inspect()
        self.assertEqual(version.engine, "v3")
        self.assertTrue((reg.root / "memory_v3" / version.generation / "memory.sqlite3").is_file())
        V3Store(reg, version)

    async def test_new_profile_and_existing_directories(self):
        old = self.root / "sample"
        old.mkdir()
        (old / "notes").write_text("untouched")
        result = await settings_ext.create_profile(self.request, settings_ext.ProfileUpdateBody(display_name="Sample"))
        pid = result["profile_id"]
        self.assertNotEqual(pid, "sample")
        self.check_store(pid)
        self.assertFalse(json.loads((self.root / (pid + ".json")).read_bytes())["memory_config"]["enabled"])
        self.assertEqual(["notes"], [v.name for v in old.iterdir()])

    async def test_reload_does_not_upgrade_an_old_card(self):
        (self.root / "old.json").write_text("{}")
        await settings_ext.load_existing_profile("old", self.request)
        self.assertFalse((self.root / "old").exists())

    def test_initial_personality_predates_the_first_chat(self):
        from src.memory.memory_manager import MemoryManager
        from src.memory.source_policy import SourcePolicy
        from src.memory.v3 import cognition
        from src.memory.conversation_store import ConversationStore
        card = dict(profile_id="sample", base_prompt="Curator",
                    persona_evolved=dict(base_prompt="Night curator", core_anchor="Care for the exhibits."))
        create_card(self.root, "sample", card)
        home = self.root / "sample"
        chat = ConversationStore(str(home))
        self.addCleanup(chat.close)
        mid = chat.append("user", "Check the east wing")
        reg = EngineRegistry(home, "sample")
        SourcePolicy(home, reg.inspect().profile_instance).restrict("single", mid, "deny_model")
        manager = MemoryManager("sample", str(home), {"enabled":True, "vector_enabled":False})
        self.addCleanup(manager.shutdown)
        active = cognition.effective(manager, card)["persona_evolved"]
        self.assertEqual(active["base_prompt"], "Night curator")
        self.assertEqual(active["core_anchor"], "Care for the exhibits.")

    def test_import_and_collision(self):
        with patch.object(profiles_import, "PROFILES_DIR", str(self.root)):
            profiles_import._save_profile("sample", {"display_name":"Sample"})
        self.check_store("sample")
        with self.assertRaises(FileExistsError):
            create_card(self.root, "sample", {})
        self.check_store("sample")

    def test_failed_initialization_leaves_no_card(self):
        with patch("src.api.new_profile.V3Store", side_effect=OSError):
            with self.assertRaises(OSError):
                create_card(self.root, "sample", {})
        self.assertEqual(list(self.root.iterdir()), [])
