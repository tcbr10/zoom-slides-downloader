"""Download Zoom cloud recordings and Google Slides decks from lists of links.

This is the download engine, and also a command-line tool. The window is app.py.

  zoom_links.txt    one recording per line:  URL   or   URL | passcode
  slides_links.txt  one presentation link per line

Empty lines and lines starting with # are ignored. Files already downloaded are
skipped, so it is safe to run again after a failure or after adding links.

Usage:
  py download.py                       Slides as PowerPoint (.pptx)
  py download.py --format pdf          Slides as PDF (or: both)
  py download.py --video camera        Zoom: combined (default), camera, screen or all
  py download.py --transcript          Zoom: also save the transcript, if there is one
  py download.py --parallel 1          files downloaded at the same time (default 3)
  py download.py --browser firefox     use the Firefox sign-in for private links
  py download.py --cookies FILE        use an exported cookies.txt (one next to this
                                       script is picked up automatically)
"""
from __future__ import annotations

import argparse
import gc
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, deque
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
SLIDES_BASE = "https://docs.google.com/presentation/d"
ZOOM_RE = re.compile(r"https?://(?:[\w-]+\.)*zoom\.us/rec(?:ording)?/(?:play|share)/([\w.-]+)")
SLIDES_RE = re.compile(r"https?://docs\.google\.com/(?:a/[^/]+/)?presentation/(?:u/\d+/)?d/(?!e/)([\w-]+)")
MAGIC = {"pptx": b"PK", "pdf": b"%PDF"}
# Zoom offers only MP4, in one quality, but up to three views of the same recording:
# "view" (camera), "share" (screen) and "view_with_share" (both in one picture).
# A view that a recording does not have is replaced by what there is.
VIDEOS = {
    "combined": "view_with_share/(view,share)/best",
    "camera": "view/best",
    "screen": "share/best",
    "all": "all",
}
PARALLEL = 3
RETRY_SECONDS = 5
ARCHIVE_LOCK = threading.Lock()

REASONS = {
    "zoom_link": "not a Zoom recording link (expected zoom.us/rec/share/... or /rec/play/...)",
    "slides_link": "not a regular Slides link (expected docs.google.com/presentation/d/<id>/...)",
    "passcode": "passcode needed: write the line as  URL | passcode",
    "wrong_passcode": "the passcode was not accepted: {detail}",
    "no_access": "no access: private presentation, or downloading is disabled by its owner",
    "sign_in": "Google sent a web page instead of the file: sign-in is needed, or no access",
    "not_found": "presentation not found (deleted, or wrong link)",
    "cookies": "could not read the sign-in: {detail}",
    "no_ytdlp": "yt-dlp is missing. Install it with:  py -m pip install -U yt-dlp",
    "network": "network error: {detail}",
    "zoom_page": "Zoom did not show the recording: wrong link, expired or deleted recording, or sign-in is needed",
    "zoom": "{detail}",
    "unexpected": "unexpected error: {detail}",
}


class Failed(Exception):
    """A link that could not be downloaded. `code` is a key of REASONS."""

    def __init__(self, code: str, detail: object = ""):
        self.code, self.detail = code, str(detail)
        super().__init__(REASONS[code].format(detail=detail))


class Stopped(Exception):
    """The user asked to pause or cancel this download."""


@dataclass
class Job:
    kind: str                 # "zoom" or "slides"
    number: int               # position in its list, used as the file name prefix
    url: str
    format: str               # slides: "pptx" or "pdf"; zoom: a key of VIDEOS
    passcode: str = ""        # zoom only
    transcript: bool = False  # zoom only: also save the transcript


@dataclass
class Progress:
    done: int             # bytes
    total: int | None     # None when the server does not say
    speed: float | None   # bytes per second; None in the first second
    part: str = ""        # which Zoom view this is


@dataclass
class Done:
    title: str = ""
    parts: list = field(default_factory=list)  # zoom: (view, "1920x1080" or "")
    transcript: bool = False


def parse_links(text: str) -> list[tuple[str, str]]:
    """Return (url, passcode) pairs from lines of  URL  or  URL | passcode."""
    items = []
    for line in text.lstrip("\ufeff").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            url, _, passcode = line.partition("|")
            items.append((url.strip(), passcode.strip()))
    return items


