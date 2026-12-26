"""校园 WiFi 切换（开机 / 手动测试前的一次性连接）。

为什么不交给系统：开机时手机热点的优先级常高于校园 WiFi，系统会先连热点，
门户认证就无从谈起（2026-10-27 实测：开机连上热点后，认证被误判成「已联网」）。
这里只在目标 SSID **处于信号范围内**时才发起一次连接；连不上就保持系统
原来的网络，不重试、不断开、不碰密码。
"""

from __future__ import annotations

import re
import time

from . import _proc
from .detector import current_ssid

# 只匹配「SSID 1 : xxx」，不会吃到「BSSID 1 : ...」
SSID_LINE_RE = re.compile(r"^\s*SSID\s+\d+\s*:\s*(.+?)\s*$", re.M)
RADIO_OFF_RE = re.compile(r"软件\s*[：:]?\s*关|Software\s*[：:]?\s*Off", re.I)


def _text(p) -> str:
    raw = p.stdout or b""
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def _run(args: list[str]) -> str:
    try:
        return _text(_proc.run(args, timeout=15))
    except Exception:
        return ""


def radio_off() -> bool:
    return bool(RADIO_OFF_RE.search(_run(["netsh", "wlan", "show", "interfaces"])))


def visible_ssids(text: str | None = None) -> list[str]:
    out = text if text is not None else _run(["netsh", "wlan", "show", "networks"])
    return [m.strip() for m in SSID_LINE_RE.findall(out) if m.strip()]


def ensure_connected(
    ssid: str,
    *,
    wait_s: float = 30.0,
    scan_s: float = 20.0,
    log=lambda msg: None,
) -> tuple[bool, str]:
    """连到指定 SSID；返回 (ok, reason)。ssid 为空 = 不管理 WiFi。

    开机瞬间 WLAN 可能还没扫完，`show networks` 里暂时看不到任何 SSID ——
    所以先给 scan_s 秒等它出现，再决定是「不在范围」还是「发起连接」。
    两种情况都不会断开当前网络，除非真的发出了 connect。
    """
    if not ssid:
        return True, ""
    cur = current_ssid()
    if cur == ssid:
        return True, ""
    if radio_off():
        return False, "WiFi 软件开关处于关闭状态"
    if ssid not in visible_ssids():
        deadline = time.monotonic() + max(0.0, scan_s)
        while time.monotonic() < deadline:
            time.sleep(3.0)
            if ssid in visible_ssids():
                break
    # 🔴 不在信号范围时绝不发 connect：那会把当前热点断掉还连不上，
    #    等于用「本来能上网」换「什么都不通」。
    if ssid not in visible_ssids():
        return False, f"校园 WiFi {ssid} 不在信号范围内（当前 {cur or '未连接'}）"
    log(f"切换 WiFi：{cur or '未连接'} → {ssid}")
    _run(["netsh", "wlan", "connect", f"name={ssid}"])
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        time.sleep(2.0)
        cur = current_ssid()
        if cur == ssid:
            return True, ""
    return False, f"等待 {int(wait_s)} 秒仍未连上 {ssid}（当前 {cur or '未连接'}）"
