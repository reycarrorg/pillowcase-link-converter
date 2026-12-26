"""Optional offline browser checks. Run after building, with Python Playwright and Chromium."""
import os
import unittest
from pathlib import Path

from playwright.sync_api import sync_playwright

DIST = Path(__file__).resolve().parents[1] / "dist"


class ImportChecks(unittest.TestCase):
    def setUp(self):
        playwright = sync_playwright().start()
        self.addCleanup(playwright.stop)
        browser = playwright.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        self.addCleanup(browser.close)
        self.page = browser.new_page(accept_downloads=True)
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.page.route("**/*", self.serve)
        self.page.add_init_script("""
          Object.defineProperty(document, 'modelContext', {value: {
            registerTool(tool) {
              if (tool.name === 'convert_pillowcase_document') window.agentConvert = tool.execute;
            }
          }});
          Object.defineProperty(navigator, 'clipboard', {value: {
            writeText: async () => { throw new Error('denied'); }
          }});
          const read = File.prototype.arrayBuffer;
          const reads = new Map();
          File.prototype.arrayBuffer = function () {
            if (!this.name.startsWith('slow')) return read.call(this);
            return new Promise((resolve, reject) => reads.set(this.name, ok =>
              ok ? resolve(new TextEncoder().encode(this.name).buffer) : reject(new Error('late error'))));
          };
          window.finish = (name, ok) => reads.get(name)(ok);
        """)
        self.page.goto("https://workbench.test/index.html")

    def serve(self, route):
        name = route.request.url.removeprefix("https://workbench.test/")
        if name in ("index.html", "app.js", "style.css"):
            route.fulfill(path=DIST / name)
        else:
            route.abort()

    def tearDown(self):
        self.assertEqual(self.errors, [])

    def pick(self, name, data=b"text"):
        self.page.set_input_files("#file-picker", {"name": name, "mimeType": "text/plain", "buffer": data})

    def test_only_latest_read_can_finish(self):
        self.pick("slow1")
        self.page.press("#document", "Control+Enter")
        self.assertIn("Wait for file", self.page.inner_text("#feedback"))
        self.pick("slow2")
        self.pick("slow3")
        self.page.evaluate("finish('slow1', true)")
        self.assertTrue(self.page.is_disabled("#convert"))
        self.page.evaluate("finish('slow3', true)")
        self.page.evaluate("finish('slow2', false)")
        self.assertEqual(self.page.input_value("#document"), "slow3")
        self.assertIn("slow3 opened", self.page.inner_text("#feedback"))
        self.assertTrue(self.page.is_enabled("#convert"))

    def test_oversized_selection_cancels_older_read(self):
        self.pick("slow")
        self.page.evaluate("""() => {
          const files = new DataTransfer();
          files.items.add(new File([new Uint8Array(10 * 1024 * 1024 + 1)], 'oversized.txt'));
          const picker = document.querySelector('#file-picker');
          picker.files = files.files;
          picker.dispatchEvent(new Event('change'));
          finish('slow', true);
        }""")
        self.assertIn("10 MB", self.page.inner_text("#feedback"))
        self.assertEqual(self.page.input_value("#document"), "")
        self.assertTrue(self.page.is_enabled("#convert"))

    def test_edits_and_cancelled_replacements_survive(self):
        self.pick("slow")
        replace = "async () => {try { await agentConvert({text:'replace'}); } catch(e) {return e.message;} }"
        self.assertIn("Wait for file", self.page.evaluate(replace))
        self.page.fill("#document", "unsaved")
        self.assertTrue(self.page.is_enabled("#convert"))
        self.page.evaluate("finish('slow', true)")
        self.page.once("dialog", lambda dialog: dialog.dismiss())
        self.assertIn("cancelled", self.page.evaluate(replace))
        self.assertEqual(self.page.input_value("#document"), "unsaved")
        self.page.once("dialog", lambda dialog: dialog.accept())
        self.page.evaluate(replace)
        self.assertEqual(self.page.input_value("#document"), "replace")

    def test_denied_clipboard_and_actual_downloads(self):
        source = "Café 🎵\r\nhttps://pillows.su/f/" + "0123456789abcdef" * 2 + "\r\n"
        expected = source.replace("pillows.su/f/", "api.pillows.su/api/download/")
        for encoding in ("utf-8", "utf-8-sig", "utf-16le", "utf-16be", "utf-32le", "utf-32be"):
            with self.subTest(encoding=encoding):
                self.page.reload()
                prefix = "" if encoding.startswith("utf-8") else "\ufeff"
                self.pick("input.txt", (prefix + source).encode(encoding))
                self.page.wait_for_function("document.querySelector('#file-name').textContent === 'input.txt'")
                self.page.click("#convert")
                self.page.click("#copy")
                self.assertIn("denied", self.page.inner_text("#feedback"))
                self.page.click("#select-output")
                self.assertTrue(self.page.eval_on_selector("#output",
                    "el => el.value.length > 0 && el.selectionStart === 0 && el.selectionEnd === el.value.length"))
                self.page.click("#tab-document")
                with self.page.expect_download() as event:
                    self.page.click("#export")
                self.assertEqual(event.value.path().read_bytes(), (prefix + expected).encode(encoding))


if __name__ == "__main__":
    unittest.main()
