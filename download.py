"""Download Zoom cloud recordings and Google Slides decks from lists of links.

This is the download engine, and also a command-line tool. The window is app.py.

  zoom_links.txt    one recording per line:  URL   or   URL | passcode
  slides_links.txt  one presentation link per line

Empty lines and lines starting with # are ignored. Files already downloaded are
skipped, so it is safe to run again after a failure or after adding links.

Usage:
  py download.py                       Slides as PowerPoint (.pptx)
  py download.py --format pdf          Slides as PDF (or: both)
  py download.py --browser firefox     use the Firefox sign-in for private links
  py download.py --cookies FILE        use an exported cookies.txt (one next to this
                                       script is picked up automatically)
"""
from __future__ import annotations

import argparse
import re
import ssl
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
SLIDES_BASE = "https://docs.google.com/presentation/d"
ZOOM_RE = re.compile(r"https?://(?:[\w-]+\.)*zoom\.us/rec(?:ording)?/(?:play|share)/[\w.-]+")
SLIDES_RE = re.compile(r"https?://docs\.google\.com/(?:a/[^/]+/)?presentation/(?:u/\d+/)?d/(?!e/)([\w-]+)")
MAGIC = {"pptx": b"PK", "pdf": b"%PDF"}

REASONS = {
    "zoom_link": "not a Zoom recording link (expected zoom.us/rec/share/... or /rec/play/...)",
    "slides_link": "not a regular Slides link (expected docs.google.com/presentation/d/<id>/...)",
    "passcode": "passcode needed: write the line as  URL | passcode",
    "no_access": "no access: private presentation, or downloading is disabled by its owner",
    "sign_in": "Google sent a web page instead of the file: sign-in is needed, or no access",
    "not_found": "presentation not found (deleted, or wrong link)",
    "cookies": "could not read the sign-in: {detail}",
    "no_ytdlp": "yt-dlp is missing. Install it with:  py -m pip install -U yt-dlp",
    "network": "network error: {detail}",
    "zoom_page": "Zoom did not show the recording: wrong link, deleted recording, or sign-in is needed",
    "zoom": "{detail}",
    "unexpected": "unexpected error: {detail}",
}


class Failed(Exception):
    """A link that could not be downloaded. `code` is a key of REASONS."""

    def __init__(self, code: str, detail: object = ""):
        self.code, self.detail = code, str(detail)
        super().__init__(REASONS[code].format(detail=detail))


class Stopped(Exception):
    """The user asked to stop."""


@dataclass
class Job:
    kind: str           # "zoom" or "slides"
    number: int         # position in its list, used as the file name prefix
    url: str
    passcode: str = ""  # zoom only
    format: str = ""    # slides only: "pptx" or "pdf"


def parse_links(text: str) -> list[tuple[str, str]]:
    """Return (url, passcode) pairs; passcode is '' when there is none."""
    items = []
    for line in text.lstrip("\ufeff").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            url, _, passcode = line.partition("|")
            items.append((url.strip(), passcode.strip()))
    return items


def read_list(path: Path) -> list[tuple[str, str]]:
    return parse_links(path.read_text(encoding="utf-8", errors="replace")) if path.exists() else []


def build_jobs(zoom, slides, formats) -> list[Job]:
    jobs = [Job("zoom", n, url, passcode=code) for n, (url, code) in enumerate(zoom, 1)]
    jobs += [Job("slides", n, url, format=f) for n, (url, _) in enumerate(slides, 1) for f in formats]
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


# --- Zoom -------------------------------------------------------------------

def download_zoom(job: Job, out: Path, auth: dict, progress, stop, logger=None) -> tuple[str, str]:
    if not ZOOM_RE.match(job.url):
        raise Failed("zoom_link")
    yt_dlp = load_ytdlp()

    def hook(status):
        if stop.is_set():
            raise yt_dlp.utils.DownloadCancelled()
        if status.get("status") == "downloading":
            done = status.get("downloaded_bytes") or 0
            progress(done, status.get("total_bytes") or status.get("total_bytes_estimate"))

    options = {
        **auth,
        "paths": {"home": str(out)},
        "outtmpl": f"{job.number:02d} - %(title).100s [%(id).10s] %(format_id)s.%(ext)s",
        # The combined video if there is one; otherwise camera and screen separately.
        "format": "view_with_share/(view,share)/best",
        "download_archive": str(out / "_downloaded.txt"),
        "windowsfilenames": True,
        "retries": 10,
        "progress_hooks": [hook],
    }
    if job.passcode:
        options["videopassword"] = job.passcode
    if logger:
        options.update(logger=logger, noprogress=True)
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(job.url, download=True)
    except yt_dlp.utils.DownloadCancelled:
        raise Stopped from None
    except (yt_dlp.utils.YoutubeDLError, OSError) as error:
        message = re.sub(r"\x1b\[[0-9;]*m", "", str(error)).replace("ERROR: ", "")
        if "protected by a passcode" in message:
            raise Failed("passcode") from None
        if "Unable to extract data" in message:
            raise Failed("zoom_page") from None
        if type(error).__name__ == "CookieLoadError":
            raise Failed("cookies", message) from None
        raise Failed("zoom", message.split("; please report this issue")[0]) from None
    if info is None:
        return "skipped", ""
    return "downloaded", info.get("title") or ""


