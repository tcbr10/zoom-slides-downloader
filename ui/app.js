"use strict";

/* The page keeps the list; Python (app.py) downloads and reports what happened.
   A status is "ready" until the item is started, and after that whatever the engine reports. */

const $ = (id) => document.getElementById(id);
const items = new Map();
let settings = {};
let nextId = Date.now(); // not repeated even if the page is loaded again
let api;

const RUNNING = ["waiting", "active", "pausing", "cancelling"];
const FINISHED = ["downloaded", "skipped", "failed", "cancelled"];
const BUTTONS = {
  ready: ["remove"],
  waiting: ["pause", "cancel"], active: ["pause", "cancel"], pausing: ["pause", "cancel"], cancelling: ["pause", "cancel"],
  paused: ["resume", "cancel"],
  downloaded: ["open", "show"], skipped: ["open", "again"],
  failed: ["retry", "remove"], cancelled: ["retry", "remove"],
};
const LABELS = {
  remove: "הסרה", pause: "השהיה", resume: "המשך", cancel: "ביטול", open: "פתיחה",
  show: "הצגה בתיקייה", again: "הורדה חוזרת", retry: "ניסיון חוזר",
};
const KINDS = { zoom: "הקלטה", slides: "מצגת" };
const VIEWS = { view: "מצלמה", share: "מסך", view_with_share: "מצלמה ומסך", pptx: "PowerPoint", pdf: "PDF" };
const VIDEO_CHOICE = { combined: "מצלמה ומסך יחד", camera: "מצלמה בלבד", screen: "מסך בלבד", all: "כל התצוגות בנפרד" };
const SLIDES_CHOICE = { pptx: "PowerPoint", pdf: "PDF", both: "PowerPoint ו-PDF" };
const BROWSERS = { chrome: "Chrome", brave: "Brave", firefox: "Firefox" };
const PASSCODE_ERRORS = ["passcode", "wrong_passcode"];
const ERRORS = {
  zoom_link: "זה לא קישור להקלטת זום.",
  slides_link: "זה לא קישור רגיל למצגת גוגל.",
  passcode: "ההקלטה מוגנת. מלאו את קוד הגישה ונסו שוב.",
  wrong_passcode: "קוד הגישה לא התקבל. בדקו אותו ונסו שוב.",
  no_access: "אין הרשאה למצגת, או שהבעלים חסם הורדה.",
  sign_in: "המצגת פרטית. בחרו בהגדרות איך להתחבר ונסו שוב.",
  not_found: "המצגת לא נמצאה. ייתכן שנמחקה או שהקישור שגוי.",
  cookies: "לא הצלחנו לקרוא את ההתחברות מהדפדפן. בדקו את הבחירה בהגדרות.",
  no_ytdlp: "רכיב ההורדה של זום חסר בתוכנה.",
  network: "החיבור נקטע. בדקו את האינטרנט ונסו שוב.",
  zoom_page: "זום לא הציג את ההקלטה. ייתכן שפג תוקפה, שנמחקה או שצריך להתחבר.",
  zoom: "זום החזיר שגיאה:",
  unexpected: "משהו השתבש:",
};

/* --- Texts --- */

const count = (n, one, many) => (n === 1 ? one : `${n} ${many}`);
const ltr = (text) => `\u2066${text}\u2069`; // keeps a number and its English unit together

function sizeText(bytes) {
  if (bytes >= 1e9) return ltr(`${(bytes / 1e9).toFixed(2)} GB`);
  if (bytes >= 1e6) return ltr(`${(bytes / 1e6).toFixed(bytes >= 1e8 ? 0 : 1)} MB`);
  return ltr(`${Math.round(bytes / 1e3)} KB`);
}

function leftText(seconds) {
  if (seconds < 60) return "נותרה פחות מדקה";
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return minutes === 1 ? "נותרה דקה" : `נותרו ${minutes} דקות`;
  const hours = Math.floor(minutes / 60), rest = minutes % 60;
  const text = hours === 1 ? "שעה" : hours === 2 ? "שעתיים" : `${hours} שעות`;
  return `${hours === 1 ? "נותרה" : "נותרו"} ${text}${rest ? ` ו-${rest} דקות` : ""}`;
}

