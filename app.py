"""The window of the downloader: the page in ui/, shown in the web view that the system already has.

The page (ui/app.js) calls the methods of Api and collects what happened with Api.poll().
"""
from __future__ import annotations

import ctypes
import http.server
import json
import mimetypes
import os
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from pathlib import Path

import download

if sys.stdout is None:  # a windowed EXE has no console, and libraries may still print
    sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")

TITLE = "הורדת הקלטות ומצגות"
MAC = sys.platform == "darwin"
# On Windows, Chrome and the browsers based on it do not let other programs read the sign-in.
BROWSERS = ["chrome", "brave", "firefox"] if MAC else ["firefox"]
SETTINGS_FILE = (Path.home() / "Library/Application Support" if MAC else Path(os.environ.get("APPDATA") or Path.home())
                 ) / "ZoomSlidesDownloader" / "settings.json"
DEFAULTS = {"folder": str(Path.home() / "Downloads" / "Zoom and Slides"), "video": "combined", "transcript": False,
            "slides": "pptx", "parallel": download.PARALLEL, "login": "", "cookies": "", "theme": "system", "text": "normal"}
CHOICES = {"video": list(download.VIDEOS), "slides": list(download.FORMATS), "parallel": [1, 2, 3, 4], "transcript": [True, False],
           "login": ["", "cookies", *BROWSERS], "theme": ["system", "light", "dark"], "text": ["normal", "large", "largest"]}


class SilentLogger:
    """Keeps yt-dlp quiet: the window shows the progress and the errors."""

    def debug(self, message): pass
    info = warning = error = debug


def valid_settings(settings) -> dict:
    """The given settings, with the default for anything missing or not allowed."""
    result = dict(DEFAULTS)
    for key, value in (settings if isinstance(settings, dict) else {}).items():
        if key in CHOICES and value in CHOICES[key] or key in ("folder", "cookies") and isinstance(value, str) and value:
            result[key] = value
    if result["login"] == "cookies" and not result["cookies"]:
        result["login"] = ""
    return result


def read_clipboard() -> str:
    if MAC:
        return subprocess.run(["pbpaste"], capture_output=True, env={**os.environ, "LC_CTYPE": "UTF-8"}, check=False
                              ).stdout.decode("utf-8", "replace")
    user32, kernel32 = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
    user32.GetClipboardData.restype = kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    for _ in range(10):  # another program may be using the clipboard at this moment
        if user32.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        return ""
    try:
        text = user32.GetClipboardData(13)  # CF_UNICODETEXT
        address = text and kernel32.GlobalLock(text)
        if not address:
            return ""
        try:
            return ctypes.wstring_at(address)
        finally:
            kernel32.GlobalUnlock(text)
    finally:
        user32.CloseClipboard()


def open_path(path: Path, select=False):
    if MAC:
        subprocess.run(["open", *(["-R"] if select else []), str(path)], check=False)
    elif select:
        subprocess.Popen(f'explorer /select,"{path}"')
    else:
        os.startfile(path)


