"""Files in messages: naming, saving and opening received ones, and the box for ones to send."""

import mimetypes
import os
import shutil
import tempfile
import time
from pathlib import Path

import wx

MAX_SIZE = 100 * 1024 * 1024      # the engine refuses anything bigger too
TEMP_DIR = Path(tempfile.gettempdir()) / "GoogleMessages"

# The usual ending for each type; mimetypes reads the registry, so its answers vary by computer.
EXTENSIONS = {
    "image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png", "image/gif": ".gif", "image/bmp": ".bmp",
    "image/x-ms-bmp": ".bmp", "image/webp": ".webp", "image/heic": ".heic", "image/heif": ".heif",
    "image/avif": ".avif",
    "video/mp4": ".mp4", "video/3gpp": ".3gp", "video/3gpp2": ".3g2", "video/quicktime": ".mov",
    "video/webm": ".webm", "video/x-matroska": ".mkv",
    "audio/aac": ".aac", "audio/amr": ".amr", "audio/mpeg": ".mp3", "audio/mp3": ".mp3", "audio/mpg": ".mp3",
    "audio/mp4": ".m4a", "audio/mp4-latm": ".m4a", "audio/3gpp": ".3gp", "audio/ogg": ".ogg",
    "audio/x-wav": ".wav", "audio/wav": ".wav", "audio/flac": ".flac",
    "text/vcard": ".vcf", "text/x-vcard": ".vcf", "text/calendar": ".ics", "text/x-calendar": ".vcs",
    "text/plain": ".txt", "application/pdf": ".pdf",
}
# Opened straight from a message. Anything else, such as a program, a script, a web page or a zip
# file, can only be saved, so that Enter on a stranger's message can never run something.
SAFE_TO_OPEN = {
    ".jpg", ".jpeg", ".jfif", ".png", ".gif", ".bmp", ".webp", ".heic", ".heif", ".avif", ".tif", ".tiff",
    ".mp4", ".m4v", ".mov", ".3gp", ".3g2", ".webm", ".mkv", ".avi", ".wmv",
    ".mp3", ".m4a", ".aac", ".amr", ".ogg", ".oga", ".opus", ".wav", ".flac", ".wma",
    ".vcf", ".ics", ".vcs", ".txt", ".pdf", ".docx", ".xlsx", ".pptx",
}
RESERVED = {"con", "prn", "aux", "nul"} | {f"{p}{n}" for p in ("com", "lpt") for n in range(1, 10)}


def file_name(attachment, sender="", timestamp=0):
    """A safe Windows file name for a received attachment, with the right ending for its type."""
    raw = (attachment.get("name") or "").replace("\\", "/").rsplit("/", 1)[-1]
    # control and direction-changing characters can disguise what a file really is
    raw = "".join(" " if ch in '<>:"|?*' else ch for ch in raw if ch.isprintable())
    stem, ext = os.path.splitext(raw.strip(" ."))
    mime = (attachment.get("mime") or "").lower()
    right = EXTENSIONS.get(mime)
    if right and ext.lower() != right and mimetypes.guess_type("x" + ext)[0] != mime \
            and EXTENSIONS.get(mimetypes.guess_type("x" + ext)[0] or "") != right:
        stem, ext = (stem + ext if ext else stem), right
    if not stem:
        stamp = time.strftime("%Y-%m-%d %H.%M", time.localtime(timestamp)) if timestamp else ""
        kind = (attachment.get("kind") or "attachment").split(" ")[0]
        stem = " ".join(p for p in (kind, "from", sender, stamp) if p) if sender else kind
        stem = " ".join("".join(" " if ch in '<>:"/\\|?*' or not ch.isprintable() else ch for ch in stem).split())
    if stem.lower().split(".")[0].strip() in RESERVED:
        stem = "_" + stem
    return stem[:120].strip(" .") + ext


def unused_path(path):
    """path, or with (2), (3)... added if there is already a file there."""
    path = Path(path)
    n, free = 2, path
    while free.exists():
        free = path.with_name(f"{path.stem} ({n}){path.suffix}")
        n += 1
    return free


def write_file(path, data):
    """Save a received file, marked as coming from the internet so Windows and Office are careful with it."""
    path = Path(path)
    partial = path.with_name(path.name + ".part")
    try:
        partial.write_bytes(data)
        os.replace(partial, path)
    finally:
        partial.unlink(missing_ok=True)
    try:
        with open(f"{path}:Zone.Identifier", "w") as f:
            f.write("[ZoneTransfer]\nZoneId=3\n")
    except OSError:
        pass  # not an NTFS disk


