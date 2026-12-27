"""Drives the real window on Windows and saves pictures of it to the folder named in SCREENSHOTS."""
import os
import sys
import threading
import time
import types
import unittest
from pathlib import Path

import test_download

WINDOWS = sys.platform == "win32"
if WINDOWS:
    import tkinter as tk

    import app
    from PIL import ImageGrab


@unittest.skipUnless(WINDOWS and test_download.yt_dlp, "needs Windows and yt-dlp")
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

    def test_large_text(self):
        self.fake_zoom()
        root, window = self.open(scaling=2.0)  # like Windows display scaling of 150%
        self.fill(window)
        window.start_button.invoke()
        self.finish(root, window)
        self.picture(root, "3-scaled.png")

    def test_paste_with_hebrew_keyboard(self):
        root, window = self.open()
        root.clipboard_clear()
        root.clipboard_append("https://zoom.us/rec/share/abc")
        window.hebrew_shortcut(types.SimpleNamespace(keysym="hebrew_he", keycode=86, widget=window.zoom))
        root.update()
        self.assertEqual(window.zoom.get("1.0", "end").strip(), "https://zoom.us/rec/share/abc")


if __name__ == "__main__":
    unittest.main()
