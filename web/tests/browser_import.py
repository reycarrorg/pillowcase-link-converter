"""Optional offline browser checks. Run after building, with Python Playwright and Chromium."""
import os
import unittest
from pathlib import Path

from playwright.sync_api import sync_playwright

DIST = Path(__file__).resolve().parents[1] / "dist"
LINK = "https://pillows.su/f/" + "0123456789abcdef" * 2


class BrowserChecks(unittest.TestCase):
    def setUp(self):
        playwright = sync_playwright().start()
        self.addCleanup(playwright.stop)
        browser = playwright.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        self.addCleanup(browser.close)
        context = browser.new_context(accept_downloads=True)
        self.page = context.new_page()
        self.errors = []
        context.on("weberror", lambda event: self.errors.append(str(event.error)))
        context.route("**/*", self.serve)
        context.add_init_script("""
          Object.defineProperty(document, 'modelContext', {value: {
            registerTool(tool) {
              if (tool.name === 'convert_pillowcase_document') window.agentConvert = tool.execute;
              if (tool.name === 'read_pillowcase_conversion_result') window.agentRead = tool.execute;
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
          window.delayNextHash = () => {
            const digest = SubtleCrypto.prototype.digest;
            SubtleCrypto.prototype.digest = function (...args) {
              SubtleCrypto.prototype.digest = digest;
              return new Promise(resolve => {
                window.releaseHash = () => resolve(digest.apply(this, args));
              });
            };
          };
          window.savedTexts = () => new Promise((resolve, reject) => {
            const req = indexedDB.open('pillowcase.history.v1', 1);
            req.onupgradeneeded = () => req.result.createObjectStore('runs', {keyPath: 'id'});
            req.onerror = () => reject(req.error);
            req.onsuccess = () => {
              const all = req.result.transaction('runs').objectStore('runs').getAll();
              all.onsuccess = () => resolve(all.result.map(run => run.originalText));
              all.onerror = () => reject(all.error);
              req.result.close();
            };
          });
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

    def wait_for_runs(self, count):
        self.page.wait_for_function("n => Number(document.querySelector('#history-count').textContent) === n",
                                    arg=count, timeout=5000)

    def start_delayed_conversion(self):
        self.page.evaluate("delayNextHash()")
        self.page.fill("#document", LINK)
        self.page.click("#convert")
        self.page.wait_for_function("() => !!window.releaseHash")

    def test_agent_receives_its_own_preview_after_later_manual_conversion(self):
        self.page.evaluate("text => { delayNextHash(); window.reply = agentConvert({text}); }", LINK)
        self.page.wait_for_function("() => !!window.releaseHash")
        self.page.fill("#document", "Later note " + LINK + " " + LINK)
        self.page.click("#convert")
        self.wait_for_runs(1)
        self.page.fill("#document", "Unconverted edit")
        self.page.evaluate("releaseHash()")
        reply = self.page.evaluate("reply")
        self.assertEqual(reply["documentPreview"], LINK.replace("pillows.su/f/", "api.pillows.su/api/download/"))
        self.assertEqual(reply["convertedOccurrences"], 1)
        self.assertFalse(reply["stale"])
        visible = self.page.evaluate("agentRead({})")
        self.assertTrue(visible["documentPreview"].startswith("Later note"))
        self.assertTrue(visible["stale"])
        self.assertEqual(self.page.input_value("#document"), "Unconverted edit")

    def test_opt_in_applies_only_to_new_runs_and_survives_reload(self):
        self.start_delayed_conversion()
        self.page.evaluate("document.querySelector('#persistent-history').click()")
        self.page.evaluate("releaseHash()")
        self.wait_for_runs(1)
        self.assertEqual(self.page.evaluate("savedTexts()"), [])
        self.page.fill("#document", "New " + LINK)
        self.page.click("#convert")
        self.wait_for_runs(2)
        self.assertEqual(self.page.evaluate("savedTexts()"), ["New " + LINK])
        self.page.reload()
        self.wait_for_runs(1)
        self.assertEqual(self.page.input_value("#document"), "")

    def test_off_on_in_another_tab_invalidates_pending_writes_even_without_events(self):
        self.page.evaluate("document.querySelector('#persistent-history').click()")
        other = self.page.context.new_page()
        other.goto(self.page.url)
        self.page.evaluate("addEventListener('storage', e => e.stopImmediatePropagation(), true)")
        self.start_delayed_conversion()
        other.evaluate("""() => {
            const box = document.querySelector('#persistent-history');
            box.click(); box.click();
        }""")
        self.page.evaluate("releaseHash()")
        self.wait_for_runs(1)
        self.assertEqual(self.page.evaluate("savedTexts()"), [])
        other.evaluate("document.querySelector('#persistent-history').click()")
        self.page.click("#settings-open")
        self.page.select_option("#theme", "dark")
        self.page.click("#auto-copy")
        other.reload()
        self.assertFalse(other.is_checked("#persistent-history"))
        self.assertTrue(other.is_checked("#auto-copy"))
        self.assertEqual(other.input_value("#theme"), "dark")
        self.assertIn("session only", self.page.text_content("#history-list"))

    def test_missing_malformed_and_unreadable_preferences_cancel_pending_writes(self):
        for change in ("localStorage.clear()", "localStorage.setItem('pillowcase.preferences.v1', '{')",
                       "Storage.prototype.getItem = () => { throw new Error('blocked'); }"):
            with self.subTest(change=change):
                self.page.reload()
                self.page.evaluate("document.querySelector('#persistent-history').click()")
                self.assertTrue(self.page.is_checked("#persistent-history"))
                self.start_delayed_conversion()
                self.page.evaluate("() => { " + change + "; releaseHash(); }")
                self.wait_for_runs(1)
                self.assertEqual(self.page.evaluate("savedTexts()"), [])
                self.assertIn("session only", self.page.text_content("#history-list"))

    def test_denied_opt_out_is_sticky_in_this_tab(self):
        self.page.evaluate("""() => {
            const box = document.querySelector('#persistent-history');
            box.click();
            const set = Storage.prototype.setItem;
            Storage.prototype.setItem = () => { throw new Error('blocked'); };
            box.click();
            Storage.prototype.setItem = set;
        }""")
        self.assertIn("off in this tab", self.page.inner_text("#feedback"))
        self.page.fill("#document", LINK)
        self.page.click("#convert")
        self.wait_for_runs(1)
        self.assertEqual(self.page.evaluate("savedTexts()"), [])
        self.page.evaluate("document.querySelector('#auto-copy').click()")
        self.page.reload()
        self.assertFalse(self.page.is_checked("#persistent-history"))

    def test_unrelated_preference_failure_pauses_history_until_explicit_opt_in(self):
        self.page.evaluate("document.querySelector('#persistent-history').click()")
        other = self.page.context.new_page()
        other.goto(self.page.url)
        self.assertTrue(other.is_checked("#persistent-history"))
        self.page.evaluate("""() => {
            const set = Storage.prototype.setItem;
            Storage.prototype.setItem = function (key, value) {
                if (key === 'pillowcase.preferences.v1.theme') throw new Error('blocked theme');
                return set.call(this, key, value);
            };
            const theme = document.querySelector('#theme');
            try {
                theme.value = 'dark';
                theme.dispatchEvent(new Event('change'));
            } finally {
                Storage.prototype.setItem = set;
            }
        }""")
        self.assertIn("off in this tab", self.page.inner_text("#feedback"))
        self.assertFalse(self.page.is_checked("#persistent-history"))

        other.evaluate("document.querySelector('#auto-copy').click()")
        self.page.wait_for_function("() => document.querySelector('#auto-copy').checked", timeout=5000)
        self.assertTrue(self.page.is_checked("#auto-copy"))
        self.assertFalse(self.page.is_checked("#persistent-history"))
        self.page.evaluate("document.querySelector('#auto-copy').click()")
        self.assertFalse(self.page.is_checked("#persistent-history"))
        self.assertTrue(other.evaluate(
            "JSON.parse(localStorage.getItem('pillowcase.preferences.v1')).persistentHistory"
        ))

        self.page.fill("#document", LINK)
        self.page.click("#convert")
        self.wait_for_runs(1)
        self.assertIn("session only", self.page.text_content("#history-list"))
        self.assertEqual(self.page.evaluate("savedTexts()"), [])
        self.page.evaluate("document.querySelector('#persistent-history').click()")
        self.assertTrue(self.page.is_checked("#persistent-history"))
        resumed = "Resumed " + LINK
        self.page.fill("#document", resumed)
        self.page.click("#convert")
        self.wait_for_runs(2)
        self.assertEqual(self.page.evaluate("savedTexts()"), [resumed])

    def test_aborted_reads_and_writes_leave_session_history_usable(self):
        self.page.evaluate("""() => {
            const transaction = IDBDatabase.prototype.transaction;
            const modes = new Set(['readonly', 'readwrite']);
            IDBDatabase.prototype.transaction = function (store, mode) {
              const tx = transaction.call(this, store, mode);
              if (modes.delete(mode)) queueMicrotask(() => tx.abort());
              return tx;
            };
            document.querySelector('#persistent-history').click();
        }""")
        self.page.wait_for_function("document.querySelector('#feedback').dataset.kind === 'warning'")
        self.page.fill("#document", LINK)
        self.page.click("#convert")
        self.wait_for_runs(1)
        self.assertIn("could not be saved", self.page.inner_text("#feedback"))
        self.assertIn("session only", self.page.text_content("#history-list"))
        self.assertEqual(self.page.evaluate("savedTexts()"), [])
        self.page.fill("#document", "Retry " + LINK)
        self.page.click("#convert")
        self.wait_for_runs(2)
        self.assertEqual(self.page.evaluate("savedTexts()"), ["Retry " + LINK])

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

    def test_replacing_a_whitespace_only_draft_needs_confirmation(self):
        text = " \n\t "
        self.page.fill("#document", text)
        self.page.once("dialog", lambda dialog: dialog.dismiss())
        self.page.click("#new-document")
        self.assertEqual(self.page.input_value("#document"), text)
        self.page.once("dialog", lambda dialog: dialog.accept())
        self.page.click("#new-document")
        self.assertEqual(self.page.input_value("#document"), "")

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
