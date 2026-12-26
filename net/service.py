"""手动测试的后台任务：同一时间只允许一个认证在跑。"""

from __future__ import annotations

import logging
import threading
import time

from . import flow

logger = logging.getLogger("xk.net")

_lock = threading.Lock()
_state: dict = {
    "running": False,
    "kind": "",
    "started_at": 0.0,
    "finished_at": 0.0,
    "result": None,
}


def start(kind: str = "test", *, wait_ip_s: float = 8.0) -> bool:
    """启动一次认证；已有任务在跑则返回 False。"""
    with _lock:
        if _state["running"]:
            return False
        _state.update(
            running=True,
            kind=kind,
            started_at=time.time(),
            finished_at=0.0,
            result=None,
        )

    def worker() -> None:
        try:
            result = flow.login_once(wait_ip_s=wait_ip_s, log=logger.info)
        except Exception as e:  # flow 内部已经兜底，这里再兜一层
            result = flow.failure("error", f"{type(e).__name__}: {e}")
        with _lock:
            _state.update(
                running=False,
                finished_at=time.time(),
                result=result,
            )

    threading.Thread(target=worker, daemon=True, name="xk-net-auth").start()
    return True


def snapshot() -> dict:
    with _lock:
        out = dict(_state)
        out["result"] = dict(_state["result"]) if _state["result"] else None
        return out
