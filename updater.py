"""Help menu parts for our Windows programs: About, and updates from GitHub.

Nothing in here is about one program, so the file can be copied to another
as it is. The program:
  - makes one Updates object for its main window, and puts About, "Check for
    updates" and the "when it starts" check item in its Help menu;
  - calls finish_update() first thing in main(), and stops if it's True;
  - publishes releases on a public GitHub repository, tagged v1.2.3, with a
    zip holding one folder: the PyInstaller folder build, exe at the top.

How an update goes in: the zip is downloaded and checked against GitHub's
checksum, and unpacked in the program's own AppData folder. The new exe is
started from there with --finish-update. It waits for the old one to close,
puts the new files over the old (or everything back, if anything goes
wrong), and starts the program again. Settings aren't in that folder."""
import ctypes
import hashlib
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
import zipfile

import wx

FINISH = "--finish-update"
UPDATED = "--updated"
FAILED = "--update-failed"
BACKUP = "update-backup"    # in the program's folder, while its files are replaced


def version_key(version):
    """1.10.0 is newer than 1.9, and 1.5 is the same as 1.5.0."""
    numbers = [int(n) for n in re.findall(r"\d+", version)[:3]]
    return tuple(numbers + [0] * (3 - len(numbers)))


def latest_release(repo, asset_name):
    """The newest release on GitHub. Only asks for public information."""
    import requests
    try:
        reply = requests.get(f"https://api.github.com/repos/{repo}/releases/latest", timeout=15,
                             headers={"Accept": "application/vnd.github+json", "User-Agent": "update-check"})
    except requests.RequestException:
        raise RuntimeError("Could not reach GitHub. Check your internet connection.") from None
    if reply.status_code in (403, 429):
        raise RuntimeError("GitHub is busy. Try again in an hour.")
    if reply.status_code != 200:
        raise RuntimeError(f"GitHub answered with error {reply.status_code}.")
    data = reply.json()
    asset = next((a for a in data.get("assets") or [] if a["name"] == asset_name), None)
    return {'version': data["tag_name"].lstrip("vV"), 'news': plain(data.get("body") or ""),
            'page': data["html_url"], 'url': asset and asset["browser_download_url"],
            'size': asset["size"] if asset else 0, 'digest': (asset or {}).get("digest") or ""}


def plain(markdown):
    """Release notes without the Markdown signs, and without the part about
    downloading and running it, which the update does for you."""
    text = re.split(r"(?mi)^#+\s*download and run", markdown.replace("\r\n", "\n"))[0]
    text = re.sub(r"(?m)^#+\s*", "", text)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1 (\2)", text)
    return text.strip()


def remove(folder):
    """Remove one of the updater's own folders. The program that was using it
    may still be closing, so this tries for a while."""
    for _ in range(10):
        shutil.rmtree(folder, ignore_errors=True)
        if not os.path.exists(folder):
            return
        time.sleep(1)