function progressTexts({ done, total, speed, part }) {
  const texts = [];
  if (settings.video === "all" || settings.slides === "both") if (VIEWS[part]) texts.push(VIEWS[part]);
  texts.push(total ? `${sizeText(done)} מתוך ${sizeText(total)}` : sizeText(done));
  if (speed) texts.push(ltr(`${sizeText(speed).slice(1, -1)}/s`));
  if (speed && total) {
    const seconds = (total - done) / speed;
    const end = new Date(Date.now() + seconds * 1000).toLocaleTimeString("he-IL", { hour: "2-digit", minute: "2-digit" });
    texts.push(leftText(seconds), `סיום ב-${ltr(end)}`);
  }
  return texts;
}

function doneTexts(item) {
  const { parts, transcript } = item.result;
  const texts = [item.status === "skipped" ? "כבר נשמרה בתיקייה" : "נשמרה"];
  if (parts.length) texts.push(parts.map(([view, size]) => `${VIEWS[view] || view} ${size ? ltr(size) : ""}`.trim()).join(", "));
  const missing = { camera: "view", screen: "share" }[item.video];
  if (missing && parts.length && !parts.some(([view]) => view === missing)) texts.push(`אין ${VIEWS[missing]} בנפרד, ולכן נשמר מה שיש`);
  if (item.transcript && parts.length) texts.push(transcript ? "עם תמלול" : "אין תמלול להקלטה");
  return texts;
}

function statusTexts(item) {
  switch (item.status) {
    case "ready": return item.kind === "zoom" ? [] : ["מוכנה להורדה"];
    case "waiting": return ["ממתינה לתורה"];
    case "active": return item.progress ? progressTexts(item.progress) : [item.kind === "zoom" ? "מתחברת לזום" : "גוגל מכינה את הקובץ"];
    case "pausing": return ["עוצרת"];
    case "cancelling": return ["מתבטלת"];
    case "paused": return ["מושהית", ...(item.kind === "zoom" && item.progress ? ["תמשיך מאותה נקודה"] : [])];
    case "cancelled": return ["בוטלה"];
    case "failed": {
      const detail = ["zoom", "unexpected"].includes(item.error.code) ? ` ${ltr(item.error.detail)}` : "";
      return [ERRORS[item.error.code] + detail];
    }
    default: return doneTexts(item);
  }
}

/* --- The list --- */

function addItems(found) {
  let added = 0, repeated = 0;
  for (const { kind, url, passcode } of found) {
    const existing = [...items.values()].find((item) => item.url === url);
    if (existing) {
      if (passcode && !existing.passcode) setPasscode(existing, passcode);
      repeated++;
      continue;
    }
    const number = 1 + Math.max(0, ...[...items.values()].filter((item) => item.kind === kind).map((item) => item.number));
    const item = { id: String(nextId++), kind, url, passcode, number, status: "ready" };
    items.set(item.id, item);
    createRow(item);
    added++;
  }
  return { added, repeated };
}

function createRow(item) {
  const row = $("item").content.firstElementChild.cloneNode(true);
  item.row = row;
  item.name = `${KINDS[item.kind]} ${item.number}`;
  row.dataset.id = item.id;
  const frame = row.querySelector(".frame");
  frame.dataset.kind = item.kind;
  frame.setAttribute("aria-label", item.name);
  const input = row.querySelector("input");
  input.id = `code-${item.id}`;
  input.value = item.passcode;
  input.addEventListener("input", () => { item.passcode = input.value.trim(); });
  input.addEventListener("keydown", (event) => { if (event.key === "Enter") item.status === "failed" ? act(item, "retry") : $("start").focus(); });
  const label = row.querySelector(".code label");
  label.htmlFor = input.id;
  input.setAttribute("aria-label", `קוד גישה, ${item.name}`);
  $("items").append(row);
  updateRow(item);
}

function setPasscode(item, passcode) {
  item.passcode = passcode;
  item.row.querySelector("input").value = passcode;
}

