"""`serve.py --net-check` 的一次性入口。

开机跑一次，无论成败都退出；不驻留、不建托盘、不占端口。
日志固定写 `<应用根>/logs/net_boot.log`。
"""

from __future__ import annotations

from pathlib import Path

from . import config as cfg, flow


def _file_log(path: Path):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > 1_000_000:
            path.replace(path.with_name(path.name + ".1"))
    except OSError:
        pass

    def log(msg: str) -> None:
        line = f"[{flow.now_text()}] {msg}\n"
        try:
            with path.open("a", encoding="utf-8") as f:
                f.write(line)
        except OSError:
            pass

    return log


# 开机时 Windows 才刚开始连 WiFi、发 DHCP，实测拿到内网 IP 要约 38 秒；
# 原先 30 秒会在 IP 到手前几秒就放弃（2026-10-27 实测）。给足 2 分钟，
# 仍是一次机会 —— 到点没 IP 就退出，不驻留。
BOOT_WAIT_IP_S = 120.0


def run(app_root: Path | str) -> int:
    root = Path(app_root)
    cfg.configure(root, enabled=True, boot=True)
    log = _file_log(root / "logs" / "net_boot.log")
    log("—— 开机校园网认证开始 ——")
    try:
        result = flow.login_once(wait_ip_s=BOOT_WAIT_IP_S, log=log, save=True)
    except Exception as e:
        log(f"✘ 异常: {type(e).__name__}: {e}")
        return 1
    log(("✔ " if result["ok"] else "✘ ") + str(result.get("message", "")))
    return 0 if result["ok"] else 1
