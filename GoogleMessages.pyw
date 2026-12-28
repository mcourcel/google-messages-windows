"""Google Messages for Windows.

Reads and sends the text messages on your Android phone, the same way Google Messages for Web
does, in a plain window that works well with JAWS.  gmessages-daemon.exe (the same engine as the
BTSpeak app, built for Windows) keeps the connection to the phone open; this program is the window,
and it speaks new messages through the screen reader.
"""

import ctypes
import datetime
import http.client
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import winreg
import winsound
from pathlib import Path

import wx
import wx.adv

import attachments
import tolk

APP_NAME = "Google Messages"
VERSION = "1.7.1"        # the same as the GitHub release, whose tag is this with a v in front
REPO = "mcourcel/google-messages-windows"
NEW_CONTACT_URL = "https://contacts.google.com/new"
WEB_PAGE = f"https://github.com/{REPO}"
DOWNLOAD_URL = f"{WEB_PAGE}/releases/latest/download/GoogleMessages-windows.zip"
FROZEN = getattr(sys, "frozen", False)
# when built with PyInstaller, the engine, sounds and help sit beside GoogleMessages.exe
HERE = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent
DAEMON_EXE = HERE / "gmessages-daemon.exe"
DATA_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "GoogleMessages"
TOKEN_PATH = DATA_DIR / "api-token"
APP_SETTINGS_PATH = DATA_DIR / "app-settings.json"
DAEMON_LOG = DATA_DIR / "daemon.log"
API_ADDR = "127.0.0.1:8767"
QR_ADDR = "127.0.0.1:8768"
API = "http://" + API_ADDR
SIGNIN_PORT = 9333
SIGNIN_WAITING = "waiting for Google sign-in"
SIGNIN_URL = ("https://accounts.google.com/ServiceLogin"
              "?continue=https%3A%2F%2Fmessages.google.com%2Fweb%2Fconversations")
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "GoogleMessagesForWindows"
HOTKEY_TEXT = "Control Alt Shift M"
PAGE = 30          # messages fetched at a time
MAX_MESSAGES = 200
TRANSFER_TIMEOUT = 660   # seconds, for sending and fetching files; the engine gives up a little sooner

# receive_sound / send_sound: a .wav chosen in Settings; empty means sounds\receive.wav or sounds\send.wav
APP_SETTINGS_DEFAULTS = {"date_after": False, "keep_in_tray": True, "receive_sound": "", "send_sound": "",
                         "save_folder": ""}