function updateRow(item) {
  const { row, status, progress } = item;
  const changed = row.dataset.status !== status;
  row.dataset.status = status;

  const title = row.querySelector(".title");
  title.title = item.url;
  title.querySelector(".name").textContent = item.title || item.name;
  title.querySelector(".url").textContent = item.title ? "" : item.url.replace(/^https?:\/\//, "");

  const askCode = item.kind === "zoom" && (status === "ready" || (status === "failed" && PASSCODE_ERRORS.includes(item.error.code)));
  row.querySelector(".code").hidden = !askCode;
  row.querySelector(".code label").textContent = status === "failed" ? "קוד גישה" : "קוד גישה, אם יש";
  row.querySelector(".status").replaceChildren(...statusTexts(item).map((text) => Object.assign(document.createElement("span"), { textContent: text })));

  // The frame: percent while downloading, and otherwise what the item is or how it ended
  const frame = row.querySelector(".frame");
  const complete = status === "downloaded" || status === "skipped";
  const moving = ["active", "pausing", "paused"].includes(status) && progress && progress.total;
  const part = complete ? 1 : moving ? Math.min(progress.done / progress.total, 1) : 0;
  const face = moving ? `${Math.floor(part * 100)}%` : `#i-${complete ? "done" : status === "failed" ? "failed" : item.kind}`;
  if (frame.dataset.face !== face) {
    frame.dataset.face = face;
    for (const layer of [frame.querySelector(".base"), frame.querySelector(".fill > span")]) {
      if (moving) layer.textContent = face;
      else layer.innerHTML = `<svg aria-hidden="true"><use href="${face}"/></svg>`;
    }
  }
  frame.style.setProperty("--part", part);
  if (moving || complete) frame.setAttribute("aria-valuenow", Math.floor(part * 100));
  else frame.removeAttribute("aria-valuenow");
  row.dataset.waiting = status === "active" && !moving;

  if (changed) updateButtons(item);
}

function updateButtons(item) {
  const box = item.row.querySelector(".actions");
  const hadFocus = box.contains(document.activeElement);
  const stopping = item.status === "pausing" || item.status === "cancelling";
  box.replaceChildren(...BUTTONS[item.status].map((action) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "button";
    button.dataset.action = action;
    button.textContent = action === "retry" && item.status === "cancelled" ? "הורדה" : LABELS[action];
    button.setAttribute("aria-label", `${button.textContent}, ${item.title || item.name}`);
    button.disabled = item.status === "cancelling" || (stopping && action === "pause");
    return button;
  }));
  if (hadFocus) (box.querySelector("button:not(:disabled)") || $("links")).focus();
}

async function act(item, action) {
  if (action === "remove") {
    const next = item.row.nextElementSibling || item.row.previousElementSibling;
    item.row.remove();
    items.delete(item.id);
    updatePage();
    (next?.querySelector(".actions button") || $("links")).focus();
  } else if (action === "retry" || action === "again") {
    await start([item], action === "again");
  } else if (action === "open") {
    if (!(await api.open_item(item.id))) say("הקובץ כבר לא נמצא בתיקייה.");
  } else if (action === "show") {
    if (!(await api.show_item(item.id))) say("הקובץ כבר לא נמצא בתיקייה.");
  } else {
    await api[action]([item.id]);
  }
}

/* --- Adding links --- */

async function addText(text) {
  if (!text.trim()) return;
  receive(await api.parse(text));
}

function receive({ items: found, unknown }) {
  const { added, repeated } = addItems(found);
  const lines = [];
  if (repeated) lines.push(count(repeated, "קישור אחד כבר היה ברשימה.", "קישורים כבר היו ברשימה."));
  if (unknown.length) lines.push(count(unknown.length, "קישור אחד לא נוסף, כי הוא לא הקלטת זום או מצגת גוגל:", "קישורים לא נוספו, כי הם לא הקלטות זום או מצגות גוגל:"));
  if (!found.length && !unknown.length) lines.push("לא נמצאו קישורים להוספה. העתיקו קישור להקלטה או למצגת ונסו שוב.");
  notice(lines.join(" "), unknown);
  if (added) say(count(added, "נוסף פריט אחד לרשימה", "פריטים נוספו לרשימה"));
  if (added) $("items").lastElementChild.scrollIntoView({ block: "nearest" });
  updatePage();
}

function notice(text, links = []) {
  $("notice").hidden = !text;
  $("notice").querySelector("p").textContent = text;
  $("notice").querySelector("ul").replaceChildren(...links.map((link) => Object.assign(document.createElement("li"), { textContent: link })));
}

/* --- Downloading --- */

async function start(list, again = false) {
  notice("");
  for (const item of list) Object.assign(item, { video: settings.video, transcript: settings.transcript });
  const problem = await api.start(list.map(({ id, kind, number, url, passcode }) => ({ id, kind, number, url, passcode, again })));
  if (problem) return notice(`אי אפשר לשמור בתיקייה שנבחרה. בחרו תיקייה אחרת ונסו שוב. ${ltr(problem)}`);
  await poll();
}

let polling = 0;
async function poll() {
  clearTimeout(polling);
  for (const [id, state, value] of await api.poll()) {
    const item = items.get(id);
    if (!item) continue;
    if (state === "progress") item.progress = value;
    else {
      item.status = state;
      if (state === "waiting" && item.kind === "slides") item.progress = null; // a presentation starts over
      if (state === "failed") {
        item.error = value;
        item.progress = null;
        say(`${item.name} נכשלה. ${ERRORS[value.code]}`);
      }
      if (state === "cancelled") item.progress = null;
      if (state === "downloaded" || state === "skipped") {
        item.result = value;
        item.title = value.title || item.title;
        say(`${item.title || item.name} נשמרה`);
      }
    }
    updateRow(item);
  }
  updatePage();
  if (having(...RUNNING, "paused").length) polling = setTimeout(poll, 250);
}

