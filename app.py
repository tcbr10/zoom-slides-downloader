"""Hebrew window for downloading Zoom recordings and Google Slides decks."""
from __future__ import annotations

import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, font, messagebox, ttk

import download

if sys.stdout is None:  # a windowed EXE has no console, and libraries may still print
    sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")

TITLE = "הורדת הקלטות זום ומצגות גוגל"
MAC = sys.platform == "darwin"
VIDEOS = {"מצלמה ומסך יחד": "combined", "מצלמה בלבד": "camera", "מסך בלבד": "screen", "כל התצוגות, בקבצים נפרדים": "all"}
VIEWS = {"view": "מצלמה", "share": "מסך", "view_with_share": "מצלמה ומסך"}
FORMATS = {"PowerPoint": ["pptx"], "PDF": ["pdf"], "שניהם": ["pptx", "pdf"]}
NO_LOGIN, COOKIES = "ללא התחברות", "קובץ cookies.txt"
# On Windows, Chrome and the browsers based on it do not let other programs read the sign-in.
BROWSERS = {f"התחברות מהדפדפן {name}": name.lower() for name in (["Chrome", "Brave", "Firefox"] if MAC else ["Firefox"])}
# Copy and paste keys by their position, which does not depend on the keyboard language.
KEYS = ({9: "<<Paste>>", 8: "<<Copy>>", 7: "<<Cut>>", 0: "<<SelectAll>>"} if MAC else
        {86: "<<Paste>>", 67: "<<Copy>>", 88: "<<Cut>>", 65: "<<SelectAll>>"})
STATES = {"waiting": "ממתין בתור", "active": "מתחיל", "pausing": "משהה", "cancelling": "מבטל", "paused": "מושהה",
          "downloaded": "ירד", "skipped": "כבר קיים", "failed": "נכשל", "cancelled": "בוטל"}
RUNNING = ("waiting", "active", "pausing", "cancelling")
COLORS = {"downloaded": "#1a7f37", "failed": "#c0262d"}
REASONS = {
    "zoom_link": "זה לא קישור להקלטת זום",
    "slides_link": "זה לא קישור רגיל למצגת גוגל",
    "passcode": "ההקלטה דורשת קוד גישה, יש למלא אותו בשדה שליד הקישור",
    "wrong_passcode": "קוד הגישה לא התקבל: {detail}",
    "no_access": "אין הרשאה למצגת, או שהבעלים חסם הורדה",
    "sign_in": "צריך להתחבר לחשבון גוגל, או שאין הרשאה למצגת",
    "not_found": "המצגת לא נמצאה",
    "cookies": "לא הצלחתי לקרוא את ההתחברות: {detail}",
    "no_ytdlp": "הרכיב yt-dlp חסר",
    "network": "שגיאת רשת: {detail}",
    "zoom_page": "זום לא הציג את ההקלטה: ייתכן שהקישור שגוי, שתוקפה פג, שנמחקה או שצריך להתחבר",
    "zoom": "שגיאה מזום: {detail}",
    "unexpected": "שגיאה לא צפויה: {detail}",
}


DOT = " \u200f· "  # with a right-to-left mark, so that two English parts next to each other are not swapped


def rtl(text: str) -> str:
    """Mark text as right-to-left, so mixed Hebrew and English keeps its order."""
    return f"\u202b{text}\u202c"


def ltr(text: str) -> str:
    """Keep a number and its English unit together inside Hebrew text."""
    return f"\u202a{text}\u202c"


def size_text(size: float) -> str:
    for unit, scale, digits in (("GB", 1e9, 2), ("MB", 1e6, 1)):
        if size >= scale:
            return f"{size / scale:.{digits}f} {unit}"
    return f"{size / 1e3:.0f} KB"


def left_text(seconds: float) -> str:
    """How long is left, in hours and minutes."""
    if seconds < 60:
        return "נותרה פחות מדקה"
    hours, minutes = divmod(round(seconds / 60), 60)
    if hours:
        return f"נותרו {hours}:{minutes:02d} שעות"
    return "נותרה דקה" if minutes == 1 else f"נותרו {minutes} דקות"


