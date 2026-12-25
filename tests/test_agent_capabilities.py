import unittest
from types import SimpleNamespace
from src.agent.settings import normalize_settings
from src.agent.capabilities import capabilities, native_tools, business_tools, capability_context


class CapabilityTests(unittest.TestCase):
    def test_explicit_persona_capability_overrides_global_defaults(self):
        for default in (False, True):
            for override in (None, False, True):
                settings = normalize_settings({'enabled': default, 'workspace_enabled': default})
                profile = {'tool_configs': {'agent': {'workspace_enabled': override}}}
                expected = default if override is None else override
                self.assertEqual(capabilities(settings, profile)['workspace_enabled'], expected)
    def test_character_tool_master_switch_restricts_all_capabilities(self):
        settings = normalize_settings(dict.fromkeys(('workspace_enabled', 'code_enabled', 'web_enabled', 'history_enabled'), True))
        profile = {'tool_configs': {'agent': {'enabled': False}}}
        self.assertFalse(any(capabilities(settings, profile).values()))

    def test_prompt_uses_registered_mcp_names(self):
        access = dict.fromkeys(('workspace_enabled', 'code_enabled', 'web_enabled', 'history_enabled'), True)
        prompt = capability_context(access)
        catalog = prompt.split('Available capabilities: ', 1)[1].split('. ', 1)[0].split(', ')
        self.assertEqual(catalog, native_tools(access) + [
            'mcp__shikigami__' + name for name in business_tools(access)])
        self.assertIn('use mcp__shikigami__task_context before acting', prompt)
        self.assertNotIn('use task_context before acting', prompt)

    def test_memory_search_permission_is_separate_from_original_history(self):
        settings = normalize_settings({"enabled": True, "history_enabled": True})
        self.assertNotIn("memory_search", business_tools(capabilities(settings, {})))
        profile = {"tool_configs": {"agent": {"memory_enabled": True, "history_enabled": False}}}
        access = capabilities(settings, profile)
        self.assertIn("memory_search", business_tools(access))
        self.assertNotIn("history_search", business_tools(access))
        self.assertIn("mcp__shikigami__memory_search", capability_context(access))

    def test_original_chat_lookup_guidance_respects_history_permission(self):
        enabled = capability_context(capabilities({"history_enabled": True}, {}))
        self.assertIn('order="relevance"', enabled)
        self.assertIn("history_context", enabled)
        self.assertNotIn("memory_search", enabled)
        disabled = capability_context(capabilities({"memory_enabled": True}, {}))
        self.assertNotIn("history_search", disabled)
        self.assertNotIn('order="relevance"', disabled)

    def test_shared_reference_handoff_is_only_for_enabled_history(self):
        from src.agent.chat_routing import dispatch_instruction, DISPATCH_INSTRUCTION
        self.assertEqual(dispatch_instruction(False), DISPATCH_INSTRUCTION)
        self.assertIn("history_search", dispatch_instruction(True))

    def test_source_choice_is_permission_scoped_and_not_a_fixed_handoff(self):
        from src.agent.chat_routing import dispatch_instruction
        for history in (True, False):
            for web in (True, False):
                access = capabilities({"web_enabled": web, "history_enabled": history}, {})
                routing = dispatch_instruction(history, web_enabled=web)
                for prompt in (routing, capability_context(access)):
                    self.assertEqual("history_search" in prompt, history)
                    self.assertEqual("web_search" in prompt, web)
                self.assertEqual(routing.count("<shikigami-task>"), 1)
                self.assertEqual("switch to web_search" in capability_context(access), history and web)
                if web:
                    self.assertIn("private context", routing)
                    self.assertIn("Respect refusals", routing)

    def test_history_routing_distinguishes_format_from_missing_facts(self):
        from src.agent.chat_routing import dispatch_instruction
        rules = dispatch_instruction(True)
        self.assertIn("response medium", rules)
        self.assertIn("specific shared fact", rules)
        self.assertNotIn("history_search", dispatch_instruction(False))

    def test_reflection_worker_keeps_delivery_in_the_conversation_layer(self):
        access = capabilities({"workspace_enabled": True}, {})
        self.assertIn("If only communication remains, use no tools",
                      capability_context(access, origin="reflection"))
        self.assertNotIn("If only communication remains", capability_context(access))
        access["web_enabled"] = True
        private = capability_context(access, origin="reflection")
        self.assertNotIn("web_search", private)
        self.assertNotIn("web_fetch", private)
        self.assertTrue(access["web_enabled"])

    def test_new_access_is_opt_in_and_code_requires_workspace(self):
        settings = normalize_settings({'enabled': True})
        self.assertFalse(settings['workspace_enabled'])
        self.assertEqual(native_tools(capabilities(settings, {})), [])
        with self.assertRaises(ValueError):
            normalize_settings({'code_enabled': True})

    def test_profile_can_override_global_defaults(self):
        settings = normalize_settings({'workspace_enabled': True, 'code_enabled': True})
        c = capabilities(settings, {'tool_configs': {'agent': {'code_enabled': False, 'web_enabled': True}}})
        self.assertFalse(c['code_enabled'])
        self.assertTrue(c['web_enabled'])
        self.assertIn('write', native_tools(c))
        self.assertNotIn('bash', native_tools(c))

    def test_explicit_native_catalog(self):
        c = capabilities(normalize_settings({'workspace_enabled': True, 'code_enabled': True, 'web_enabled': True}), {})
        self.assertEqual(set(native_tools(c)), {'read', 'write', 'edit', 'glob', 'grep', 'bash', 'job_output', 'job_kill', 'web_fetch'})