class Api:
    """What the page can call. Names that start with _ are not visible to it."""

    def __init__(self, settings_file=SETTINGS_FILE):
        self._file = settings_file
        try:
            self._settings = valid_settings(json.loads(settings_file.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            self._settings = dict(DEFAULTS)
        self._events, self._lock = [], threading.Lock()
        self._files = {}
        self._runner = download.Runner(self._report, self._settings["parallel"], SilentLogger())
        self._window, self._quitting = None, False

    def _report(self, key, state, value):
        if state == "progress":
            value = {"done": value.done, "total": value.total, "speed": value.speed, "part": value.part}
        elif state in ("downloaded", "skipped"):
            self._files[key] = [Path(path) for path in value.files]
            value = {"title": value.title, "parts": value.parts, "transcript": value.transcript}
        elif state == "failed":
            value = {"code": value.code, "detail": value.detail}
        with self._lock:
            if state == "progress":  # only the newest one matters
                self._events = [event for event in self._events if event[:2] != [key, state]]
            self._events.append([key, state, value])

    def poll(self):
        with self._lock:
            events, self._events = self._events, []
        return events

    # --- Settings

    def state(self):
        return {"settings": self._settings, "browsers": BROWSERS}

    def save(self, settings):
        self._settings = valid_settings(settings)
        self._runner.set_parallel(self._settings["parallel"])
        try:
            self._file.parent.mkdir(parents=True, exist_ok=True)
            self._file.write_text(json.dumps(self._settings, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass  # they still apply until the window is closed
        return self._settings

    def _dialog(self, kind, **options):
        import webview
        chosen = self._window.create_file_dialog(getattr(webview.FileDialog, kind), **options)
        return str(chosen[0]) if chosen else ""

    def pick_folder(self):
        folder = Path(self._settings["folder"])
        return self._dialog("FOLDER", directory=str(folder if folder.is_dir() else Path.home()))

    def pick_cookies(self):
        return self._dialog("OPEN", file_types=("cookies.txt (*.txt)",))

    # --- Links

    def parse(self, text):
        items, unknown = download.parse(text)
        return {"items": [{"kind": kind, "url": url, "passcode": code} for kind, url, code in items], "unknown": unknown}

    def paste(self):
        return self.parse(read_clipboard())

    def open_list(self):
        path = self._dialog("OPEN", file_types=("Text (*.txt;*.csv;*.md)", "All files (*.*)"))
        return self.parse(download.read_file(Path(path))) if path else None

    # --- Downloads

    def start(self, items):
        """Returns "" or the reason that the folder cannot be used."""
        settings = self._settings
        out = Path(settings["folder"]).expanduser()
        try:
            out.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            return str(error)
        auth = {}
        if settings["login"] == "cookies":
            auth = {"cookiefile": settings["cookies"]}
        elif settings["login"]:
            auth = {"cookiesfrombrowser": (settings["login"],)}
        self._runner.add({item["id"]: download.Job(
            item["kind"], item["number"], item["url"], settings["video" if item["kind"] == "zoom" else "slides"],
            item["passcode"], settings["transcript"], item["again"]) for item in items}, out, auth)
        return ""

    def pause(self, keys):
        self._runner.pause(keys)

    def resume(self, keys):
        self._runner.resume(keys)

    def cancel(self, keys):
        self._runner.cancel(keys)

    # --- Files

    def open_folder(self):
        folder = Path(self._settings["folder"])
        try:
            folder.mkdir(parents=True, exist_ok=True)
            open_path(folder)
        except OSError:
            pass

    def open_item(self, key, select=False):
        path = next((path for path in self._files.get(key, []) if path.exists()), None)
        if path:
            open_path(path, select)
        return bool(path)

    def show_item(self, key):
        return self.open_item(key, select=True)

    # --- The window

    def fill_screen(self):
        self._window.maximize()

    def _closing(self):
        """Closing during a download is confirmed in the page. This runs on the window's own thread, so it must not wait."""
        if self._quitting or not self._runner.busy():
            return True
        threading.Thread(target=self._window.evaluate_js, args=("confirmQuit()",), daemon=True).start()
        return False

    def quit(self):
        self._quitting = True
        threading.Timer(0.1, self._window.destroy).start()  # after this call has returned to the page


def bind_without_lookup(server):
    """Replaces HTTPServer.server_bind, which also looks up this computer's name on the network.

    The window gets its page from a small server inside the program. The name is not needed for that,
    and on some networks looking it up takes half a minute, in which the window stays empty."""
    socketserver.TCPServer.server_bind(server)
    server.server_name, server.server_port = server.server_address[:2]


def open_window(api: Api, **options):
    import webview
    http.server.HTTPServer.server_bind = bind_without_lookup
    # The registry of some Windows computers gives these files a wrong type, and then they are not loaded.
    mimetypes.add_type("text/javascript", ".js")
    mimetypes.add_type("text/css", ".css")
    api._window = webview.create_window(TITLE, "ui/index.html", js_api=api, width=1000, height=780, min_size=(560, 520),
                                        background_color="#e8eff0", text_select=True, **options)
    api._window.events.closing += api._closing
    return api._window


def self_test(path: str):
    """Used by the build: check that the packed app reaches both services. Both links are fake."""
    lines = []
    try:
        lines.append(f"yt-dlp {download.load_ytdlp().version.__version__}")
        jobs = {"zoom": download.Job("zoom", 1, "https://zoom.us/rec/share/invalid-self-test", "combined"),
                "slides": download.Job("slides", 1, "https://docs.google.com/presentation/d/invalid-self-test/edit", "pptx")}
        with tempfile.TemporaryDirectory() as folder:
            runner = download.Runner(lambda key, state, value: lines.append(
                f"{key} {state} {getattr(value, 'code', '')} {value or ''}"), logger=SilentLogger())
            runner.add(jobs, Path(folder), {})
            runner.wait()
    except Exception as error:
        lines.append(f"crashed {error!r}")
    Path(path).write_text("\n".join(lines), encoding="utf-8")


def window_test(window, path: str):
    """Used by the build: report when the page is ready in the packed app. The window stays open for a picture."""
    start, ready = time.monotonic(), None
    while not ready and time.monotonic() - start < 60:
        try:
            ready = window.evaluate_js("document.body.dataset.ready")
        except Exception as error:  # the page has not been loaded yet
            print(error)
        time.sleep(0.1)
    fonts = window.evaluate_js("[...document.fonts].filter((font) => font.status === 'loaded').length") if ready else 0
    Path(path).write_text(f"page {'ready' if ready else 'missing'} after {time.monotonic() - start:.1f}s, {fonts} fonts", encoding="utf-8")


def main():
    if sys.argv[1:2] == ["--self-test"]:
        return self_test(sys.argv[2])
    import webview
    window = open_window(Api())
    # A lasting profile for the web view opens much faster than a new one every time. The page keeps nothing in it.
    options = {"private_mode": False, "storage_path": str(SETTINGS_FILE.parent / "webview")}
    try:
        if sys.argv[1:2] == ["--window-test"]:
            webview.start(window_test, (window, sys.argv[2]), **options)
        else:
            webview.start(**options)
    except Exception as error:
        if MAC or "WebView2" not in str(error):
            raise
        yes = ctypes.windll.user32.MessageBoxW(
            None, "התוכנה צריכה את הרכיב WebView2 של Microsoft, והוא חסר במחשב הזה.\n\nלפתוח את דף ההורדה שלו?",
            TITLE, 0x4 | 0x30 | 0x180000)  # Yes/No, warning, right to left
        if yes == 6:
            webbrowser.open("https://go.microsoft.com/fwlink/p/?LinkId=2124703")


if __name__ == "__main__":
    main()