# --- Google Slides ----------------------------------------------------------

def ssl_context():
    """Use certifi where it is installed: a packed Mac app has no certificates of its own."""
    try:
        import certifi
    except ImportError:
        return ssl.create_default_context()
    return ssl.create_default_context(cafile=certifi.where())


def slides_opener(auth: dict):
    handlers = [urllib.request.HTTPSHandler(context=ssl_context())]
    if auth:
        yt_dlp = load_ytdlp()
        try:
            with yt_dlp.YoutubeDL({**auth, "quiet": True}) as ydl:
                handlers.append(urllib.request.HTTPCookieProcessor(ydl.cookiejar))
        except (yt_dlp.utils.YoutubeDLError, OSError) as error:
            raise Failed("cookies", error) from None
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
            if error.code in (401, 403):
                raise Failed("no_access") from None
            if error.code == 404:
                raise Failed("not_found") from None
            reason = f"HTTP {error.code}"
            if error.code != 429 and error.code < 500:
                break
        except OSError as error:
            reason = str(error)
        if attempt < 3 and stop.wait(5 * 2 ** attempt):
            raise Stopped
    raise Failed("network", reason)


def download_slides(job: Job, out: Path, opener, progress, stop) -> tuple[str, str]:
    match = SLIDES_RE.match(job.url)
    if not match:
        raise Failed("slides_link")
    deck_id = match.group(1)
    tag = f"[{deck_id[:12]}].{job.format}"
    for path in out.iterdir():
        if path.name.endswith(tag):
            return "skipped", path.name[:-len(tag)].strip()

    export = f"{SLIDES_BASE}/{deck_id}/export/{job.format}"
    key = urllib.parse.parse_qs(urllib.parse.urlparse(job.url).query).get("resourcekey")
    if key:
        export += "?" + urllib.parse.urlencode({"resourcekey": key[0]})

    part = out / f"{deck_id}.{job.format}.part"
    try:
        with open_with_retry(opener, export, stop) as response:
            title = slides_title(response.headers)
            total = int(response.headers.get("Content-Length") or 0)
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
    return "downloaded", title


# --- Running a list ---------------------------------------------------------

def run_jobs(jobs, out: Path, auth: dict, report, stop=None, logger=None) -> dict:
    """Download every job in order. One failure does not stop the others.

    report(index, state, value) is called with state:
      "started"; "progress" (value: (bytes done, total or None));
      "downloaded" / "skipped" (value: title); "failed" (value: Failed); "stopped"
    """
    stop = stop or threading.Event()
    counts = {"downloaded": 0, "skipped": 0, "failed": 0, "stopped": 0}
    opener = None
    for index, job in enumerate(jobs):
        def progress(done, total, index=index):
            report(index, "progress", (done, total))

        try:
            if stop.is_set():
                raise Stopped
            report(index, "started", None)
            folder = out / job.kind
            folder.mkdir(parents=True, exist_ok=True)
            if job.kind == "zoom":
                state, value = download_zoom(job, folder, auth, progress, stop, logger)
            else:
                opener = opener or slides_opener(auth)
                state, value = download_slides(job, folder, opener, progress, stop)
        except Stopped:
            state, value = "stopped", None
        except Failed as error:
            state, value = "failed", error
        except Exception as error:  # keep going with the rest of the list
            state, value = "failed", Failed("unexpected", f"{type(error).__name__}: {error}")
        counts[state] += 1
        report(index, state, value)
    return counts


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Download Zoom recordings and Google Slides from lists of links.")
    parser.add_argument("--zoom", type=Path, default=HERE / "zoom_links.txt", help="Zoom list file")
    parser.add_argument("--slides", type=Path, default=HERE / "slides_links.txt", help="Slides list file")
    parser.add_argument("--out", type=Path, default=HERE / "downloads", help="output folder")
    parser.add_argument("--format", choices=["pptx", "pdf", "both"], default="pptx", help="Slides format")
    login = parser.add_mutually_exclusive_group()
    login.add_argument("--browser", help="take the sign-in from this browser (firefox on Windows)")
    login.add_argument("--cookies", type=Path, help="exported cookies.txt file")
    args = parser.parse_args(argv)
    if not args.browser and not args.cookies and (HERE / "cookies.txt").exists():
        args.cookies = HERE / "cookies.txt"
    if args.cookies and not args.cookies.exists():
        parser.error(f"cookies file not found: {args.cookies}")

    formats = ["pptx", "pdf"] if args.format == "both" else [args.format]
    jobs = build_jobs(read_list(args.zoom), read_list(args.slides), formats)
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
        label = f"{job.kind} {job.number}" + (f" ({job.format})" if job.format else "")
        if state == "started":
            print(f"\n== {label}: {job.url}")
        elif state == "failed":
            failures.append((label, job.url, value))
            print(f"   FAILED: {value}")
        elif state != "progress":
            print(f"   {state} {value or ''}")

    counts = run_jobs(jobs, args.out, auth, report)
    print(f"\nDownloaded: {counts['downloaded']}   Already there: {counts['skipped']}   Failed: {counts['failed']}")
    for label, url, reason in failures:
        print(f" - {label}: {reason}\n   {url}")
    print(f"Files are in: {args.out}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