def progress_text(value: download.Progress) -> str:
    pieces = [VIEWS[value.part]] if value.part in VIEWS else []
    if value.total:
        pieces.append(f"{min(value.done / value.total, 1):.0%}")
        pieces.append(f"{ltr(size_text(value.done))} מתוך {ltr(size_text(value.total))}")
    else:
        pieces.append(ltr(size_text(value.done)))
    if value.speed:
        pieces.append(ltr(size_text(value.speed) + "/s"))
        if value.total:
            seconds = (value.total - value.done) / value.speed
            pieces.append(left_text(seconds))
            pieces.append("סיום ב-" + time.strftime("%H:%M", time.localtime(time.time() + seconds)))
    return DOT.join(pieces)


def done_text(job: download.Job, done: download.Done) -> str:
    pieces = [f"{VIEWS.get(view, view)} {ltr(size)}".strip() for view, size in done.parts]
    views = [view for view, _ in done.parts]
    missing = {"camera": "view", "screen": "share"}.get(job.format)
    if views and missing and missing not in views:
        pieces.append(f"אין בהקלטה {VIEWS[missing]} בנפרד, ירד מה שקיים")
    if job.transcript and views:
        pieces.append("עם תמלול" if done.transcript else "אין תמלול להקלטה")
    return DOT.join(pieces)


class SilentLogger:
    """Keeps yt-dlp quiet: the window shows the progress and the errors."""

    def debug(self, message): pass
    info = warning = error = debug


