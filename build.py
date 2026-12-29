"""Build dist/GoogleMessages: GoogleMessages.exe plus the engine, sounds and help beside it.

gmessages-daemon.exe must already be built (see daemon/README.txt); this only packages it.
Run with --with-sounds to copy your own sounds/ folder in as well.
"""
import shutil
import subprocess
import sys
from pathlib import Path

here = Path(__file__).resolve().parent
dist = here / "dist" / "GoogleMessages"
subprocess.run([
    sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--windowed", "--onedir",
    "--name", "GoogleMessages",
    "--add-binary", "Tolk.dll;.", "--add-binary", "SAAPI64.dll;.", "--add-binary", "nvdaControllerClient64.dll;.",
    # extras that requests would use if it had them, but doesn't need
    *[f"--exclude-module={name}" for name in ("cryptography", "OpenSSL", "chardet", "brotli", "setuptools",
                                               "win32api", "curses", "readline")],
    "GoogleMessages.pyw",
], cwd=here, check=True)
for name in ("gmessages-daemon.exe", "help.txt", "Tolk-LICENSE.txt", "LICENSE", "README.md"):
    if (here / name).exists():
        shutil.copy2(here / name, dist / name)
if "--with-sounds" in sys.argv and (here / "sounds").exists():
    # off by default: the sounds are personal and are not part of the published zip
    shutil.copytree(here / "sounds", dist / "sounds", dirs_exist_ok=True, ignore=shutil.ignore_patterns("*.ogg"))
else:
    shutil.rmtree(dist / "sounds", ignore_errors=True)
archive = shutil.make_archive(str(here / "dist" / "GoogleMessages-windows"), "zip", dist.parent, dist.name)
print("Built", dist, "and", archive)
