"""Drives the real window and saves pictures of it to the folder named in SCREENSHOTS.

Runs on Windows, and on a Mac only on the build server, because it takes over the screen and keyboard.
"""
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import download
import test_download

WINDOWS = sys.platform == "win32"
MAC = sys.platform == "darwin" and bool(os.environ.get("CI"))
HEBREW_KEYBOARD = """
import Carbon
let filter = [kTISPropertyInputSourceID as String: "com.apple.keylayout.Hebrew"] as CFDictionary
let found = TISCreateInputSourceList(filter, true).takeRetainedValue() as! [TISInputSource]
print("enable", TISEnableInputSource(found[0]), "select", TISSelectInputSource(found[0]))
"""
if WINDOWS or MAC:
    import tkinter as tk

    import app
    from PIL import ImageGrab


@unittest.skipUnless((WINDOWS or MAC) and test_download.yt_dlp, "needs yt-dlp, and Windows or the Mac build server")
class WindowTest(test_download.Base):
    def open(self, scaling=None):
        root = tk.Tk()
        self.addCleanup(root.destroy)
        errors = []
        root.report_callback_exception = lambda *error: errors.append(error)
        self.addCleanup(lambda: self.assertEqual(errors, []))
        if scaling:
            root.tk.call("tk", "scaling", scaling)
        window = app.App(root)
        window.out.set(str(self.out))
        root.attributes("-topmost", True)
        root.update()
        return root, window

    def picture(self, root, name):
        for _ in range(5):
            root.update()
            time.sleep(0.1)
        folder = os.environ.get("SCREENSHOTS")
        if folder:
            x, y = root.winfo_rootx(), root.winfo_rooty()
            Path(folder).mkdir(exist_ok=True)
            ImageGrab.grab((x, y - 32, x + root.winfo_width(), y + root.winfo_height())).save(Path(folder, name))

    def wait(self, root, condition, seconds=30):
        deadline = time.time() + seconds
        while not condition() and time.time() < deadline:
            root.update()
            time.sleep(0.02)
        self.assertTrue(condition())

    def states(self, window):
        return [row.state for row in window.rows]

    def fill(self, window):
        window.zoom.fill([("https://us02web.zoom.us/rec/share/combined-123", ""),
                          ("https://zoom.us/rec/share/locked-456789", "p@ss|1"),
                          ("https://zoom.us/rec/share/locked-000000", "")])
        window.slides.insert("1.0", "\n".join(test_download.DECK + deck for deck in (
            "d/GOOD_id-123456789/edit", "d/PRIVATE890123/edit", "d/GONE567890123")))

    def test_download_from_the_window(self):
        self.fake_zoom()
        root, window = self.open()
        self.picture(root, "1-empty.png")
        self.fill(window)
        window.transcript.set(True)
        window.start_button.invoke()
        self.assertTrue(window.running)
        self.wait(root, lambda: not window.running)
        self.assertEqual(self.states(window), ["downloaded", "downloaded", "failed", "downloaded", "failed", "failed"])
        self.assertIn("ירדו 3", window.summary.cget("text"))
        self.assertIn("עם תמלול", window.rows[0].status.cget("text"))
        self.assertEqual(str(window.start_button.cget("state")), "normal")
        self.picture(root, "3-finished.png")

    def test_buttons_while_downloading(self):
        self.fake_zoom()
        root, window = self.open()
        window.zoom.fill([(f"https://zoom.us/rec/share/slow-{n}", "") for n in range(5)])
        window.parallel.set("2")
        window.start_button.invoke()
        rows = window.rows
        self.wait(root, lambda: rows[0].progress and rows[0].progress.done > 300_000)
        rows[0].pause.invoke()
        rows[3].cancel.invoke()
        self.wait(root, lambda: self.states(window) == ["paused", "active", "active", "cancelled", "waiting"])
        self.assertEqual(rows[0].pause.cget("text"), "המשך")
        self.wait(root, lambda: rows[1].progress.speed)
        self.assertIn("/s", rows[1].status.cget("text"))
        self.assertIn("סיום ב-", rows[1].status.cget("text"))
        self.assertIn("מהירות כוללת", window.summary.cget("text"))
        self.picture(root, "2-running.png")
        window.pause_button.invoke()
        self.wait(root, lambda: not set(self.states(window)) & set(app.RUNNING))
        self.assertEqual(window.pause_button.cget("text"), "המשך הכול")
        window.pause_button.invoke()
        rows[0].pause.invoke()  # all were resumed, so this pauses the first one again
        self.wait(root, lambda: rows[0].state == "paused")
        self.wait(root, lambda: rows[4].state == "active" or rows[4].state == "downloaded")
        with mock.patch.object(app.messagebox, "askokcancel", return_value=True):
            window.cancel_button.invoke()
        self.wait(root, lambda: not window.running)
        self.assertEqual((rows[0].state, rows[3].state), ("cancelled", "cancelled"))
        self.assertNotIn("failed", self.states(window), [row.status.cget("text") for row in rows])
        self.assertFalse([name for name in self.files("zoom") if name.endswith(".part")])

    @unittest.skipUnless(WINDOWS, "Windows only")
    def test_large_text(self):
        self.fake_zoom()
        root, window = self.open(scaling=2.0)  # like Windows display scaling of 150%
        self.fill(window)
        window.start_button.invoke()
        self.wait(root, lambda: not window.running)
        self.picture(root, "4-scaled.png")

    def test_paste_list(self):
        """A pasted list fills the rows, and the passcode goes to its own field."""
        root, window = self.open()
        root.clipboard_clear()
        root.clipboard_append("https://zoom.us/rec/share/a\nPasscode: 12#x\nhttps://zoom.us/rec/share/b")
        window.zoom.rows[0][2].event_generate("<<Paste>>")
        root.update()
        self.assertEqual(window.zoom.values(), [("https://zoom.us/rec/share/a", "12#x"), ("https://zoom.us/rec/share/b", "")])
        self.assertEqual(len(window.zoom.rows), 3)  # and an empty one for the next link
        window.zoom.rows[0][4].invoke()
        self.assertEqual(window.zoom.values(), [("https://zoom.us/rec/share/b", "")])

    def test_texts(self):
        plain = lambda text: re.sub("[\u202a-\u202c\u200f]", "", text)
        text = plain(app.progress_text(download.Progress(250_000_000, 1_000_000_000, 100_000.0, "view")))
        self.assertRegex(text, r"^מצלמה · 25% · 250.0 MB מתוך 1.00 GB · 100 KB/s · נותרו 2:05 שעות · סיום ב-\d\d:\d\d$")
        self.assertEqual(plain(app.progress_text(download.Progress(5_000_000, None, 2e6))), "5.0 MB · 2.0 MB/s")
        self.assertEqual([app.left_text(s) for s in (59, 61, 600, 3590, 36000)],
                         ["נותרה פחות מדקה", "נותרה דקה", "נותרו 10 דקות", "נותרו 1:00 שעות", "נותרו 10:00 שעות"])

    @unittest.skipUnless(MAC, "Mac only")
    def test_real_paste_on_mac(self):
        """Presses the real Cmd+V, first with the English keyboard and then with the Hebrew one."""
        root, window = self.open()
        events = []
        root.bind_all("<Command-KeyPress>", lambda e: events.append((e.keysym, e.keycode >> 24)), add="+")
        root.clipboard_clear()
        root.clipboard_append("https://zoom.us/rec/share/abc")
        for keyboard in ("English", "Hebrew"):
            if keyboard == "Hebrew":
                with tempfile.TemporaryDirectory() as folder:
                    script = Path(folder, "keyboard.swift")
                    script.write_text(HEBREW_KEYBOARD)
                    print(subprocess.run(["swift", str(script)], capture_output=True, text=True, timeout=60))
            window.zoom.clear()
            root.focus_force()
            window.zoom.rows[0][2].focus_force()
            root.update()
            press = subprocess.Popen(["osascript", "-e", f'tell application "System Events" to set frontmost of '
                                      f"(first process whose unix id is {os.getpid()}) to true", "-e", "delay 0.5",
                                      "-e", 'tell application "System Events" to key code 9 using command down'])
            deadline = time.time() + 20
            while time.time() < deadline and (press.poll() is None or not window.zoom.values()):
                root.update()
                time.sleep(0.02)
            print(keyboard, "keys seen:", events)
            self.assertEqual(window.zoom.values(), [("https://zoom.us/rec/share/abc", "")], keyboard)

    @unittest.skipUnless(WINDOWS, "Windows only")
    def test_paste_with_hebrew_keyboard(self):
        root, window = self.open()
        root.clipboard_clear()
        root.clipboard_append("https://zoom.us/rec/share/abc")
        window.hebrew_shortcut(types.SimpleNamespace(keysym="hebrew_he", keycode=86, widget=window.zoom.rows[0][2]))
        root.update()
        self.assertEqual(window.zoom.values(), [("https://zoom.us/rec/share/abc", "")])


if __name__ == "__main__":
    unittest.main()