def load_app_settings():
    settings = dict(APP_SETTINGS_DEFAULTS)
    try:
        settings.update(json.loads(APP_SETTINGS_PATH.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    return settings


def save_app_settings(settings):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = APP_SETTINGS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(settings), encoding="utf-8")
    os.replace(tmp, APP_SETTINGS_PATH)


app_settings = load_app_settings()


# ------------------------------------------------------------------ talking to the daemon

class ApiError(Exception):
    pass


def http_request(addr, method, path, body=None, headers=None, timeout=60):
    """One request to a local server; returns (status, body bytes)."""
    return http_response(addr, method, path, body, headers, timeout)[:2]


def http_response(addr, method, path, body=None, headers=None, timeout=60):
    """One request to a local server; returns (status, body bytes, reply headers).

    Uses http.client rather than urllib on purpose: urllib always sends "Connection: close", and
    some antivirus web filters (ESET was seen doing it) then reset about half of all connections
    to 127.0.0.1 with WinError 10054.  Leaving the connection open and closing it ourselves
    after reading the reply avoids that.  A GET that is reset anyway is tried once more.
    """
    host, port = addr.rsplit(":", 1)
    for attempt in (1, 2):
        conn = http.client.HTTPConnection(host, int(port), timeout=timeout)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, resp.read(), resp.headers
        except (ConnectionResetError, ConnectionAbortedError, http.client.RemoteDisconnected):
            if method != "GET" or attempt == 2:
                raise
        finally:
            conn.close()


def call(method, path, body=None, timeout=60):
    return json.loads(call_raw(method, path, body, timeout)[0] or b"null")


def call_raw(method, path, body=None, timeout=60):
    """The reply's bytes and headers; raises ApiError when the engine reports a problem."""
    # read on every request, because the password changes whenever the daemon restarts
    try:
        headers = {"X-Api-Token": TOKEN_PATH.read_text().strip()}
    except OSError:
        raise ApiError("The Google Messages engine is not running.") from None
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    try:
        status, raw, reply_headers = http_response(API_ADDR, method, path, data, headers, timeout)
    except (OSError, http.client.HTTPException) as e:
        raise ApiError("The Google Messages engine is not responding (" + str(e) + ").") from None
    if status >= 400:
        try:
            msg = json.loads(raw).get("error", f"HTTP error {status}")
        except Exception:
            msg = f"HTTP error {status}"
        raise ApiError(msg)
    return raw, reply_headers


def get(path, timeout=60, **params):
    if params:
        path += "?" + urllib.parse.urlencode(params)
    return call("GET", path, timeout=timeout)


def post(path, body=None, timeout=60):
    return call("POST", path, body or {}, timeout)


def download_attachment(message_id, part):
    """(bytes, preview); preview is True when the phone only had a small version to give."""
    query = urllib.parse.urlencode({"message": message_id, "part": part})
    raw, headers = call_raw("GET", "/attachment?" + query, timeout=TRANSFER_TIMEOUT)
    return raw, headers.get("X-Attachment-Preview") == "1"


def send_message(conv, text, files, progress=lambda text: None, sent=lambda path: None):
    """Send text and files. Each file is a message of its own. In a text (SMS or MMS) conversation the
    text goes along with the first file; chat (RCS) messages can't hold both, so there it follows."""
    text = text if text.strip() else ""
    together = conv.get("type") != "RCS"
    done = 0
    try:
        for i, path in enumerate(files):
            progress("Sending file" if len(files) == 1 else f"Sending file {i + 1} of {len(files)}")
            body = {"conversation": conv["id"], "file": path}
            if together and text:
                body["text"] = text
            post("/send", body, timeout=TRANSFER_TIMEOUT)
            if together:
                text = ""
            done += 1
            sent(path)
        if text:
            post("/send", {"conversation": conv["id"], "text": text})
    except ApiError as e:
        if done:
            what = "The file did go, but not the text." if len(files) == 1 else f"Only {done} of {len(files)} files went."
            if done == len(files) > 1:
                what = "The files did go, but not the text."
            raise ApiError(f"{what} {e}") from None
        raise


class Daemon:
    """Starts gmessages-daemon.exe if it isn't already running, and stops it again on exit."""

    def __init__(self):
        self.proc = None
        self.log = None

    def running(self):
        try:
            get("/status", timeout=5)
            return True
        except ApiError:
            return False

    def start(self):
        if self.running():
            return
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        try:
            TOKEN_PATH.unlink()  # a stale password from a previous run would look like a live engine
        except OSError:
            pass
        self.log = open(DAEMON_LOG, "ab")
        self.proc = subprocess.Popen(
            [str(DAEMON_EXE), "-listen", API_ADDR, "-qr-listen", QR_ADDR, "-data", str(DATA_DIR)],
            stdin=subprocess.DEVNULL, stdout=self.log, stderr=self.log,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        for _ in range(40):
            if self.proc.poll() is not None:
                raise ApiError(f"The Google Messages engine stopped at once. See {DAEMON_LOG}")
            if self.running():
                return
            time.sleep(0.25)
        raise ApiError("The Google Messages engine did not start.")

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        if self.log:
            self.log.close()


# ------------------------------------------------------------------ text helpers

def when(ts):
    if not ts:
        return ""
    t = datetime.datetime.fromtimestamp(ts)
    now = datetime.datetime.now()
    clock = t.strftime("%I:%M %p").lstrip("0")
    if t.date() == now.date():
        return clock
    if t.date() == (now - datetime.timedelta(days=1)).date():
        return "yesterday " + clock
    if (now - t).days < 7:
        return t.strftime("%A ") + clock
    if t.year == now.year:
        return t.strftime("%B ") + str(t.day)
    return t.strftime("%B ") + str(t.day) + t.strftime(", %Y")


def one_line(text, limit=1000):
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit] + "..."


def conv_name(c):
    return c.get("name") or ", ".join(c.get("numbers") or []) or "Unknown"


def conversation_label(c):
    parts = [conv_name(c)]
    if c.get("unread"):
        parts.append("unread")
    if c.get("pinned"):
        parts.append("pinned")
    date_after = app_settings["date_after"]
    if not date_after:
        parts.append(when(c.get("timestamp")))
    snippet = one_line(c.get("snippet"), 150)
    if snippet:
        who = "You" if c.get("snippet_from_me") else ""
        if not who and c.get("is_group") and c.get("snippet_from"):
            who = c["snippet_from"]
        parts.append((who + ": " if who else "") + snippet)
    if date_after:
        parts.append(when(c.get("timestamp")))
    return ", ".join(p for p in parts if p)


def message_label(m):
    text = one_line(m.get("text")) or "(no text)"
    media = ", ".join(m.get("media") or [])
    if media and text.lower() != media.lower():  # a file with no text already has its kind as the text
        text += f" (with {media})"
    stamp = when(m.get("timestamp"))
    if m.get("from_me") and m.get("status", "").startswith("OUTGOING_FAILED"):
        text += " (not sent)"
    if app_settings["date_after"]:
        return f"{m['sender']}: {text}, {stamp}" if stamp else f"{m['sender']}: {text}"
    return f"{m['sender']}, {stamp}: {text}" if stamp else f"{m['sender']}: {text}"


def conversation_details(c, folder):
    people = c.get("participants") or [{"name": "", "number": n} for n in c.get("numbers") or []]
    lines = [conv_name(c), ""]
    if c.get("is_group"):
        lines.append(f"Group conversation with {len(people)} other people:")
    if not people:
        lines.append("Only you")
    for p in people:
        name, number = p.get("name") or "", p.get("number") or ""
        line = f"{name}, {number}" if name and number and name != number else (name or number or "Unknown")
        if p.get("in_contacts") is False:
            line += ", not in your contacts"
        lines.append(line)
    lines.append("")
    lines.append("Type: chat (RCS)" if c.get("type") == "RCS" else "Type: text message (SMS or MMS)")
    if c.get("timestamp"):
        lines.append("Last message: " + when(c["timestamp"]))
    status = ["Archived" if folder == "archive" else "Inbox"]
    if c.get("unread"):
        status.append("unread")
    if c.get("pinned"):
        status.append("pinned")
    if c.get("read_only"):
        status.append("you cannot reply")
    lines.append("Status: " + ", ".join(status))
    return "\n".join(lines)


def people_to_add(c):
    """The people in a conversation who have a phone number but are not in the phone's contacts."""
    people = c.get("participants") or []
    return [p for p in people if p.get("in_contacts") is False and any(ch.isdigit() for ch in p.get("number") or "")]


def version_key(text):
    """1.10 is newer than 1.9, and 1.6.0 is the same as 1.6."""
    parts = [int(p) if p.isdigit() else 0 for p in text.strip().lstrip("vV").split(".")]
    while parts and parts[-1] == 0:
        parts.pop()
    return parts


def latest_release():
    """(version, what's new) of the newest release on GitHub."""
    request = urllib.request.Request(f"https://api.github.com/repos/{REPO}/releases/latest",
                                     headers={"User-Agent": "GoogleMessages-windows",
                                              "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(request, timeout=20) as r:
            release = json.load(r)
        version = release["tag_name"].lstrip("vV")
    except urllib.error.HTTPError as e:
        raise ApiError("GitHub is busy. Try again in an hour." if e.code in (403, 429)
                       else f"GitHub answered with error {e.code}.") from None
    except (OSError, ValueError, KeyError, http.client.HTTPException):
        raise ApiError("Could not reach GitHub. Check your internet connection.") from None
    return version, (release.get("body") or "").replace("**", "").replace("\r", "").strip()


def emoji_name(text):
    """Name emoji, so speech says "hamburger" rather than nothing."""
    names = []
    for ch in text or "":
        if ord(ch) in (0x200D, 0xFE0F, 0xFE0E):
            continue
        names.append(unicodedata.name(ch, ch).lower() if ord(ch) > 0x2000 else ch)
    return " ".join(names)


def pairing_prompt(p):
    if p.get("number"):
        digits = " ".join(p["number"])
        return f"On your phone, choose number {digits}, or the {emoji_name(p.get('emoji'))} emoji."
    if p.get("emoji"):
        return f"On your phone, tap the {emoji_name(p['emoji'])} emoji."
    if p.get("qr_data"):
        return "Waiting for the phone to scan the QR code."
    if p.get("status") == SIGNIN_WAITING:
        return ("Waiting for you to sign in to Google in the browser window. "
                "Press Alt+Tab to get to it. It closes by itself when sign-in is done.")
    return "Pairing: " + (p.get("status") or "in progress")


SOUNDS_DIR = HERE / "sounds"


def sound_path(name, chosen=None):
    """The file for "receive" or "send": the one picked in Settings, else sounds/<name>.wav."""
    if chosen is None:
        chosen = app_settings.get(f"{name}_sound", "")
    return Path(chosen) if chosen else SOUNDS_DIR / f"{name}.wav"


def play_sound(name, chosen=None):
    """Play the sound for name, or the Windows beep if its file is missing (Windows only plays .wav)."""
    path = sound_path(name, chosen)
    try:
        if path.is_file():
            winsound.PlaySound(str(path), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
            return
    except RuntimeError:
        pass
    winsound.MessageBeep(winsound.MB_ICONASTERISK)


class Announcer:
    """Speaks through the screen reader, but not while windows are changing: NVDA throws away all
    speech when another window comes to the front, so what is said just then waits a moment."""

    SETTLE = 0.5

    def __init__(self):
        self.changed_at = 0.0
        self.waiting = []

    def window_changed(self):
        self.changed_at = time.monotonic()

    def say(self, text, interrupt=True):
        if self.waiting:
            self.waiting.append(text)
        elif time.monotonic() - self.changed_at < self.SETTLE:
            self.waiting.append(text)
            wx.CallLater(int(self.SETTLE * 1000), self.speak_waiting)
        else:
            tolk.speak(text, interrupt)

    def speak_waiting(self):
        left = self.changed_at + self.SETTLE - time.monotonic()
        if left > 0.02:  # yet another window
            wx.CallLater(int(left * 1000) + 10, self.speak_waiting)
            return
        texts, self.waiting = self.waiting, []
        tolk.speak(" ".join(texts), False)  # after the name of the window you are now in


announcer = Announcer()
say = announcer.say


def find_browser():
    candidates = []
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"), os.environ.get("LOCALAPPDATA")):
        if base:
            candidates.append(Path(base) / "Google/Chrome/Application/chrome.exe")
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")):
        if base:
            candidates.append(Path(base) / "Microsoft/Edge/Application/msedge.exe")
    return next((p for p in candidates if p.exists()), None)


def start_with_windows():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, RUN_VALUE)
            return True
    except OSError:
        return False


def set_start_with_windows(on):
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            if FROZEN:
                command = f'"{Path(sys.executable).resolve()}" --tray'
            else:
                pythonw = Path(sys.executable).with_name("pythonw.exe")
                command = f'"{pythonw}" "{Path(__file__).resolve()}" --tray'
            winreg.SetValueEx(k, RUN_VALUE, 0, winreg.REG_SZ, command)
        else:
            try:
                winreg.DeleteValue(k, RUN_VALUE)
            except OSError:
                pass


# ------------------------------------------------------------------ dialogs

class TextDialog(wx.Dialog):
    """Read-only text in an edit field the screen reader can arrow through."""

    def __init__(self, parent, title, text):
        super().__init__(parent, title=title, style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        s = wx.BoxSizer(wx.VERTICAL)
        self.text = wx.TextCtrl(self, value=text, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_RICH2,
                                size=(560, 320))
        s.Add(self.text, 1, wx.EXPAND | wx.ALL, 8)
        close = wx.Button(self, wx.ID_CANCEL, "&Close")
        s.Add(close, 0, wx.ALIGN_RIGHT | wx.ALL, 8)
        self.SetSizerAndFit(s)
        self.text.SetFocus()
        self.text.SetInsertionPoint(0)


class ButtonDialog(TextDialog):
    """Text to read, with buttons for what can be done about it: (label, function) pairs."""

    def __init__(self, parent, title, text, *buttons):
        super().__init__(parent, title, text)
        row = wx.BoxSizer(wx.HORIZONTAL)
        for label, func in buttons:
            button = wx.Button(self, label=label)
            button.Bind(wx.EVT_BUTTON, lambda e, f=func: f())
            button.MoveBeforeInTabOrder(self.FindWindowById(wx.ID_CANCEL))
            row.Add(button, 0, wx.RIGHT, 8)
        self.GetSizer().Insert(1, row, 0, wx.LEFT, 8)
        self.Fit()


def show_text(parent, title, text):
    with TextDialog(parent, title, text) as d:
        d.ShowModal()


class SettingsDialog(wx.Dialog):
    def __init__(self, parent, daemon_settings):
        super().__init__(parent, title="Settings")
        s = wx.BoxSizer(wx.VERTICAL)
        self.announce = wx.CheckBox(self, label="&Announce new messages")
        self.speak_text = wx.CheckBox(self, label="&Read the message text in announcements")
        self.play_sound = wx.CheckBox(self, label="&Play a sound for new messages")
        self.phone_alerts = wx.CheckBox(self, label="Let my p&hone keep alerting while this app is running")
        self.date_after = wx.CheckBox(self, label="Put the &date and time after the message")
        self.keep_in_tray = wx.CheckBox(self, label="&Keep running in the notification area when the window is closed")
        self.autostart = wx.CheckBox(self, label="&Start with Windows")
        self.announce.SetValue(daemon_settings.get("announce", True))
        self.speak_text.SetValue(daemon_settings.get("speak_text", True))
        self.play_sound.SetValue(daemon_settings.get("play_sound", True))
        self.phone_alerts.SetValue(daemon_settings.get("phone_alerts", False))
        self.date_after.SetValue(app_settings["date_after"])
        self.keep_in_tray.SetValue(app_settings["keep_in_tray"])
        self.autostart.SetValue(start_with_windows())
        for cb in (self.announce, self.speak_text, self.play_sound, self.phone_alerts, self.date_after,
                   self.keep_in_tray, self.autostart):
            s.Add(cb, 0, wx.ALL, 6)
        self.sounds = {}  # name -> chosen path, "" for the default
        self.add_sound_row(s, "receive", "New message sound",
                           ("&Browse new sound", "Play &new sound", "Use defa&ult new sound"))
        self.add_sound_row(s, "send", "Sent message sound",
                           ("Bro&wse sent sound", "Play sen&t sound", "Use de&fault sent sound"))
        s.Add(self.CreateButtonSizer(wx.OK | wx.CANCEL), 0, wx.ALIGN_RIGHT | wx.ALL, 8)
        self.SetSizerAndFit(s)
        self.announce.SetFocus()

    def add_sound_row(self, sizer, name, label, button_labels):
        self.sounds[name] = app_settings.get(f"{name}_sound", "")
        sizer.Add(wx.StaticText(self, label=label + ":"), 0, wx.LEFT | wx.RIGHT | wx.TOP, 6)
        field = wx.TextCtrl(self, style=wx.TE_READONLY, size=(420, -1))
        field.SetName(label)
        sizer.Add(field, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 6)
        row = wx.BoxSizer(wx.HORIZONTAL)
        for text, action in zip(button_labels, (self.browse_sound, self.test_sound, self.default_sound)):
            btn = wx.Button(self, label=text)
            btn.Bind(wx.EVT_BUTTON, lambda e, a=action: a(name, field))
            row.Add(btn, 0, wx.RIGHT, 6)
        sizer.Add(row, 0, wx.ALL, 6)
        self.show_sound(name, field)

    def show_sound(self, name, field):
        chosen = self.sounds[name]
        if chosen:
            field.SetValue(chosen)
        else:
            default = sound_path(name, "")
            field.SetValue(f"Default ({default.name})" if default.is_file() else "Default (Windows beep)")

    def browse_sound(self, name, field):
        start = Path(self.sounds[name]) if self.sounds[name] else SOUNDS_DIR
        with wx.FileDialog(self, "Choose a sound", defaultDir=str(start.parent if start.suffix else start),
                           wildcard="WAV sounds (*.wav)|*.wav",
                           style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST) as d:
            if d.ShowModal() != wx.ID_OK:
                return
            self.sounds[name] = d.GetPath()
        self.show_sound(name, field)
        play_sound(name, self.sounds[name])
        field.SetFocus()

    def test_sound(self, name, field):
        play_sound(name, self.sounds[name])

    def default_sound(self, name, field):
        self.sounds[name] = ""
        self.show_sound(name, field)
        say("Default sound")


class NewMessageDialog(wx.Dialog):
    """Pick a contact (or type a number) and write the first message."""

    def __init__(self, parent):
        super().__init__(parent, title="New message", style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        self.contacts = []
        self.shown = []
        s = wx.BoxSizer(wx.VERTICAL)
        s.Add(wx.StaticText(self, label="&To, type a name or a phone number:"), 0, wx.LEFT | wx.TOP, 8)
        self.to = wx.TextCtrl(self)
        s.Add(self.to, 0, wx.EXPAND | wx.ALL, 8)
        self.list_label = wx.StaticText(self, label="&Contacts, loading")
        s.Add(self.list_label, 0, wx.LEFT, 8)
        self.list = wx.ListBox(self, size=(460, 200))
        s.Add(self.list, 1, wx.EXPAND | wx.ALL, 8)
        s.Add(wx.StaticText(self, label="&Message:"), 0, wx.LEFT, 8)
        self.message = wx.TextCtrl(self, style=wx.TE_MULTILINE, size=(460, 90))
        s.Add(self.message, 0, wx.EXPAND | wx.ALL, 8)
        self.attach = attachments.AttachmentBox(self, say)
        self.attach.add_to(s, 8)
        self.attach.list.Bind(wx.EVT_KEY_DOWN, self.on_attach_key)
        s.Add(self.attach.button, 0, wx.LEFT, 8)
        self.message.Bind(wx.EVT_TEXT_PASTE, self.on_paste)
        buttons = wx.StdDialogButtonSizer()
        self.send = wx.Button(self, wx.ID_OK, "&Send")
        buttons.AddButton(self.send)
        buttons.AddButton(wx.Button(self, wx.ID_CANCEL))
        buttons.Realize()
        s.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 8)
        self.SetSizerAndFit(s)
        self.to.Bind(wx.EVT_TEXT, lambda e: self.filter())
        self.send.Bind(wx.EVT_BUTTON, self.on_send)
        self.to.SetFocus()
        self.numbers = None

        def load():
            try:
                contacts = get("/contacts")
            except ApiError as e:
                wx.CallAfter(self.loaded, None, str(e))
                return
            wx.CallAfter(self.loaded, contacts, None)
        threading.Thread(target=load, daemon=True).start()

    def loaded(self, contacts, err):
        if not self:
            return
        if err:
            self.list_label.SetLabel("&Contacts, could not load: " + err)
            return
        self.contacts = contacts or []
        self.filter()

    def filter(self):
        q = self.to.GetValue().strip().lower()
        qd = "".join(ch for ch in q if ch.isdigit())
        self.shown = [c for c in self.contacts
                      if not q or q in (c["name"] or "").lower()
                      or (qd and qd in "".join(ch for ch in c["number"] if ch.isdigit()))]
        self.list.Set([f"{c['name'] or c['formatted'] or c['number']}, {c['formatted'] or c['number']}"
                       for c in self.shown])
        if self.shown:
            self.list.SetSelection(0)
        self.list_label.SetLabel(f"&Contacts, {len(self.shown)} shown")

    def on_attach_key(self, e):
        if e.GetKeyCode() in (wx.WXK_DELETE, wx.WXK_NUMPAD_DELETE):
            self.attach.remove_selected()
            if not self.attach.paths:
                self.message.SetFocus()
        else:
            e.Skip()

    def on_paste(self, e):
        files = attachments.clipboard_files()
        if files:
            self.attach.add(files)
        else:
            e.Skip()

    def on_send(self, event):
        text = self.message.GetValue()
        typed = self.to.GetValue().strip()
        digits = "".join(ch for ch in typed if ch.isdigit() or ch == "+")
        sel = self.list.GetSelection()
        if not text.strip() and not self.attach.paths:
            wx.MessageBox("Write a message or attach a file first.", "New message", wx.OK | wx.ICON_INFORMATION, self)
            self.message.SetFocus()
            return
        if len(digits.lstrip("+")) >= 7 and not any(ch.isalpha() for ch in typed):
            self.numbers, self.name = [digits], typed
        elif sel != wx.NOT_FOUND and self.shown:
            c = self.shown[sel]
            self.numbers, self.name = [c["number"]], c["name"] or c["formatted"] or c["number"]
        else:
            wx.MessageBox("Choose a contact or type a phone number.", "New message", wx.OK | wx.ICON_INFORMATION, self)
            self.to.SetFocus()
            return
        self.text = text
        self.files = list(self.attach.paths)
        self.EndModal(wx.ID_OK)


class PairingDialog(wx.Dialog):
    """Shows pairing progress and speaks each new instruction.  Closes itself when pairing ends."""

    def __init__(self, parent, qr=False, browser_proc=None):
        super().__init__(parent, title="Pairing with your phone")
        self.browser_proc = browser_proc
        self.last_prompt = None
        self.outcome = None
        self.busy = False
        s = wx.BoxSizer(wx.VERTICAL)
        self.text = wx.TextCtrl(self, style=wx.TE_MULTILINE | wx.TE_READONLY, size=(460, 110))
        s.Add(self.text, 0, wx.EXPAND | wx.ALL, 8)
        self.qr = None
        if qr:
            self.qr = wx.StaticBitmap(self, size=(400, 400))
            s.Add(self.qr, 0, wx.ALIGN_CENTER | wx.ALL, 8)
            self.qr_data = None
        s.Add(wx.Button(self, wx.ID_CANCEL, "&Cancel pairing"), 0, wx.ALIGN_RIGHT | wx.ALL, 8)
        self.SetSizerAndFit(s)
        self.text.SetFocus()
        self.timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, lambda e: self.poll(), self.timer)
        self.timer.Start(1000)
        self.poll()

    def poll(self):
        if self.busy:
            return
        self.busy = True
        want_qr = self.qr is not None
        have = self.qr_data if want_qr else None

        def work():
            try:
                st = get("/status", timeout=10)
                png = None
                if want_qr and st["pairing"].get("qr_data") and st["pairing"]["qr_data"] != have:
                    status, png = http_request(QR_ADDR, "GET", "/qr.png", timeout=10)
                    if status != 200:
                        png = None
                wx.CallAfter(self.update, st, png)
            except (ApiError, OSError, http.client.HTTPException):
                wx.CallAfter(self.update, None, None)
        threading.Thread(target=work, daemon=True).start()

    def update(self, st, png):
        if not self:
            return
        self.busy = False
        if st is None:
            return
        p = st["pairing"]
        if st.get("paired"):
            self.finish("paired")
            return
        if not p.get("active"):
            self.finish("Pairing stopped: " + (p.get("status") or "unknown"))
            return
        if (self.browser_proc and self.browser_proc.poll() is not None and p.get("status") == SIGNIN_WAITING):
            # the browser was closed before sign-in finished; give the engine a moment to notice first
            self.browser_proc = None
            wx.CallLater(3000, self.browser_gone)
        if png is not None:
            img = wx.Image(io.BytesIO(png), wx.BITMAP_TYPE_PNG)
            self.qr.SetBitmap(wx.Bitmap(img))
            self.qr_data = p.get("qr_data")
        prompt = pairing_prompt(p)
        if self.qr is not None and p.get("qr_data"):
            prompt += (" The QR code is shown in this window. On the Android phone open Google Messages, "
                       "tap your profile picture, choose Device pairing, then QR code scanner, and point the "
                       "camera at the screen. The code changes every 30 seconds.")
        if prompt != self.last_prompt:
            self.last_prompt = prompt
            self.text.SetValue(prompt)
            self.text.SetInsertionPoint(0)
            say(prompt)

    def browser_gone(self):
        if not self:
            return
        try:
            p = get("/status")["pairing"]
            if p.get("active") and p.get("status") == SIGNIN_WAITING:
                post("/pair/cancel")
        except ApiError:
            pass

    def finish(self, outcome):
        self.timer.Stop()
        self.outcome = outcome
        self.EndModal(wx.ID_OK)


# ------------------------------------------------------------------ tray icon

class TrayIcon(wx.adv.TaskBarIcon):
    def __init__(self, frame):
        super().__init__()
        self.frame = frame
        icon = wx.ArtProvider.GetIcon(wx.ART_INFORMATION, wx.ART_OTHER, (16, 16))
        self.SetIcon(icon, APP_NAME)
        self.Bind(wx.adv.EVT_TASKBAR_LEFT_DCLICK, lambda e: frame.bring_back())
        self.Bind(wx.adv.EVT_TASKBAR_LEFT_UP, lambda e: frame.bring_back())

    def CreatePopupMenu(self):
        menu = wx.Menu()
        show = menu.Append(wx.ID_ANY, "&Show Google Messages")
        quit_ = menu.Append(wx.ID_ANY, "E&xit")
        self.Bind(wx.EVT_MENU, lambda e: self.frame.bring_back(), show)
        self.Bind(wx.EVT_MENU, lambda e: self.frame.quit(), quit_)
        return menu


# ------------------------------------------------------------------ main window

class MainFrame(wx.Frame):
    HOTKEY_ID = 0xB001

    def __init__(self, daemon, start_hidden):
        super().__init__(None, title=APP_NAME, size=(1000, 650))
        self.daemon = daemon
        self.closing = False
        self.folder = "inbox"
        self.convs = []          # as the daemon returned them
        self.conv_keys = []
        self.cur = None          # the open conversation
        self.msgs = []
        self.msg_keys = []
        self.msg_count = PAGE
        self.marked = None
        self.changed = set()
        self.checking = False    # for updates
        self.sending = False     # one send at a time, so nothing goes out twice
        self.quiet_until = 0.0   # no list refreshes before this, so they don't cut off an announcement
        self.refresh_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, lambda e: self.apply_updates(), self.refresh_timer)
        self.live = {}           # conversation id -> (when it came, the conversation), as sent by the phone
        self.unlisted = set()    # conversations with a new message but no update from the phone yet
        self.catch_up_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, lambda e: self.catch_up(), self.catch_up_timer)
        self.to_say = []         # announcements about to be spoken
        self.say_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, lambda e: self.speak_announcements(), self.say_timer)
        self.selected_changed = False

        panel = wx.Panel(self)
        left = wx.BoxSizer(wx.VERTICAL)
        self.conv_label = wx.StaticText(panel, label="&Conversations")
        self.conv_list = wx.ListBox(panel, style=wx.LB_SINGLE)
        left.Add(self.conv_label, 0, wx.ALL, 4)
        left.Add(self.conv_list, 1, wx.EXPAND | wx.ALL, 4)

        right = wx.BoxSizer(wx.VERTICAL)
        self.msg_label = wx.StaticText(panel, label="&Messages, no conversation open")
        self.msg_list = wx.ListBox(panel, style=wx.LB_SINGLE)
        right.Add(self.msg_label, 0, wx.ALL, 4)
        right.Add(self.msg_list, 1, wx.EXPAND | wx.ALL, 4)
        self.reply_label = wx.StaticText(panel, label="&Reply, Enter sends, Shift+Enter starts a new line")
        self.reply = wx.TextCtrl(panel, style=wx.TE_MULTILINE, size=(-1, 80))
        self.send_btn = wx.Button(panel, label="&Send")
        right.Add(self.reply_label, 0, wx.ALL, 4)
        right.Add(self.reply, 0, wx.EXPAND | wx.ALL, 4)
        self.attach = attachments.AttachmentBox(panel, say)
        self.attach.add_to(right, 4)
        self.send_btn.MoveAfterInTabOrder(self.attach.button)
        buttons = wx.BoxSizer(wx.HORIZONTAL)
        buttons.Add(self.attach.button, 0, wx.RIGHT, 8)
        buttons.Add(self.send_btn)
        right.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 4)
        self.reply.Bind(wx.EVT_TEXT_PASTE, self.on_paste)

        row = wx.BoxSizer(wx.HORIZONTAL)
        row.Add(left, 2, wx.EXPAND)
        row.Add(right, 3, wx.EXPAND)
        panel.SetSizer(row)
        self.CreateStatusBar()
        self.build_menu()

        self.Bind(wx.EVT_CHAR_HOOK, self.on_key)
        self.conv_list.Bind(wx.EVT_LISTBOX_DCLICK, lambda e: self.open_selected())
        self.msg_list.Bind(wx.EVT_LISTBOX_DCLICK, lambda e: self.activate_message())
        self.conv_list.Bind(wx.EVT_CONTEXT_MENU, self.on_conv_menu)
        self.msg_list.Bind(wx.EVT_CONTEXT_MENU, self.on_msg_menu)
        self.send_btn.Bind(wx.EVT_BUTTON, lambda e: self.send_reply())
        self.Bind(wx.EVT_CLOSE, self.on_close)
        self.Bind(wx.EVT_HOTKEY, lambda e: self.bring_back(), id=self.HOTKEY_ID)
        self.RegisterHotKey(self.HOTKEY_ID, wx.MOD_CONTROL | wx.MOD_ALT | wx.MOD_SHIFT, ord("M"))
        self.tray = TrayIcon(self)

        self.set_reply_enabled(False)
        if not start_hidden:
            self.Show()
            self.conv_list.SetFocus()
        threading.Thread(target=self.event_loop, daemon=True).start()
        self.check_paired(start_hidden)

    # ---- plumbing

    def bg(self, func, done=None, failed=None):
        """Run func on a worker thread, then done(result) or failed(message) on the window's thread."""
        def finish(cb, arg):
            if not self.closing and cb:
                cb(arg)

        def work():
            try:
                r = func()
            except ApiError as e:
                wx.CallAfter(finish, failed or self.error, str(e))
                return
            wx.CallAfter(finish, done, r)
        threading.Thread(target=work, daemon=True).start()

    def error(self, text):
        wx.MessageBox(text, APP_NAME, wx.OK | wx.ICON_ERROR, self)

    def status(self, text):
        self.SetStatusText(text)

    def build_menu(self):
        bar = wx.MenuBar()
        m = wx.Menu()
        self.add(m, "&New message\tCtrl+N", self.new_message)
        self.add(m, "&Refresh\tF5", self.refresh_all)
        m.AppendSeparator()
        self.add(m, "&Inbox\tCtrl+1", lambda: self.show_folder("inbox"))
        self.add(m, "&Archived conversations\tCtrl+2", lambda: self.show_folder("archive"))
        m.AppendSeparator()
        self.add(m, "&Hide to notification area\tCtrl+H", self.hide_to_tray)
        self.add(m, "E&xit\tCtrl+Q", self.quit)
        bar.Append(m, "&File")
        m = wx.Menu()
        self.add(m, "&Details\tCtrl+I", lambda: self.conv_action("details"))
        self.add(m, "Add to &contacts...", self.add_to_contacts)
        self.archive_item = self.add(m, "&Archive\tCtrl+E", lambda: self.conv_action("archive-toggle"))
        self.add(m, "Move to &trash (Delete key in the list)", lambda: self.conv_action("trash"))
        self.add(m, "Report &spam and block", lambda: self.conv_action("spam"))
        m.AppendSeparator()
        self.add(m, "&Load older messages\tCtrl+O", self.load_older)
        m.AppendSeparator()
        self.add(m, "Attach &files...\tCtrl+Shift+A", self.attach_files)
        self.add(m, "&Open attachment (Shift+Enter in the messages)", self.open_attachment)
        self.add(m, "Sa&ve attachment...\tCtrl+S", self.save_attachment)
        bar.Append(m, "&Conversation")
        m = wx.Menu()
        self.add(m, "&Pair with your phone", self.pair)
        self.add(m, "&Connection status", self.show_status)
        self.add(m, "&Unpair phone", self.unpair)
        bar.Append(m, "&Phone")
        m = wx.Menu()
        self.add(m, "&Settings...", self.settings)
        bar.Append(m, "&Tools")
        m = wx.Menu()
        self.add(m, "&Help\tF1", self.help)
        self.add(m, "Check for &updates...", self.check_for_updates)
        m.AppendSeparator()
        self.add(m, "&About Google Messages", self.about)
        bar.Append(m, "&Help")
        self.SetMenuBar(bar)

    def add(self, menu, label, func):
        item = menu.Append(wx.ID_ANY, label)
        self.Bind(wx.EVT_MENU, lambda e: func(), item)
        return item

    # ---- keyboard

    def on_key(self, e):
        key, focus = e.GetKeyCode(), self.FindFocus()
        enter = key in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER)
        plain = not (e.ShiftDown() or e.ControlDown() or e.AltDown())
        if focus is self.conv_list:
            if enter and plain:
                return self.open_selected()
            if key in (wx.WXK_DELETE, wx.WXK_NUMPAD_DELETE) and plain:
                return self.conv_action("trash")
        elif focus is self.msg_list:
            if enter and plain:
                return self.activate_message()
            if enter and e.ShiftDown() and not (e.ControlDown() or e.AltDown()):
                return self.open_attachment()
            if key == wx.WXK_ESCAPE:
                return self.conv_list.SetFocus()
        elif focus is self.reply:
            if enter and plain:
                return self.send_reply()
            if key == wx.WXK_ESCAPE:
                return self.msg_list.SetFocus()
        elif focus is self.attach.list:
            if key in (wx.WXK_DELETE, wx.WXK_NUMPAD_DELETE) and plain:
                self.attach.remove_selected()
                if not self.attach.paths:
                    self.reply.SetFocus()
                return
            if key == wx.WXK_ESCAPE:
                return self.reply.SetFocus()
        e.Skip()

    # ---- conversations

    def check_paired(self, quiet):
        def done(st):
            if st.get("paired"):
                self.load_conversations()
            else:
                self.status("Not paired with a phone yet")
                self.conv_list.Set(["Not paired yet. Choose Pair with your phone from the Phone menu."])
                if not quiet:
                    wx.CallAfter(self.offer_pairing)
        self.bg(lambda: get("/status"), done)

    def offer_pairing(self):
        if wx.MessageBox("This computer is not paired with your phone yet. Pair now?", APP_NAME,
                         wx.YES_NO | wx.ICON_QUESTION, self) == wx.YES:
            self.pair()

    def show_folder(self, folder):
        self.folder = folder
        self.conv_keys = []
        self.load_conversations(announce=True)
        self.conv_list.SetFocus()

    def load_conversations(self, announce=False, select=None):
        folder = self.folder
        started = time.monotonic()

        def done(convs):
            if folder != self.folder:
                return
            # The phone takes several seconds to list everything; what it sent meanwhile is newer.
            self.live = {k: v for k, v in self.live.items() if v[0] > started}
            for _, c in self.live.values():
                convs = self.merged(convs, c)
            self.show_conversations(convs, announce, select)
        self.bg(lambda: get("/conversations", count=100, folder=folder), done)

    def merged(self, convs, c):
        """The list with one conversation put in, updated or taken out, in the order the phone uses."""
        old = next((x for x in convs if x["id"] == c["id"]), None)
        rest = [x for x in convs if x["id"] != c["id"]]
        folder = c.get("folder") or (self.folder if old else "inbox")
        if folder != self.folder:
            return rest
        if old and not c.get("snippet") and c.get("timestamp") == old.get("timestamp"):
            c = dict(c, snippet=old.get("snippet"), snippet_from_me=old.get("snippet_from_me"),
                     snippet_from=old.get("snippet_from"))
        return sorted(rest + [c], key=lambda x: (not x.get("pinned"), -(x.get("timestamp") or 0)))

    def show_live(self):
        """Put what the phone has sent into the list, without asking it for the list again."""
        if not self.conv_keys:
            if not self.convs:  # the first conversation in an empty folder
                self.load_conversations()
            return  # otherwise still loading, which takes these in when it finishes
        convs = self.convs
        for _, c in self.live.values():
            convs = self.merged(convs, c)
        self.show_conversations(convs)

    def show_conversations(self, convs, announce=False, select=None):
        folder = self.folder
        self.convs = convs
        keys = [c["id"] for c in convs]
        labels = [conversation_label(c) for c in convs]
        if select is not None:
            keep = select
        else:
            i = self.conv_list.GetSelection()
            keep = self.conv_keys[i] if 0 <= i < len(self.conv_keys) else None
        before = self.conv_list.GetStringSelection()
        self.sync_list(self.conv_list, self.conv_keys, keys, labels, keep)
        if self.conv_list.GetStringSelection() != before:
            self.selected_changed = True
        self.conv_keys = keys
        if not convs:
            self.conv_list.Set(["No archived conversations." if folder == "archive" else "No conversations."])
        title = "Archived conversations" if folder == "archive" else "Conversations"
        unread = sum(1 for c in convs if c.get("unread"))
        label = f"&{title}, {unread} unread" if unread else f"&{title}"
        self.conv_label.SetLabel(label)
        self.archive_item.SetItemLabel("Move to &inbox\tCtrl+E" if folder == "archive" else "&Archive\tCtrl+E")
        text = f"{len(convs)} {title.lower()}" + (f", {unread} unread" if unread else "")
        self.status(text)
        if announce:
            say(text)

    @staticmethod
    def sync_list(lb, old_keys, new_keys, labels, keep):
        """Update a list box row by row. Windows keeps the selection on the same row while others come
        and go, so the screen reader only speaks when the selected row itself changes."""
        if not old_keys or not new_keys or lb.GetCount() != len(old_keys):
            lb.Set(labels)
            if labels:
                lb.SetSelection(new_keys.index(keep) if keep in new_keys else 0)
            return
        was = lb.GetSelection()
        keys, wanted = list(old_keys), set(new_keys)
        for i in range(len(keys) - 1, -1, -1):
            if keys[i] not in wanted:
                lb.Delete(i)
                del keys[i]
        for i, (key, label) in enumerate(zip(new_keys, labels)):
            if i < len(keys) and keys[i] == key:
                if lb.GetString(i) != label:
                    lb.SetString(i, label)
                continue
            if key in keys:
                j = keys.index(key)
                lb.Delete(j)
                del keys[j]
            lb.Insert(label, i)
            keys.insert(i, key)
        place = new_keys.index(keep) if keep in new_keys else min(max(was, 0), len(new_keys) - 1)
        if lb.GetSelection() != place:
            lb.SetSelection(place)

    def selected_conv(self):
        i = self.conv_list.GetSelection()
        if 0 <= i < len(self.convs) and self.conv_keys:
            return self.convs[i]
        return None

    def open_selected(self):
        c = self.selected_conv()
        if c is None:
            wx.Bell()
            return
        self.open_conversation(c)

    def open_conversation(self, c, focus=True):
        if self.attach.paths and (self.cur is None or self.cur["id"] != c["id"]):
            # never let a file picked for one person go to another
            self.attach.clear()
            say("The files you had attached were taken off.", interrupt=False)
        self.cur = c
        self.msg_count = PAGE
        self.msg_keys = []
        self.msgs = []
        self.marked = None
        self.msg_list.Set([])
        self.msg_label.SetLabel(f"&Messages with {conv_name(c)}, loading")
        self.set_reply_enabled(not c.get("read_only"))
        self.load_messages(focus=focus, select_last=True)

    def set_reply_enabled(self, on):
        self.reply.Enable(on)
        self.attach.button.Enable(on)
        self.send_btn.Enable(on)

    def load_messages(self, focus=False, select_last=False, select=None, quiet=False):
        c = self.cur
        if c is None:
            return
        count = self.msg_count

        def done(data):
            if self.cur is not c:
                return
            conv = data.get("conversation") or c
            msgs = data.get("messages") or []
            self.msgs = msgs
            keys = (["__older"] if len(msgs) >= count and count < MAX_MESSAGES else []) + [m["id"] for m in msgs]
            labels = (["Load older messages"] if keys and keys[0] == "__older" else []) + [message_label(m) for m in msgs]
            i = self.msg_list.GetSelection()
            keep = select or (keys[-1] if select_last and keys else
                              (self.msg_keys[i] if 0 <= i < len(self.msg_keys) else None))
            if select_last or select:
                self.msg_list.Set(labels)
                if labels:
                    self.msg_list.SetSelection(keys.index(keep) if keep in keys else len(labels) - 1)
            else:
                self.sync_list(self.msg_list, self.msg_keys, keys, labels, keep)
            self.msg_keys = keys
            self.msg_label.SetLabel(f"&Messages with {conv_name(conv)}, {len(msgs)} shown")
            if focus:
                self.msg_list.SetFocus()
            if msgs and msgs[-1]["id"] != self.marked and (not quiet or self.IsActive()):
                self.marked = msgs[-1]["id"]
                self.bg(lambda: post("/markread", {"conversation": c["id"], "message": self.marked}),
                        lambda r: None, lambda err: None)
        self.bg(lambda: get("/messages", conversation=c["id"], count=count), done,
                (lambda err: None) if quiet else None)

    def load_older(self):
        if self.cur is None or not self.msg_keys or self.msg_keys[0] != "__older":
            wx.Bell()
            return
        first = self.msg_keys[1] if len(self.msg_keys) > 1 else None
        self.msg_count = min(self.msg_count + PAGE, MAX_MESSAGES)
        self.load_messages(select=first, focus=True)

    def activate_message(self):
        i = self.msg_list.GetSelection()
        if i < 0 or i >= len(self.msg_keys):
            return
        if self.msg_keys[i] == "__older":
            self.load_older()
            return
        m = next(x for x in self.msgs if x["id"] == self.msg_keys[i])
        text = f"From {m['sender']}, {when(m.get('timestamp'))}\n\n" + (m.get("text") or "(no text)")
        files = m.get("attachments") or []
        if not files:
            show_text(self, "Message", text)
            return
        text += "\n\nAttachments:"
        for a in files:
            size = ", " + attachments.size_text(a["size"]) if a.get("size") else ""
            name = f", {a['name']}" if a.get("name") and a["name"] not in a["kind"] else ""
            text += f"\n{a['kind'][:1].upper() + a['kind'][1:]}{name}{size}"
        with ButtonDialog(self, "Message", text,
                          ("&Open attachment", lambda: self.open_attachment(m)),
                          ("&Save attachment...", lambda: self.save_attachment(m))) as d:
            d.ShowModal()

    def selected_message(self):
        i = self.msg_list.GetSelection()
        if 0 <= i < len(self.msg_keys) and self.msg_keys[i] != "__older":
            return next((x for x in self.msgs if x["id"] == self.msg_keys[i]), None)
        return None

    # ---- attachments

    def attach_files(self):
        if self.cur is None or not self.attach.button.IsEnabled():
            say("Open a conversation first." if self.cur is None else "You cannot reply here.")
            return
        if self.attach.browse():
            self.reply.SetFocus()

    def on_paste(self, e):
        files = attachments.clipboard_files() if self.attach.button.IsEnabled() else []
        if files:
            self.attach.add(files)
        else:
            e.Skip()

    def pick_attachment(self, m, verb, offer_all=False):
        """The numbers of the attachments to act on: the only one, or chosen from a list."""
        files = (m or {}).get("attachments") or []
        if not files:
            say("No attachment in this message.")
            return []
        if len(files) == 1:
            return [0]
        labels = [f"{i + 1}, {a['kind']}" + (f", {a['name']}" if a.get("name") and a["name"] not in a["kind"] else "")
                  for i, a in enumerate(files)]
        if offer_all:
            labels.append(f"All {len(files)}")
        with wx.SingleChoiceDialog(wx.GetActiveWindow() or self, f"{verb} which attachment?", APP_NAME, labels) as d:
            if d.ShowModal() != wx.ID_OK:
                return []
            i = d.GetSelection()
        return list(range(len(files))) if i == len(files) else [i]

    def attachment_name(self, m, part):
        return attachments.file_name(m["attachments"][part], "" if m.get("from_me") else m["sender"], m.get("timestamp"))

    def fetch_attachments(self, m, targets, done):
        """Download [(part, path)] in the background, then done(paths, how many were only previews)."""
        say("Downloading")
        self.status("Downloading")

        def work():
            previews = 0
            for part, path in targets:
                data, preview = download_attachment(m["id"], part)
                previews += preview
                try:
                    attachments.write_file(path, data)
                except OSError as e:
                    raise ApiError(f"Could not save {path.name}. {e.strerror or e}") from None
            return previews

        def finished(previews):
            self.status("Ready")
            done([path for _, path in targets], previews)

        def failed(err):
            self.status("Not downloaded")
            wx.MessageBox("Could not get the attachment. " + err, APP_NAME, wx.OK | wx.ICON_ERROR,
                          wx.GetActiveWindow() or self)
        self.bg(work, finished, failed)

    def open_attachment(self, m=None):
        m = m or self.selected_message()
        for part in self.pick_attachment(m, "Open"):
            name = self.attachment_name(m, part)
            if not attachments.safe_to_open(name):
                say(f"{name} is not a kind of file that is safe to open from a message. You can save it instead.")
                return

            def done(paths, previews):
                if previews:
                    say("The phone only had a small version.")
                try:
                    os.startfile(paths[0])
                except OSError:
                    wx.MessageBox(f"Windows has no program to open {name}. Save it instead.", APP_NAME,
                                  wx.OK | wx.ICON_INFORMATION, wx.GetActiveWindow() or self)
            self.fetch_attachments(m, [(part, attachments.temp_path(name))], done)

    def save_attachment(self, m=None):
        m = m or self.selected_message()
        parts = self.pick_attachment(m, "Save", offer_all=True)
        if not parts:
            return
        folder = app_settings["save_folder"]
        if not os.path.isdir(folder):
            folder = str(Path.home() / "Downloads")
        parent = wx.GetActiveWindow() or self
        if len(parts) == 1:
            name = attachments.unused_path(Path(folder) / self.attachment_name(m, parts[0])).name
            with wx.FileDialog(parent, "Save attachment", folder, name, "All files|*.*",
                               wx.FD_SAVE | wx.FD_OVERWRITE_PROMPT) as d:
                if d.ShowModal() != wx.ID_OK:
                    return
                targets = [(parts[0], Path(d.GetPath()))]
        else:
            with wx.DirDialog(parent, f"Folder to save the {len(parts)} attachments in", folder) as d:
                if d.ShowModal() != wx.ID_OK:
                    return
                chosen = Path(d.GetPath())
            targets, taken = [], set()
            for part in parts:
                path = attachments.unused_path(chosen / self.attachment_name(m, part))
                n = 2
                while str(path).lower() in taken:  # two in one message can have the same name
                    path = attachments.unused_path(path.with_name(f"{path.stem} {n}{path.suffix}"))
                    n += 1
                taken.add(str(path).lower())
                targets.append((part, path))
        app_settings["save_folder"] = str(targets[0][1].parent)
        save_app_settings(app_settings)

        def done(paths, previews):
            text = f"Saved {paths[0].name}" if len(paths) == 1 else f"Saved {len(paths)} files in {paths[0].parent.name}"
            if previews:
                text += ". The phone only had a small version" + ("" if len(paths) == 1 else f" of {previews}")
            self.status(text)
            say(text)
        self.fetch_attachments(m, targets, done)

    def send_progress(self, text):
        """Callable from the sending thread."""
        def show():
            if not self.closing:
                self.status(text)
                say(text)
        wx.CallAfter(show)

    def send_reply(self):
        c = self.cur
        text = self.reply.GetValue()
        files = list(self.attach.paths)
        if c is None or not (text.strip() or files):
            wx.Bell()
            return
        if self.sending:
            say("Still sending")
            return
        self.sending = True
        self.status("Sending")

        def file_sent(path):
            def update():
                if not self.closing and self.cur is not None and self.cur["id"] == c["id"]:
                    self.attach.remove(path)
                    if c.get("type") != "RCS" and self.reply.GetValue() == text:
                        self.reply.Clear()  # it went along with the first file
            wx.CallAfter(update)

        def done(r):
            if self.reply.GetValue() == text:
                self.reply.Clear()
            self.sending = False
            self.status("Sent")
            play_sound("send")
            say("Sent")
            if self.cur is c:
                self.load_messages(quiet=True)

        def failed(err):
            self.sending = False
            self.status("Not sent")
            self.error("Message not sent. " + err)
        self.bg(lambda: send_message(c, text, files, self.send_progress, file_sent), done, failed)

    def new_message(self):
        with NewMessageDialog(self) as d:
            if d.ShowModal() != wx.ID_OK:
                return
            numbers, text, files = d.numbers, d.text, d.files

        def work():
            conv = post("/start", {"numbers": numbers})
            send_message(conv, text, files, self.send_progress)
            return conv

        def done(conv):
            play_sound("send")
            say("Sent")
            self.conv_keys = []
            self.load_conversations(select=conv["id"])
            self.open_conversation(conv)
        self.status("Sending")
        self.bg(work, done, lambda err: self.error("Message not sent. " + err))

    # ---- context menus

    def popup(self, items):
        menu = wx.Menu()
        for label, func in items:
            item = menu.Append(wx.ID_ANY, label)
            menu.Bind(wx.EVT_MENU, lambda e, f=func: f(), item)
        self.PopupMenu(menu)
        menu.Destroy()

    def on_conv_menu(self, e):
        if self.selected_conv() is None:
            return
        archive = "Move to inbox" if self.folder == "archive" else "Archive"
        add = [("Add to contacts...", self.add_to_contacts)] if people_to_add(self.selected_conv()) else []
        self.popup([
            ("Open", self.open_selected),
            ("Details", lambda: self.conv_action("details")),
            *add,
            (archive, lambda: self.conv_action("archive-toggle")),
            ("Move to trash", lambda: self.conv_action("trash")),
            ("Report spam and block", lambda: self.conv_action("spam")),
        ])

    def on_msg_menu(self, e):
        m = self.selected_message()
        if m is None:
            return

        def copy():
            if wx.TheClipboard.Open():
                wx.TheClipboard.SetData(wx.TextDataObject(m.get("text") or ""))
                wx.TheClipboard.Close()
                say("Copied")
        items = [("Read whole message", self.activate_message), ("Copy text", copy)]
        if m.get("attachments"):
            items += [("Open attachment", self.open_attachment), ("Save attachment...", self.save_attachment)]
        self.popup(items)

    def acting_on(self):
        """The conversation a command is about: the one in the list when you are there, else the open one."""
        if self.FindFocus() is self.conv_list or self.cur is None:
            return self.selected_conv()
        # the list has the phone's latest word on it, such as whether someone is a contact by now
        return next((x for x in self.convs if x["id"] == self.cur["id"]), self.cur)

    def add_to_contacts(self):
        """The phone has no command for adding contacts, so this opens Google Contacts in the browser."""
        c = self.acting_on()
        if c is None:
            wx.Bell()
            return
        people = people_to_add(c)
        if not people:
            some = any(p.get("in_contacts") is False for p in c.get("participants") or [])
            wx.MessageBox("There is no phone number to add for this sender." if some else
                          "Everyone in this conversation is already in your contacts.",
                          "Add to contacts", wx.OK | wx.ICON_INFORMATION, self)
            return
        person = people[0]
        if len(people) > 1:
            labels = [p["number"] if (p.get("name") or p["number"]) == p["number"] else f"{p['name']}, {p['number']}"
                      for p in people]
            with wx.SingleChoiceDialog(self, "Add who to your contacts?", "Add to contacts", labels) as d:
                if d.ShowModal() != wx.ID_OK:
                    return
                person = people[d.GetSelection()]
        number = person["number"]
        if wx.MessageBox(f"Add {number} to your contacts?\n\nThis copies the number and opens Google Contacts in your "
                         "web browser. Type the name, then save. If the Phone box is empty, paste the number there "
                         "with Control+V.\n\nUse the same Google account as your phone's contacts.",
                         "Add to contacts", wx.OK | wx.CANCEL | wx.ICON_QUESTION, self) != wx.OK:
            return
        if wx.TheClipboard.Open():
            wx.TheClipboard.SetData(wx.TextDataObject(number))
            wx.TheClipboard.Flush()
            wx.TheClipboard.Close()
        webbrowser.open(NEW_CONTACT_URL + "?" + urllib.parse.urlencode({"phone": number}))

    def conv_action(self, action):
        c = self.acting_on()
        if c is None:
            wx.Bell()
            return
        if action == "details":
            show_text(self, "Conversation details", conversation_details(c, self.folder))
            return
        if action == "archive-toggle":
            action = "unarchive" if self.folder == "archive" else "archive"
        name = conv_name(c)
        prompts = {"trash": f"Move {name} to the trash?",
                   "spam": f"Report {name} as spam? This also blocks them."}
        if action in prompts and wx.MessageBox(prompts[action], APP_NAME, wx.YES_NO | wx.NO_DEFAULT | wx.ICON_QUESTION,
                                               self) != wx.YES:
            return
        done_text = {"archive": "Archived", "unarchive": "Moved to inbox", "trash": "Moved to trash",
                     "spam": "Reported as spam and blocked"}[action]
        keys = list(self.conv_keys)
        i = keys.index(c["id"]) if c["id"] in keys else -1
        rest = keys[i + 1:] + keys[:i][::-1] if i >= 0 else []

        def done(r):
            say(done_text)
            if self.cur is c:
                self.cur = None
                self.msg_list.Set([])
                self.msg_keys = []
                self.msg_label.SetLabel("&Messages, no conversation open")
                self.set_reply_enabled(False)
            self.conv_keys = []
            self.load_conversations(select=rest[0] if rest else None)
            self.conv_list.SetFocus()
        self.bg(lambda: post("/conversation", {"conversation": c["id"], "action": action}), done)

    def refresh_all(self):
        self.load_conversations(announce=True)
        if self.cur is not None:
            self.load_messages()

    # ---- new messages from the engine

    def event_loop(self):
        seq = -1
        while not self.closing:
            try:
                r = get("/events", timeout=40, after=seq, wait=25)
            except ApiError:
                time.sleep(3)
                continue
            seq = r.get("seq", seq)
            for ev in r.get("events") or []:
                wx.CallAfter(self.on_event, ev)

    def on_event(self, ev):
        if self.closing:
            return
        if ev["kind"] == "announce":
            text = ev.get("text", "")
            if ev.get("sound"):
                play_sound("receive")
            self.to_say.append(text)
            if self.IsActive() and self.FindFocus() in (self.conv_list, self.msg_list):
                # JAWS reads the selected row when it changes, which would cut the announcement short,
                # so give the lists a moment to change first
                if not self.say_timer.IsRunning():
                    self.selected_changed = False
                    self.say_timer.StartOnce(700)
            else:
                self.selected_changed = False
                self.speak_announcements()
            if "paired" in ev.get("text", "") or "pair again" in ev.get("text", ""):
                self.check_paired(True)
        elif ev["kind"] == "update":
            conv, data = ev.get("conversation"), ev.get("data")
            self.changed.add(conv)
            if data:
                now = time.monotonic()
                self.live = {k: v for k, v in self.live.items() if now - v[0] < 120}
                self.live[conv] = (now, data)
                self.unlisted.discard(conv)
            elif time.monotonic() - self.live.get(conv, (-9999,))[0] > 2:
                self.unlisted.add(conv)
                self.catch_up_timer.StartOnce(4000)
            if not self.refresh_timer.IsRunning():
                self.refresh_timer.StartOnce(200)

    def speak_announcements(self):
        texts, self.to_say = self.to_say, []
        if not texts:
            return
        # if the selected row changed, JAWS is reading it now, and the announcement says the same and more
        say(" ".join(texts), interrupt=self.selected_changed)
        self.selected_changed = False
        self.quiet_until = time.monotonic() + min(1.5 + sum(map(len, texts)) * 0.08, 20)

    def would_interrupt(self):
        """Whether changing the selected conversation's row now would cut off an announcement."""
        if self.to_say:
            return False  # the next announcement is waiting for exactly this change
        if time.monotonic() >= self.quiet_until or not self.IsActive() or self.FindFocus() is not self.conv_list:
            return False
        c = self.selected_conv()
        live = self.live.get(c["id"]) if c else None
        if not live:
            return False
        new = next((x for x in self.merged(self.convs, live[1]) if x["id"] == c["id"]), None)
        return new is None or conversation_label(new) != self.conv_list.GetStringSelection()

    def apply_updates(self):
        if self.would_interrupt():
            self.refresh_timer.StartOnce(int(max(self.quiet_until - time.monotonic(), 0) * 1000) + 100)
            return
        changed, self.changed = self.changed, set()
        self.show_live()
        if self.cur is not None and self.cur["id"] in changed:
            self.load_messages(quiet=True)

    def catch_up(self):
        """A message came but the phone didn't send its conversation: fetch the newest few, which is quick."""
        if not self.unlisted or not self.conv_keys:
            return
        self.unlisted.clear()
        started, folder = time.monotonic(), self.folder

        def done(convs):
            for c in convs:
                if self.live.get(c["id"], (0,))[0] < started:
                    self.live[c["id"]] = (started, dict(c, folder=c.get("folder") or folder))
            self.show_live()
        self.bg(lambda: get("/conversations", count=10, folder=folder), done, lambda err: None)

    # ---- phone

    def pair(self):
        def got_status(st):
            if st.get("paired"):
                wx.MessageBox("Already paired with a phone. Unpair first to pair a different phone.", APP_NAME,
                              wx.OK | wx.ICON_INFORMATION, self)
                return
            if st["pairing"]["active"]:
                self.run_pairing_dialog(PairingDialog(self, qr=bool(st["pairing"].get("qr_data"))))
                return
            choices = ["Sign in with Google in a browser window (recommended)",
                       "Show a QR code for the phone's camera to scan (needs someone to aim the phone)"]
            with wx.SingleChoiceDialog(self, "How do you want to pair?", "Pair with your phone", choices) as d:
                if d.ShowModal() != wx.ID_OK:
                    return
                if d.GetSelection() == 0:
                    self.pair_with_google()
                else:
                    self.pair_with_qr()
        self.bg(lambda: get("/status"), got_status)

    def pair_with_google(self):
        browser = find_browser()
        if browser is None:
            self.error("Chrome or Edge is needed for Google sign-in, and neither was found.")
            return
        wx.MessageBox(
            "A browser window will now open on the Google sign-in page. Sign in with the Google account "
            "that your phone's Messages app uses. If Google asks you to tap a number on your phone, do that. "
            "When sign-in is done the browser closes by itself, and this program tells you which emoji or "
            "number to choose on your phone.", APP_NAME, wx.OK | wx.ICON_INFORMATION, self)
        profile = tempfile.mkdtemp(prefix="gmessages-signin-")
        proc = subprocess.Popen([
            str(browser), f"--remote-debugging-port={SIGNIN_PORT}", "--remote-debugging-address=127.0.0.1",
            f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check", "--new-window",
            # Without this, Chrome ties the Google sign-in to this PC's security chip and Google
            # hands out cookies that die within hours once they are copied out of the browser.
            "--disable-features=EnableBoundSessionCredentials,DeviceBoundSessions,DeviceBoundSessionsForGoogle",
            "--enable-features=BoundSessionCredentialsKillSwitch",
            SIGNIN_URL,
        ])
        try:
            post("/pair/browser", {"port": SIGNIN_PORT})
        except ApiError as e:
            proc.terminate()
            shutil.rmtree(profile, ignore_errors=True)
            self.error(str(e))
            return
        self.run_pairing_dialog(PairingDialog(self, browser_proc=proc), proc, profile)

    def pair_with_qr(self):
        try:
            post("/pair")
        except ApiError as e:
            self.error(str(e))
            return
        self.run_pairing_dialog(PairingDialog(self, qr=True))

    def run_pairing_dialog(self, dlg, proc=None, profile=None):
        with dlg:
            dlg.ShowModal()
            outcome = dlg.outcome
            dlg.timer.Stop()
        if outcome is None:  # cancelled by the user
            try:
                post("/pair/cancel")
            except ApiError:
                pass
            outcome = "Pairing cancelled."
        if proc is not None and proc.poll() is None:
            proc.terminate()
        if profile:
            # the browser takes a moment to let go of its files
            threading.Thread(target=lambda: (time.sleep(5), shutil.rmtree(profile, ignore_errors=True)),
                             daemon=True).start()
        self.Raise()
        if outcome == "paired":
            wx.MessageBox("Paired. You can now read and send messages.", APP_NAME, wx.OK | wx.ICON_INFORMATION, self)
            self.conv_keys = []
            self.load_conversations()
        else:
            wx.MessageBox(outcome, APP_NAME, wx.OK | wx.ICON_INFORMATION, self)
        self.conv_list.SetFocus()

    def unpair(self):
        if wx.MessageBox("Unpair this computer from your phone?", APP_NAME,
                         wx.YES_NO | wx.NO_DEFAULT | wx.ICON_QUESTION, self) != wx.YES:
            return

        def done(r):
            self.cur = None
            self.convs, self.conv_keys, self.msg_keys = [], [], []
            self.msg_list.Set([])
            self.set_reply_enabled(False)
            self.check_paired(True)
            wx.MessageBox("Unpaired.", APP_NAME, wx.OK | wx.ICON_INFORMATION, self)
        self.bg(lambda: post("/unpair"), done)

    def show_status(self):
        def done(st):
            lines = []
            if not st.get("paired"):
                lines.append("Not paired with a phone.")
            else:
                lines.append("Paired with your phone.")
                lines.append("Connected." if st.get("connected") else "Not connected right now.")
                if not st.get("phone_responding"):
                    lines.append("The phone is not responding. Check that it is on and has internet.")
                for s in st.get("sims") or []:
                    lines.append(f"SIM: {s.get('carrier') or 'unknown carrier'} {s.get('number') or ''}".strip())
            if st.get("last_error"):
                lines.append("Last problem: " + st["last_error"])
            show_text(self, "Connection status", "\n".join(lines))
        self.bg(lambda: get("/status"), done)

    # ---- settings, help

    def settings(self):
        def got(s):
            with SettingsDialog(self, s) as d:
                if d.ShowModal() != wx.ID_OK:
                    return
                new = {"announce": d.announce.GetValue(), "speak_text": d.speak_text.GetValue(),
                       "play_sound": d.play_sound.GetValue(), "phone_alerts": d.phone_alerts.GetValue()}
                redraw = app_settings["date_after"] != d.date_after.GetValue()
                app_settings["date_after"] = d.date_after.GetValue()
                app_settings["keep_in_tray"] = d.keep_in_tray.GetValue()
                for name, chosen in d.sounds.items():
                    app_settings[f"{name}_sound"] = chosen
                autostart = d.autostart.GetValue()
            try:
                save_app_settings(app_settings)
                if autostart != start_with_windows():
                    set_start_with_windows(autostart)
            except OSError as e:
                self.error(f"Could not save the settings: {e}")
            self.bg(lambda: post("/settings", new), lambda r: None)
            if redraw:
                self.conv_keys = []
                self.load_conversations()
                if self.cur is not None:
                    self.load_messages(select=self.selected_message() and self.selected_message()["id"])
        self.bg(lambda: get("/settings"), got)

    def help(self):
        try:
            text = (HERE / "help.txt").read_text(encoding="utf-8")
        except OSError as e:
            text = f"The help file could not be read: {e}"
        show_text(self, "Google Messages help", text)

    # ---- window and tray

    def about(self):
        text = (f"Google Messages for Windows\nVersion {VERSION}\n\n"
                "Reads and sends the text messages on your Android phone, in a plain window made for screen readers.\n\n"
                "By Martin Courcelles.\n"
                f"Web page: {WEB_PAGE}\n\n"
                "Free software under the GNU Affero General Public License, version 3; see the LICENSE file beside "
                "the program. The connection to the phone uses libgm from mautrix-gmessages, and speech uses Tolk.\n\n"
                "This is not a Google product.")
        with ButtonDialog(self, "About Google Messages", text,
                          ("Check for &updates", self.check_for_updates),
                          ("&Web page", lambda: webbrowser.open(WEB_PAGE))) as d:
            d.ShowModal()

    def check_for_updates(self):
        if self.checking:
            return
        self.checking = True
        say("Checking for updates")

        def parent():
            return wx.GetActiveWindow() or self

        def done(found):
            self.checking = False
            version, news = found
            if version_key(version) <= version_key(VERSION):
                wx.MessageBox(f"You have the newest version, {VERSION}." if version_key(version) == version_key(VERSION)
                              else f"You have version {VERSION}, which is newer than the one on GitHub, {version}.",
                              "Check for updates", wx.OK | wx.ICON_INFORMATION, parent())
                return
            text = (f"Version {version} is available. You have {VERSION}.\n\n"
                    "To update: press Download, which opens in your web browser. When it has downloaded, exit this "
                    f"program with Control+Q, then unzip over the old version in {HERE.parent}. "
                    "Your pairing and settings are kept.\n\n"
                    f"What's new:\n\n{news}")
            with ButtonDialog(parent(), "Update available", text,
                              ("&Download", lambda: webbrowser.open(DOWNLOAD_URL))) as d:
                d.ShowModal()

        def failed(err):
            self.checking = False
            wx.MessageBox("Could not check for updates. " + err, "Check for updates", wx.OK | wx.ICON_ERROR, parent())
        self.bg(latest_release, done, failed)

    def hide_to_tray(self):
        announcer.window_changed()
        self.Hide()
        say(f"Google Messages is still running. Press {HOTKEY_TEXT} to bring it back.")

    def bring_back(self):
        if self.IsIconized():
            self.Iconize(False)
        self.Show()
        self.Raise()
        # Windows only hands focus to a window that asks while it has the user's attention
        ctypes.windll.user32.SetForegroundWindow(self.GetHandle())
        self.conv_list.SetFocus()

    def on_close(self, e):
        if e.CanVeto() and app_settings["keep_in_tray"] and not self.closing:
            e.Veto()
            self.hide_to_tray()
            return
        self.quit()

    def quit(self):
        if self.closing:
            return
        self.closing = True
        for timer in (self.refresh_timer, self.catch_up_timer, self.say_timer):
            timer.Stop()
        self.UnregisterHotKey(self.HOTKEY_ID)
        self.tray.RemoveIcon()
        self.tray.Destroy()
        self.daemon.stop()
        self.Destroy()


def main():
    start_hidden = "--tray" in sys.argv
    app = wx.App()

    def on_activate(e):  # every window and dialog, coming to the front or leaving it
        announcer.window_changed()
        e.Skip()
    app.Bind(wx.EVT_ACTIVATE, on_activate)
    checker = wx.SingleInstanceChecker("GoogleMessagesForWindows-" + wx.GetUserId())
    tolk.load()
    if checker.IsAnotherRunning():
        say(f"Google Messages is already running. Press {HOTKEY_TEXT} to bring it up.")
        time.sleep(3)
        return
    if not DAEMON_EXE.exists():
        wx.MessageBox(f"{DAEMON_EXE.name} is missing from {HERE}.", APP_NAME, wx.OK | wx.ICON_ERROR)
        return
    attachments.clear_temp()
    daemon = Daemon()
    try:
        daemon.start()
    except ApiError as e:
        wx.MessageBox(str(e), APP_NAME, wx.OK | wx.ICON_ERROR)
        daemon.stop()
        return
    frame = MainFrame(daemon, start_hidden)
    if start_hidden:
        say("Google Messages started.")
    app.MainLoop()
    tolk.unload()


if __name__ == "__main__":
    main()