/* --- The whole page --- */

const having = (...states) => [...items.values()].filter((item) => states.includes(item.status));

function updatePage() {
  const empty = !items.size;
  document.body.dataset.empty = empty;
  $("links-label").textContent = empty ? "הדביקו קישורים להקלטות זום ולמצגות גוגל" : "הוספת קישורים";
  const ready = having("ready"), running = having(...RUNNING), paused = having("paused"), finished = having(...FINISHED);
  $("count").textContent = count(items.size, "פריט אחד", "פריטים");
  $("clear").hidden = !clearable().length;
  $("clear").textContent = running.length || paused.length ? "הסרת מה שהסתיים" : "ניקוי הרשימה";

  const several = running.length + paused.length > 1;
  $("start").textContent = ready.length === 1 ? "הורדת פריט אחד" : `הורדת ${ready.length} פריטים`;
  $("pause-all").textContent = running.length ? "השהיית הכול" : "המשך הכול";
  const focused = document.activeElement;
  $("start").hidden = !ready.length;
  $("pause-all").hidden = $("cancel-all").hidden = !several;
  if (focused.hidden) (several ? $("pause-all") : $("links")).focus(); // the button that was pressed is gone

  const texts = [];
  if (running.length || paused.length || finished.length) {
    const total = running.length + paused.length + finished.length;
    const saved = having("downloaded", "skipped").length, failed = having("failed").length;
    if (running.length || paused.length) texts.push(`הסתיימו ${finished.length} מתוך ${total}`);
    else if (!failed && saved) texts.push(saved === 1 ? "הפריט נשמר" : `כל ${saved} הפריטים נשמרו`);
    else if (saved) texts.push(count(saved, "נשמר פריט אחד", "פריטים נשמרו"));
    if (failed) texts.push(count(failed, "פריט אחד נכשל", "פריטים נכשלו"));
    const speed = having("active").reduce((sum, item) => sum + (item.progress?.speed || 0), 0);
    if (speed) texts.push(`מהירות כוללת ${ltr(`${sizeText(speed).slice(1, -1)}/s`)}`);
  }
  $("summary").replaceChildren(...texts.map((text) => Object.assign(document.createElement("span"), { textContent: text })));
}

// While downloading, only what is finished; otherwise everything
const clearable = () => having(...FINISHED, ...(having(...RUNNING, "paused").length ? [] : ["ready"]));

function say(text) { // for screen readers
  const line = document.createElement("p");
  line.textContent = text;
  $("live").append(line);
  setTimeout(() => line.remove(), 4000);
}

function ask(title, text, no, yes) {
  const dialog = $("confirm");
  $("confirm-title").textContent = title;
  $("confirm-text").textContent = text;
  dialog.querySelector("[value=no]").textContent = no;
  dialog.querySelector("[value=yes]").textContent = yes;
  dialog.returnValue = "";
  dialog.showModal();
  return new Promise((resolve) => dialog.addEventListener("close", () => resolve(dialog.returnValue === "yes"), { once: true }));
}

window.confirmQuit = async () => { // called by Python when the window is closed during a download
  if ($("confirm").open) return;
  if (await ask("לסגור באמצע ההורדה?", "ההורדות ייעצרו. הקלטה שלא הסתיימה תמשיך מאותה נקודה אם תוסיפו אותה שוב באותו מקום ברשימה.", "להמשיך להוריד", "לסגור")) api.quit();
};

/* --- Settings --- */

