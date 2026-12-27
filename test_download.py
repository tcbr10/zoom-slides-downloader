"""Tests against a local server that imitates Google and Zoom. No real service is contacted."""
import http.server
import re
import socketserver
import tempfile
import threading
import time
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
VIDEO = b"".join(i.to_bytes(4, "big") for i in range(750_000))  # 3 MB in which every place is different


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, code, body=b"", headers=(), slow=False):
        self.send_response(code)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            if self.command != "HEAD":
                for start in range(0, len(body), 1 << 16):
                    if slow:
                        time.sleep(0.05)  # 3 MB take about 2.5 seconds
                    self.wfile.write(body[start:start + (1 << 16)])
        except ConnectionError:
            pass

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        name = self.path.strip("/").split("/")[0].split("?")[0]
        server = self.server
        with server.lock:
            server.hits[name] = server.hits.get(name, 0) + 1
            server.active += 1
            server.most_active = max(server.most_active, server.active)
        try:
            self.answer(name, server.hits[name])
        finally:
            with server.lock:
                server.active -= 1

    def answer(self, name, hit):
        if name.endswith(".mp4"):
            wanted = re.match(r"bytes=(\d+)-", self.headers.get("Range", ""))
            start = int(wanted.group(1)) if wanted else 0
            if start >= len(VIDEO):
                return self.reply(416, headers=[("Content-Range", f"bytes */{len(VIDEO)}")])
            if start:
                self.server.resumed.append(start)
            headers = [("Content-Type", "video/mp4"), ("Accept-Ranges", "bytes")]
            if wanted:
                headers.append(("Content-Range", f"bytes {start}-{len(VIDEO) - 1}/{len(VIDEO)}"))
            return self.reply(206 if wanted else 200, VIDEO[start:], headers, slow=name.startswith("slow"))
        if name.endswith(".vtt"):
            return self.reply(200, "WEBVTT\n\n00:00.000 --> 00:01.000\nשלום\n".encode())
        if name.startswith("PRIVATE"):
            return self.reply(200, b"<!doctype html>sign in")
        if name.startswith("DENIED"):
            return self.reply(403)
        if name.startswith("GONE"):
            return self.reply(404)
        if name.startswith("BUSY") and hit < 3:
            return self.reply(429)
        if name.startswith("KEY") and "resourcekey=0-abc" not in self.path:
            return self.reply(404)
        kind = self.path.split("?")[0].rsplit("/", 1)[-1]
        title = urllib.parse.quote(f"שיעור 1: מבוא?.{kind}")
        body = (b"PK\x03\x04" if kind == "pptx" else b"%PDF-1.7") + b"x" * 5000
        self.reply(200, body, [("Content-Disposition", f"attachment; filename=\"_.{kind}\"; filename*=UTF-8''{title}")])


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.lock = threading.Lock()
        self.hits, self.resumed, self.active, self.most_active = {}, [], 0, 0

    def server_bind(self):  # without the slow lookup of this computer's network name
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address


