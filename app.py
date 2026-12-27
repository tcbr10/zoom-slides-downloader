"""Hebrew window for downloading Zoom recordings and Google Slides decks."""
from __future__ import annotations

import os
import queue
import subprocess
import sys
import tempfile
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, font, messagebox, ttk

import download

if sys.stdout is None:  # a windowed EXE has no console, and libraries may still print
    sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")

TITLE = "הורדת הקלטות זום ומצגות גוגל"
FORMATS = {"PowerPoint": ["pptx"], "PDF": ["pdf"], "שניהם": ["pptx", "pdf"]}
MAC = sys.platform == "darwin"
NO_LOGIN, COOKIES = "ללא התחברות", "קובץ cookies.txt"
# On Windows, Chrome and the browsers based on it do not let other programs read the sign-in.
BROWSERS = {f"התחברות מהדפדפן {name}": name.lower() for name in (["Chrome", "Brave", "Firefox"] if MAC else ["Firefox"])}
# Copy and paste keys by their position, which does not depend on the keyboard language.
KEYS = ({9: "<<Paste>>", 8: "<<Copy>>", 7: "<<Cut>>", 0: "<<SelectAll>>"} if MAC else
        {86: "<<Paste>>", 67: "<<Copy>>", 88: "<<Cut>>", 65: "<<SelectAll>>"})
STATES = {"waiting": "ממתין", "started": "מתחיל", "downloaded": "ירד", "skipped": "כבר קיים",
          "failed": "נכשל", "stopped": "נעצר"}
REASONS = {
    "zoom_link": "זה לא קישור להקלטת זום",
    "slides_link": "זה לא קישור רגיל למצגת גוגל",
    "passcode": "חסר קוד גישה, יש לכתוב אותו אחרי הקישור עם קו מפריד",
    "no_access": "אין הרשאה למצגת, או שהבעלים חסם הורדה",
    "sign_in": "צריך להתחבר לחשבון גוגל, או שאין הרשאה למצגת",
    "not_found": "המצגת לא נמצאה",
    "cookies": "לא הצלחתי לקרוא את ההתחברות: {detail}",
    "no_ytdlp": "הרכיב yt-dlp חסר",
    "network": "שגיאת רשת: {detail}",
    "zoom_page": "זום לא הציג את ההקלטה: ייתכן שהקישור שגוי, שההקלטה נמחקה או שצריך להתחבר",
    "zoom": "שגיאה מזום: {detail}",
    "unexpected": "שגיאה לא צפויה: {detail}",
}


def rtl(text: str) -> str:
    """Mark text as right-to-left, so mixed Hebrew and English keeps its order."""
    return f"\u202b{text}\u202c"