def safe_to_open(name):
    return os.path.splitext(name)[1].lower() in SAFE_TO_OPEN


def temp_path(name):
    TEMP_DIR.mkdir(exist_ok=True)
    return Path(tempfile.mkdtemp(dir=TEMP_DIR)) / name


def clear_temp():
    """Forget files opened or pasted earlier. One still open in another program stays."""
    shutil.rmtree(TEMP_DIR, ignore_errors=True)


def size_text(size):
    if size >= 1024 * 1024:
        return f"{size / 1024 / 1024:.1f} megabytes"
    return f"{max(1, round(size / 1024))} kilobytes"


def clipboard_files():
    """Paths of files copied in File Explorer, or a copied picture saved to a file; [] for neither."""
    if not wx.TheClipboard.Open():
        return []
    try:
        files = wx.FileDataObject()
        if wx.TheClipboard.IsSupported(wx.DataFormat(wx.DF_FILENAME)) and wx.TheClipboard.GetData(files):
            return list(files.GetFilenames())
        # Word and Excel offer a picture of copied text as well, and there the text is what's wanted
        if wx.TheClipboard.IsSupported(wx.DataFormat(wx.DF_UNICODETEXT)):
            return []
        picture = wx.BitmapDataObject()
        if wx.TheClipboard.IsSupported(wx.DataFormat(wx.DF_BITMAP)) and wx.TheClipboard.GetData(picture):
            path = temp_path("Pasted picture.png")
            if picture.GetBitmap().SaveFile(str(path), wx.BITMAP_TYPE_PNG):
                return [str(path)]
        return []
    finally:
        wx.TheClipboard.Close()


class AttachmentBox:
    """An "Attach files" button and the list of files to send, which only shows when there are some."""

    def __init__(self, parent, say, start_folder=lambda: ""):
        self.parent, self.say, self.start_folder = parent, say, start_folder
        self.paths = []
        self.label = wx.StaticText(parent, label="Files to send, Delete removes one")
        self.list = wx.ListBox(parent, size=(-1, 60))
        self.button = wx.Button(parent, label="&Attach files...")
        self.button.Bind(wx.EVT_BUTTON, lambda e: self.browse())
        self.label.Hide()
        self.list.Hide()

    def add_to(self, sizer, border):
        sizer.Add(self.label, 0, wx.LEFT, border)
        sizer.Add(self.list, 0, wx.EXPAND | wx.ALL, border)

    def browse(self):
        with wx.FileDialog(self.parent, "Attach files", defaultDir=self.start_folder(),
                           wildcard="All files|*.*",
                           style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST | wx.FD_MULTIPLE) as d:
            if d.ShowModal() != wx.ID_OK:
                return False
            paths = d.GetPaths()
        return self.add(paths)

    def add(self, paths):
        added, problems = [], []
        for path in paths:
            name = os.path.basename(path)
            try:
                size = os.path.getsize(path)
            except OSError:
                problems.append(f"{name} could not be read.")
                continue
            if os.path.isdir(path):
                problems.append(f"{name} is a folder. Only files can be sent.")
            elif size == 0:
                problems.append(f"{name} is empty.")
            elif size > MAX_SIZE:
                problems.append(f"{name} is bigger than 100 megabytes.")
            elif path not in self.paths:
                self.paths.append(path)
                added.append(name)
        if added:
            self.refresh(len(self.paths) - 1)
            self.say("Attached " + (added[0] if len(added) == 1 else f"{len(added)} files"))
        if problems:
            wx.MessageBox("\n".join(problems), "Attach files", wx.OK | wx.ICON_INFORMATION, self.parent)
        return bool(added)

    def remove_selected(self):
        i = self.list.GetSelection()
        if 0 <= i < len(self.paths):
            name = os.path.basename(self.paths.pop(i))
            self.refresh(i)
            self.say(f"Removed {name}")

    def remove(self, path):
        if path in self.paths:
            self.paths.remove(path)
            self.refresh(0)

    def clear(self):
        self.paths = []
        self.refresh(0)

    def refresh(self, select):
        labels = []
        for path in self.paths:
            try:
                size = ", " + size_text(os.path.getsize(path))
            except OSError:
                size = ""
            labels.append(os.path.basename(path) + size)
        self.list.Set(labels)
        if labels:
            self.list.SetSelection(max(0, min(select, len(labels) - 1)))
        self.label.Show(bool(labels))
        self.list.Show(bool(labels))
        self.parent.Layout()
