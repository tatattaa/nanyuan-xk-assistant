"""联网检测与门户识别（纯标准库）。

从 campus_net/detector.py 移植，做了三处适配：
1. 不再只认名为 `WLAN` 的网卡：WLAN 无有效 IP 时回退到有线网卡；
2. `169.254.x` 一律视为「连上了但没拿到内网 IP」；
3. 所有请求可绑定源 IP，避免手机热点/USB 共享抢走默认路由时误判。
"""

from __future__ import annotations

import functools
import http.client
import re
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request

from . import _proc as proc

# 联网测试点：必须用 HTTP（门户无法重定向 HTTPS）。
# expect = 在线时响应里应出现的内容（小写）。
TEST_URLS = [
    ("NCSI", "http://www.msftconnecttest.com/connecttest.txt", "microsoft connect test"),
    ("Apple", "http://captive.apple.com", "success"),
    ("Baidu", "http://www.baidu.com", "baidu"),
]
TEST_HOSTS = ("www.msftconnecttest.com", "captive.apple.com", "www.baidu.com")

PORTAL_MARKERS = [
    ("drcom", "Dr.COM / 城市热点", [
        "dr.com", "drcom", "drcomserver", "ddddd", "0mkkey", "login_proc",
        "城市热点", "a79.htm", "dr1003", "eportal/portal", "portal_api",
    ]),
    ("sangfor", "深信服 AC / 上网行为管理", [
        "sangfor", "深信服", "ac_portal", "ac_auth",
    ]),
    ("srun", "深澜 Srun", [
        "srun_portal", "cgi-bin/get_challenge", "cgi-bin/srun_portal", "/srun", "srun",
    ]),
    ("ruijie", "锐捷 ePortal", [
        "interfacedo", "ruijie", "rg_portal",
    ]),
]

IPV4_RE = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")
JS_LOCATION_RE = re.compile(
    r"""(?:window\.)?location(?:\.href)?\s*=\s*["']([^"']+)["']"""
    r"""|location\.replace\(\s*["']([^"']+)["']\s*\)""",
    re.I,
)

ADAPTER_SPLIT_RE = re.compile(r"\r?\n(?=\S[^\r\n]*[:：]\s*$)", re.M)
WLAN_HEADER_RE = re.compile(
    r"适配器\s+(WLAN|Wi-?Fi|无线网络连接)\s*[:：]|adapter\s+(WLAN|Wi-?Fi|Wireless)",
    re.I,
)
ETH_HEADER_RE = re.compile(
    r"适配器\s+(以太网|本地连接|Ethernet)\s*[:：]|adapter\s+(Ethernet|Local Area Connection)",
    re.I,
)
IPV4_FIELD_RE = re.compile(
    r"(?:IPv4\s*(?:地址|Address)[^\r\n:：]*[:：]\s*)(\d{1,3}(?:\.\d{1,3}){3})", re.I
)
MAC_FIELD_RE = re.compile(
    r"(?:物理地址|Physical Address)[^\r\n:：]*[:：]\s*"
    r"([0-9A-Fa-f]{2}(?:[-:][0-9A-Fa-f]{2}){5})",
    re.I,
)
GW_FIELD_RE = re.compile(
    r"(?:默认网关|Default Gateway)[^\r\n:：]*[:：]\s*"
    r"(\d{1,3}(?:\.\d{1,3}){3})",
    re.I,
)
SSID_RE = re.compile(r"^\s*SSID\s*[:：]\s*(.+?)\s*$", re.M)


def run_cmd(args, timeout=20):
    """执行 Windows 命令并按 utf-8/gbk 顺序解码（不弹控制台窗口）。"""
    try:
        p = proc.run(args, timeout=timeout)
    except Exception as e:
        return f"(命令执行失败: {e})"
    for enc in ("utf-8", "gbk"):
        try:
            return p.stdout.decode(enc)
        except UnicodeDecodeError:
            continue
    return p.stdout.decode("utf-8", errors="replace")


def valid_ip(ip: str) -> bool:
    """有效内网 IPv4：非空、非回环、非 169.254 链路本地地址。"""
    ip = (ip or "").strip()
    return bool(ip) and ip != "0.0.0.0" and not ip.startswith("127.") \
        and not ip.startswith("169.254.")


