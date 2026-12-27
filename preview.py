"""Shows the window's page in a browser, with the real engine and imitated downloads. For work on the design.

  python preview.py 8765    then open http://localhost:8765
"""
import http.server
import json
import random
import sys
import tempfile
from pathlib import Path

import app
import download

UI = Path(__file__).resolve().parent / "ui"
BRIDGE = """<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=IBM+Plex+Sans+Hebrew:wght@400;500;600&display=swap">
<style>body { font-family: "IBM Plex Sans Hebrew", system-ui, sans-serif !important; }</style>
<script>window.pywebview = { api: new Proxy({ state: 1 }, { get: (_, name) => async (...args) =>
  (await fetch("/api/" + name, { method: "POST", body: JSON.stringify(args) })).json() }) };</script>"""


def imitate(job, out, _sign_in, progress, stop, _logger=None):
    """What happens is chosen by words in the link: locked, expired, camera."""
    slides = job.kind == "slides"
    if stop.wait(1.5 if slides else 0.8):
        raise download.Stopped
    if "locked" in job.url and job.passcode != "1234":
        raise download.Failed("wrong_passcode" if job.passcode else "passcode")
    if "expired" in job.url:
        raise download.Failed("sign_in" if slides else "zoom_page")
    total = None if slides else 266_000_000
    done = saved.get(job.url, 0)
    while done < (total or 6_000_000):
        done += random.randint(300_000, 900_000) * (1 if slides else 8)
        saved[job.url] = 0 if slides else done
        progress(done, total, "pptx" if slides else "view")
        if stop.wait(0.2):
            raise download.Stopped
    saved.pop(job.url, None)
    path = out / f"{job.number}.txt"
    path.write_text("preview")
    title = "מבוא לסטטיסטיקה, סיכום יחידה 3" if slides else f"שיעור {job.number}: מבוא לסטטיסטיקה"
    return "downloaded", download.Done(title, [("pptx", "")] if slides else [("view_with_share", "1920x1080")], False, [str(path)])


SAMPLE = """היי, אלה ההקלטות מהשבוע:
https://us02web.zoom.us/rec/share/first-lesson-Xy7a.Qp
Passcode: 1234
https://us02web.zoom.us/rec/share/locked-lesson-Bb2k.Zt
https://zoom.us/rec/play/expired-lesson-9sLm
והמצגת: https://docs.google.com/presentation/d/1AbCdEfGhIjKlMnOpQrStUvWx/edit
https://zoom.us/j/123456789
"""
saved = {}


class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args):
        super().__init__(*args, directory=UI)

    def log_message(self, *args):
        pass

    def send(self, body, kind):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.split("?")[0] == "/":
            page = (UI / "index.html").read_text(encoding="utf-8").replace("<script src", BRIDGE + "\n  <script src")
            return self.send(page.encode(), "text/html; charset=utf-8")
        super().do_GET()

    def do_POST(self):
        args = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        name = self.path.rsplit("/", 1)[-1]
        result = None if name.startswith("_") else getattr(api, name)(*args)
        self.send(json.dumps(result).encode(), "application/json")


if __name__ == "__main__":
    folder = Path(tempfile.mkdtemp())
    download.download_zoom = download.download_slides = imitate
    app.open_path = lambda path, select=False: print("open", path)
    app.read_clipboard = lambda: SAMPLE  # and not what the developer has copied
    api = app.Api(folder / "settings.json")
    api.save({**app.DEFAULTS, "folder": str(folder / "Zoom and Slides")})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Handler)
    server.serve_forever()
