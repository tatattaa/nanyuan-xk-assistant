"""校园网门户认证编排。

一次机会：切校园 WiFi → 等 IP → 检测 → 定位门户 → 认证 → 复查，
失败不重连、不驻留。不动系统代理，不碰教务令牌。

成功判据 = **门户会话建立**。公网是否可用只作记录 —— 本校账号实测
`is_radius_auth=0`、公网被拦，但校内教务照常可用。
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from urllib.parse import urlsplit

from . import auth, config as cfg, eportal, secret, wifi
from .detector import (
    TEST_HOSTS,
    adapter_info,
    build_opener,
    current_ssid,
    detect_state,
)

logger = logging.getLogger("xk.net")

PORTAL_PORTS = (801, 80)

# 拿到 IP 后等门户就绪的时长。开机切网后 DNS / 路由需要几秒才稳，
# 一次探测失败不代表没有门户（2026-10-27 实测被这个坑到）。
PORTAL_WAIT_S = 45.0

# 被系统切回热点时最多抢回来几次。2026-10-27 21:59:55 实测：连上 NFU 才 12 秒，
# 系统就以「用户要求了不同的连接」断开 NFU 并连回手机热点。
MAX_WIFI_RECLAIM = 3


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _redact(text: str, password: str) -> str:
    text = str(text or "")
    return text.replace(password, "***") if password else text


def _redacting_log(log, password: str):
    def inner(msg: str) -> None:
        log(_redact(msg, password))

    return inner


def _portal_base(url: str) -> str:
    """从任意 URL 取 scheme://host[:port]；测试点域名不算门户。"""
    text = (url or "").strip()
    if text and "://" not in text:
        text = "http://" + text
    sp = urlsplit(text)
    if not sp.netloc or (sp.hostname or "") in TEST_HOSTS:
        return ""
    return f"{sp.scheme or 'http'}://{sp.netloc}"


def _candidates(data: dict, state: dict) -> list[str]:
    out: list[str] = []
    cached = cfg.portal_cache().get("portal_url", "")
    for url in (data.get("portal_url"), cached, state.get("portal_url")):
        base = _portal_base(url)
        if base and base not in out:
            out.append(base)
    return out


def _connect_portal(data: dict, state: dict, source_ip: str, username: str, log):
    for base in _candidates(data, state):
        sp = urlsplit(base)
        client, conf = eportal.discover(
            sp.hostname,
            source_ip,
            username,
            preferred_port=sp.port,
            log=log,
        )
        if client:
            return base, client, conf
    return "", None, {}


def _session(client, username: str, ip: str, mac: str):
    items, msg = client.online_list(username, ip, mac)
    if items:
        return items[0], msg, ""
    return None, msg, ("" if items is not None else (msg or "会话查询失败"))


def _session_desc(sess: dict) -> str:
    if not sess:
        return ""
    return (
        f"会话 {sess.get('online_session', '-')}"
        f" / 上线 {sess.get('online_time', '-')}"
        f" / 流量 上行 {sess.get('uplink_bytes', '?')}B"
        f" 下行 {sess.get('downlink_bytes', '?')}B"
        f" / radius={sess.get('is_radius_auth', '?')}"
    )


def _finish(
    ok: bool,
    stage: str,
    message: str,
    *,
    save: bool,
    adapter: dict | None = None,
    ssid: str = "",
    portal: str = "",
    session: dict | None = None,
    public_ok: bool = False,
) -> dict:
    result = {
        "ok": bool(ok),
        "stage": stage,
        "message": message,
        "at": now_text(),
        "ip": (adapter or {}).get("ip", ""),
        "kind": (adapter or {}).get("kind", ""),
        "ssid": ssid,
        "portal": portal,
        "session": session,
        "radius": str((session or {}).get("is_radius_auth", "")),
        "public_ok": bool(public_ok),
    }
    if save:
        cfg.save_last_result(result)
    return result


def failure(stage: str, message: str, *, save: bool = True) -> dict:
    return _finish(False, stage, message, save=save)


def wait_for_ip(wait_s: float, log) -> dict:
    """等有效内网 IP；wait_s=0 时只查一次。"""
    adapter = adapter_info()
    if adapter["valid"]:
        return adapter
    if wait_s > 0:
        log(f"等待校园网获取内网 IP（最多 {int(wait_s)} 秒）…")
    start = time.monotonic()
    deadline = start + max(0.0, wait_s)
    next_note = 15.0
    while time.monotonic() < deadline:
        time.sleep(2.0)
        adapter = adapter_info()
        if adapter["valid"]:
            return adapter
        elapsed = time.monotonic() - start
        if elapsed >= next_note:
            log(f"  仍在等待内网 IP（已等 {int(elapsed)} 秒）…")
            next_note += 15.0
    return adapter


