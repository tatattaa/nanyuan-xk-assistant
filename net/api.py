"""校园网自动登录的 HTTP 接口（/api/net/*）。

与抢课完全独立：不读写 RUNTIME，不参与 /api/state，不影响开始/停止按钮。
密码只写不读 —— 任何响应都不含明文或密文。
"""

from __future__ import annotations

import sys

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from . import autostart, config as cfg, flow, secret, service

router = APIRouter(prefix="/api/net", tags=["net"])


class NetConfigBody(BaseModel):
    username: str = ""
    password: str | None = None
    service: str = ""
    autostart: bool | None = None


class NetAutostartBody(BaseModel):
    enabled: bool


def _require_enabled() -> None:
    if not cfg.is_enabled():
        raise HTTPException(
            status_code=409,
            detail={"kind": "net_disabled", "message": cfg.disabled_reason()},
        )


def _status() -> dict:
    return {
        "enabled": cfg.is_enabled(),
        "reason": cfg.disabled_reason(),
        "platform_ok": sys.platform == "win32",
        "config": cfg.public(),
        "autostart": autostart.health(),
        "last": cfg.last_result() or None,
        "job": service.snapshot(),
    }


@router.get("/status")
def net_status():
    return _status()


@router.post("/config")
def net_config(body: NetConfigBody):
    _require_enabled()
    username = body.username.strip()
    if not username:
        # 不做「空学号也照存」：那会在状态没读到、输入框还空着时把已有配置抹掉
        raise HTTPException(
            status_code=400,
            detail={"kind": "net_config", "message": "请先填学号"},
        )
    data = cfg.load()
    data["username"] = username
    data["service"] = body.service.strip()

    new_password = body.password if body.password else ""
    if new_password:
        try:
            data["password_dpapi"] = secret.protect(new_password)
        except secret.DPAPIError as e:
            raise HTTPException(
                status_code=500,
                detail={"kind": "dpapi_error", "message": str(e)},
            ) from e
        data["saved_at"] = flow.now_text()

    if body.autostart is True and not data.get("password_dpapi"):
        raise HTTPException(
            status_code=400,
            detail={"kind": "net_config", "message": "开启开机自启前请先填密码"},
        )

    try:
        cfg.save(data)
    except OSError as e:
        raise HTTPException(
            status_code=500,
            detail={"kind": "net_config", "message": f"保存配置失败：{e}"},
        ) from e

    if body.autostart is not None:
        if not autostart.available():
            if body.autostart:
                raise HTTPException(
                    status_code=400,
                    detail={"kind": "net_autostart", "message": "当前系统不支持开机自启"},
                )
        else:
            try:
                if body.autostart:
                    autostart.enable()
                else:
                    autostart.disable()
            except OSError as e:
                raise HTTPException(
                    status_code=500,
                    detail={
                        "kind": "net_autostart",
                        "message": f"写入开机自启失败：{e}",
                    },
                ) from e

    return _status()


@router.post("/autostart")
def net_autostart(body: NetAutostartBody):
    """开机自启开关单独生效：勾选/取消立刻写/删 Run 项，不依赖「保存」。

    🔴 取消时**只删本工具那一条** Run 值，不碰别的启动项；没有开机项 = 开机
    不会启动任何与校园网有关的进程。
    """
    _require_enabled()
    if not autostart.available():
        raise HTTPException(
            status_code=400,
            detail={"kind": "net_autostart", "message": "当前系统不支持开机自启"},
        )
    if body.enabled:
        if not cfg.public().get("has_password"):
            raise HTTPException(
                status_code=400,
                detail={"kind": "net_config", "message": "开启开机自启前请先保存密码"},
            )
        try:
            autostart.enable()
        except OSError as e:
            raise HTTPException(
                status_code=500,
                detail={"kind": "net_autostart", "message": f"写入开机自启失败：{e}"},
            ) from e
    else:
        try:
            autostart.disable()
        except OSError as e:
            raise HTTPException(
                status_code=500,
                detail={"kind": "net_autostart", "message": f"删除开机自启失败：{e}"},
            ) from e
    return _status()


@router.post("/test")
def net_test():
    _require_enabled()
    if not cfg.public().get("has_password"):
        raise HTTPException(
            status_code=400,
            detail={"kind": "net_config", "message": "请先保存校园网密码"},
        )
    if not service.start("test", wait_ip_s=30.0):
        raise HTTPException(
            status_code=409,
            detail={"kind": "net_busy", "message": "已有一次认证在跑，请稍候"},
        )
    return {"ok": True, "job": service.snapshot()}