def parse_zoom(text: str) -> list[tuple[str, str]]:
    """Like parse_links, and also understands the text that Zoom's "copy link" button gives,
    where the passcode is on a line of its own after the link."""
    items = []
    for url, passcode in parse_links(text):
        link = re.search(r"\S*(?:://|zoom\.us/)\S*", url)
        code = re.search(r"(?:passcode|password|קוד גישה|סיסמה)\s*:\s*(\S+)", url, re.I)
        if link:
            items.append((link.group(), passcode or (code.group(1) if code else "")))
        elif code and items and not items[-1][1]:
            items[-1] = (items[-1][0], code.group(1))
    return items


def read_file(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""


def build_jobs(zoom, slides, formats, video="combined", transcript=False) -> list[Job]:
    def unique(items):  # a link that appears twice is downloaded once
        found = {}
        for url, code in items:
            found[url] = found.get(url) or code
        return enumerate(found.items(), 1)

    jobs = [Job("zoom", n, url, video, code, transcript) for n, (url, code) in unique(zoom)]
    jobs += [Job("slides", n, url, f) for n, (url, _) in unique(slides) for f in formats]
    return jobs


def safe_name(name: str) -> str:
    """Make a file name that Windows accepts."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    return name[:100].strip(" .") or "untitled"


def load_ytdlp():
    try:
        import yt_dlp
    except ImportError:
        raise Failed("no_ytdlp") from None
    return yt_dlp


def load_cookies(auth: dict):
    """Read the sign-in from a browser or a cookies.txt file. Returns a cookie jar, or None without a sign-in."""
    if not auth:
        return None
    yt_dlp = load_ytdlp()
    try:
        with yt_dlp.YoutubeDL({**auth, "quiet": True}) as ydl:
            return ydl.cookiejar
    except (yt_dlp.utils.YoutubeDLError, OSError) as error:
        raise Failed("cookies", error) from None


# --- Zoom -------------------------------------------------------------------

def close_files(error: BaseException) -> None:
    """Close the file and connection that yt-dlp leaves open when it is stopped in the middle.

    It keeps the file locked while it is open, so it could not be resumed or deleted."""
    step = error.__traceback__
    while step:
        context = step.tb_frame.f_locals.get("ctx")
        for name in ("stream", "data"):
            opened = getattr(context, name, None)
            if hasattr(opened, "close"):
                opened.close()
        step = step.tb_next


def download_zoom(job: Job, out: Path, cookies, progress, stop, logger=None) -> tuple[str, Done]:
    match = ZOOM_RE.match(job.url)
    if not match:
        raise Failed("zoom_link")
    archive = out / "_downloaded.txt"
    key = f"zoom {match.group(1)}"
    if job.format != "combined" or job.transcript:
        key += f" {job.format}" + ("+transcript" if job.transcript else "")
    if key in read_file(archive).splitlines():
        return "skipped", Done()
    yt_dlp = load_ytdlp()

    def hook(status):
        if status.get("status") == "downloading":
            done = status.get("downloaded_bytes") or 0
            total = status.get("total_bytes") or status.get("total_bytes_estimate")
            if stop.is_set() and done != total:  # a file that is already whole is left to finish
                raise yt_dlp.utils.DownloadCancelled()
            progress(done, total, (status.get("info_dict") or {}).get("format_id") or "")

    options = {
        "paths": {"home": str(out)},
        "outtmpl": f"{job.number:02d} - %(title).100s [%(id).10s] %(format_id)s.%(ext)s",
        "format": VIDEOS[job.format],
        "windowsfilenames": True,
        "retries": 10,
        "progress_hooks": [hook],
    }
    if job.transcript:
        options.update(writesubtitles=True, subtitleslangs=["transcript", "cc"])
    if job.passcode:
        options["videopassword"] = job.passcode
    if logger:
        options.update(logger=logger, noprogress=True)
    info = None
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            for cookie in cookies or ():
                ydl.cookiejar.set_cookie(cookie)
            try:
                page = ydl.extract_info(job.url, download=False, process=False)
            except (TypeError, KeyError, AttributeError):  # yt-dlp trips over the page of an expired recording
                raise Failed("zoom_page") from None
            if not stop.is_set():
                info = ydl.process_ie_result(page, download=True)
    except yt_dlp.utils.DownloadCancelled as error:
        close_files(error)
    except (yt_dlp.utils.YoutubeDLError, OSError) as error:
        message = re.sub(r"\x1b\[[0-9;]*m", "", str(error)).replace("ERROR: ", "")
        message = message.split("; please report this issue")[0]
        if "protected by a passcode" in message:
            raise Failed("passcode") from None
        if job.passcode and re.search("passcode|password", message, re.I):
            raise Failed("wrong_passcode", message) from None
        if "Unable to extract data" in message or "No video formats found" in message:
            raise Failed("zoom_page") from None
        raise Failed("zoom", message) from None
    if info is None:
        raise Stopped
    with ARCHIVE_LOCK, archive.open("a", encoding="utf-8") as file:
        file.write(key + "\n")
    parts = []
    for item in info.get("requested_downloads") or []:
        size = f"{item['width']}x{item['height']}" if item.get("width") and item.get("height") else ""
        parts.append((item.get("format_id") or "", size))
    return "downloaded", Done(info.get("title") or "", parts, bool(info.get("requested_subtitles")))


def remove_unfinished(job: Job, folder: Path) -> None:
    """Delete what a cancelled Zoom download left behind. Finished files are kept."""
    match = ZOOM_RE.match(job.url) if job.kind == "zoom" else None
    if not match or not folder.is_dir():
        return
    for _ in range(30):
        gc.collect()  # Windows cannot delete a file that is still open, for example in a virus scan
        try:
            for path in folder.iterdir():
                if (path.name.startswith(f"{job.number:02d} - ") and f"[{match.group(1)[:10]}] " in path.name
                        and path.name.endswith((".part", ".ytdl"))):
                    path.unlink(missing_ok=True)
            return
        except OSError:
            time.sleep(0.1)


# --- Google Slides ----------------------------------------------------------

def ssl_context():
    """Use certifi where it is installed: a packed Mac app has no certificates of its own."""
    try:
        import certifi
    except ImportError:
        return ssl.create_default_context()
    return ssl.create_default_context(cafile=certifi.where())


def slides_opener(cookies):
    handlers = [urllib.request.HTTPSHandler(context=ssl_context())]
    if cookies is not None:
        handlers.append(urllib.request.HTTPCookieProcessor(cookies))
    opener = urllib.request.build_opener(*handlers)
    opener.addheaders = [("User-Agent", "Mozilla/5.0")]
    return opener


def slides_title(headers) -> str:
    disposition = headers.get("Content-Disposition", "")
    encoded = re.search(r"filename\*=UTF-8''([^;]+)", disposition, re.I)
    plain = re.search(r'filename="([^"]+)"', disposition)
    if encoded:
        name = urllib.parse.unquote(encoded.group(1))
    else:
        name = plain.group(1) if plain else "presentation"
    return re.sub(r"\.(pptx|pdf)$", "", name, flags=re.I)


def open_with_retry(opener, url: str, stop):
    for attempt in range(4):
        try:
            return opener.open(url, timeout=300)
        except urllib.error.HTTPError as error:
            error.close()
            if error.code in (401, 403):
                raise Failed("no_access") from None
            if error.code == 404:
                raise Failed("not_found") from None
            reason = f"HTTP {error.code}"
            if error.code != 429 and error.code < 500:
                break
        except OSError as error:
            reason = str(error)
        if attempt < 3 and stop.wait(RETRY_SECONDS * 2 ** attempt):
            raise Stopped
    raise Failed("network", reason)


def download_slides(job: Job, out: Path, opener, progress, stop) -> tuple[str, Done]:
    match = SLIDES_RE.match(job.url)
    if not match:
        raise Failed("slides_link")
    deck_id = match.group(1)
    tag = f"[{deck_id[:12]}].{job.format}"
    for path in out.iterdir():
        if path.name.endswith(tag):
            return "skipped", Done(path.name[:-len(tag)].strip())

    export = f"{SLIDES_BASE}/{deck_id}/export/{job.format}"
    key = urllib.parse.parse_qs(urllib.parse.urlparse(job.url).query).get("resourcekey")
    if key:
        export += "?" + urllib.parse.urlencode({"resourcekey": key[0]})

    part = out / f"{deck_id}.{job.format}.part"
    try:
        with open_with_retry(opener, export, stop) as response:
            title = slides_title(response.headers)
            total = int(response.headers.get("Content-Length") or 0) or None
            done = 0
            try:
                with part.open("wb") as file:
                    while chunk := response.read(1 << 16):
                        if stop.is_set():
                            raise Stopped
                        file.write(chunk)
                        done += len(chunk)
                        progress(done, total)
            except OSError as error:
                raise Failed("network", error) from None
        with part.open("rb") as file:
            is_deck = file.read(4).startswith(MAGIC[job.format])
        if not is_deck:  # Google answers with a sign-in or error page instead of the file
            raise Failed("sign_in")
        part.replace(out / f"{job.number:02d} - {safe_name(title)} {tag}")
    finally:
        part.unlink(missing_ok=True)
    return "downloaded", Done(title)


# --- Running a list ---------------------------------------------------------

class Meter:
    """Measures speed over the last few seconds, and limits how often progress is reported."""

    def __init__(self, seconds=8.0, interval=0.25):
        self.seconds, self.interval = seconds, interval
        self.samples = deque()
        self.part = None

    def update(self, done, total, part="") -> Progress | None:
        now = time.monotonic()
        if part != self.part or (self.samples and done < self.samples[-1][1]):
            self.part = part
            self.samples.clear()
        if self.samples and now - self.samples[-1][0] < self.interval and done != total:
            return None
        self.samples.append((now, done))
        while now - self.samples[0][0] > self.seconds and len(self.samples) > 2:
            self.samples.popleft()
        start, first = self.samples[0]
        return Progress(done, total, (done - first) / (now - start) if now - start >= 1 else None, part)


class Runner:
    """Downloads jobs in order, a few at a time. One failure does not stop the others.

    pause, resume and cancel take job indexes and may be called from any thread. A paused job
    lets the next one start, and after resume it waits for its turn again.

    report(index, state, value) is called, from several threads, with state:
      "waiting", "active", "paused", "cancelled"; "pausing" / "cancelling" (asked, not done yet);
      "progress" (value: Progress); "downloaded" / "skipped" (value: Done); "failed" (value: Failed)
    """

    def __init__(self, jobs, out: Path, auth: dict, report, logger=None, parallel=PARALLEL):
        self.jobs, self.out, self.auth, self.report, self.logger = jobs, out, auth, report, logger
        self.parallel = parallel
        self.states = ["waiting"] * len(jobs)
        self.change = threading.Condition(threading.RLock())
        self.stops = [threading.Event() for _ in jobs]  # tells an active download to stop
        self.wanted = [""] * len(jobs)                  # and what it becomes: "paused" or "cancelled"
        self.sign_in = threading.Lock()
        self.cookies = self.opener = None
        self.cleaners = []

    def set_parallel(self, parallel):
        """Takes effect when the next download starts; running ones are not interrupted."""
        with self.change:
            self.parallel = parallel
            self.change.notify_all()

    def pause(self, indexes):
        self._request(indexes, "paused")

    def cancel(self, indexes):
        self._request(indexes, "cancelled")

    def resume(self, indexes):
        with self.change:
            for index in indexes:
                if self.states[index] == "paused":
                    self._set(index, "waiting")
            self.change.notify_all()

    def _request(self, indexes, wanted):
        with self.change:
            for index in indexes:
                state = self.states[index]
                if state == "active":
                    if self.wanted[index] != "cancelled":
                        self.wanted[index] = wanted
                        self.stops[index].set()
                        self.report(index, "pausing" if wanted == "paused" else "cancelling", None)
                elif state == "waiting" or (state == "paused" and wanted == "cancelled"):
                    self._set(index, wanted)
            self.change.notify_all()

    def _set(self, index, state, value=None):
        if state == "cancelled":  # in the background, because it may take a moment
            job = self.jobs[index]
            cleaner = threading.Thread(target=remove_unfinished, args=(job, self.out / job.kind), daemon=True)
            cleaner.start()
            self.cleaners.append(cleaner)
        self.states[index] = state
        self.report(index, state, value)

    def run(self) -> Counter:
        """Return when every job is finished or cancelled; paused jobs are waited for."""
        with self.change:
            while True:
                active = self.states.count("active")
                if "waiting" in self.states and active < self.parallel:
                    index = self.states.index("waiting")
                    self.stops[index].clear()
                    self.wanted[index] = ""
                    self._set(index, "active")
                    threading.Thread(target=self._work, args=(index,), daemon=True).start()
                elif active or "waiting" in self.states or "paused" in self.states:
                    self.change.wait()
                else:
                    break
        for cleaner in self.cleaners:
            cleaner.join()
        return Counter(self.states)

    def _work(self, index):
        state, value = self._download(index)
        with self.change:
            self._set(index, state or self.wanted[index], value)
            self.change.notify_all()

    def _download(self, index):
        """Return the final state and its value, or ("", None) if the download was stopped."""
        job, stop, meter = self.jobs[index], self.stops[index], Meter()

        def progress(done, total, part=""):
            value = meter.update(done, total, part)
            if value:
                self.report(index, "progress", value)

        try:
            folder = self.out / job.kind
            folder.mkdir(parents=True, exist_ok=True)
            with self.sign_in:  # once for the whole list: a browser may ask the user to approve it
                if self.opener is None:
                    self.cookies = load_cookies(self.auth)
                    self.opener = slides_opener(self.cookies)
            if job.kind == "zoom":
                return download_zoom(job, folder, self.cookies, progress, stop, self.logger)
            return download_slides(job, folder, self.opener, progress, stop)
        except Stopped:
            return "", None
        except Failed as error:
            return "failed", error
        except Exception as error:  # keep going with the rest of the list
            return "failed", Failed("unexpected", f"{type(error).__name__}: {error}")


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Download Zoom recordings and Google Slides from lists of links.")
    parser.add_argument("--zoom", type=Path, default=HERE / "zoom_links.txt", help="Zoom list file")
    parser.add_argument("--slides", type=Path, default=HERE / "slides_links.txt", help="Slides list file")
    parser.add_argument("--out", type=Path, default=HERE / "downloads", help="output folder")
    parser.add_argument("--format", choices=["pptx", "pdf", "both"], default="pptx", help="Slides format")
    parser.add_argument("--video", choices=list(VIDEOS), default="combined", help="which Zoom view to save")
    parser.add_argument("--transcript", action="store_true", help="also save the Zoom transcript, if there is one")
    parser.add_argument("--parallel", type=int, choices=range(1, 5), default=PARALLEL, help="files at the same time")
    login = parser.add_mutually_exclusive_group()
    login.add_argument("--browser", help="take the sign-in from this browser (firefox on Windows)")
    login.add_argument("--cookies", type=Path, help="exported cookies.txt file")
    args = parser.parse_args(argv)
    if not args.browser and not args.cookies and (HERE / "cookies.txt").exists():
        args.cookies = HERE / "cookies.txt"
    if args.cookies and not args.cookies.exists():
        parser.error(f"cookies file not found: {args.cookies}")

    formats = ["pptx", "pdf"] if args.format == "both" else [args.format]
    jobs = build_jobs(parse_zoom(read_file(args.zoom)), parse_links(read_file(args.slides)), formats,
                      args.video, args.transcript)
    if not jobs:
        print(f"No links found. Add links to {args.zoom.name} and {args.slides.name}.")
        return 1
    auth = {}
    if args.browser:
        auth = {"cookiesfrombrowser": (args.browser,)}
    elif args.cookies:
        auth = {"cookiefile": str(args.cookies)}

    failures = []

    def report(index, state, value):
        job = jobs[index]
        label = f"{job.kind} {job.number} ({job.format})"
        if state == "active":
            print(f"[{label}] started: {job.url}")
        elif state == "failed":
            failures.append((label, job.url, value))
            print(f"[{label}] FAILED: {value}")
        elif state in ("downloaded", "skipped"):
            print(f"[{label}] {state} {value.title}")

    counts = Runner(jobs, args.out, auth, report, parallel=args.parallel).run()
    print(f"\nDownloaded: {counts['downloaded']}   Already there: {counts['skipped']}   Failed: {counts['failed']}")
    for label, url, reason in failures:
        print(f" - {label}: {reason}\n   {url}")
    print(f"Files are in: {args.out}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
