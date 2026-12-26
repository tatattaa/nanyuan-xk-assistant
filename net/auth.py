"""Dr.COM / 城市热点 门户认证（只实现本校实测过的一套）。

新接口: GET /eportal/portal/login（JSONP）
旧接口: GET /drcom/login（eportal API 不可达时兜底）

失败信息含义：
    unbind isp uid   -> 账号未绑定运营商（通常等于无套餐）
    ldap auth error  -> 统一身份认证密码错误
    userid error1    -> 学号不存在

⚠️ 登录 URL 里带密码（厂商设计），调用方不得把完整 URL 写进日志。
"""

from __future__ import annotations

import urllib.parse

from . import eportal
from .detector import build_opener, http_probe

SUFFIX_RULES = (
    ("电信", "@dx"),
    ("联通", "@lt"),
    ("移动", "@yd"),
    ("dx", "@dx"),
    ("lt", "@lt"),
    ("yd", "@yd"),
    ("cmcc", "@yd"),
)


def _suffix(service: str) -> str:
    s = (service or "").strip()
    if not s:
        return ""
    low = s.lower()
    for key, suffix in SUFFIX_RULES:
        if key in low:
            return suffix
    return ""


def _host(portal_base: str, entry_url: str) -> str:
    for u in (portal_base, entry_url):
        sp = urllib.parse.urlsplit(u or "")
        if sp.hostname:
            return sp.hostname
    return ""


def _legacy_login(host: str, user: str, password: str, opener, log) -> tuple[bool, str]:
    params = {
        "callback": "dr1003",
        "DDDDD": user,
        "upass": password,
        "0MKKey": "123456",
        "R1": "0",
        "R2": "",
        "R3": "0",
        "R6": "0",
        "para": "00",
        "v6ip": "",
        "terminal_type": "1",
        "lang": "zh-cn",
    }
    url = f"http://{host}/drcom/login?{urllib.parse.urlencode(params, safe=',@')}"
    r = http_probe(opener, url, timeout=6)
    if r.get("error"):
        log(f"  旧接口请求失败: {r['error']}")
        return False, ""
    data = eportal.parse_jsonp(r.get("body", ""))
    if not data:
        log(f"  旧接口响应无法解析: {(r.get('body') or '')[:200]}")
        return False, ""
    msg = str(data.get("msg", ""))
    log(f"  旧接口返回: {msg or data}")
    ok = str(data.get("result", "")) in ("1", "ok")
    return ok, msg


def login_drcom(
    portal_base: str,
    username: str,
    password: str,
    service: str = "",
    ip: str = "",
    entry_url: str = "",
    opener=None,
    log=print,
    source_ip: str = "",
    mac: str = "",
    ac_ip: str = "",
    client=None,
    conf=None,
) -> tuple[bool, str]:
    host = _host(portal_base, entry_url)
    if not host:
        log("  !! 未取得门户主机地址")
        return False, "未取得门户主机地址"

    conf = conf or {}
    if client is None:
        client, conf = eportal.discover(host, source_ip, username, log=log)

    data = (conf or {}).get("data") or {}
    suffix = _suffix(service) or (data.get("account_suffix") or "")
    user = username + suffix
    if suffix:
        log(f"  账号加运营商后缀: {username} + {suffix}")

    msg = ""
    if client is not None:
        log(f"  eportal 认证: {client.api_url} (login_method={data.get('login_method', '-')})")
        ok, msg, _ = client.login(user, password, ip, mac, ac_ip=ac_ip)
        log(f"  门户返回: {msg or '(空)'}")
        hint = eportal.explain_error(msg)
        if hint:
            log(f"  提示: {hint}")
        if ok or "已经在线" in msg or "already online" in msg.lower():
            return True, msg
    else:
        log("  eportal API 不可达，尝试旧接口 /drcom/login")

    if not ip:
        log("  !! 缺少本机内网 IP，无法继续")
        return False, "缺少本机内网 IP"

    opener = opener or build_opener(source_ip or ip)
    ok, legacy_msg = _legacy_login(host, user, password, opener, log)
    msg = legacy_msg or msg
    hint = eportal.explain_error(msg)
    if hint and not ok:
        log(f"  提示: {hint}")
    return ok, msg