class Base(unittest.TestCase):
    def setUp(self):
        self.server = Server()
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.out = Path(folder.name)
        for name, value in (("SLIDES_BASE", self.base), ("RETRY_SECONDS", 0)):
            patch = mock.patch.object(download, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def fake_zoom(self):
        """Replace only the page parsing of yt-dlp's Zoom module; the rest is the real yt-dlp."""
        def extract(ie, url):
            video_id = ie._match_id(url)
            if video_id.startswith("expired"):
                raise TypeError("'NoneType' object is not subscriptable")  # as the real module does
            if video_id.startswith("locked") and ie.get_param("videopassword") != "p@ss|1":
                raise yt_dlp.utils.ExtractorError(
                    "This video is protected by a passcode, use the --video-password option", expected=True)
            names = ["view", "share", "view_with_share"]
            if video_id.startswith("split"):
                names = names[:2]
            elif video_id.startswith("camera"):
                names = names[:1]
            slow = "slow-" if video_id.startswith("slow") else ""
            return {"id": video_id, "title": "שיעור: 1/2", "formats": [
                {"format_id": n, "url": f"{self.base}/{slow}{n}.mp4", "ext": "mp4", "preference": p, "width": 1280, "height": 720}
                for n, p in zip(names, (0, -1, 1))],
                "subtitles": {"cc": [{"url": f"{self.base}/cc.vtt", "ext": "vtt"}]} if video_id.startswith("combined") else {}}

        patch = mock.patch.object(ZoomIE, "_real_extract", extract)
        patch.start()
        self.addCleanup(patch.stop)

    def run_list(self, *links, on_event=None, parallel=3, **choices):
        """Download a list. Returns the final state of each job, or the reason it failed."""
        jobs = dict(enumerate(download.build_jobs([link if isinstance(link, tuple) else download.parse(link)[0][0]
                                                   for link in links], **choices)))
        self.ends = {}

        def report(key, state, value):
            if on_event:
                on_event(runner, key, state, value)
            self.ends[key] = (state, value)

        runner = download.Runner(report, parallel)
        runner.add(jobs, self.out, {})
        waiter = threading.Thread(target=runner.wait, daemon=True)
        waiter.start()
        waiter.join(30)
        self.assertFalse(waiter.is_alive(), "the list did not finish")
        return [value.code if state == "failed" else state for _, (state, value) in sorted(self.ends.items())]

    def files(self, kind):
        return sorted(p.name for p in (self.out / kind).iterdir() if not p.name.startswith("_"))


class ListTest(unittest.TestCase):
    def test_links_in_any_text(self):
        items, unknown = download.parse(
            "\ufeff# https://zoom.us/rec/share/note\r\nhttps://zoom.us/rec/share/a | p@ss|w%0rd \r\nzoom.us/rec/play/b\r\n"
            "Meeting Recording:\nhttps://us02web.zoom.us/rec/share/c?x=1\n\nAccess Passcode: 9$k^V.2\n"
            "השיעור (https://zoom.us/rec/share/d) קוד גישה: abc והמצגת https://docs.google.com/presentation/d/xyz/edit#slide=1\n"
            "Passcode: not-for-slides\nhttps://zoom.us/j/123 https://example.com/a\nPasscode: not-for-unknown\n"
            "https://zoom.us/rec/share/b2 https://zoom.us/rec/share/a\nשלום")
        self.assertEqual(items, [
            ("zoom", "https://zoom.us/rec/share/a", "p@ss|w%0rd"), ("zoom", "https://zoom.us/rec/play/b", ""),
            ("zoom", "https://us02web.zoom.us/rec/share/c?x=1", "9$k^V.2"), ("zoom", "https://zoom.us/rec/share/d", "abc"),
            ("slides", "https://docs.google.com/presentation/d/xyz/edit#slide=1", ""), ("zoom", "https://zoom.us/rec/share/b2", "")])
        self.assertEqual(unknown, ["https://zoom.us/j/123", "https://example.com/a"])

    def test_numbers(self):
        jobs = download.build_jobs([("zoom", "a", "1"), ("slides", "b", ""), ("zoom", "c", "")], "both", "camera", True)
        self.assertEqual([(j.kind, j.number, j.format, j.passcode) for j in jobs],
                         [("zoom", 1, "camera", "1"), ("slides", 1, "both", ""), ("zoom", 2, "camera", "")])

    def test_speed(self):
        meter = download.Meter()
        seen = []
        for second in range(0, 21):
            with mock.patch.object(time, "monotonic", return_value=100 + second):
                seen.append(meter.update(second * 10 if second <= 10 else 100 + (second - 10) * 50, 1000))
        self.assertIsNone(seen[0].speed)
        self.assertEqual(seen[5].speed, 10)
        self.assertEqual(seen[20].speed, 50)  # follows the last seconds, not the average since the start
        with mock.patch.object(time, "monotonic", return_value=120.1):
            self.assertIsNone(meter.update(601, 1000))  # too soon to report again


class SlidesTest(Base):
    def test_both_formats_and_second_run(self):
        link = DECK + "d/GOOD_id-123456789/edit?usp=sharing#slide=id.p"
        self.assertEqual(self.run_list(link, slides="both"), ["downloaded"])
        names = ["01 - שיעור 1_ מבוא_ [GOOD_id-1234].pdf", "01 - שיעור 1_ מבוא_ [GOOD_id-1234].pptx"]
        self.assertEqual(self.files("slides"), names)
        self.assertEqual(self.ends[0][1].title, "שיעור 1_ מבוא_")
        self.assertEqual(sorted(Path(path).name for path in self.ends[0][1].files), names)
        self.assertEqual(self.run_list(link, slides="both"), ["skipped"])
        Path(self.ends[0][1].files[0]).unlink()
        self.assertEqual(self.run_list(link, slides="both"), ["downloaded"])  # only the one that is missing
        self.assertEqual(self.files("slides"), names)

    def test_every_outcome(self):
        links = [DECK + "u/1/d/BUSY567890123/edit", DECK + "d/KEY4567890123/edit?resourcekey=0-abc",
                 DECK + "d/PRIVATE890123/edit", DECK + "d/DENIED7890123/view", DECK + "d/GONE567890123",
                 ("slides", DECK + "d/e/2PACX-abc/pub", "")]
        self.assertEqual(self.run_list(*links),
                         ["downloaded", "downloaded", "sign_in", "no_access", "not_found", "slides_link"])
        self.assertEqual(len(self.files("slides")), 2)  # nothing left behind by the failures

    def test_waiting_jobs(self):
        """Pause, resume and cancel jobs whose turn has not come."""
        states = []

        def on_event(runner, key, state, value):
            states.append((key, state))
            if (key, state) == (0, "active"):
                runner.pause([1])
                runner.cancel([2])
            elif (key, state) == (3, "downloaded"):  # the paused job was passed over
                runner.resume([1])

        links = [DECK + f"d/DECK{n}678901234/edit" for n in range(4)]
        self.assertEqual(self.run_list(*links, on_event=on_event, parallel=1),
                         ["downloaded", "downloaded", "cancelled", "downloaded"])
        self.assertLess(states.index((3, "downloaded")), states.index((1, "active")))

    def test_add_and_try_again(self):
        """Links can be added at any time, and a failed one can be tried again."""
        ends = {}
        runner = download.Runner(lambda key, state, value: ends.__setitem__(key, state))
        deck = lambda name: download.Job("slides", 1, DECK + f"d/{name}/edit", "pptx")
        runner.add({"a": deck("GONE567890123")}, self.out, {})
        runner.wait()
        self.assertEqual((ends, runner.busy()), ({"a": "failed"}, False))
        runner.add({"a": deck("GOOD567890123"), "b": deck("NEXT567890123")}, self.out, {})
        runner.wait()
        self.assertEqual(ends, {"a": "downloaded", "b": "downloaded"})
        again = deck("GOOD567890123")
        again.again = True
        hits = self.server.hits["GOOD567890123"]
        runner.add({"a": again}, self.out, {})
        runner.wait()
        self.assertEqual((ends["a"], self.server.hits["GOOD567890123"]), ("downloaded", hits + 1))


@unittest.skipUnless(yt_dlp, "yt-dlp is not installed")
class ZoomTest(Base):
    def setUp(self):
        super().setUp()
        self.fake_zoom()

    def views(self):
        return [name.rsplit("[", 1)[1] for name in self.files("zoom")]

    def test_downloads(self):
        links = ["https://us02web.zoom.us/rec/share/combined-123.x?startTime=1", "https://zoom.us/rec/play/split-7890123",
                 "https://zoom.us/rec/share/locked-456789 | p@ss|1", "https://zoom.us/rec/share/locked-000000",
                 "https://zoom.us/rec/share/expired-1", ("zoom", "https://evilzoom.us/rec/share/q", "")]
        self.assertEqual(self.run_list(*links), ["downloaded"] * 3 + ["passcode", "zoom_page", "zoom_link"])
        self.assertEqual(self.views(), ["combined-1] view_with_share.mp4", "split-7890] share.mp4", "split-7890] view.mp4",
                                        "locked-456] view_with_share.mp4"])
        for name in self.files("zoom"):
            self.assertEqual((self.out / "zoom" / name).read_bytes(), VIDEO)
        done = self.ends[0][1]
        self.assertEqual(done.parts, [("view_with_share", "1280x720")])
        self.assertEqual(self.run_list(*links)[:3], ["skipped"] * 3)
        self.assertEqual(self.ends[0][1].files, done.files)
        Path(done.files[0]).unlink()  # a file that was deleted is downloaded again
        self.assertEqual(self.run_list(*links)[:3], ["downloaded", "skipped", "skipped"])

    def test_choice_of_view(self):
        links = ["https://zoom.us/rec/share/combined-1", "https://zoom.us/rec/share/camera-only-1"]
        self.assertEqual(self.run_list(*links, video="screen", transcript=True), ["downloaded"] * 2)
        self.assertEqual(self.views(), ["combined-1] share.cc.vtt", "combined-1] share.mp4", "camera-onl] view.mp4"])
        self.assertEqual([self.ends[i][1].transcript for i in (0, 1)], [True, False])
        # Another view of the same recording is a new download, not one that is already there.
        self.assertEqual(self.run_list(links[0], video="all"), ["downloaded"])
        self.assertEqual(len([v for v in self.views() if v.startswith("combined") and v.endswith("mp4")]), 3)

    def test_pause_and_resume(self):
        """The second half continues from where the first one stopped, and the file is whole.
        It is resumed at the very moment it is paused, when the file could still be locked."""
        paused = []

        def on_event(runner, index, state, value):
            if state == "progress" and not paused and value.done > 500_000:
                paused.append(value.done)
                runner.pause([0])
            elif state == "paused":
                self.assertEqual(len([n for n in self.files("zoom") if n.endswith(".part")]), 1)
                runner.resume([0])

        self.assertEqual(self.run_list("https://zoom.us/rec/share/slow-1", on_event=on_event), ["downloaded"])
        self.assertEqual(len(self.server.resumed), 1)
        self.assertGreaterEqual(self.server.resumed[0], 400_000)
        self.assertEqual((self.out / "zoom" / self.files("zoom")[0]).read_bytes(), VIDEO)

    def test_cancel_leaves_nothing(self):
        def on_event(runner, index, state, value):
            if index == 0 and state == "progress" and value.done > 300_000:
                runner.cancel([0])

        links = ["https://zoom.us/rec/share/slow-1", "https://zoom.us/rec/share/combined-1"]
        self.assertEqual(self.run_list(*links, on_event=on_event), ["cancelled", "downloaded"])
        self.assertEqual(self.views(), ["combined-1] view_with_share.mp4"])

    def test_cancel_while_paused(self):
        def on_event(runner, index, state, value):
            if state == "progress" and value.done > 300_000:
                runner.pause([0])
            elif state == "paused":
                threading.Timer(0.1, runner.cancel, [[0]]).start()

        self.assertEqual(self.run_list("https://zoom.us/rec/share/slow-1", on_event=on_event), ["cancelled"])
        self.assertEqual(self.files("zoom"), [])

    def test_parallel(self):
        links = [f"https://zoom.us/rec/share/slow-{n}" for n in range(3)]
        active = []
        result = self.run_list(*links, parallel=2, on_event=lambda runner, *_: active.append(sum(task.state == "active" for task in runner.tasks.values())))
        self.assertEqual(result, ["downloaded"] * 3)
        self.assertEqual(max(active), 2)
        self.assertGreaterEqual(self.server.most_active, 2)  # and they really overlap

    def test_pause_at_the_end(self):
        """A file whose last byte has arrived is finished, not paused."""
        def on_event(runner, index, state, value):
            if state == "progress" and value.done == value.total:
                runner.pause([0])

        self.assertEqual(self.run_list("https://zoom.us/rec/share/combined-1", on_event=on_event), ["downloaded"])


if __name__ == "__main__":
    unittest.main()
