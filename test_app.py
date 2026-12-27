"""Drives the real window and saves pictures of it to the folder named in SCREENSHOTS.

Run it as a program, and not with unittest, because the window needs the main thread:  python test_app.py
It takes over the screen, keyboard and clipboard, so on a Mac it only runs on the build server.
"""
import ctypes
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import app
import test_download

MAC = sys.platform == "darwin"
HEBREW_KEYBOARD = """
import Carbon
let filter = [kTISPropertyInputSourceID as String: "com.apple.keylayout.Hebrew"] as CFDictionary
let found = TISCreateInputSourceList(filter, true).takeRetainedValue() as! [TISInputSource]
print("enable", TISEnableInputSource(found[0]), "select", TISSelectInputSource(found[0]))
"""
ZOOM = "https://us02web.zoom.us/rec/share/"
window = api = None


def js(code):
    return window.evaluate_js(code)


def copy(text):
    if MAC:
        subprocess.run(["pbcopy"], input=text.encode(), env={**os.environ, "LC_CTYPE": "UTF-8"}, check=True)
    else:
        subprocess.run(["powershell", "-NoProfile", "-Command", "Set-Clipboard -Value ([Console]::In.ReadToEnd())"],
                       input=text.encode("utf-8"), env={**os.environ, "PYTHONUTF8": "1"}, check=True)


def picture(name):
    folder = os.environ.get("SCREENSHOTS")
    if folder:
        from PIL import ImageGrab
        time.sleep(0.6)
        Path(folder).mkdir(exist_ok=True)
        ImageGrab.grab().save(Path(folder, name))