def _parse_adapter(block: str, kind: str, name: str) -> dict:
    disconnected = bool(re.search(r"媒体已断开|Media disconnected", block, re.I))
    m = IPV4_FIELD_RE.search(block)
    ip = m.group(1) if m else ""
    mac = ""
    mac_m = MAC_FIELD_RE.search(block)
    if mac_m:
        mac = re.sub(r"[-:]", "", mac_m.group(1)).lower()
    gw = ""
    gw_m = GW_FIELD_RE.search(block)
    if gw_m:
        gw = gw_m.group(1)
    return {
        "connected": (not disconnected) and bool(ip),
        "ip": ip,
        "mac": mac,
        "gateway": gw,
        "kind": kind,
        "name": name,
        "valid": valid_ip(ip),
    }


def _empty_adapter(text: str) -> dict:
    return {
        "connected": False,
        "ip": "",
        "mac": "",
        "gateway": "",
        "kind": "",
        "name": "",
        "valid": False,
        "text": text,
    }


def adapter_info(ipconfig_text: str | None = None) -> dict:
    """解析 `ipconfig /all`：优先 WLAN，其次有效的有线网卡。

    返回的 dict 始终带 `valid`（True 才代表拿到了可用的校园网内网地址）。
    """
    text = ipconfig_text if ipconfig_text is not None else run_cmd(["ipconfig", "/all"])
    wlan = None
    wired = None
    for block in ADAPTER_SPLIT_RE.split(text):
        head = block.strip().splitlines()[0] if block.strip() else ""
        if WLAN_HEADER_RE.search(head):
            info = _parse_adapter(block, "wlan", head.strip().rstrip(":："))
            wlan = info if wlan is None else wlan
        elif ETH_HEADER_RE.search(head):
            info = _parse_adapter(block, "ethernet", head.strip().rstrip(":："))
            if info["valid"] and (wired is None or not wired["valid"]):
                wired = info
    chosen = None
    if wlan and wlan["valid"]:
        chosen = wlan
    elif wired and wired["valid"]:
        chosen = wired
    elif wlan:
        chosen = wlan
    elif wired:
        chosen = wired
    out = dict(chosen or _empty_adapter(text))
    out["text"] = text
    return out


def current_ssid() -> str:
    out = run_cmd(["netsh", "wlan", "show", "interfaces"], timeout=10)
    m = SSID_RE.search(out)
    return m.group(1) if m else ""


def _connect_first(address, timeout, source_address):
    """只尝试解析结果的第一个 IPv4，避免无外网时逐个地址超时。"""
    host, port = address
    infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    if not infos:
        raise OSError(f"无法解析 {host}")
    family, socktype, proto, _, sockaddr = infos[0]
    sock = socket.socket(family, socktype, proto)
    try:
        if timeout is not None:
            sock.settimeout(timeout)
        if source_address:
            sock.bind(source_address)
        sock.connect(sockaddr)
        return sock
    except OSError:
        sock.close()
        raise


class _OneShotHTTPConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = _connect_first(
            (self.host, self.port), self.timeout, self.source_address
        )


class _OneShotHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        sock = _connect_first(
            (self.host, self.port), self.timeout, self.source_address
        )
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _SourceHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, source_ip):
        super().__init__()
        self._source_ip = source_ip

    def http_open(self, req):
        return self.do_open(
            functools.partial(
                _OneShotHTTPConnection, source_address=(self._source_ip, 0)
            ),
            req,
        )


class _SourceHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, source_ip, context):
        super().__init__(context=context)
        self._source_ip = source_ip
        self._context = context

    def https_open(self, req):
        return self.do_open(
            functools.partial(
                _OneShotHTTPSConnection,
                source_address=(self._source_ip, 0),
                context=self._context,
            ),
            req,
        )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def build_opener(source_ip: str = ""):
    """直连、不跟随重定向、不校验证书（门户常为自签名）。"""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    if source_ip:
        http_handler = _SourceHTTPHandler(source_ip)
        https_handler = _SourceHTTPSHandler(source_ip, ctx)
    else:
        http_handler = urllib.request.HTTPHandler()
        https_handler = urllib.request.HTTPSHandler(context=ctx)
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirect(),
        http_handler,
        https_handler,
    )


