"""Minimal ctypes wrapper for Tolk, which sends text to JAWS, NVDA and other
screen readers, falling back to SAPI when none is running."""
import ctypes
import os

_HERE = os.path.dirname(os.path.abspath(__file__))
_dll = None


def load():
    global _dll
    # Tolk loads nvdaControllerClient64.dll and SAAPI64.dll by name, so make
    # sure Windows looks for them next to this file.
    ctypes.windll.kernel32.SetDllDirectoryW(_HERE)
    _dll = ctypes.cdll.LoadLibrary(os.path.join(_HERE, "Tolk.dll"))
    _dll.Tolk_TrySAPI.argtypes = [ctypes.c_bool]
    _dll.Tolk_DetectScreenReader.restype = ctypes.c_wchar_p
    _dll.Tolk_Output.argtypes = [ctypes.c_wchar_p, ctypes.c_bool]
    _dll.Tolk_Output.restype = ctypes.c_bool
    _dll.Tolk_Silence.restype = ctypes.c_bool
    _dll.Tolk_TrySAPI(True)
    _dll.Tolk_Load()


def unload():
    if _dll:
        _dll.Tolk_Unload()


def screen_reader():
    return _dll.Tolk_DetectScreenReader() if _dll else None


def speak(text, interrupt=True):
    if _dll:
        _dll.Tolk_Output(text, interrupt)


def silence():
    if _dll:
        _dll.Tolk_Silence()