class WindowTest(test_download.Base):
    def setUp(self):
        super().setUp()
        self.fake_zoom()
        js("changeSettings(%s)" % json.dumps({**app.DEFAULTS, "folder": str(self.out), "theme": "light"}))
        self.wait(lambda: api._settings["folder"] == str(self.out))

    def tearDown(self):
        js("document.querySelectorAll('dialog[open]').forEach((dialog) => dialog.close())")  # if a test failed
        js("api.cancel(having(...RUNNING, 'paused').map((item) => item.id))")
        self.wait(lambda: not api._runner.busy())
        self.wait(lambda: js("having(...RUNNING, 'paused').length") == 0)
        js("document.getElementById('clear').click()")

    def wait(self, condition, seconds=20):
        end = time.time() + seconds
        while time.time() < end:
            if condition():
                return
            time.sleep(0.05)
        self.fail(f"waited too long; the list is {self.statuses()}")

    def statuses(self):
        return js("[...items.values()].map((item) => item.status)")

    def add(self, *links):
        js(f"addText({json.dumps(chr(10).join(links))})")
        self.wait(lambda: len(self.statuses()) == len(links))

    def press(self, row, action):
        js(f"document.querySelectorAll('.item')[{row}].querySelector('[data-action={action}]').click()")

    def text(self, row):
        return js(f"document.querySelectorAll('.item')[{row}].querySelector('.body').innerText")

    def test_1_first_screen(self):
        self.assertEqual(js("document.body.dataset.empty"), "true")
        self.assertEqual(js("document.activeElement.id"), "links")
        js("document.fonts.load('600 16px \"Plex Hebrew\"', 'א').then((fonts) => { window.fontFound = fonts.length; })")
        self.wait(lambda: js("window.fontFound") is not None)
        self.assertEqual(js("window.fontFound"), 1)
        picture("1-empty.png")

    def test_2_paste_button_and_download(self):
        copy(f"שלום, ההקלטות:\n{ZOOM}combined-1\n{ZOOM}locked-456789\nקוד גישה: p@ss|1\n{ZOOM}locked-000000\n"
             f"{test_download.DECK}d/GOOD_id-123456789/edit\nhttps://zoom.us/j/123")
        js("document.getElementById('paste').click()")
        self.wait(lambda: self.statuses() == ["ready"] * 4)
        self.assertIn("https://zoom.us/j/123", js("document.getElementById('notice').innerText"))
        self.assertEqual(js("[...document.querySelectorAll('.code input')].map((input) => input.value)"), ["", "p@ss|1", "", ""])
        picture("2-ready.png")
        js("document.getElementById('start').click()")
        self.wait(lambda: self.statuses() == ["downloaded", "downloaded", "failed", "downloaded"])
        self.assertIn("שיעור", self.text(0))
        self.assertIn("מלאו את קוד הגישה", self.text(2))
        picture("4-finished.png")
        # The passcode is corrected in the row itself, and only that one is tried again.
        js("{ const input = document.querySelectorAll('.code input')[2]; input.value = 'p@ss|1'; input.dispatchEvent(new Event('input')); }")
        self.press(2, "retry")
        self.wait(lambda: self.statuses() == ["downloaded"] * 4)
        self.wait(lambda: js("document.getElementById('summary').textContent") == "כל 4 הפריטים נשמרו")
        self.assertEqual(len(self.files("zoom")), 3)

    def test_3_buttons_while_downloading(self):
        self.add(*[f"{ZOOM}slow-{n}" for n in range(5)])
        js("changeSettings({ parallel: 2 })")
        self.wait(lambda: api._runner.parallel == 2)
        js("document.getElementById('start').click()")
        self.wait(lambda: (js("items.values().next().value.progress?.done") or 0) > 300_000)
        self.press(0, "pause")
        self.press(3, "cancel")
        self.wait(lambda: self.statuses() == ["paused", "active", "active", "cancelled", "waiting"])
        self.wait(lambda: "סיום ב-" in self.text(1))
        self.assertRegex(self.text(1), r"[KM]B/s")
        js("changeSettings({ theme: 'dark' })")
        picture("3-running-dark.png")
        js("document.getElementById('pause-all').click()")
        self.wait(lambda: not {"waiting", "active", "pausing"} & set(self.statuses()))
        self.assertEqual(js("document.getElementById('pause-all').textContent"), "המשך הכול")
        js("document.getElementById('pause-all').click()")
        self.wait(lambda: "active" in self.statuses())
        self.press(3, "retry")  # what was cancelled can be downloaded after all
        self.wait(lambda: self.statuses() == ["downloaded"] * 5)
        self.assertFalse([name for name in self.files("zoom") if name.endswith(".part")])
        for name in self.files("zoom"):
            self.assertEqual((self.out / "zoom" / name).read_bytes(), test_download.VIDEO)

    def test_4_closing_during_a_download(self):
        self.add(f"{ZOOM}slow-1")
        js("document.getElementById('start').click()")
        self.wait(lambda: self.statuses() == ["active"])
        if MAC:
            subprocess.run(["osascript", "-e", 'tell application "System Events" to click button 1 of window 1 of '
                            f"(first process whose unix id is {os.getpid()})"], check=True)
        else:
            ctypes.windll.user32.PostMessageW(ctypes.windll.user32.FindWindowW(None, app.TITLE), 0x10, 0, 0)  # WM_CLOSE
        self.wait(lambda: js("document.getElementById('confirm').open"))
        picture("5-closing.png")
        js("document.querySelector('#confirm [value=no]').click()")
        self.wait(lambda: self.statuses() == ["downloaded"])

    def test_5_settings(self):
        js("document.getElementById('open-settings').click()")
        self.assertEqual(js("document.querySelector('[name=video]:checked').value"), "combined")
        js("document.querySelector('[name=slides][value=pdf]').click()")
        self.wait(lambda: json.loads(api._file.read_text(encoding="utf-8"))["slides"] == "pdf")
        self.wait(lambda: "PDF" in js("document.getElementById('choices').textContent"))
        picture("6-settings.png")
        js("document.getElementById('settings').close()")

    def test_6_real_paste_key(self):
        """Presses the real Ctrl+V or Cmd+V; on a Mac also with the Hebrew keyboard."""
        for keyboard in ("English", "Hebrew") if MAC else ("English",):
            if keyboard == "Hebrew":
                with tempfile.TemporaryDirectory() as folder:
                    script = Path(folder, "keyboard.swift")
                    script.write_text(HEBREW_KEYBOARD)
                    print(subprocess.run(["swift", str(script)], capture_output=True, text=True, timeout=90))
            copy(f"{ZOOM}key-{keyboard}")
            if MAC:
                subprocess.run(["osascript", "-e", 'tell application "System Events" to set frontmost of '
                                f"(first process whose unix id is {os.getpid()}) to true", "-e", "delay 0.5",
                                "-e", 'tell application "System Events" to key code 9 using command down'], check=True)
            else:
                user32 = ctypes.windll.user32
                user32.SetForegroundWindow(user32.FindWindowW(None, app.TITLE))
                time.sleep(0.5)
                for key, up in ((0x11, 0), (0x56, 0), (0x56, 2), (0x11, 2)):
                    user32.keybd_event(key, 0, up, 0)
            self.wait(lambda: any(f"key-{keyboard}" in url for url in js("[...items.values()].map((item) => item.url)")))


def run():
    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(WindowTest))
    run.passed = result.wasSuccessful()
    api.quit()


if __name__ == "__main__":
    if MAC and not os.environ.get("CI"):
        sys.exit("On a Mac this only runs on the build server.")
    import webview
    run.passed = False
    api = app.Api(Path(tempfile.mkdtemp()) / "settings.json")
    window = app.open_window(api)
    webview.start(run)
    os._exit(0 if run.passed else 1)