def http_probe(opener, url: str, timeout=6) -> dict:
    """GET 一次，不跟随重定向；网络异常不抛出。"""
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0 nanyuan-xk-net"}
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            return {
                "url": url,
                "status": resp.status,
                "location": resp.headers.get("Location", ""),
                "server": resp.headers.get("Server", ""),
                "content_type": resp.headers.get("Content-Type", ""),
                "body": resp.read(8192).decode("utf-8", errors="replace"),
                "error": "",
            }
    except urllib.error.HTTPError as e:
        return {
            "url": url,
            "status": e.code,
            "location": e.headers.get("Location", "") if e.headers else "",
            "server": e.headers.get("Server", "") if e.headers else "",
            "content_type": e.headers.get("Content-Type", "") if e.headers else "",
            "body": e.read(8192).decode("utf-8", errors="replace"),
            "error": "",
        }
    except Exception as e:
        return {
            "url": url,
            "status": None,
            "location": "",
            "server": "",
            "content_type": "",
            "body": "",
            "error": f"{type(e).__name__}: {e}",
        }


def resolve_ipv4(host: str) -> list[str]:
    try:
        return sorted(
            {
                ai[4][0]
                for ai in socket.getaddrinfo(host, 80, socket.AF_INET, socket.SOCK_STREAM)
            }
        )
    except OSError:
        return []


def identify_portal(*texts) -> tuple[str, str, list[str]]:
    """在 URL/HTML 中找门户特征；无特征返回 ('unknown', ...)。"""
    joined = "\n".join(t.lower() for t in texts if t)
    best_key, best_name, best_hits = (
        "unknown",
        "无法识别（通用 Portal）",
        [],
    )
    for key, name, markers in PORTAL_MARKERS:
        hits = [m for m in markers if m in joined]
        if len(hits) > len(best_hits):
            best_key, best_name, best_hits = key, name, hits
    return best_key, best_name, best_hits


def extract_js_redirect(html: str) -> str | None:
    if not html:
        return None
    m = JS_LOCATION_RE.search(html)
    return (m.group(1) or m.group(2)) if m else None


def is_online_result(r: dict) -> bool:
    return r.get("status") == 200 and "microsoft connect test" in (
        r.get("body") or ""
    ).lower()


def internet_ok(opener, check_url: str = "") -> tuple[bool, str]:
    """外网是否真的可用（只作参考，不作为校园网登录的成功判据）。"""
    ncsi = http_probe(opener, TEST_URLS[0][1], timeout=4)
    if is_online_result(ncsi):
        return True, TEST_URLS[0][1]
    if check_url and check_url != TEST_URLS[0][1]:
        r = http_probe(opener, check_url, timeout=4)
        if (
            r.get("status") == 200
            and not r.get("location")
            and identify_portal(r.get("body", ""))[0] == "unknown"
        ):
            return True, check_url
    return False, ""


REDIRECT_CODES = (301, 302, 303, 307, 308)


def follow_redirects(opener, url: str, max_hops=6) -> list[dict]:
    """跟随 HTTP 30x 与页面 JS 跳转（有的门户是 200 + location.href）。"""
    chain = []
    current = url
    for _ in range(max_hops):
        r = http_probe(opener, current)
        chain.append(r)
        if r.get("error"):
            break
        if r.get("status") in REDIRECT_CODES and r.get("location"):
            current = urllib.parse.urljoin(current, r["location"])
            continue
        js = extract_js_redirect(r.get("body", ""))
        if not js:
            break
        current = urllib.parse.urljoin(current, js)
    return chain


def _detect_hijack(resolved: dict) -> str | None:
    counts: dict[str, int] = {}
    for ips in resolved.values():
        for ip in set(ips):
            counts[ip] = counts.get(ip, 0) + 1
    for ip, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        if n >= 2:
            return ip
    return None


