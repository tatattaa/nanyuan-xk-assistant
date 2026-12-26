"""Windows DPAPI 加解密（仅标准库 ctypes）。

密文绑定当前 Windows 用户：换 Windows 用户或换机后解不开，由界面提示重输。
绝不在日志/接口里返回明文。
"""

from __future__ import annotations

import base64
import ctypes
import sys
from ctypes import wintypes


class DPAPIError(RuntimeError):
    """DPAPI 不可用或加解密失败。"""


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_byte)),
    ]


_CRYPTPROTECT_UI_FORBIDDEN = 0x01


def _blob(data: bytes):
    # 至少 1 字节，避免空密码时 create_string_buffer 报错
    buf = ctypes.create_string_buffer(data, max(len(data), 1))
    return _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte))), buf


def _call(fn, blob_in: _DATA_BLOB) -> bytes:
    out = _DATA_BLOB()
    ok = fn(
        ctypes.byref(blob_in),
        None,
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out),
    )
    if not ok:
        raise DPAPIError(f"DPAPI 调用失败（WinError {ctypes.get_last_error()}）")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        try:
            ctypes.windll.kernel32.LocalFree(
                ctypes.cast(out.pbData, ctypes.c_void_p)
            )
        except (AttributeError, OSError):
            pass


def _require_windows() -> None:
    if sys.platform != "win32":
        raise DPAPIError("DPAPI 仅支持 Windows")


def protect(text: str) -> str:
    """明文 -> base64(DPAPI 密文)。"""
    _require_windows()
    blob, _buf = _blob(text.encode("utf-8"))
    return base64.b64encode(
        _call(ctypes.windll.crypt32.CryptProtectData, blob)
    ).decode("ascii")


def unprotect(token: str) -> str:
    """base64(DPAPI 密文) -> 明文；失败抛 DPAPIError。"""
    _require_windows()
    try:
        raw = base64.b64decode(token.encode("ascii"), validate=True)
    except (ValueError, UnicodeError) as e:
        raise DPAPIError(f"密文格式错误: {e}") from e
    blob, _buf = _blob(raw)
    return _call(ctypes.windll.crypt32.CryptUnprotectData, blob).decode("utf-8")