function showSettings() {
  document.documentElement.dataset.text = settings.text;
  const dark = settings.theme === "dark" || (settings.theme === "system" && matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  for (const input of $("settings").querySelectorAll("input")) {
    if (input.type === "checkbox") input.checked = settings[input.name];
    else input.checked = String(settings[input.name]) === input.value;
  }
  $("login").value = settings.login;
  $("login-hint").textContent = settings.login === "cookies" ? `הקובץ שנבחר: ${ltr(settings.cookies)}`
    : settings.login ? `התחברו לזום או לגוגל ב-${BROWSERS[settings.login]}, והתוכנה תשתמש בהתחברות הזאת.`
    : "רוב הקישורים נפתחים בלי התחברות.";
  $("folder").textContent = settings.folder.split(/[\\/]/).slice(-2).join(" / ");
  $("folder").title = settings.folder;
  $("choices").textContent = `הקלטות: ${VIDEO_CHOICE[settings.video]}${settings.transcript ? " ותמלול" : ""}, מצגות: ${SLIDES_CHOICE[settings.slides]}`;
}

async function changeSettings(changes) {
  settings = await api.save({ ...settings, ...changes });
  showSettings();
}

async function changed({ target }) {
  if (target.name === "login" && target.value === "cookies") {
    const path = await api.pick_cookies();
    await changeSettings(path ? { login: "cookies", cookies: path } : {});
  } else {
    await changeSettings({ [target.name]: target.type === "checkbox" ? target.checked : target.name === "parallel" ? Number(target.value) : target.value });
  }
}

/* --- Events --- */

async function begin() {
  api = window.pywebview.api;
  const state = await api.state();
  settings = state.settings;
  $("login").replaceChildren(...[["", "ללא התחברות"], ...state.browsers.map((name) => [name, `לפי ההתחברות ב-${BROWSERS[name]}`]), ["cookies", "מקובץ cookies.txt"]]
    .map(([value, text]) => new Option(text, value)));
  showSettings();
  updatePage();
  $("links").focus();

  const links = $("links");
  const isField = (element) => element.matches?.("input[type=text], textarea");
  document.addEventListener("paste", (event) => { // anywhere, except inside a passcode field
    if (isField(event.target) && event.target !== links) return;
    if ($("settings").open || $("confirm").open) return;
    event.preventDefault();
    addText(event.clipboardData.getData("text"));
  });
  links.addEventListener("input", () => { $("paste").textContent = links.value.trim() ? "הוספה" : "הדבקה"; });
  links.addEventListener("keydown", (event) => { if (event.key === "Enter" && !event.shiftKey) { event.preventDefault(); $("paste").click(); } });
  $("paste").addEventListener("click", async () => {
    if (links.value.trim()) await addText(links.value);
    else receive(await api.paste());
    links.value = "";
    $("paste").textContent = "הדבקה";
  });
  $("open-list").addEventListener("click", async () => { const result = await api.open_list(); if (result) receive(result); });
  document.addEventListener("dragover", (event) => { event.preventDefault(); document.body.classList.add("dropping"); });
  document.addEventListener("dragleave", (event) => { if (!event.relatedTarget) document.body.classList.remove("dropping"); });
  document.addEventListener("drop", async (event) => {
    event.preventDefault();
    document.body.classList.remove("dropping");
    const files = [...event.dataTransfer.files];
    const texts = files.length ? await Promise.all(files.map((file) => file.text())) : [event.dataTransfer.getData("text")];
    addText(texts.join("\n"));
  });
  $("close-notice").addEventListener("click", () => { notice(""); links.focus(); });

  $("items").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-action]");
    if (button) act(items.get(button.closest(".item").dataset.id), button.dataset.action);
  });
  $("clear").addEventListener("click", () => {
    for (const item of clearable()) { item.row.remove(); items.delete(item.id); }
    notice("");
    updatePage();
    links.focus();
  });
  $("start").addEventListener("click", () => start(having("ready")));
  $("pause-all").addEventListener("click", () => {
    const running = having(...RUNNING);
    if (running.length) api.pause(running.map((item) => item.id));
    else api.resume(having("paused").map((item) => item.id));
  });
  $("cancel-all").addEventListener("click", async () => {
    const list = having(...RUNNING, "paused");
    if (await ask(`לבטל ${list.length} הורדות?`, "מה שירד עד עכשיו מהן יימחק. קבצים שכבר נשמרו יישארו.", "לא לבטל", "לבטל את כולן")) api.cancel(having(...RUNNING, "paused").map((item) => item.id));
  });

  $("pick-folder").addEventListener("click", async () => { const folder = await api.pick_folder(); if (folder) changeSettings({ folder }); });
  $("open-folder").addEventListener("click", () => api.open_folder());
  for (const id of ["open-settings", "change-choices"]) $(id).addEventListener("click", () => $("settings").showModal());
  $("settings").addEventListener("change", changed);
  $("settings").addEventListener("click", (event) => { if (event.target === $("settings")) $("settings").close(); }); // outside the panel
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", showSettings);
  if (screen.availWidth < 1040 || screen.availHeight < 820) api.fill_screen();
  document.body.dataset.ready = "true";
}

if (window.pywebview?.api?.state) begin();
else window.addEventListener("pywebviewready", begin);