def detect_state(
    opener=None,
    portal_hint: str = "",
    source_ip: str | None = None,
    ipconfig_text: str | None = None,
) -> dict:
    """完整探测：联网状态 + 门户捕获 + 系统识别 + 本机内网 IP。

    source_ip 默认取当前网卡地址，所有请求绑定该源 IP；显式传 "" 可关闭绑定。
    ipconfig_text 可注入（测试/复用上一次的输出）。
    """
    if ipconfig_text is None:
        ipconfig_text = run_cmd(["ipconfig", "/all"])
    adapter = adapter_info(ipconfig_text)
    if source_ip is None:
        source_ip = adapter["ip"]

    resolved = {h: resolve_ipv4(h) for h in TEST_HOSTS}
    hijack_ip = _detect_hijack(resolved)

    if not adapter["valid"]:
        return {
            "online": False,
            "results": [],
            "resolved": resolved,
            "hijack_ip": hijack_ip or "",
            "chain": [],
            "portal_url": "",
            "portal_html": "",
            "portal_server": "",
            "portal_ctype": "",
            "system_key": "unknown",
            "system_name": "无法识别（未连接校园网）",
            "system_hits": [],
            "ipconfig_text": ipconfig_text,
            "adapter": adapter,
            "user_ip": adapter["ip"],
            "user_mac": adapter["mac"],
            "note": (
                "网卡是 169.254 链路本地地址（连上了但没拿到内网 IP）"
                if adapter["ip"].startswith("169.254.")
                else "未连接网卡或未取得有效内网 IP"
            ),
        }

    if opener is None:
        opener = build_opener(source_ip or "")

    results = []
    for name, url, expect in TEST_URLS:
        r = http_probe(opener, url, timeout=4)
        r["name"] = name
        r["expect"] = expect
        results.append(r)
        if name == "NCSI" and (r.get("error") or is_online_result(r)):
            break
    online = is_online_result(results[0])

    portal_url = portal_html = portal_server = portal_ctype = ""
    chain = []
    note = ""
    expects = {u: e for _, u, e in TEST_URLS}

    signal = None
    for r in results[:2]:
        if r.get("error"):
            continue
        body = (r.get("body") or "").lower()
        expect = expects.get(r["url"])
        if (
            r.get("status") in REDIRECT_CODES and r.get("location")
        ) or (r.get("status") == 200 and expect and expect not in body):
            signal = r
            break

    if signal:
        chain = follow_redirects(opener, signal["url"])
        ok = [r for r in chain if not r.get("error")]
        if ok:
            last = ok[-1]
            portal_url = last["url"]
            portal_server = last.get("server", "")
            portal_ctype = last.get("content_type", "")
            portal_html = "\n".join(r.get("body", "") for r in reversed(ok))
        else:
            note = "跳转链全部请求失败"
    elif hijack_ip:
        r = http_probe(opener, f"http://{hijack_ip}/")
        if not r.get("error"):
            portal_url = f"http://{hijack_ip}/"
            portal_html = r.get("body", "")
            portal_server = r.get("server", "")
            portal_ctype = r.get("content_type", "")
        else:
            note = f"DNS 劫持地址 {hijack_ip} 不可达"
    else:
        baidu = next(
            (r for r in results if r.get("name") == "Baidu"), results[-1]
        )
        body = baidu.get("body", "")
        if baidu.get("status") in REDIRECT_CODES and baidu.get("location"):
            chain = follow_redirects(opener, baidu["url"])
            ok = [r for r in chain if not r.get("error")]
            if ok:
                last = ok[-1]
                merged = "\n".join(r.get("body", "") for r in reversed(ok))
                if identify_portal(last["url"], merged)[0] != "unknown":
                    portal_url, portal_html = last["url"], merged
                    portal_server = last.get("server", "")
                    portal_ctype = last.get("content_type", "")
        elif body and identify_portal(body)[0] != "unknown":
            portal_url, portal_html = baidu["url"], body
            portal_server = baidu.get("server", "")
            portal_ctype = baidu.get("content_type", "")
        elif not online and not portal_hint:
            note = "未在线且未见门户特征"

    if not portal_url and portal_hint:
        r = http_probe(opener, portal_hint, timeout=5)
        if not r.get("error") and r.get("status"):
            portal_url = portal_hint
            portal_html = r.get("body", "")
            portal_server = r.get("server", "")
            portal_ctype = r.get("content_type", "")

    system_key, system_name, system_hits = identify_portal(
        portal_url, portal_html, portal_hint
    )
    return {
        "online": online,
        "results": results,
        "resolved": resolved,
        "hijack_ip": hijack_ip or "",
        "chain": chain,
        "portal_url": portal_url,
        "portal_html": portal_html,
        "portal_server": portal_server,
        "portal_ctype": portal_ctype,
        "system_key": system_key,
        "system_name": system_name,
        "system_hits": system_hits,
        "ipconfig_text": ipconfig_text,
        "adapter": adapter,
        "user_ip": adapter["ip"],
        "user_mac": adapter["mac"],
        "note": note,
    }