class ScrollArea(ttk.Frame):
    """A frame with a scroll bar; its content goes in .inner."""

    def __init__(self, parent, height):
        super().__init__(parent)
        self.columnconfigure(1, weight=1)
        self.rowconfigure(0, weight=1)
        background = ttk.Style(self).lookup("TFrame", "background") or self.winfo_toplevel().cget("background")
        self.canvas = tk.Canvas(self, height=height, highlightthickness=0, background=background)
        self.canvas.grid(row=0, column=1, sticky="nsew")
        bar = ttk.Scrollbar(self, command=self.canvas.yview)
        bar.grid(row=0, column=0, sticky="ns", padx=(0, 6))
        self.canvas.configure(yscrollcommand=bar.set)
        self.inner = ttk.Frame(self.canvas)
        window = self.canvas.create_window(0, 0, anchor="nw", window=self.inner)
        self.inner.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=(0, 0, e.width, e.height)))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(window, width=e.width))

    def wheel(self, delta):
        if self.inner.winfo_height() > self.canvas.winfo_height():
            self.canvas.yview_scroll(-delta if MAC else -delta // 120, "units")

    def show_end(self):
        self.update_idletasks()
        self.canvas.yview_moveto(1)


class ZoomLinks(ScrollArea):
    """Rows of a link and its passcode. There is always an empty row at the end."""

    def __init__(self, parent, height, px, menu):
        super().__init__(parent, height)
        self.px, self.menu = px, menu
        self.rows = []
        self.inner.columnconfigure(2, weight=1)
        ttk.Label(self.inner, text="קישור להקלטה", foreground="#666666").grid(row=0, column=2, sticky="e")
        ttk.Label(self.inner, text="קוד גישה, אם יש", foreground="#666666").grid(row=0, column=1, sticky="e", padx=px(8))
        self.next_line = 1
        self.add()

    def add(self):
        link, code = tk.StringVar(self), tk.StringVar(self)
        remove = ttk.Button(self.inner, text="✕", width=3, takefocus=False)
        code_box = ttk.Entry(self.inner, textvariable=code, width=18)
        link_box = ttk.Entry(self.inner, textvariable=link)
        row = (link, code, link_box, code_box, remove)
        remove.configure(command=lambda: self.remove(row))
        for column, widget in enumerate((remove, code_box, link_box)):
            widget.grid(row=self.next_line, column=column, sticky="ew", pady=self.px(2), padx=self.px(8) if column == 1 else 0)
        self.next_line += 1
        self.rows.append(row)
        for variable in (link, code):
            variable.trace_add("write", self.changed)
        link_box.bind("<<Paste>>", lambda event: self.paste(row))
        self.menu(link_box)
        self.menu(code_box)

    def changed(self, *_):
        if any(variable.get().strip() for variable in self.rows[-1][:2]):
            self.add()
            self.show_end()

    def remove(self, row):
        if row is self.rows[-1]:
            return
        self.rows.remove(row)
        for widget in row[2:]:
            widget.destroy()

    def clear(self):
        for row in self.rows[:-1]:
            self.remove(row)

    def paste(self, row):
        """Spread a pasted list over the rows, and put a pasted passcode in its own field."""
        try:
            items = download.parse_zoom(self.clipboard_get())
        except tk.TclError:
            return "break"
        if items and (len(items) > 1 or items[0][1] or not row[0].get().strip()):
            self.fill(items, row)
            return "break"
        return None

    def fill(self, items, row=None):
        for link, code in items:
            if row is None or row[0].get().strip():
                row = next(r for r in self.rows if not r[0].get().strip() and not r[1].get().strip())
            row[0].set(link)
            if code:
                row[1].set(code)

    def values(self):
        return [(row[0].get().strip(), row[1].get().strip()) for row in self.rows if row[0].get().strip()]


class DownloadRow(ttk.Frame):
    """One download: its name, progress, and its own pause and cancel buttons."""

    def __init__(self, parent, px, job, on_pause, on_cancel):
        super().__init__(parent)
        self.px, self.job, self.state = px, job, "waiting"
        self.progress = None
        self.columnconfigure(3, weight=1)
        name = f"זום {job.number}" if job.kind == "zoom" else f"מצגת {job.number} {job.format.upper()}"
        ttk.Label(self, text=rtl(name), width=13, anchor="e").grid(row=0, column=4, sticky="ne")
        url = job.url if len(job.url) <= 70 else job.url[:69] + "…"
        self.title = ttk.Label(self, text=url, anchor="e", justify="right")
        self.title.grid(row=0, column=2, columnspan=2, sticky="ew")
        self.bar = ttk.Progressbar(self, maximum=1000, length=px(130))
        self.bar.grid(row=1, column=2, sticky="w", padx=(0, px(10)))
        self.status = ttk.Label(self, text=STATES["waiting"], anchor="e", justify="right")
        self.status.grid(row=1, column=3, columnspan=2, sticky="ew")
        self.cancel = ttk.Button(self, text="ביטול", width=8, command=on_cancel)
        self.cancel.grid(row=0, column=0, rowspan=2)
        self.pause = ttk.Button(self, text="השהיה", width=8, command=on_pause)
        self.pause.grid(row=0, column=1, rowspan=2, padx=px(8))
        ttk.Separator(self).grid(row=2, column=0, columnspan=5, sticky="ew", pady=px(5))
        self.bind("<Configure>", self.fit)

    def fit(self, _event=None):
        width = self.winfo_width() - (0 if self.state in COLORS or self.state in ("skipped", "cancelled") else self.px(340))
        self.status.configure(wraplength=max(width, self.px(200)))

    def show(self, state, value):
        if state == "progress":
            self.progress = value
            if self.state == "active":
                self.status.configure(text=rtl(progress_text(value)))
            self.bar.configure(value=1000 * value.done / value.total if value.total else 0)
            return
        self.state = state
        text = STATES[state]
        if state == "paused" and self.progress and self.job.kind == "zoom" and self.progress.total:
            text += f"{DOT}{self.progress.done / self.progress.total:.0%}"
        elif state == "failed":
            text += DOT + REASONS[value.code].format(detail=value.detail)
        elif state in ("downloaded", "skipped"):
            if value.title:
                self.title.configure(text=rtl(value.title))
            text = DOT.join(filter(None, (text, done_text(self.job, value))))
        self.status.configure(text=rtl(text), foreground=COLORS.get(state, ""))
        self.pause.configure(text="המשך" if state == "paused" else "השהיה",
                             state="disabled" if state in ("pausing", "cancelling") else "normal")
        self.cancel.configure(state="disabled" if state == "cancelling" else "normal")
        if state not in RUNNING and state != "paused":
            for widget in (self.pause, self.cancel, self.bar):
                widget.grid_remove()
        self.fit()


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.events: queue.Queue = queue.Queue()
        self.runner = None
        self.running = False
        self.rows: list[DownloadRow] = []

        root.title(TITLE)
        # Sizes are in pixels, so on a high-resolution screen they grow with the text.
        scale = max(1.0, root.winfo_fpixels("1i") / 96) if sys.platform == "win32" else 1.0
        self.px = px = lambda size: round(size * scale)
        height = min(px(860), root.winfo_screenheight() - px(110))  # room for the taskbar
        left = max(0, (root.winfo_screenwidth() - px(940)) // 2)
        root.geometry(f"{px(940)}x{height}+{left}+{px(10)}")
        root.minsize(px(860), min(px(640), height))
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.bind_all("<Command-KeyPress>" if MAC else "<Control-KeyPress>", self.hebrew_shortcut)
        root.bind_all("<MouseWheel>", self.wheel)

        page = ttk.Frame(root, padding=px(14))
        page.pack(fill="both", expand=True)
        page.columnconfigure(0, weight=1)
        page.rowconfigure(1, weight=1)
        page.rowconfigure(4, weight=1)
        page.rowconfigure(8, weight=4)

        self.zoom = ZoomLinks(page, px(118), px, self.add_menu)
        self.zoom.grid(row=1, column=0, sticky="nsew")
        self.header(page, 0, "קישורי הקלטות זום", "אפשר להדביק כמה קישורים בבת אחת",
                    lambda text: self.zoom.fill(download.parse_zoom(text)), self.zoom.clear)
        self.video = tk.StringVar(value=next(iter(VIDEOS)))
        self.transcript = tk.BooleanVar(value=False)
        options = self.options(page, 2)
        ttk.Checkbutton(options, text="גם תמלול, אם קיים", variable=self.transcript).grid(row=0, column=1, padx=(0, px(16)))
        self.option(options, 2, "מה להוריד מזום", self.video, list(VIDEOS), 26)

        self.slides = tk.Text(page, height=4, wrap="none", undo=True, relief="solid", borderwidth=1, padx=6, pady=4)
        self.slides.grid(row=4, column=0, sticky="nsew")
        self.add_menu(self.slides)
        self.header(page, 3, "קישורי מצגות גוגל", "קישור אחד בכל שורה",
                    self.add_slides, lambda: self.slides.delete("1.0", "end"))
        self.format = tk.StringVar(value="PowerPoint")
        self.login = tk.StringVar(value=NO_LOGIN)
        self.parallel = tk.StringVar(value=str(download.PARALLEL))
        self.cookies = ""
        options = self.options(page, 5)
        self.option(options, 1, "הורדות במקביל", self.parallel, ["1", "2", "3", "4"], 3).bind(
            "<<ComboboxSelected>>", lambda _: self.runner and self.runner.set_parallel(int(self.parallel.get())))
        self.option(options, 3, "קישורים פרטיים", self.login, [NO_LOGIN, *BROWSERS, COOKIES], 24).bind(
            "<<ComboboxSelected>>", self.login_changed)
        self.option(options, 5, "סוג קובץ למצגות", self.format, list(FORMATS), 11)

        folder = ttk.Frame(page)
        folder.grid(row=6, column=0, sticky="ew", pady=(px(8), 0))
        folder.columnconfigure(2, weight=1)
        self.out = tk.StringVar(value=str(Path.home() / "Downloads" / "Zoom and Slides"))
        ttk.Button(folder, text="פתיחת התיקייה", command=self.open_folder).grid(row=0, column=0)
        ttk.Button(folder, text="בחירת תיקייה", command=self.choose_folder).grid(row=0, column=1, padx=px(8))
        ttk.Entry(folder, textvariable=self.out).grid(row=0, column=2, sticky="ew")
        ttk.Label(folder, text="שמירה בתיקייה").grid(row=0, column=3, padx=(px(8), 0))

        buttons = ttk.Frame(page)
        buttons.grid(row=7, column=0, sticky="ew", pady=px(10))
        buttons.columnconfigure(2, weight=1)
        self.cancel_button = ttk.Button(buttons, text="ביטול הכול", command=self.cancel_all)
        self.cancel_button.grid(row=0, column=0)
        self.pause_button = ttk.Button(buttons, text="השהיית הכול", command=self.pause_all)
        self.pause_button.grid(row=0, column=1, padx=px(8))
        self.summary = ttk.Label(buttons, anchor="e")
        self.summary.grid(row=0, column=2, sticky="ew", padx=px(12))
        self.start_button = ttk.Button(buttons, text="התחלת הורדה", command=self.start)
        self.start_button.grid(row=0, column=3, ipadx=px(12))

        self.list = ScrollArea(page, px(180))
        self.list.grid(row=8, column=0, sticky="nsew")
        self.list.inner.columnconfigure(0, weight=1)
        self.refresh()

    # --- Building blocks

    def header(self, page, row, title, hint, load, clear):
        px = self.px
        frame = ttk.Frame(page)
        frame.grid(row=row, column=0, sticky="ew", pady=(0 if row == 0 else px(10), px(4)))
        frame.columnconfigure(2, weight=1)
        size = font.nametofont("TkDefaultFont").actual("size") + 3
        ttk.Label(frame, text=title, font=("TkDefaultFont", size, "bold")).grid(row=0, column=3)
        ttk.Label(frame, text=hint, foreground="#666666").grid(row=0, column=2, sticky="e", padx=px(10))
        ttk.Button(frame, text="ניקוי", command=clear).grid(row=0, column=0)
        ttk.Button(frame, text="טעינה מקובץ", command=lambda: self.load_file(load)).grid(row=0, column=1, padx=px(8))

    def options(self, page, row):
        frame = ttk.Frame(page)
        frame.grid(row=row, column=0, sticky="ew", pady=(self.px(8), 0))
        frame.columnconfigure(0, weight=1)
        return frame

    def option(self, parent, column, label, variable, values, width):
        ttk.Label(parent, text=label).grid(row=0, column=column + 1, padx=(self.px(8), 0))
        combo = ttk.Combobox(parent, textvariable=variable, values=values, state="readonly", width=width, justify="right")
        combo.grid(row=0, column=column, padx=(self.px(20), 0))
        return combo

    def hebrew_shortcut(self, event):
        """Tk ignores Ctrl/Cmd+V/C/X/A while the keyboard is in Hebrew; handle them by key position."""
        if event.keysym.lower() in ("v", "c", "x", "a"):
            return
        action = KEYS.get(event.keycode >> 24 if MAC else event.keycode)  # on a Mac the key is in the top byte
        if action:
            event.widget.event_generate(action)

    def wheel(self, event):
        try:
            widget = self.root.winfo_containing(event.x_root, event.y_root)
        except KeyError:  # the open list of a combo box
            return
        while widget is not None and not isinstance(widget, ScrollArea):
            widget = widget.master
        if widget is not None:
            widget.wheel(event.delta)

    def add_menu(self, widget):
        for click in ("<Button-2>", "<Button-3>", "<Control-Button-1>") if MAC else ("<Button-3>",):
            widget.bind(click, self.context_menu)

    def context_menu(self, event):
        menu = tk.Menu(self.root, tearoff=False)
        for text, action in (("הדבקה", "<<Paste>>"), ("העתקה", "<<Copy>>"), ("גזירה", "<<Cut>>")):
            menu.add_command(label=text, command=lambda a=action: event.widget.event_generate(a))
        event.widget.focus_set()
        menu.tk_popup(event.x_root, event.y_root)

    # --- Choices

    def load_file(self, load):
        path = filedialog.askopenfilename(title="בחירת קובץ קישורים", filetypes=[("Text", "*.txt"), ("*", "*.*")])
        if path:
            load(download.read_file(Path(path)))

    def add_slides(self, text):
        if self.slides.get("1.0", "end").strip():
            text = self.slides.get("1.0", "end").rstrip() + "\n" + text
        self.slides.delete("1.0", "end")
        self.slides.insert("1.0", text.lstrip("\ufeff"))

    def choose_folder(self):
        path = filedialog.askdirectory(title="לאן לשמור", mustexist=False)
        if path:
            self.out.set(str(Path(path)))

    def login_changed(self, _event=None):
        if self.login.get() == COOKIES:
            self.cookies = filedialog.askopenfilename(title="בחירת cookies.txt", filetypes=[("Text", "*.txt")])
            if not self.cookies:
                self.login.set(NO_LOGIN)

    def open_folder(self):
        path = Path(self.out.get())
        if not path.is_dir():
            messagebox.showinfo(TITLE, "התיקייה עוד לא קיימת, היא תיווצר בהורדה הראשונה")
        elif sys.platform == "win32":
            os.startfile(path)
        else:
            subprocess.run(["open", str(path)], check=False)

    # --- Downloading

    def start(self):
        jobs = download.build_jobs(self.zoom.values(), download.parse_links(self.slides.get("1.0", "end")),
                                   FORMATS[self.format.get()], VIDEOS[self.video.get()], self.transcript.get())
        if not jobs:
            messagebox.showinfo(TITLE, "צריך להדביק לפחות קישור אחד")
            return
        out = Path(self.out.get().strip()).expanduser()
        try:
            if not out.is_absolute():
                raise OSError(out)
            out.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            messagebox.showerror(TITLE, f"אי אפשר לשמור בתיקייה הזאת\n{error}")
            return
        login = self.login.get()
        auth = {}
        if login in BROWSERS:
            auth = {"cookiesfrombrowser": (BROWSERS[login],)}
        elif login == COOKIES:
            auth = {"cookiefile": self.cookies}

        for row in self.rows:
            row.destroy()
        self.rows = []
        for index, job in enumerate(jobs):
            row = DownloadRow(self.list.inner, self.px, job, lambda i=index: self.pause_row(i),
                              lambda i=index: self.runner.cancel([i]))
            row.grid(row=index, column=0, sticky="ew")
            self.rows.append(row)
        self.list.canvas.yview_moveto(0)
        self.running = True
        self.runner = download.Runner(jobs, out, auth, lambda *event: self.events.put(event), SilentLogger(),
                                      int(self.parallel.get()))
        self.refresh()
        # The runner works in the background and talks to the window only through the queue.
        threading.Thread(target=lambda: self.events.put((None, "done", self.runner.run())), daemon=True).start()
        self.root.after(100, self.poll)

    def poll(self):
        changed = False
        try:
            while True:
                index, state, value = self.events.get_nowait()
                changed = True
                if state == "done":
                    self.running = False
                else:
                    self.rows[index].show(state, value)
        except queue.Empty:
            pass
        if changed:
            self.refresh()
        if self.running:
            self.root.after(100, self.poll)

    def refresh(self):
        """Update the summary and the buttons that act on the whole list."""
        states = [row.state for row in self.rows]
        running = any(state in RUNNING for state in states)
        paused = "paused" in states
        self.start_button.configure(state="disabled" if self.running else "normal")
        self.pause_button.configure(state="normal" if self.running and (running or paused) else "disabled",
                                    text="המשך הכול" if paused and not running else "השהיית הכול")
        self.cancel_button.configure(state="normal" if self.running and (running or paused) else "disabled")
        if not states:
            return
        finished = [state for state in states if state not in RUNNING and state != "paused"]
        pieces = [f"הסתיימו {len(finished)} מתוך {len(states)}"]
        for state, label in (("downloaded", "ירדו"), ("skipped", "כבר קיימים"), ("failed", "נכשלו"), ("cancelled", "בוטלו")):
            if state in states:
                pieces.append(f"{label} {states.count(state)}")
        speeds = [row.progress.speed for row in self.rows if row.state == "active" and row.progress and row.progress.speed]
        if speeds:
            pieces.append(f"מהירות כוללת {ltr(size_text(sum(speeds)) + '/s')}")
        self.summary.configure(text=rtl(DOT.join(pieces)))

    def pause_row(self, index):
        if self.runner.states[index] == "paused":
            self.runner.resume([index])
        else:
            self.runner.pause([index])

    def pause_all(self):
        everything = range(len(self.rows))
        if any(row.state in RUNNING for row in self.rows):
            self.runner.pause(everything)
        else:
            self.runner.resume(everything)

    def cancel_all(self):
        if messagebox.askokcancel(TITLE, "לבטל את כל ההורדות שעוד לא הסתיימו"):
            self.runner.cancel(range(len(self.rows)))

    def close(self):
        if self.running and not messagebox.askokcancel(TITLE, "ההורדה עוד לא הסתיימה, לסגור בכל זאת"):
            return
        self.root.destroy()


def self_test(path: str):
    """Used by the build: check that the packed app reaches both services. Both links are fake."""
    lines = []
    try:
        lines.append(f"yt-dlp {download.load_ytdlp().version.__version__}")
        jobs = download.build_jobs([("https://zoom.us/rec/share/invalid-self-test", "")],
                                   [("https://docs.google.com/presentation/d/invalid-self-test/edit", "")], ["pptx"])
        with tempfile.TemporaryDirectory() as folder:
            download.Runner(jobs, Path(folder), {}, lambda i, state, value: lines.append(
                f"{jobs[i].kind} {state} {getattr(value, 'code', '')} {value or ''}"), SilentLogger()).run()
    except Exception as error:
        lines.append(f"crashed {error!r}")
    Path(path).write_text("\n".join(lines), encoding="utf-8")


def main():
    if sys.argv[1:2] == ["--self-test"]:
        return self_test(sys.argv[2])
    if sys.platform == "win32":  # sharp text on high-resolution screens
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            pass
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
