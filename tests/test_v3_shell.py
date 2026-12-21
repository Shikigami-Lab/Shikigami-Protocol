from pathlib import Path
import unittest


STATIC = Path(__file__).resolve().parents[1] / "static"
HTML = (STATIC / "index.html").read_text(encoding="utf-8")
CHAT = (STATIC / "css/conversation.css").read_text(encoding="utf-8")
PREF = (STATIC / "css/preferences.css").read_text(encoding="utf-8")


class ShellTests(unittest.TestCase):
    def test_one_rail_preserves_component_navigation(self):
        self.assertEqual(HTML.count('class="canvas-nav"'), 1)
        self.assertTrue('id="canvas-navigation"' in HTML)
        rail = HTML.split('id="canvas-navigation"')[1].split('class="canvas-content"')[0]
        self.assertIn('v-if="!isMemoryBrowser" type="button" class="pref-search"', rail)
        self.assertIn('v-else v-for="item in prefPages"', rail)
        self.assertFalse('data-v3-page=' in HTML)
        self.assertTrue('class="mem-subtab-bar"' in (STATIC / "js/memory-v3.js").read_text(encoding="utf-8"))
        bar = PREF.split('.memory-browser .mem-subtab-bar {')[1].split('}')[0]
        for rule in ('position:absolute', 'flex-direction:column', 'overflow:auto'):
            self.assertIn(rule, bar)

    def test_shared_dimensions_and_fallback(self):
        for token in ('--shell-width', '--shell-avatar', '--shell-height'):
            for css in (CHAT, PREF):
                self.assertTrue(f'var({token})' in css, token)
        self.assertTrue('prefName.charAt(0)' in HTML.split('class="pref-role"')[1].split('</button>')[0])

    def test_mobile_menu_and_escape(self):
        self.assertTrue('aria-controls="canvas-navigation"' in HTML)
        self.assertTrue('$nextTick(() => $refs.prefToggle?.focus())' in HTML)
        self.assertTrue('$nextTick(() => $refs.prefDismiss.focus())' in HTML)
        self.assertTrue('@keydown.esc' in HTML.split('ref="settingsDialog"')[1].split('class="canvas-nav-header"')[0])
        self.assertTrue('@media(max-width:768px)' in PREF)
        self.assertTrue('.canvas-nav.is-open + .canvas-content .mem-subtab-bar' in PREF)
