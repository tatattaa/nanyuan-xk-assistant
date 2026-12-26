"""Dr.COM 5.x eportal HTTP API 客户端（纯标准库）。

实测环境：广州南方学院 NFU，门户 172.30.255.34:801。
所有请求可绑定源 IP，避免手机热点/USB 共享抢走默认路由时请求走错网卡。

⚠️ 门户的登录接口本身把密码放在 GET 查询串里（厂商设计），
   所以调用方绝不能把完整 URL 写进日志。
"""

from __future__ import annotations

import http.client
import json
import re
import time
import urllib.parse

API_PATH = "/eportal/portal/"
DEFAULT_PORTS = (801, 80)
CALLBACK = "dr1003"
JSONP_RE = re.compile(r"^[^(]*\((.*)\)\s*;?\s*$", re.S)

ERROR_HINTS = [
    ("unbind isp", "账号未绑定运营商（通常等于无套餐），需在校园网自助服务绑定/缴费后重试"),
    ("ldap auth error", "统一身份认证密码错误"),
    ("userid error", "账号不存在，请检查学号"),
    ("password error", "密码错误"),
    ("already online", "该 IP 已在线"),
    ("已经在线", "该 IP 已在线"),
    ("captcha", "需要验证码，暂不支持自动处理"),
    ("验证码", "需要验证码，暂不支持自动处理"),
    ("radius", "RADIUS 授权失败（通常表示无套餐/未绑定运营商）"),
]


def parse_jsonp(body: str):
    """解析 dr1003({...}); 形式的 JSONP，失败返回 None。"""
    if not body:
        return None
    text = body.strip()
    m = JSONP_RE.search(text)
    raw = m.group(1) if m else text
    try:
        return json.loads(raw)
    except ValueError:
        return None


def explain_error(msg: str) -> str:
    low = (msg or "").lower()
    for key, hint in ERROR_HINTS:
        if key in low:
            return hint
    return ""


def _decode(raw: bytes) -> str:
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _ok(data) -> bool:
    return bool(data) and str(data.get("result", data.get("code", ""))) in ("1", "ok")


class PortalClient:
    def __init__(self, host: str, port: int = 801, source_ip: str = "", timeout: float = 6):
        self.host = host
        self.port = int(port)
        self.source_ip = source_ip or ""
        self.timeout = timeout

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def api_url(self) -> str:
        return self.base_url + API_PATH

    def _get(self, endpoint: str, params: dict, timeout: float | None = None):
        qs = urllib.parse.urlencode(params, safe=",")
        path = f"{API_PATH}{endpoint}?{qs}"
        conn = http.client.HTTPConnection(
            self.host,
            self.port,
            timeout=timeout or self.timeout,
            source_address=(self.source_ip, 0) if self.source_ip else None,
        )
        try:
            conn.request(
                "GET",
                path,
                headers={
                    "User-Agent": "Mozilla/5.0 nanyuan-xk-net",
                    "Accept": "*/*",
                },
            )
            resp = conn.getresponse()
            body = _decode(resp.read(200000))
            return parse_jsonp(body), resp.status, ""
        except Exception as e:
            return None, None, f"{type(e).__name__}: {e}"
        finally:
            conn.close()

    def load_config(self, user: str = ""):
        data, _status, err = self._get(
            "page/loadConfig",
            {
                "callback": CALLBACK,
                "user_account": user,
                "jsVersion": "4.2",
                "lang": "zh-cn",
            },
        )
        if err:
            return False, {"error": err}
        return _ok(data) or bool(data and data.get("data")), data or {}

    def online_list(self, user: str, ip: str, mac: str = ""):
        """返回 (会话列表, 说明)。空列表 = 未认证；None = 请求失败。"""
        data, _status, err = self._get(
            "online_list",
            {
                "callback": CALLBACK,
                "user_account": user,
                "wlan_user_mac": mac or "000000000000",
                "wlan_user_ip": ip,
                "jsVersion": "4.2",
                "lang": "zh-cn",
            },
        )
        if err:
            return None, err
        if not data:
            return None, "门户返回内容无法解析"
        items = data.get("list") or []
        return (items if isinstance(items, list) else []), data.get("msg", "")

    def login(
        self,
        user: str,
        password: str,
        ip: str,
        mac: str = "",
        ac_ip: str = "",
        ac_name: str = "",
    ):
        common = {
            "callback": CALLBACK,
            "login_method": "1",
            "user_account": user,
            "user_password": password,
            "wlan_user_ip": ip,
            "wlan_user_ipv6": "",
            "wlan_user_mac": mac,
            "wlan_ac_ip": ac_ip,
            "wlan_ac_name": ac_name,
            "jsVersion": "4.2",
            "terminal_type": "1",
            "R6": "0",
            "lang": "zh-cn",
            "v": str(int(time.time() * 1000)),
        }
        data, _status, err = self._get("login", common)
        if err:
            return False, f"请求失败: {err}", {}
        if not data:
            return False, "门户返回内容无法解析", {}
        return _ok(data), str(data.get("msg", "")), data


def discover(
    host: str,
    source_ip: str = "",
    user: str = "",
    preferred_port: int | None = None,
    log=None,
):
    """在 host 上定位 eportal API（依次试指定端口 / 801 / 80）。"""
    ports = []
    for p in (preferred_port, *DEFAULT_PORTS):
        if p and int(p) not in ports:
            ports.append(int(p))
    for port in ports:
        client = PortalClient(host, port, source_ip)
        ok, data = client.load_config(user)
        if ok:
            if log:
                log(f"  门户 API: {client.api_url}")
            return client, data
        if log:
            reason = (data or {}).get("error", "无响应")
            log(f"  {client.api_url} 不可用 ({reason})")
    return None, {}