def download(release, staging, exe_name, progress):
    """Fetch, check and unpack a release. Returns the unpacked folder."""
    import requests
    kind, _, wanted = release['digest'].partition(":")
    if kind != "sha256" or not wanted:
        raise RuntimeError("GitHub didn't give a checksum for the download.")
    shutil.rmtree(staging, ignore_errors=True)
    os.makedirs(staging, exist_ok=True)
    path = os.path.join(staging, "update.zip")
    digest, done = hashlib.sha256(), 0
    with requests.get(release['url'], stream=True, timeout=30, headers={"User-Agent": "update-check"}) as reply:
        reply.raise_for_status()
        with open(path, "wb") as f:
            for chunk in reply.iter_content(256 * 1024):
                f.write(chunk)
                digest.update(chunk)
                done += len(chunk)
                if release['size']:
                    progress(done * 100 // release['size'])
    if digest.hexdigest() != wanted.lower():
        raise RuntimeError("The download was damaged.")
    new = os.path.join(staging, "new")
    with zipfile.ZipFile(path) as z:
        z.extractall(new)
    os.remove(path)
    for folder in [new] + [os.path.join(new, name) for name in os.listdir(new)]:
        if os.path.isfile(os.path.join(folder, exe_name)):
            return folder
    raise RuntimeError(f"The download has no {exe_name} in it.")


def can_write(folder):
    try:
        path = os.path.join(folder, f"update-test-{os.getpid()}.tmp")
        with open(path, "w"):
            pass
        os.remove(path)
        return True
    except OSError:
        return False


def start(exe, *arguments):
    """Start an exe as a program of its own: without the reset, PyInstaller
    would have it use this one's files."""
    subprocess.Popen([exe, *arguments], cwd=os.path.dirname(exe), close_fds=True,
                     env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"))


# --- In the new exe, started from the unpacked download ---

def wait_for(pid, seconds):
    """Wait for another program to finish. True once it has."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.OpenProcess(0x00100000, False, pid)   # SYNCHRONIZE
    if not handle:
        return True
    try:
        return kernel.WaitForSingleObject(handle, int(seconds * 1000)) == 0
    finally:
        kernel.CloseHandle(handle)


def patiently(action, *arguments):
    """Antivirus programs hold on to new files for a moment."""
    for attempt in range(20):
        try:
            return action(*arguments)
        except OSError:
            if attempt == 19:
                raise
            time.sleep(0.5)


def replace_files(source, target):
    """Copy source's files over target's. If one can't be, put them all back.
    Files of your own in target are left alone."""
    backup = os.path.join(target, BACKUP)
    if os.path.exists(backup):
        remove(backup)
    moved, added = [], []
    try:
        for folder, _, names in os.walk(source):
            inside = os.path.relpath(folder, source)
            os.makedirs(os.path.join(target, inside), exist_ok=True)
            for name in names:
                old = os.path.normpath(os.path.join(target, inside, name))
                if os.path.exists(old):
                    saved = os.path.normpath(os.path.join(backup, inside, name))
                    os.makedirs(os.path.dirname(saved), exist_ok=True)
                    patiently(os.replace, old, saved)
                    moved.append((old, saved))
                else:
                    added.append(old)
                patiently(shutil.copy2, os.path.join(folder, name), old)
    except Exception:
        for path in added:
            if os.path.exists(path):
                patiently(os.remove, path)
        for old, saved in reversed(moved):
            patiently(os.replace, saved, old)
        raise


def finish_update(app_name):
    """Call first in main(). True if this was the new exe putting itself in
    place, so main() has nothing else to do."""
    if len(sys.argv) < 5 or sys.argv[1] != FINISH:
        return False
    target, pid, exe_name = sys.argv[2], int(sys.argv[3]), os.path.basename(sys.argv[4])
    app = wx.App(False)
    # In front, so Windows lets the program come to the front when it starts.
    window = wx.Frame(None, title=f"Updating {app_name}", size=(400, 120))
    wx.StaticText(window, label=f"Updating {app_name}. It will start again in a moment.", pos=(12, 12))
    window.Show()
    window.Raise()

    def work():
        result = UPDATED
        try:
            if not wait_for(pid, 60):
                raise RuntimeError("the old version didn't close")
            replace_files(os.path.dirname(sys.executable), target)
        except Exception as e:
            result = f"{FAILED}={e}"

        def end():
            try:
                start(os.path.join(target, exe_name), result)
            finally:
                wx.CallLater(1500, window.Destroy)
        wx.CallAfter(end)
    threading.Thread(target=work, daemon=True).start()
    app.MainLoop()
    return True


# --- In the program ---

class TextDialog(wx.Dialog):
    """Text to read at your own pace, with buttons below it. ShowModal gives
    the pressed button's id, or wx.ID_CANCEL for Escape."""

    def __init__(self, parent, title, text, buttons):
        super().__init__(parent, title=title, size=(640, 440),
                         style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        box = wx.TextCtrl(self, value=text, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_RICH2)
        box.SetName(title)
        row = wx.BoxSizer(wx.HORIZONTAL)
        for id, label in buttons:
            button = wx.Button(self, id, label)
            button.Bind(wx.EVT_BUTTON, lambda event, id=id: self.EndModal(id))
            row.Add(button, 0, wx.LEFT, 8)
        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer.Add(box, 1, wx.EXPAND | wx.ALL, 8)
        sizer.Add(row, 0, wx.ALIGN_RIGHT | wx.ALL, 8)
        self.SetSizer(sizer)
        self.SetEscapeId(wx.ID_CANCEL)
        box.SetInsertionPoint(0)
        box.SetFocus()


class Updates:
    """Checks for, offers and installs updates for one main window.

    say(text) speaks a message. get(key, default) and put(key, value) read
    and save a setting. data_folder is the program's own AppData folder.
    quit() closes the program, if closing the window doesn't. occupied()
    says whether something unfinished, such as a half-typed message, is in
    the main window; updates wait until it isn't."""

    RETRIES = 5    # at the start, in case the internet isn't there yet

    def __init__(self, frame, name, version, repo, asset, about, say, get, put, data_folder,
                 quit=None, occupied=None):
        self.frame, self.name, self.version = frame, name, version
        self.repo, self.asset, self.about_text = repo, asset, about
        self.say, self.get, self.put = say, get, put
        self.staging = os.path.join(data_folder, "Update")
        self.page = f"https://github.com/{repo}"
        self.quit = quit or frame.Close
        self.occupied = occupied or (lambda: False)
        self.retries = self.RETRIES
        self.busy = False
        self.percent = None    # how far a download has got

    def started(self):
        """Call once the main window is up."""
        for argument in sys.argv[1:]:
            if argument == UPDATED:
                wx.CallLater(2500, self.say, f"{self.name} is now version {self.version}.")
            elif argument.startswith(FAILED):
                reason = argument.partition("=")[2]
                wx.CallLater(1500, self._message, f"The update could not be installed: {reason}. "
                             f"You still have version {self.version}.", wx.ICON_ERROR)
        if getattr(sys, "frozen", False):
            # What the last update left behind.
            leftovers = [self.staging, os.path.join(os.path.dirname(sys.executable), BACKUP)]
            self.cleaner = threading.Thread(target=lambda: [remove(f) for f in leftovers if os.path.exists(f)],
                                            daemon=True)
            self.cleaner.start()
        if self.at_start() and not any(a.startswith(FAILED) for a in sys.argv[1:]):
            wx.CallLater(3000, self.check, False)

    def at_start(self):
        return self.get('check_updates', True)

    def toggle_at_start(self):
        on = not self.at_start()
        self.put('check_updates', on)
        self.say(f"{self.name} will check for updates when it starts." if on
                 else f"{self.name} won't check for updates when it starts.")

    def _message(self, text, icon=wx.ICON_INFORMATION):
        wx.MessageBox(text, f"{self.name} updates", wx.OK | icon, self.frame)

    def about(self):
        web, check = wx.NewIdRef(), wx.NewIdRef()
        with TextDialog(self.frame, f"About {self.name}",
                        f"{self.name}\nVersion {self.version}\n\n{self.about_text}\n\nWeb page: {self.page}",
                        [(check, "Check for &updates"), (web, "&Web page"), (wx.ID_CANCEL, "Close")]) as dialog:
            pressed = dialog.ShowModal()
        if pressed == web.GetId():
            webbrowser.open(self.page)
        elif pressed == check.GetId():
            self.check()

    def check(self, asked=True):
        """Look for a newer version. When it wasn't asked for, only speak up
        if there is one."""
        if self.busy:
            if asked:
                self.say("Already checking for updates." if self.percent is None
                         else f"Downloading the update, {self.percent} percent.")
            return
        self.busy = True
        if asked:
            self.say("Checking for updates...")

        def worker():
            try:
                release, error = latest_release(self.repo, self.asset), None
            except Exception as e:
                release, error = None, e
            wx.CallAfter(self._checked, release, error, asked)
        threading.Thread(target=worker, daemon=True).start()

    def _checked(self, release, error, asked):
        if not self.frame:
            return
        if error or version_key(release['version']) <= version_key(self.version):
            self.busy = False
            if asked and error:
                self._message(f"Could not check for updates. {error}", wx.ICON_ERROR)
            elif error and self.retries:
                self.retries -= 1
                wx.CallLater(60 * 1000, self.check, False)
            elif asked:
                self._message(f"You have the newest version, {self.version}.")
        elif not asked and self.get('skip_version', None) == release['version']:
            self.busy = False
        else:
            self._when_free(lambda: self._offer(release), asked)

    def _when_free(self, action, even_occupied=False):
        """Run action once you're in the program's main window, not typing in
        one of its boxes, in the middle of something, or using another
        program."""
        if not self.frame:
            return
        if self.frame.IsActive() and self.frame.IsEnabled() and (even_occupied or not self.occupied()):
            action()
        else:
            wx.CallLater(1000, self._when_free, action, even_occupied)

    def _offer(self, release):
        here = os.path.dirname(sys.executable)
        installs = bool(getattr(sys, "frozen", False) and release['url'] and can_write(here))
        how = (f"Press Update now, and {self.name} downloads it ({release['size'] / 1048576:.0f} megabytes), "
               "installs it and starts again. You can keep going while it downloads. Your settings are kept."
               if installs else "This copy can't update itself. Press Download page to get it in your web browser.")
        yes, skip = wx.NewIdRef(), wx.NewIdRef()
        with TextDialog(self.frame, f"{self.name} update available",
                        f"{self.name} {release['version']} is available. You have {self.version}.\n\n{how}\n\n"
                        f"{release['news']}",
                        [(yes, "&Update now" if installs else "&Download page"),
                         (skip, "&Skip this version"), (wx.ID_CANCEL, "&Not now")]) as dialog:
            pressed = dialog.ShowModal()
        if pressed == yes.GetId() and installs:
            self._install(release, here)
            return
        self.busy = False
        if pressed == yes.GetId():
            webbrowser.open(release['page'])
        elif pressed == skip.GetId():
            self.put('skip_version', release['version'])
            self.say(f"Skipping {release['version']}. Check for updates in the Help menu still offers it.")

    def _install(self, release, here):
        self.percent = 0
        self.say("Downloading the update...")
        exe_name = os.path.basename(sys.executable)

        def progress(percent):
            if percent // 25 > self.percent // 25 and percent < 100:
                wx.CallAfter(self.say, f"Update {percent} percent.")
            self.percent = percent

        def worker():
            try:
                if getattr(self, 'cleaner', None):
                    self.cleaner.join()
                folder = download(release, self.staging, exe_name, progress)
            except Exception as e:
                wx.CallAfter(self._not_installed, e)
                return
            wx.CallAfter(self._downloaded, os.path.join(folder, exe_name), here, exe_name)
        threading.Thread(target=worker, daemon=True).start()

    def _downloaded(self, new_exe, here, exe_name):
        if self.frame and self.occupied():
            self.say("The update is ready. It will be installed once you've finished what you're writing.")
        self._when_free(lambda: self._hand_over(new_exe, here, exe_name))

    def _not_installed(self, error):
        self.busy, self.percent = False, None
        if self.frame:
            self._message(f"The update could not be installed. {error} You still have version {self.version}.",
                          wx.ICON_ERROR)

    def _hand_over(self, new_exe, here, exe_name):
        self.say(f"Installing the update. {self.name} will start again.")
        try:
            start(new_exe, FINISH, here, str(os.getpid()), exe_name)
        except OSError as e:
            self._not_installed(e)
            return
        self.quit()