def login_once(
    *,
    wait_ip_s: float = 5.0,
    log=None,
    save: bool = True,
) -> dict:
    """执行一次完整认证；任何异常都转成失败结果，不向外抛。"""
    base_log = log or logger.info
    password = ""
    try:
        data = cfg.load()
        username = str(data.get("username", "") or "").strip()
        token = str(data.get("password_dpapi", "") or "")
        if not token:
            return _finish(
                False, "no_credentials", "还没有保存校园网密码", save=save
            )
        try:
            password = secret.unprotect(token)
        except secret.DPAPIError as e:
            return _finish(
                False,
                "no_credentials",
                f"密码解密失败（换 Windows 用户或换机后需要重输）：{e}",
                save=save,
            )

        log = _redacting_log(base_log, password)

        # 先切到校园 WiFi：开机时系统往往已经连上手机热点，不切过去就永远
        # 走不到门户（连上了也只会把热点联网误判成「校园网已联网」）。
        wifi_ssid = str(data.get("wifi_ssid", cfg.DEFAULT_WIFI_SSID) or "").strip()
        ok_wifi, wifi_why = wifi.ensure_connected(
            wifi_ssid, wait_s=cfg.WIFI_CONNECT_WAIT_S, log=log
        )
        if not ok_wifi:
            log(f"✘ {wifi_why}")
            return _finish(
                False,
                "wifi",
                wifi_why,
                save=save,
                ssid=current_ssid(),
            )

        adapter = wait_for_ip(wait_ip_s, log)
        ssid = current_ssid() if adapter.get("kind") == "wlan" else ""
        if not adapter.get("valid"):
            detail = adapter.get("ip") or "无 IP"
            reason = (
                "网卡拿到了 169.254 地址（没拿到校园网内网 IP）"
                if str(adapter.get("ip", "")).startswith("169.254.")
                else "没有可用的内网 IP"
            )
            log(f"✘ {reason}: {detail}")
            return _finish(
                False,
                "no_ip",
                f"{reason}（{detail}）",
                save=save,
                adapter=adapter,
                ssid=ssid,
            )

        source_ip = adapter["ip"]
        log(f"检测: {adapter['kind'] or '网卡'} {source_ip}"
            + (f" / WiFi {ssid}" if ssid else ""))

        # 📌 门户地址优先用配置里的，其次用本校实测门户。靠「拦到跳转」才认门户的
        #    前提是系统 DNS 已经可用 —— 开机头十几秒恰好不可用，所以直接打门户更稳。
        raw_portal = data.get("portal_url", None)
        portal_hint = (
            _portal_base(str(raw_portal or ""))
            if raw_portal is not None
            else cfg.DEFAULT_PORTAL_URL
        )

        # 🔴 切网后不能立刻下结论：开机时 DHCP 刚拿到 IP，DNS / 默认路由 / 门户
        #    劫持都还没就绪，第一次探测经常是「未在线且未见门户特征」。
        #    2026-10-27 实测：21:18:24 拿到 IP，21:18:29 就放弃 → 明明校园网已连上却没认证。
        #    这里在 PORTAL_WAIT_S 内反复探测，直到「已联网」或「抓到门户」。
        deadline = time.monotonic() + PORTAL_WAIT_S
        attempt = 0
        reclaims = 0
        st: dict = {}
        while True:
            if attempt and time.monotonic() >= deadline:
                break

            # 系统会把刚连上的校园 WiFi 再切回热点（21:59:55 那次就是），
            # 于是「外网可用」其实是热点的网 —— 不能当成校园网认证成功。
            if wifi_ssid:
                ssid = current_ssid()
                if ssid != wifi_ssid:
                    if reclaims >= MAX_WIFI_RECLAIM:
                        why = (f"校园 WiFi {wifi_ssid} 被系统切到"
                               f"「{ssid or '未连接'}」，认证未完成")
                        log(f"✘ {why}")
                        return _finish(False, "wifi_lost", why, save=save,
                                       adapter=adapter, ssid=ssid)
                    reclaims += 1
                    log(f"  已切到「{ssid or '未连接'}」，切回 {wifi_ssid}"
                        f"（第 {reclaims} 次）…")
                    ok_wifi, wifi_why = wifi.ensure_connected(
                        wifi_ssid, wait_s=cfg.WIFI_CONNECT_WAIT_S, log=log
                    )
                    if not ok_wifi:
                        log(f"✘ {wifi_why}")
                        return _finish(False, "wifi_lost", wifi_why, save=save,
                                       adapter=adapter, ssid=current_ssid())
                    adapter = wait_for_ip(
                        min(30.0, max(0.0, deadline - time.monotonic())), log
                    )
                    if adapter.get("valid"):
                        source_ip = adapter["ip"]
                    continue

            attempt += 1
            opener = build_opener(source_ip)
            st = detect_state(
                opener=opener,
                portal_hint=portal_hint,
                source_ip=source_ip,
                ipconfig_text=adapter.get("text"),
            )
            if st.get("online") or st.get("portal_url"):
                # 探测本身要好几秒，期间 WiFi 可能又被换掉 → 复查一次再采信
                cur = current_ssid() if wifi_ssid else ""
                if not wifi_ssid or cur == wifi_ssid:
                    break
                log(f"  探测期间 WiFi 变成「{cur}」，这次结果作废…")
                continue

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            first = (st.get("results") or [{}])[0]
            detail = first.get("error") or f"HTTP {first.get('status')}"
            log(f"  门户尚未就绪（第 {attempt} 次探测：{detail}），"
                f"{int(min(3.0, remaining))} 秒后重试…")
            time.sleep(3.0)
            fresh = adapter_info()
            if fresh.get("valid") and fresh["ip"] and fresh["ip"] != source_ip:
                source_ip = fresh["ip"]
                adapter = fresh
                log(f"  IP 已变更: {source_ip}")
        log(
            "外网: "
            + ("可用" if st.get("online") else "不可用")
            + (f" / {st.get('note')}" if st.get("note") else "")
        )

        on_campus = (not wifi_ssid) or current_ssid() == wifi_ssid
        if st.get("online") and not on_campus:
            why = (f"外网可用，但连的是「{current_ssid() or '未连接'}」"
                   f"而不是 {wifi_ssid}，未做校园网认证")
            log(f"✘ {why}")
            return _finish(False, "wifi_lost", why, save=save,
                           adapter=adapter, ssid=current_ssid())

        if st.get("online"):
            return _finish(
                True,
                "online",
                "校园网已联网，无需认证",
                save=save,
                adapter=adapter,
                ssid=current_ssid() or ssid,
                portal=st.get("portal_url", ""),
                public_ok=True,
            )

        portal, client, conf = _connect_portal(data, st, source_ip, username, log)
        if client is None:
            log("✘ 未定位到门户认证接口")
            note = st.get("note") or "请确认已连接校园网 WiFi"
            return _finish(
                False,
                "no_portal",
                f"未定位到门户认证接口（{note}）",
                save=save,
                adapter=adapter,
                ssid=ssid,
            )

        sess, _msg, sess_err = _session(client, username, source_ip, adapter.get("mac", ""))
        if sess:
            cfg.save_portal_cache(
                {"portal_url": portal or client.base_url, "updated": now_text()}
            )
            log(f"  已有在线会话: {_session_desc(sess)}")
            return _finish(
                True,
                "already",
                "门户已有在线会话，无需重复认证",
                save=save,
                adapter=adapter,
                ssid=ssid,
                portal=client.api_url,
                session=sess,
            )
        if sess_err:
            log(f"  会话查询: {sess_err}")

        system = str(data.get("auth_system", "auto") or "auto")
        if system not in ("auto", "drcom", ""):
            return _finish(
                False,
                "login_failed",
                f"认证系统 {system} 尚未实现（当前只支持 Dr.COM）",
                save=save,
                adapter=adapter,
                ssid=ssid,
                portal=client.api_url,
            )

        log(f"认证系统: Dr.COM / 城市热点（{client.api_url}）")
        ok, portal_msg = auth.login_drcom(
            portal_base=portal or client.base_url,
            username=username,
            password=password,
            service=str(data.get("service", "") or ""),
            ip=source_ip,
            entry_url=st.get("portal_url", ""),
            opener=opener,
            log=log,
            source_ip=source_ip,
            mac=adapter.get("mac", ""),
            ac_ip=str(data.get("wlan_ac_ip", "") or ""),
            client=client,
            conf=conf,
        )

        sess = None
        for _ in range(2):
            time.sleep(1.0)
            sess, _msg, _err = _session(
                client, username, source_ip, adapter.get("mac", "")
            )
            if sess:
                break

        if sess:
            cfg.save_portal_cache(
                {"portal_url": portal or client.base_url, "updated": now_text()}
            )
            log(f"  会话已建立: {_session_desc(sess)}")
            return _finish(
                True,
                "ok",
                "门户认证成功" + (f"（{portal_msg}）" if portal_msg else ""),
                save=save,
                adapter=adapter,
                ssid=ssid,
                portal=client.api_url,
                session=sess,
            )

        if ok:
            message = "认证已提交，但门户未显示在线会话"
        else:
            hint = eportal.explain_error(portal_msg)
            message = "认证失败" + (f"：{portal_msg}" if portal_msg else "")
            if hint:
                message += f"（{hint}）"
        log(f"✘ {message}")
        return _finish(
            False,
            "no_session" if ok else "login_failed",
            message,
            save=save,
            adapter=adapter,
            ssid=ssid,
            portal=client.api_url,
        )
    except Exception as e:
        message = f"{type(e).__name__}: {e}"
        base_log(f"✘ 认证过程异常: {_redact(message, password)}")
        return _finish(
            False, "error", _redact(message, password), save=save
        )
