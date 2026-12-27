"""Drives the real window and saves pictures of it to the folder named in SCREENSHOTS.

Runs on Windows, and on a Mac only on the build server, because it takes over the screen and keyboard.
"""
import os
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path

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

    def finish(self, root, window):
        deadline = time.time() + 30
        while window.running and time.time() < deadline:
            root.update()
            time.sleep(0.02)
        self.assertFalse(window.running)

    def fill(self, window):
        window.zoom.insert("1.0", "https://us02web.zoom.us/rec/share/combined-123\nhttps://zoom.us/rec/share/locked-456789")
        window.slides.insert("1.0", "\n".join(test_download.DECK + deck for deck in (
            "d/GOOD_id-123456789/edit", "d/PRIVATE890123/edit", "d/GONE567890123")))

    def test_download_from_the_window(self):
        self.fake_zoom()
        root, window = self.open()
        self.picture(root, "1-empty.png")
        self.fill(window)
        window.start_button.invoke()
        self.assertTrue(window.running)
        self.finish(root, window)
        states = [window.table.set(row, "state") for row in window.table.get_children()]
        self.assertEqual(states, ["ירד", "נכשל", "ירד", "נכשל", "נכשל"])
        self.assertIn("ירדו 2, כבר קיימים 0, נכשלו 3", window.summary.cget("text"))
        self.assertEqual(len(self.files("zoom") + self.files("slides")), 2)
        window.table.selection_set("1")
        self.picture(root, "2-finished.png")

    @unittest.skipUnless(WINDOWS, "Windows only")
    def test_large_text(self):
        self.fake_zoom()
        root, window = self.open(scaling=2.0)  # like Windows display scaling of 150%
        self.fill(window)
        window.start_button.invoke()
        self.finish(root, window)
        self.picture(root, "3-scaled.png")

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
            window.zoom.delete("1.0", "end")
            root.focus_force()
            window.zoom.focus_force()
            root.update()
            press = subprocess.Popen(["osascript", "-e", f'tell application "System Events" to set frontmost of '
                                      f"(first process whose unix id is {os.getpid()}) to true", "-e", "delay 0.5",
                                      "-e", 'tell application "System Events" to key code 9 using command down'])
            deadline = time.time() + 20
            while time.time() < deadline and (press.poll() is None or not window.zoom.get("1.0", "end").strip()):
                root.update()
                time.sleep(0.02)
            print(keyboard, "keys seen:", events)
            self.assertEqual(window.zoom.get("1.0", "end").strip(), "https://zoom.us/rec/share/abc", keyboard)

    @unittest.skipUnless(WINDOWS, "Windows only")
    def test_paste_with_hebrew_keyboard(self):
        root, window = self.open()
        root.clipboard_clear()
        root.clipboard_append("https://zoom.us/rec/share/abc")
        window.hebrew_shortcut(types.SimpleNamespace(keysym="hebrew_he", keycode=86, widget=window.zoom))
        root.update()
        self.assertEqual(window.zoom.get("1.0", "end").strip(), "https://zoom.us/rec/share/abc")


if __name__ == "__main__":
    unittest.main()