class SilentLogger:
    """Keeps yt-dlp quiet: the window shows the progress and the errors."""

    def debug(self, message): pass
    info = warning = error = debug


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.events: queue.Queue = queue.Queue()
        self.stop = threading.Event()
        self.running = False
        self.jobs: list[download.Job] = []
        self.details: dict[str, str] = {}

        root.title(TITLE)
        # Sizes are in pixels, so on a high-resolution screen they grow with the text.
        scale = max(1.0, root.winfo_fpixels("1i") / 96) if sys.platform == "win32" else 1.0
        px = lambda size: round(size * scale)
        height = min(px(740), root.winfo_screenheight() - px(110))  # room for the taskbar
        left = max(0, (root.winfo_screenwidth() - px(900)) // 2)
        root.geometry(f"{px(900)}x{height}+{left}+{px(10)}")
        root.minsize(px(720), min(px(620), height))
        ttk.Style(root).configure("Treeview", rowheight=px(24))
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.bind_all("<Command-KeyPress>" if MAC else "<Control-KeyPress>", self.hebrew_shortcut)

        page = ttk.Frame(root, padding=px(16))
        page.pack(fill="both", expand=True)
        page.columnconfigure(0, weight=1)
        page.rowconfigure(1, weight=2)
        page.rowconfigure(3, weight=2)
        page.rowconfigure(7, weight=3)

        self.zoom = self.link_box(page, 0, "קישורי הקלטות זום",
                                  "קישור אחד בכל שורה, ואם יש קוד גישה: קישור | קוד")
        self.slides = self.link_box(page, 2, "קישורי מצגות גוגל", "קישור אחד בכל שורה")

        options = ttk.Frame(page)
        options.grid(row=4, column=0, sticky="ew", pady=(12, 0))
        options.columnconfigure(0, weight=1)
        self.format = tk.StringVar(value="PowerPoint")
        self.login = tk.StringVar(value=NO_LOGIN)
        self.cookies = ""
        self.option(options, 5, "סוג קובץ למצגות", self.format, list(FORMATS), 12)
        login = self.option(options, 2, "קישורים פרטיים", self.login, [NO_LOGIN, *BROWSERS, COOKIES], 26)
        login.bind("<<ComboboxSelected>>", self.login_changed)

        folder = ttk.Frame(page)
        folder.grid(row=5, column=0, sticky="ew", pady=(10, 0))
        folder.columnconfigure(1, weight=1)
        self.out = tk.StringVar(value=str(Path.home() / "Downloads" / "Zoom and Slides"))
        ttk.Button(folder, text="בחירת תיקייה", command=self.choose_folder).grid(row=0, column=0)
        ttk.Entry(folder, textvariable=self.out).grid(row=0, column=1, sticky="ew", padx=8)
        ttk.Label(folder, text="שמירה בתיקייה").grid(row=0, column=2)

        buttons = ttk.Frame(page)
        buttons.grid(row=6, column=0, sticky="ew", pady=12)
        buttons.columnconfigure(1, weight=1)
        ttk.Button(buttons, text="פתיחת התיקייה", command=self.open_folder).grid(row=0, column=0)
        self.summary = ttk.Label(buttons, anchor="e")
        self.summary.grid(row=0, column=1, sticky="ew", padx=12)
        self.stop_button = ttk.Button(buttons, text="עצירה", command=self.request_stop, state="disabled")
        self.stop_button.grid(row=0, column=2, padx=(0, 8))
        self.start_button = ttk.Button(buttons, text="התחלת הורדה", command=self.start)
        self.start_button.grid(row=0, column=3, ipadx=12)

        table = ttk.Frame(page)
        table.grid(row=7, column=0, sticky="nsew")
        table.columnconfigure(1, weight=1)
        table.rowconfigure(0, weight=1)
        self.table = ttk.Treeview(table, columns=("detail", "state", "item"), show="headings", height=6)
        for name, text, width, stretch in (("detail", "פרטים", 520, True), ("state", "מצב", 110, False),
                                           ("item", "פריט", 150, False)):
            self.table.heading(name, text=text, anchor="e")
            self.table.column(name, width=px(width), minwidth=px(80), stretch=stretch, anchor="e")
        self.table.tag_configure("downloaded", foreground="#1a7f37")
        self.table.tag_configure("failed", foreground="#c0262d")
        self.table.grid(row=0, column=1, sticky="nsew")
        bar = ttk.Scrollbar(table, command=self.table.yview)
        bar.grid(row=0, column=0, sticky="ns")
        self.table.configure(yscrollcommand=bar.set)
        self.table.bind("<<TreeviewSelect>>", self.show_detail)
        # Long error messages are cut in the table, so the selected row is shown in full here.
        self.detail = ttk.Label(page, anchor="e", justify="right", wraplength=px(850))
        self.detail.grid(row=8, column=0, sticky="ew", pady=(8, 0))

    # --- Building blocks

    def link_box(self, page, row, title, hint):
        header = ttk.Frame(page)
        header.grid(row=row, column=0, sticky="ew", pady=(0 if row == 0 else 12, 4))
        header.columnconfigure(1, weight=1)
        size = font.nametofont("TkDefaultFont").actual("size") + 3
        ttk.Label(header, text=title, font=("TkDefaultFont", size, "bold")).grid(row=0, column=2)
        ttk.Label(header, text=hint, foreground="#666666", anchor="e").grid(row=0, column=1, sticky="e", padx=10)
        frame = ttk.Frame(page)
        frame.grid(row=row + 1, column=0, sticky="nsew")
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        box = tk.Text(frame, height=5, wrap="none", undo=True, relief="solid", borderwidth=1, padx=6, pady=4)
        box.grid(row=0, column=0, sticky="nsew")
        bar = ttk.Scrollbar(frame, command=box.yview)
        bar.grid(row=0, column=1, sticky="ns")
        box.configure(yscrollcommand=bar.set)
        for click in ("<Button-2>", "<Button-3>", "<Control-Button-1>") if MAC else ("<Button-3>",):
            box.bind(click, self.context_menu)
        ttk.Button(header, text="טעינה מקובץ", command=lambda: self.load_file(box)).grid(row=0, column=0)
        return box

    def option(self, parent, column, label, variable, values, width):
        ttk.Label(parent, text=label).grid(row=0, column=column + 1, padx=(8, 0))
        combo = ttk.Combobox(parent, textvariable=variable, values=values, state="readonly", width=width,
                             justify="right")
        combo.grid(row=0, column=column, padx=(24, 0))
        return combo

    def hebrew_shortcut(self, event):
        """Tk ignores Ctrl/Cmd+V/C/X/A while the keyboard is in Hebrew; handle them by key position."""
        if event.keysym.lower() in ("v", "c", "x", "a"):
            return
        action = KEYS.get(event.keycode >> 24 if MAC else event.keycode)  # on a Mac the key is in the top byte
        if action:
            event.widget.event_generate(action)

    def context_menu(self, event):
        menu = tk.Menu(self.root, tearoff=False)
        for text, action in (("הדבקה", "<<Paste>>"), ("העתקה", "<<Copy>>"), ("גזירה", "<<Cut>>")):
            menu.add_command(label=text, command=lambda a=action: event.widget.event_generate(a))
        event.widget.focus_set()
        menu.tk_popup(event.x_root, event.y_root)

    # --- Choices

    def load_file(self, box):
        path = filedialog.askopenfilename(title="בחירת קובץ קישורים", filetypes=[("Text", "*.txt"), ("*", "*.*")])
        if path:
            text = Path(path).read_text(encoding="utf-8-sig", errors="replace")
            box.delete("1.0", "end")
            box.insert("1.0", text)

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
        jobs = download.build_jobs(download.parse_links(self.zoom.get("1.0", "end")),
                                   download.parse_links(self.slides.get("1.0", "end")),
                                   FORMATS[self.format.get()])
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

        self.jobs = jobs
        self.details.clear()
        self.detail.configure(text="")
        self.table.delete(*self.table.get_children())
        for index, job in enumerate(jobs):
            name = f"זום {job.number}" if job.kind == "zoom" else f"מצגת {job.number} {job.format.upper()}"
            self.table.insert("", "end", iid=str(index), values=(job.url, STATES["waiting"], rtl(name)))
        self.finished = 0
        self.set_running(True)
        self.summary.configure(text=rtl(f"הושלמו 0 מתוך {len(jobs)}"))
        self.stop.clear()
        threading.Thread(target=self.work, args=(jobs, out, auth), daemon=True).start()
        self.root.after(100, self.poll)

    def work(self, jobs, out, auth):
        """Runs in the background; talks to the window only through the queue."""
        counts = download.run_jobs(jobs, out, auth, lambda *event: self.events.put(event), self.stop, SilentLogger())
        self.events.put((None, "done", counts))

    def poll(self):
        try:
            while True:
                index, state, value = self.events.get_nowait()
                if state == "done":
                    self.finish(value)
                    return
                self.update_row(str(index), state, value)
        except queue.Empty:
            self.root.after(100, self.poll)

    def update_row(self, row, state, value):
        if state == "progress":
            done, total = value
            text = f"{min(done / total, 1):.0%}" if total else f"{done / 1e6:.1f} MB"
            self.table.set(row, "state", text)
            return
        self.table.set(row, "state", STATES[state])
        if state == "started":
            self.table.see(row)
            return
        self.table.item(row, tags=(state,))
        if state == "failed":
            self.details[row] = rtl(REASONS[value.code].format(detail=value.detail))
        elif value:
            self.details[row] = rtl(value)
        if row in self.details:
            self.table.set(row, "detail", self.details[row].replace("\n", " "))
        self.finished += 1
        self.summary.configure(text=rtl(f"הושלמו {self.finished} מתוך {len(self.jobs)}"))
        self.show_detail()

    def finish(self, counts):
        self.set_running(False)
        text = f"ירדו {counts['downloaded']}, כבר קיימים {counts['skipped']}, נכשלו {counts['failed']}"
        if counts["stopped"]:
            text += f", נעצרו {counts['stopped']}"
        self.summary.configure(text=rtl(text))

    def show_detail(self, _event=None):
        selected = self.table.selection()
        if selected:
            row = selected[0]
            self.detail.configure(text=f"{self.details.get(row, '')}\n{self.jobs[int(row)].url}".strip())

    def set_running(self, running):
        self.running = running
        self.start_button.configure(state="disabled" if running else "normal")
        self.stop_button.configure(state="normal" if running else "disabled")

    def request_stop(self):
        self.stop.set()
        self.stop_button.configure(state="disabled")
        self.summary.configure(text="עוצר את ההורדה")

    def close(self):
        if self.running and not messagebox.askokcancel(TITLE, "ההורדה עוד לא הסתיימה, לסגור בכל זאת"):
            return
        self.stop.set()
        self.root.destroy()


def self_test(path: str):
    """Used by the build: check that the packed EXE reaches both services. Both links are fake."""
    lines = []
    try:
        lines.append(f"yt-dlp {download.load_ytdlp().version.__version__}")
        jobs = download.build_jobs([("https://zoom.us/rec/share/invalid-self-test", "")],
                                   [("https://docs.google.com/presentation/d/invalid-self-test/edit", "")], ["pptx"])
        with tempfile.TemporaryDirectory() as folder:
            download.run_jobs(jobs, Path(folder), {}, lambda i, state, value: lines.append(
                f"{jobs[i].kind} {state} {getattr(value, 'code', '')} {value or ''}"), logger=SilentLogger())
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
