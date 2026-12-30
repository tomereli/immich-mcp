# -*- coding: utf-8 -*-
"""The thumbnail Windows Explorer shows for a file, HEIC and video included."""
from __future__ import annotations

import ctypes
import uuid
from ctypes import wintypes
from typing import Any, Optional

from PIL import Image

_THUMBNAIL_ONLY, _IN_CACHE_ONLY = 0x8, 0x10  # SIIGBF
_FACTORY = uuid.UUID("bcc18b79-ba16-442f-80c4-8a59c30c463b").bytes_le  # IShellItemImageFactory
_RELEASE, _GET_IMAGE = 2, 3  # where they stand in its table


class _Bitmap(ctypes.Structure):
    _fields_ = [("type", wintypes.LONG), ("width", wintypes.LONG), ("height", wintypes.LONG),
                ("row", wintypes.LONG), ("planes", wintypes.WORD), ("bits", wintypes.WORD),
                ("data", ctypes.c_void_p)]


class _Header(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("width", wintypes.LONG), ("height", wintypes.LONG),
                ("planes", wintypes.WORD), ("bits", wintypes.WORD), ("compression", wintypes.DWORD),
                ("image", wintypes.DWORD), ("x", wintypes.LONG), ("y", wintypes.LONG),
                ("used", wintypes.DWORD), ("important", wintypes.DWORD)]


def _method(thing: ctypes.c_void_p, at: int, returns: Any, *takes: Any) -> Any:
    table = ctypes.cast(ctypes.cast(thing, ctypes.POINTER(ctypes.c_void_p))[0],
                        ctypes.POINTER(ctypes.c_void_p))
    return ctypes.WINFUNCTYPE(returns, ctypes.c_void_p, *takes)(table[at])


def get(path: str, edge: int, cached_only: bool) -> Optional[Image.Image]:
    ole, shell = ctypes.OleDLL("ole32"), ctypes.OleDLL("shell32")
    shell.SHCreateItemFromParsingName.argtypes = [
        wintypes.LPCWSTR, ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
    try:
        ole.CoInitialize(None)
        started = True
    except OSError:
        started = False  # the thread is set up already, in the other mode
    factory = ctypes.c_void_p()
    try:
        shell.SHCreateItemFromParsingName(path, None, _FACTORY, ctypes.byref(factory))
        handle = wintypes.HBITMAP()
        _method(factory, _GET_IMAGE, ctypes.HRESULT, wintypes.SIZE, ctypes.c_int,
                ctypes.POINTER(wintypes.HBITMAP))(
            factory, wintypes.SIZE(edge, edge),
            _THUMBNAIL_ONLY | (_IN_CACHE_ONLY if cached_only else 0), ctypes.byref(handle))
        return _image(handle)
    except OSError:
        return None  # there is no thumbnail for it
    finally:
        if factory:
            _method(factory, _RELEASE, wintypes.ULONG)(factory)
        if started:
            ole.CoUninitialize()


def _image(handle: wintypes.HBITMAP) -> Optional[Image.Image]:
    gdi, user = ctypes.WinDLL("gdi32"), ctypes.WinDLL("user32")
    gdi.GetObjectW.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p]
    gdi.DeleteObject.argtypes = [wintypes.HANDLE]
    gdi.GetDIBits.argtypes = [wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
                              ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT]
    user.GetDC.argtypes, user.GetDC.restype = [wintypes.HWND], wintypes.HDC
    user.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    screen = user.GetDC(None)
    try:
        info = _Bitmap()
        if not gdi.GetObjectW(handle, ctypes.sizeof(info), ctypes.byref(info)):
            return None
        width, height = info.width, abs(info.height)
        header = _Header(ctypes.sizeof(_Header), width, -height, 1, 32)  # top row first
        pixels = ctypes.create_string_buffer(width * height * 4)
        if not gdi.GetDIBits(screen, handle, 0, height, pixels, ctypes.byref(header), 0):
            return None
        return Image.frombytes("RGB", (width, height), pixels.raw, "raw", "BGRX")
    finally:
        user.ReleaseDC(None, screen)
        gdi.DeleteObject(handle)
