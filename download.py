"""Download Zoom cloud recordings and Google Slides decks from lists of links.

This is the download engine, and also a command-line tool. The window is app.py.

The links are read from links.txt, in any order, one or more per line. A passcode
goes after its link:  URL | passcode   (or on the next line:  Passcode: 1234)

Lines starting with # are ignored. Files already downloaded are skipped, so it is
safe to run again after a failure or after adding links.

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
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
SLIDES_BASE = "https://docs.google.com/presentation/d"
ZOOM_RE = re.compile(r"https?://(?:[\w-]+\.)*zoom\.us/rec(?:ording)?/(?:play|share)/([\w.-]+)")
SLIDES_RE = re.compile(r"https?://docs\.google\.com/(?:a/[^/]+/)?presentation/(?:u/\d+/)?d/(?!e/)([\w-]+)")
LINK_RE = re.compile(r"(?:https?://|\b(?:[\w-]+\.)*zoom\.us/|\bdocs\.google\.com/)[^\s|<>\"]+")
CODE_RE = re.compile(r"(?:passcode|password|קוד גישה|סיסמה)\s*:\s*(\S+)", re.I)
MAGIC = {"pptx": b"PK", "pdf": b"%PDF"}
FORMATS = {"pptx": ["pptx"], "pdf": ["pdf"], "both": ["pptx", "pdf"]}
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
    number: int               # position among its kind, used as the file name prefix
    url: str
    format: str               # slides: a key of FORMATS; zoom: a key of VIDEOS
    passcode: str = ""        # zoom only
    transcript: bool = False  # zoom only: also save the transcript
    again: bool = False       # download even if the file is already there


@dataclass
class Progress:
    done: int             # bytes
    total: int | None     # None when the server does not say
    speed: float | None   # bytes per second; None in the first second
    part: str = ""        # which Zoom view or Slides format this is


@dataclass
class Done:
    title: str = ""
    parts: list = field(default_factory=list)  # zoom: (view, "1920x1080" or ""); slides: (format, "")
    transcript: bool = False
    files: list = field(default_factory=list)


def parse(text: str) -> tuple[list[tuple[str, str, str]], list[str]]:
    """Find the links in any pasted text, such as a message or what Zoom's "copy link" button gives.

    Returns (kind, url, passcode) for each recording and presentation, and the links that are neither."""
    items, unknown, last = [], [], None
    for line in text.lstrip("\ufeff").splitlines():
        if line.lstrip().startswith("#"):
            continue
        links = list(LINK_RE.finditer(line))
        ends = [link.start() for link in links[1:]] + [len(line)]
        # The text after each link may hold its passcode, and so may a line without links.
        for link, end in zip(links or [None], ends):
            if link:
                url = link.group().rstrip("),;'")
                url = url if "://" in url else "https://" + url
                kind = "zoom" if ZOOM_RE.match(url) else "slides" if SLIDES_RE.match(url) else ""
                last = [kind, url, ""]
                (items if kind else unknown).append(last if kind else url)
            after = line[link.end() if link else 0:end]
            code = CODE_RE.search(after)
            code = code.group(1) if code else after.partition("|")[2].strip()
            if code and last and last[0] == "zoom" and not last[2]:
                last[2] = code
    found = {}  # a link that appears twice is downloaded once
    for kind, url, code in items:
        found[kind, url] = found.get((kind, url)) or code
    return [(kind, url, code) for (kind, url), code in found.items()], unknown


def read_file(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""


def build_jobs(items, slides="pptx", video="combined", transcript=False) -> list[Job]:
    jobs, numbers = [], {"zoom": 0, "slides": 0}
    for kind, url, code in items:
        numbers[kind] += 1
        jobs.append(Job(kind, numbers[kind], url, video if kind == "zoom" else slides, code, transcript))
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

def download_zoom(job: Job, out: Path, cookies, progress, stop, logger=None) -> tuple[str, Done]:
    match = ZOOM_RE.match(job.url)
    if not match:
        raise Failed("zoom_link")
    archive = out / "_downloaded.txt"
    key = f"zoom {match.group(1)}"
    if job.format != "combined" or job.transcript:
        key += f" {job.format}" + ("+transcript" if job.transcript else "")
    if not job.again and key in read_file(archive).splitlines():
        # The list says it was downloaded; if the file was deleted since, it is downloaded again.
        files = [path for path in sorted(out.iterdir()) if f"[{match.group(1)[:10]}] " in path.name and path.suffix == ".mp4"]
        if files:
            return "skipped", Done(files[0].name.split(" - ", 1)[-1].rsplit(" [", 1)[0], files=[str(path) for path in files])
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
        "overwrites": job.again or None,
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
    except yt_dlp.utils.DownloadCancelled:
        pass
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
    with ARCHIVE_LOCK:
        if key not in read_file(archive).splitlines():
            with archive.open("a", encoding="utf-8") as file:
                file.write(key + "\n")
    parts, files = [], []
    for item in info.get("requested_downloads") or []:
        files.append(item.get("filepath") or "")
        size = f"{item['width']}x{item['height']}" if item.get("width") and item.get("height") else ""
        parts.append((item.get("format_id") or "", size))
    return "downloaded", Done(info.get("title") or "", parts, bool(info.get("requested_subtitles")), files)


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
    key = urllib.parse.parse_qs(urllib.parse.urlparse(job.url).query).get("resourcekey")
    state, done = "skipped", Done()
    for kind in FORMATS[job.format]:
        tag = f"[{match.group(1)[:12]}].{kind}"
        path = next((path for path in out.iterdir() if path.name.endswith(tag)), None)
        if not path or job.again:
            path = download_deck(job, match.group(1), kind, tag, key, out, opener, progress, stop)
            state = "downloaded"
        done.title = path.name.split(" - ", 1)[-1][:-len(tag)].strip()
        done.parts.append((kind, ""))
        done.files.append(str(path))
    return state, done


def download_deck(job, deck_id, kind, tag, key, out, opener, progress, stop) -> Path:
    export = f"{SLIDES_BASE}/{deck_id}/export/{kind}"
    if key:
        export += "?" + urllib.parse.urlencode({"resourcekey": key[0]})
    part = out / f"{deck_id}.{kind}.part"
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
                        progress(done, total, kind)
            except OSError as error:
                raise Failed("network", error) from None
        with part.open("rb") as file:
            is_deck = file.read(4).startswith(MAGIC[kind])
        if not is_deck:  # Google answers with a sign-in or error page instead of the file
            raise Failed("sign_in")
        path = out / f"{job.number:02d} - {safe_name(title)} {tag}"
        part.replace(path)
        return path
    finally:
        part.unlink(missing_ok=True)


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


class Access:
    """The folder and the sign-in shared by jobs that were started together."""

    def __init__(self, out: Path, auth: dict):
        self.out, self.auth = out, auth
        self.lock = threading.Lock()
        self.cookies = self.opener = None

    def sign_in(self):  # once for all the jobs: a browser may ask the user to approve it
        with self.lock:
            if self.opener is None:
                self.cookies = load_cookies(self.auth)
                self.opener = slides_opener(self.cookies)


@dataclass
class Task:
    job: Job
    access: Access
    state: str = "waiting"
    wanted: str = ""  # what an active task becomes when it stops: "paused" or "cancelled"
    stop: threading.Event = field(default_factory=threading.Event)


class Runner:
    """Downloads jobs in the order they were added, a few at a time. One failure does not stop the others.

    Jobs are known by a key that the caller chooses. All methods may be called from any thread, also
    while downloads are running. A paused job lets the next one start, and after resume it waits for
    its turn again. Adding a finished, failed or cancelled job again downloads it again.

    report(key, state, value) is called, from several threads, with state:
      "waiting", "active", "paused", "cancelled"; "pausing" / "cancelling" (asked, not done yet);
      "progress" (value: Progress); "downloaded" / "skipped" (value: Done); "failed" (value: Failed)
    """

    def __init__(self, report, parallel=PARALLEL, logger=None):
        self.report, self.parallel, self.logger = report, parallel, logger
        self.tasks: dict[object, Task] = {}
        self.change = threading.Condition(threading.RLock())
        self.cleaners = []

    def add(self, jobs: dict, out: Path, auth: dict):
        access = Access(out, auth)
        with self.change:
            for key, job in jobs.items():
                if key in self.tasks and self.tasks[key].state in ("waiting", "active", "paused"):
                    continue
                self.tasks.pop(key, None)  # so that it moves to the end of the queue
                self.tasks[key] = Task(job, access)
                self.report(key, "waiting", None)
            self._start_next()

    def set_parallel(self, parallel):
        """Running downloads are not interrupted."""
        with self.change:
            self.parallel = parallel
            self._start_next()

    def pause(self, keys):
        self._request(keys, "paused")

    def cancel(self, keys):
        self._request(keys, "cancelled")

    def resume(self, keys):
        with self.change:
            for key in keys:
                if self.tasks[key].state == "paused":
                    self._set(key, "waiting")
            self._start_next()

    def busy(self) -> bool:
        with self.change:
            return any(task.state in ("waiting", "active", "paused") for task in self.tasks.values())

    def wait(self):
        """Return when every job is finished or cancelled; paused jobs are waited for."""
        with self.change:
            while self.busy():
                self.change.wait()
        for cleaner in self.cleaners:
            cleaner.join()

    def _request(self, keys, wanted):
        with self.change:
            for key in keys:
                task = self.tasks[key]
                if task.state == "active":
                    if task.wanted != "cancelled":
                        task.wanted = wanted
                        task.stop.set()
                        self.report(key, "pausing" if wanted == "paused" else "cancelling", None)
                elif task.state == "waiting" or (task.state == "paused" and wanted == "cancelled"):
                    self._set(key, wanted)
            self._start_next()

    def _set(self, key, state, value=None):
        task = self.tasks[key]
        if state == "cancelled":  # in the background, because it may take a moment
            cleaner = threading.Thread(target=remove_unfinished, args=(task.job, task.access.out / task.job.kind), daemon=True)
            cleaner.start()
            self.cleaners.append(cleaner)
        task.state = state
        self.report(key, state, value)
        self.change.notify_all()

    def _start_next(self):
        free = self.parallel - sum(task.state == "active" for task in self.tasks.values())
        for key in [key for key, task in self.tasks.items() if task.state == "waiting"][:max(free, 0)]:
            task = self.tasks[key]
            task.stop.clear()
            task.wanted = ""
            self._set(key, "active")
            threading.Thread(target=self._work, args=(key, task), daemon=True).start()

    def _work(self, key, task):
        state, value = self._download(key, task)
        with self.change:
            self._set(key, state or task.wanted, value)
            self._start_next()

    def _download(self, key, task):
        """Return the final state and its value, or ("", None) if the download was stopped."""
        job, access, meter = task.job, task.access, Meter()

        def progress(done, total, part=""):
            value = meter.update(done, total, part)
            if value:
                self.report(key, "progress", value)

        try:
            folder = access.out / job.kind
            folder.mkdir(parents=True, exist_ok=True)
            access.sign_in()
            if job.kind == "zoom":
                return download_zoom(job, folder, access.cookies, progress, task.stop, self.logger)
            return download_slides(job, folder, access.opener, progress, task.stop)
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
    parser.add_argument("links", nargs="?", type=Path, default=HERE / "links.txt", help="file with the links")
    parser.add_argument("--out", type=Path, default=HERE / "downloads", help="output folder")
    parser.add_argument("--format", choices=list(FORMATS), default="pptx", help="Slides format")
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

    items, unknown = parse(read_file(args.links))
    for url in unknown:
        print(f"Not a Zoom recording or a Google Slides link: {url}")
    if not items:
        print(f"No links found. Add links to {args.links}")
        return 1
    jobs = dict(enumerate(build_jobs(items, args.format, args.video, args.transcript)))
    auth = {}
    if args.browser:
        auth = {"cookiesfrombrowser": (args.browser,)}
    elif args.cookies:
        auth = {"cookiefile": str(args.cookies)}

    failures, finished = [], {"downloaded": 0, "skipped": 0}

    def report(key, state, value):
        job = jobs[key]
        label = f"{job.kind} {job.number}"
        if state == "active":
            print(f"[{label}] started: {job.url}")
        elif state == "failed":
            failures.append((label, job.url, value))
            print(f"[{label}] FAILED: {value}")
        elif state in finished:
            finished[state] += 1
            print(f"[{label}] {state} {value.title}")

    runner = Runner(report, args.parallel)
    runner.add(jobs, args.out, auth)
    runner.wait()
    print(f"\nDownloaded: {finished['downloaded']}   Already there: {finished['skipped']}   Failed: {len(failures)}")
    for label, url, reason in failures:
        print(f" - {label}: {reason}\n   {url}")
    print(f"Files are in: {args.out}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
