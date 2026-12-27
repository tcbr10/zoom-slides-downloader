"""Tests against a local server that imitates Google and Zoom. No real service is contacted."""
import http.server
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

import download

try:
    import yt_dlp
    from yt_dlp.extractor.zoom import ZoomIE
except ImportError:
    yt_dlp = None

DECK = "https://docs.google.com/presentation/"
BIG = 3_000_000


class Server(http.server.BaseHTTPRequestHandler):
    hits = {}

    def log_message(self, *args):
        pass

    def reply(self, code, body=b"", headers=()):
        self.send_response(code)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except ConnectionError:
                pass

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        name = self.path.strip("/").split("/")[0].split("?")[0]
        self.hits[name] = self.hits.get(name, 0) + 1
        if name.endswith(".mp4"):
            return self.reply(200, b"\0" * BIG, [("Content-Type", "video/mp4")])
        if name.startswith("PRIVATE"):
            return self.reply(200, b"<!doctype html>sign in")
        if name.startswith("DENIED"):
            return self.reply(403)
        if name.startswith("GONE"):
            return self.reply(404)
        if name.startswith("BUSY") and self.hits[name] < 3:
            return self.reply(429)
        if name.startswith("KEY") and "resourcekey=0-abc" not in self.path:
            return self.reply(404)
        kind = self.path.split("?")[0].rsplit("/", 1)[-1]
        title = urllib.parse.quote(f"שיעור 1: מבוא?.{kind}")
        body = (b"PK\x03\x04" if kind == "pptx" else b"%PDF-1.7") + b"x" * 5000
        self.reply(200, body, [("Content-Disposition", f"attachment; filename=\"_.{kind}\"; filename*=UTF-8''{title}")])


class Base(unittest.TestCase):
    def setUp(self):
        Server.hits.clear()
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Server)
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}"
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.out = Path(folder.name)
        patch = mock.patch.object(download, "SLIDES_BASE", self.base)
        patch.start()
        self.addCleanup(patch.stop)

    def fake_zoom(self):
        """Replace only the page parsing of yt-dlp's Zoom module; the rest is the real yt-dlp."""
        def extract(ie, url):
            video_id = ie._match_id(url)
            if video_id.startswith("locked") and ie.get_param("videopassword") != "p@ss|1":
                raise yt_dlp.utils.ExtractorError(
                    "This video is protected by a passcode, use the --video-password option", expected=True)
            names = ["view", "share"] if video_id.startswith("split") else ["view", "share", "view_with_share"]
            return {"id": video_id, "title": "שיעור: 1/2", "formats": [
                {"format_id": n, "url": f"{self.base}/{n}.mp4", "ext": "mp4", "preference": p}
                for n, p in zip(names, (0, -1, 1))]}

        patch = mock.patch.object(ZoomIE, "_real_extract", extract)
        patch.start()
        self.addCleanup(patch.stop)

    def run_list(self, zoom="", slides="", formats=("pptx",), stop=None, on_event=None):
        jobs = download.build_jobs(download.parse_links(zoom), download.parse_links(slides), formats)
        ends = {}

        def report(index, state, value):
            if on_event:
                on_event(index, state, value)
            if state not in ("started", "progress"):
                ends[index] = value.code if state == "failed" else state

        download.run_jobs(jobs, self.out, {}, report, stop)
        return [ends[i] for i in range(len(jobs))]

    def files(self, kind):
        return sorted(p.name for p in (self.out / kind).iterdir() if not p.name.startswith("_"))


class SlidesTest(Base):
    def test_parse(self):
        self.assertEqual(download.parse_links("\ufeff# note\r\n\r\n a | p@ss|w%0rd \r\nb"), [("a", "p@ss|w%0rd"), ("b", "")])

    def test_names_formats_and_second_run(self):
        link = DECK + "d/GOOD_id-123456789/edit?usp=sharing#slide=id.p"
        self.assertEqual(self.run_list(slides=link, formats=("pptx", "pdf")), ["downloaded", "downloaded"])
        self.assertEqual(self.files("slides"), ["01 - שיעור 1_ מבוא_ [GOOD_id-1234].pdf",
                                                "01 - שיעור 1_ מבוא_ [GOOD_id-1234].pptx"])
        self.assertEqual(self.run_list(slides=link, formats=("pptx", "pdf")), ["skipped", "skipped"])

    def test_every_outcome(self):
        links = [DECK + "u/1/d/BUSY567890123/edit", DECK + "d/KEY4567890123/edit?resourcekey=0-abc",
                 DECK + "d/PRIVATE890123/edit", DECK + "d/DENIED7890123/view", DECK + "d/GONE567890123",
                 DECK + "d/e/2PACX-abc/pub", "https://docs.google.com/document/d/xyz/edit"]
        with mock.patch.object(threading.Event, "wait", return_value=False):
            result = self.run_list(slides="\n".join(links))
        self.assertEqual(result, ["downloaded", "downloaded", "sign_in", "no_access", "not_found",
                                  "slides_link", "slides_link"])
        self.assertEqual(len(self.files("slides")), 2)  # nothing left behind by the failures

    def test_stop(self):
        stop = threading.Event()
        links = DECK + "d/GOOD_id-123456789/edit\n" + DECK + "d/OTHER678901234/edit"
        result = self.run_list(slides=links, stop=stop, on_event=lambda i, state, v: state == "downloaded" and stop.set())
        self.assertEqual(result, ["downloaded", "stopped"])


@unittest.skipUnless(yt_dlp, "yt-dlp is not installed")
class ZoomTest(Base):
    def setUp(self):
        super().setUp()
        self.fake_zoom()

    def test_downloads(self):
        links = ("https://us02web.zoom.us/rec/share/combined-123.x?startTime=1\nhttps://zoom.us/rec/play/split-7890123\n"
                 "https://zoom.us/rec/share/locked-456789 | p@ss|1\nhttps://zoom.us/rec/share/locked-000000\n"
                 "https://evilzoom.us/rec/share/q\nhttps://zoom.us/j/123")
        progress = []
        result = self.run_list(zoom=links, on_event=lambda i, state, v: state == "progress" and progress.append(v))
        self.assertEqual(result, ["downloaded"] * 3 + ["passcode", "zoom_link", "zoom_link"])
        files = self.files("zoom")
        self.assertEqual([f.rsplit("[", 1)[1] for f in files], [
            "combined-1] view_with_share.mp4", "split-7890] share.mp4", "split-7890] view.mp4",
            "locked-456] view_with_share.mp4"])
        self.assertTrue(all((self.out / "zoom" / f).stat().st_size == BIG for f in files))
        self.assertIn((BIG, BIG), progress)
        self.assertEqual(self.run_list(zoom=links)[:3], ["skipped"] * 3)

    def test_stop_in_the_middle(self):
        stop = threading.Event()
        result = self.run_list(zoom="https://zoom.us/rec/share/aaa\nhttps://zoom.us/rec/share/bbb", stop=stop,
                               on_event=lambda i, state, v: state == "progress" and stop.set())
        self.assertEqual(result, ["stopped", "stopped"])
        self.assertFalse([f for f in self.files("zoom") if f.endswith(".mp4")])


if __name__ == "__main__":
    unittest.main()
