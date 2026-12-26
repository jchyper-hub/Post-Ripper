"""Keep Windows document handlers independent of the temporary PyInstaller bundle."""
from contextlib import contextmanager
import ctypes
import os
import sys
from threading import RLock


_launch_lock = RLock()


@contextmanager
def external_launch():
    if sys.platform != "win32" or not hasattr(sys, "_MEIPASS"):
        yield
        return

    # SetDllDirectory is process-wide. Limit the change to the launch itself.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.SetDllDirectoryW.argtypes = [ctypes.c_wchar_p]
    kernel.GetDllDirectoryW.argtypes = [ctypes.c_uint32, ctypes.c_wchar_p]
    kernel.GetDllDirectoryW.restype = ctypes.c_uint32
    with _launch_lock:
        previous = ctypes.create_unicode_buffer(32768)
        ctypes.set_last_error(0)
        length = kernel.GetDllDirectoryW(len(previous), previous)
        if length >= len(previous) or (not length and ctypes.get_last_error()):
            raise ctypes.WinError(ctypes.get_last_error())
        if not kernel.SetDllDirectoryW(None):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            yield
        finally:
            if not kernel.SetDllDirectoryW(previous.value or None):
                raise ctypes.WinError(ctypes.get_last_error())


def open_external(path):
    with external_launch():
        os.startfile(path)
