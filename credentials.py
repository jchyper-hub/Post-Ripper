"""Read an existing matching API login from Windows Credential Manager."""

import ctypes
import json
import os
from ctypes import wintypes


class CredentialError(RuntimeError):
    pass


def load_saved_login():
    if os.name != "nt":
        raise CredentialError("Saved sign-in requires Windows. Enter the API password instead.")

    class Credential(ctypes.Structure):
        _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD),
                    ("TargetName", wintypes.LPWSTR), ("Comment", wintypes.LPWSTR),
                    ("LastWritten", wintypes.FILETIME), ("CredentialBlobSize", wintypes.DWORD),
                    ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)), ("Persist", wintypes.DWORD),
                    ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
                    ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR)]

    api = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
    api.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(Credential))]
    api.CredReadW.restype = wintypes.BOOL
    api.CredFree.argtypes = [ctypes.c_void_p]
    pointer = ctypes.POINTER(Credential)()
    if not api.CredReadW("Post Ripper API Connection", 1, 0, ctypes.byref(pointer)):
        raise CredentialError("No shared saved API login is available. Enter the password instead.")
    try:
        item = pointer.contents
        if not item.CredentialBlob or not 0 < item.CredentialBlobSize <= 8192:
            raise ValueError
        raw = json.loads(ctypes.string_at(item.CredentialBlob, item.CredentialBlobSize).decode("utf-8"))
        if not isinstance(raw, dict) or raw.get("version") != 1:
            raise ValueError
        if not all(isinstance(raw.get(key), str) and raw[key] for key in ("clientId", "catchUsername", "catchPassword")):
            raise ValueError
        return {key: raw[key] for key in ("clientId", "catchUsername", "catchPassword")}
    except (ValueError, UnicodeError, AttributeError):
        raise CredentialError("The saved API login could not be read safely. Enter the password instead.") from None
    finally:
        api.CredFree(pointer)
