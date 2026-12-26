"""开机自启：HKCU\\...\\Run 里写一条 `--net-check`，无需管理员权限。

不用 VBS/wscript：打包后的 exe 本身无控制台；源码态用 pythonw.exe。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "NanyuanCampusNet"


def _key() -> str:
    return os.environ.get("XK_NET_RUN_KEY", "").strip() or RUN_KEY


def _value_name() -> str:
    return os.environ.get("XK_NET_RUN_VALUE", "").strip() or VALUE_NAME


def command() -> str:
    """当前应该写进注册表的命令行。"""
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}" --net-check'
    serve_py = Path(__file__).resolve().parent.parent / "serve.py"
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    exe = pythonw if pythonw.exists() else Path(sys.executable)
    return f'"{exe}" "{serve_py}" --net-check'


def _winreg():
    import winreg  # noqa: PLC0415  —— 非 Windows 上 import 会失败

    return winreg


def available() -> bool:
    return sys.platform == "win32"


def _read() -> str:
    winreg = _winreg()
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, _key(), 0, winreg.KEY_READ
        ) as k:
            value, _kind = winreg.QueryValueEx(k, _value_name())
            return str(value or "")
    except FileNotFoundError:
        return ""
    except OSError:
        return ""


def is_enabled() -> bool:
    return bool(_read())


def current_command() -> str:
    return _read()


def _write(cmd: str) -> None:
    winreg = _winreg()
    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER, _key(), 0, winreg.KEY_SET_VALUE
    ) as k:
        winreg.SetValueEx(k, _value_name(), 0, winreg.REG_SZ, cmd)


def _delete() -> None:
    winreg = _winreg()
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, _key(), 0, winreg.KEY_SET_VALUE
        ) as k:
            winreg.DeleteValue(k, _value_name())
    except FileNotFoundError:
        pass
    except OSError:
        pass


def enable() -> None:
    _write(command())


def disable() -> None:
    _delete()


def health() -> dict:
    """给界面展示；任何异常都不外抛。"""
    expected = command()
    if not available():
        return {
            "available": False,
            "enabled": False,
            "command": "",
            "path_ok": True,
            "expected": expected,
        }
    try:
        current = current_command()
        enabled = bool(current)
        return {
            "available": True,
            "enabled": enabled,
            "command": current,
            "path_ok": (not enabled) or (current.strip() == expected.strip()),
            "expected": expected,
        }
    except Exception as e:
        return {
            "available": False,
            "enabled": False,
            "command": "",
            "path_ok": True,
            "expected": expected,
            "error": f"{type(e).__name__}: {e}",
        }
