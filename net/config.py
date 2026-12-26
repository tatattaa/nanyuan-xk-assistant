"""校园网自动登录的本地配置。

与抢课完全独立，固定落在应用根的 `state/net/`：
    config.json   学号 + DPAPI 密文 + 运营商后缀
    last.json     最近一次认证结果（给界面展示）
    portal.json   最近成功的门户地址（只做缓存，可随时删）

🔴 不使用 `Path(__file__)` 推导根目录：onefile 下那是 `%TEMP%\\_MEIxxxxx`。
   serve.py 启动时会用 `_app_root()` 调 configure()。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

_ROOT: Path | None = None
_ENABLED = True
_REASON = ""
_BOOT = False

# 开机/测试前要切换到的校园 WiFi。config.json 里写 `"wifi_ssid": ""` 可关闭切换；
# 键不存在时用这个默认值（老配置没这个键 —— 2026-10-27 用户确认校园网名为 NFU）。
DEFAULT_WIFI_SSID = "NFU"
WIFI_CONNECT_WAIT_S = 30.0

# 本校门户（2026-10-27 实测，Dr.COM eportal）。开机头十几秒 DNS 往往还没起来，
# 靠「拦到跳转」认门户会白等；直接打这个地址更稳。config.json 里的
# `"portal_url"` 优先；写 `""` 表示不做这个直连探测。
DEFAULT_PORTAL_URL = "http://172.30.255.34:801"


def configure(
    root: Path | str | None,
    *,
    enabled: bool = True,
    reason: str = "",
    boot: bool = False,
) -> None:
    global _ROOT, _ENABLED, _REASON, _BOOT
    _ROOT = Path(root) if root else None
    _ENABLED = enabled
    _REASON = reason
    _BOOT = boot


def home() -> Path | None:
    """配置目录；None = 本次运行不落盘。

    XK_STATE_DIR 与抢课的落盘目录保持同一套语义（serve.py 按端口注入）：
      · `off`            → 界面实例不落盘（CI / 纯内存自检）
      · 其它路径          → 该目录下的 net/（隔离实例互不污染）
    开机一次性任务不认 `off` —— 它是机器级功能，配置本来就在 state/net。
    """
    raw = os.environ.get("XK_NET_DIR", "").strip()
    if raw:
        return Path(raw)
    state_dir = os.environ.get("XK_STATE_DIR", "").strip()
    if state_dir and not _BOOT:
        if state_dir.lower() == "off":
            return None
        return Path(state_dir) / "net"
    root = _ROOT or Path(__file__).resolve().parent.parent
    return root / "state" / "net"


def is_enabled() -> bool:
    return bool(_ENABLED and home() is not None)


def disabled_reason() -> str:
    if not _ENABLED:
        return _REASON or "此实例不支持校园网自动登录"
    if home() is None:
        return "本次运行关闭了落盘（XK_STATE_DIR=off），无法保存校园网账号"
    return ""


def _path(name: str) -> Path | None:
    h = home()
    return None if h is None else h / name


def _read(path: Path | None) -> dict:
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(path: Path | None, data: dict) -> None:
    if path is None:
        raise OSError("本次运行未启用落盘")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def load() -> dict:
    return _read(_path("config.json"))


def save(data: dict) -> None:
    _write(_path("config.json"), data)


def last_result() -> dict:
    return _read(_path("last.json"))


def save_last_result(data: dict) -> None:
    try:
        _write(_path("last.json"), data)
    except OSError:
        pass


def portal_cache() -> dict:
    return _read(_path("portal.json"))


def save_portal_cache(data: dict) -> None:
    try:
        _write(_path("portal.json"), data)
    except OSError:
        pass


def public() -> dict:
    """给界面的配置摘要 —— 永远不含密码/密文。"""
    d = load()
    return {
        "username": d.get("username", "") or "",
        "has_password": bool(d.get("password_dpapi")),
        "service": d.get("service", "") or "",
        "saved_at": d.get("saved_at", "") or "",
    }
