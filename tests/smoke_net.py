"""校园网自动登录（net/）离线自检。

不连真实校园网、不写真实注册表 Run 项、不打真实教务：
· 门户用一个本地假 eportal（JSONP）代替；
· 开机自启写进 HKCU\\Software\\NanyuanXKTest\\... 这个一次性测试子键；
· 所有落盘都在临时目录（XK_NET_DIR / XK_STATE_DIR）。

    python tests/smoke_net.py
"""

import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, ".")

_TMP = Path(tempfile.mkdtemp(prefix="xk_net_smoke_"))
os.environ["XK_NET_DIR"] = str(_TMP / "net")
os.environ["XK_STATE_DIR"] = str(_TMP / "state")
_TEST_KEY = r"Software\NanyuanXKTest\Run_" + str(os.getpid())
os.environ["XK_NET_RUN_KEY"] = _TEST_KEY
os.environ["XK_NET_RUN_VALUE"] = "NetSmoke"

from net import autostart, boot, config as cfg, eportal, wifi  # noqa: E402
from net import flow, secret  # noqa: E402
from net.detector import adapter_info  # noqa: E402

_fails: list[str] = []


def expect(label, cond, detail=""):
    print(("  OK   " if cond else "  FAIL ") + label + ("" if cond else f"  → {detail}"))
    if not cond:
        _fails.append(label)


PASSWORD = "Pw-9f3a!中"


# ---------------------------------------------------------------- ① DPAPI
print("=" * 62)
print("① DPAPI：能往返，密文里不含明文")
token = secret.protect(PASSWORD)
expect("protect 返回非空密文", bool(token), token[:20])
expect("密文不含明文", PASSWORD not in token)
expect("unprotect 还原一致", secret.unprotect(token) == PASSWORD)

# ---------------------------------------------------------- ② 网卡解析
print()
print("=" * 62)
print("② ipconfig 解析：WLAN / 有线 / 169.254 都判得对")

WLAN_UP = """
无线局域网适配器 WLAN:

   连接特定的 DNS 后缀 . . . . . . . :
   描述. . . . . . . . . . . . . . . : Intel(R) Wi-Fi 6 AX201
   物理地址. . . . . . . . . . . . . : AA-BB-CC-DD-EE-FF
   DHCP 已启用 . . . . . . . . . . . : 是
   IPv4 地址 . . . . . . . . . . . . : 10.101.184.69(首选)
   默认网关. . . . . . . . . . . . . : 10.101.184.1

以太网适配器 以太网:

   媒体已断开源电缆.
   物理地址. . . . . . . . . . . . . : 11-22-33-44-55-66
"""

WIRED_UP = """
以太网适配器 以太网:

   物理地址. . . . . . . . . . . . . : 11-22-33-44-55-66
   IPv4 地址 . . . . . . . . . . . . : 192.168.1.20(首选)
   默认网关. . . . . . . . . . . . . : 192.168.1.1
"""

WLAN_LINKLOCAL = """
无线局域网适配器 WLAN:

   物理地址. . . . . . . . . . . . . : AA-BB-CC-DD-EE-FF
   IPv4 地址 . . . . . . . . . . . . : 169.254.212.121(首选)
"""

EN_TEXT = """
Wireless LAN adapter Wi-Fi:

   Physical Address. . . . . . . . . : AA-BB-CC-DD-EE-FF
   IPv4 Address. . . . . . . . . . . : 10.0.0.7(Preferred)
   Default Gateway . . . . . . . . . : 10.0.0.1
"""

w = adapter_info(WLAN_UP)
expect("中文 WLAN 取到 IP", w["ip"] == "10.101.184.69", w)
expect("WLAN 有效且 kind=wlan", w["valid"] and w["kind"] == "wlan", w)
expect("MAC 去分隔符并小写", w["mac"] == "aabbccddeeff", w["mac"])
expect("默认网关", w["gateway"] == "10.101.184.1", w["gateway"])

e = adapter_info(WIRED_UP)
expect("WLAN 无效时回退有线", e["valid"] and e["kind"] == "ethernet" and e["ip"] == "192.168.1.20", e)

l = adapter_info(WLAN_LINKLOCAL)
expect("169.254 不算有效 IP", not l["valid"] and l["ip"] == "169.254.212.121", l)

en = adapter_info(EN_TEXT)
expect("英文 ipconfig 也能解析", en["valid"] and en["ip"] == "10.0.0.7", en)


# -------------------------------------------------- ③ 假 eportal（JSONP）
class Handler(BaseHTTPRequestHandler):
    logged_in = False
    seen_password = ""

    def do_GET(self):  # noqa: N802
        sp = urlsplit(self.path)
        qs = parse_qs(sp.query)
        if sp.path.endswith("/page/loadConfig"):
            body = 'dr1003({"result":1,"data":{"login_method":"1","account_suffix":"@yd"}});'
        elif sp.path.endswith("/online_list"):
            if Handler.logged_in:
                body = ('dr1003({"result":1,"list":[{"online_session":"S1",'
                        '"online_time":"2026-10-27 08:00:00","is_radius_auth":"0"}],'
                        '"msg":""});')
            else:
                body = 'dr1003({"result":1,"list":[],"msg":""});'
        elif sp.path.endswith("/login"):
            Handler.seen_password = qs.get("user_password", [""])[0]
            ok = Handler.seen_password == PASSWORD
            Handler.logged_in = Handler.logged_in or ok
            msg = "认证成功" if ok else "ldap auth error"
            body = f'dr1003({{"result":{1 if ok else 0},"msg":"{msg}"}});'
        else:
            self.send_response(404)
            self.end_headers()
            return
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/javascript; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):  # 别把带密码的查询串打到控制台
        pass


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
PORT = server.server_address[1]

print()
print("=" * 62)
print("③ 假 eportal：发现 API / 查会话 / 登录 / 失败提示")
client, conf = eportal.discover("127.0.0.1", preferred_port=PORT, user="2410")
expect("discover 找到本地门户", client is not None, conf)
items, msg = client.online_list("2410", "10.0.0.5", "aabbccddeeff")
expect("认证前没有在线会话", items == [], (items, msg))
ok, msg, _ = client.login("2410", "wrong", "10.0.0.5", "aabbccddeeff")
expect("错误密码 → 失败", not ok and "ldap" in msg, msg)
ok, msg, _ = client.login("2410", PASSWORD, "10.0.0.5", "aabbccddeeff")
expect("正确密码 → 成功", ok, msg)
items, _ = client.online_list("2410", "10.0.0.5", "aabbccddeeff")
expect("认证后存在在线会话", bool(items) and items[0].get("online_session") == "S1", items)
expect("portal 实际收到的密码正确", Handler.seen_password == PASSWORD)
expect("失败提示能翻译成中文", bool(eportal.explain_error("ldap auth error")))
expect("JSONP 解析容错", eportal.parse_jsonp('dr1003({"result":1});') == {"result": 1})


# ------------------------------------------- ④ 编排：成功判据 = 门户会话
print()
print("=" * 62)
print("④ login_once：公网不可用不算失败；没有会话才算失败")

cfg.save({
    "username": "2410",
    "password_dpapi": secret.protect(PASSWORD),
    "service": "",
    "auth_system": "auto",
    "wifi_ssid": "",
})

# 🔴 自检绝不许真的切 WiFi（会把开发者自己的网络断掉）：编排用桩，
#    切换逻辑本身在 ⑧ 里用注入的假 netsh 输出单独测。
_real_ensure_connected = wifi.ensure_connected
wifi.ensure_connected = lambda ssid, **kw: (True, "")

ADAPTER = {
    "connected": True, "ip": "10.0.0.5", "mac": "aabbccddeeff",
    "gateway": "10.0.0.1", "kind": "wlan", "name": "WLAN",
    "valid": True, "text": "",
}


class FakePortal:
    """第一次查会话 = 未认证；之后 = 已认证。"""

    def __init__(self, become_online=True):
        self.calls = 0
        self.become_online = become_online
        self.base_url = "http://127.0.0.1"
        self.api_url = "http://127.0.0.1/eportal/portal/"

    def online_list(self, user, ip, mac=""):
        self.calls += 1
        if self.become_online and self.calls > 1:
            return [{"online_session": "S1", "is_radius_auth": "0"}], ""
        return [], ""


def patch_flow(portal, login_ok=True):
    flow.wait_for_ip = lambda wait_s, log: dict(ADAPTER)
    flow.current_ssid = lambda: "NFU"
    flow.PORTAL_WAIT_S = 0.0   # 探测重试用真实时钟，自检里不等
    flow.detect_state = lambda **kw: {"online": False, "portal_url": "", "note": ""}
    flow.build_opener = lambda ip: None
    flow._connect_portal = lambda *a, **kw: ("http://127.0.0.1", portal, {})
    flow.auth.login_drcom = lambda **kw: (login_ok, "认证成功" if login_ok else "ldap auth error")
    flow.time.sleep = lambda _s: None


patch_flow(FakePortal(become_online=True))
r = flow.login_once(wait_ip_s=0, log=lambda _m: None)
expect("成功：门户会话建立即算成功（即使公网不可用）",
       r["ok"] and r["stage"] == "ok" and r["public_ok"] is False, r)
last_text = (cfg.home() / "last.json").read_text(encoding="utf-8")
expect("last.json 不含明文密码", PASSWORD not in last_text)
expect("last.json 可被界面读取", json.loads(last_text).get("ok") is True)

# 门户晚几秒才就绪（开机切网后 DNS/路由刚起来）→ 探测必须重试，不能第一次没特征就放弃
_retry = {"n": 0}


def _late_portal(**kw):
    _retry["n"] += 1
    if _retry["n"] < 3:
        return {"online": False, "portal_url": "", "note": "未在线且未见门户特征"}
    return {"online": False, "portal_url": "http://127.0.0.1", "note": ""}


flow.detect_state = _late_portal
flow.PORTAL_WAIT_S = 60.0
flow.adapter_info = lambda: dict(ADAPTER)
r = flow.login_once(wait_ip_s=0, log=lambda _m: None)
expect("门户晚几秒就绪 → 重试后认证成功", r["ok"] and _retry["n"] >= 3, (r, _retry["n"]))

# 2026-10-27 21:59:55 实测：刚连上的 NFU 12 秒后被系统切回热点。此时「外网可用」
# 是热点的网，不许当成校园网认证成功；要切回 NFU 再判。
cfg.save({
    "username": "2410",
    "password_dpapi": secret.protect(PASSWORD),
    "service": "",
    "wifi_ssid": "NFU",
})
_ssids = iter(["PhoneHotspot", "NFU"])
flow.current_ssid = lambda: next(_ssids, "NFU")
flow.detect_state = lambda **kw: {"online": True, "portal_url": "", "note": ""}
flow.PORTAL_WAIT_S = 60.0
r = flow.login_once(wait_ip_s=0, log=lambda _m: None)
expect("被切回热点 → 切回 NFU 后才判成功", r["ok"] and r["ssid"] == "NFU", r)
expect("场景标记：热点上的「已联网」不算认证成功", r["stage"] == "online", r)

# 一直抢不回来（系统/用户就是要用热点）→ 必须老实报错，不能谎报已认证
flow.current_ssid = lambda: "PhoneHotspot"
r = flow.login_once(wait_ip_s=0, log=lambda _m: None)
expect("校园 WiFi 反复被切走 → wifi_lost（不谎报成功）",
       (not r["ok"]) and r["stage"] == "wifi_lost", r)

patch_flow(FakePortal(become_online=False))
r = flow.login_once(wait_ip_s=0, log=lambda _m: None)
expect("失败：登录已提交但没有会话 → 不算成功",
       (not r["ok"]) and r["stage"] == "no_session", r)
expect("日志脱敏", flow._redact(f"x {PASSWORD} y", PASSWORD) == "x *** y")

cfg.save({})
r = flow.login_once(wait_ip_s=0, log=lambda _m: None)
expect("没有保存密码 → no_credentials（且不碰网络）", r["stage"] == "no_credentials", r)


# -------------------------------------------------- ⑤ 接口（TestClient）
print()
print("=" * 62)
print("⑤ /api/net/*：密码只写不读；禁用实例拒绝写")

cfg.save({
    "username": "2410",
    "password_dpapi": secret.protect(PASSWORD),
    "service": "电信",
    "auth_system": "auto",
})
cfg.configure(_TMP, enabled=True, reason="", boot=False)

from fastapi.testclient import TestClient  # noqa: E402

from net import api as net_api  # noqa: E402
from ui.app import create_app  # noqa: E402

http = TestClient(create_app())
def all_keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from all_keys(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from all_keys(v)


resp = http.get("/api/net/status")
d = resp.json()
expect("GET status 200", resp.status_code == 200, resp.text[:200])
_bad = [k for k in all_keys(d) if k in ("password", "password_dpapi")]
expect("status 不含密码/密文字段", not _bad, json.dumps(d)[:300])
expect("status 回显学号但不回显密码", d["config"]["username"] == "2410" and d["config"]["has_password"])

resp = http.post("/api/net/config", json={
    "username": "2410", "password": PASSWORD, "service": "电信", "autostart": False,
})
expect("POST config 200", resp.status_code == 200, resp.text[:300])
body = resp.text
expect("响应里没有明文密码", PASSWORD not in body)
on_disk = (cfg.home() / "config.json").read_text(encoding="utf-8")
expect("磁盘上是 DPAPI 密文，不是明文", "password_dpapi" in on_disk and PASSWORD not in on_disk)

resp = http.post("/api/net/autostart", json={"enabled": True})
expect("POST autostart true → 200 且写入开机项",
       resp.status_code == 200 and autostart.is_enabled(), resp.text[:200])
resp = http.post("/api/net/autostart", json={"enabled": False})
expect("POST autostart false → 200 且开机项被删除",
       resp.status_code == 200 and not autostart.is_enabled(), resp.text[:200])

started = {"n": 0}


def fake_start(kind="test", *, wait_ip_s=8.0):
    started["n"] += 1
    return True


net_api.service.start = fake_start
resp = http.post("/api/net/test")
expect("POST test 200（后台任务已替换，不联网）", resp.status_code == 200 and started["n"] == 1,
       resp.text[:300])

cfg.save({"username": "2410", "service": ""})
resp = http.post("/api/net/test")
expect("没密码时 test → 400", resp.status_code == 400, resp.text[:200])
resp = http.post("/api/net/autostart", json={"enabled": True})
expect("没密码时开自启 → 400（不会留下后台任务）", resp.status_code == 400, resp.text[:200])

resp = http.post("/api/net/config", json={"username": "", "password": PASSWORD})
expect("空学号 → 400（不覆盖已有配置）", resp.status_code == 400, resp.text[:200])

cfg.configure(_TMP, enabled=False, reason="模拟模式不会去碰真实校园网", boot=False)
resp = http.get("/api/net/status")
expect("禁用实例：status.enabled=False 且带原因",
       resp.json()["enabled"] is False and "模拟模式" in resp.json()["reason"], resp.text[:200])
resp = http.post("/api/net/config", json={"username": "2410"})
expect("禁用实例：写配置 → 409", resp.status_code == 409, resp.text[:200])
cfg.configure(_TMP, enabled=True, reason="", boot=False)

# 开了访问口令时，/api/net/* 也必须被同一道中间件拦住（不能让新的接口成为后门）
os.environ["XK_ACCESS_KEY"] = "246810"
http_locked = TestClient(create_app())
expect("有口令：不带 key → 401", http_locked.get("/api/net/status").status_code == 401)
expect("有口令：带正确 key → 200",
       http_locked.get("/api/net/status",
                       headers={"X-Access-Key": "246810"}).status_code == 200)
del os.environ["XK_ACCESS_KEY"]


# -------------------------------------------------- ⑥ 开机自启（测试键）
print()
print("=" * 62)
print("⑥ 开机自启：写/读/删都在测试子键里，不碰真实 Run")

if sys.platform == "win32":
    try:
        autostart.enable()
        expect("enable 后读得到", autostart.is_enabled())
        h = autostart.health()
        expect("命令里带 --net-check", "--net-check" in h["command"], h)
        expect("路径与当前程序一致（path_ok）", h["path_ok"] is True, h)
        autostart.disable()
        expect("disable 后读不到", not autostart.is_enabled())
    finally:
        import winreg
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, _TEST_KEY)
        except OSError:
            pass
else:
    expect("非 Windows：available()=False", autostart.available() is False)


# ---------------------------------------------------------------- ⑦ boot
print()
print("=" * 62)
print("⑦ --net-check：没密码时安全退出、写日志、不联网")

cfg.save({})
boot_root = _TMP / "bootroot"
rc = boot.run(boot_root)
log_file = boot_root / "logs" / "net_boot.log"
expect("没有密码 → 退出码 1", rc == 1, rc)
expect("日志文件已创建", log_file.exists())
text = log_file.read_text(encoding="utf-8") if log_file.exists() else ""
expect("日志写明原因", "还没有保存校园网密码" in text, text[-200:])
expect("日志不含明文密码", PASSWORD not in text)

# ------------------------------------------------------------ ⑧ WiFi 切换
print()
print("=" * 62)
print("⑧ 校园 WiFi：只在信号范围内切；不在范围绝不断当前网络")

_example = (
    "接口 WLAN 上有 2 个网络可见\r\n\r\n"
    "SSID 1 : NFU\r\n    BSSID 1 : aa:bb:cc:dd:ee:ff\r\n"
    "SSID 2 : PhoneHotspot\r\n"
)
expect("解析可见 SSID（不吃 BSSID 行）",
       wifi.visible_ssids(_example) == ["NFU", "PhoneHotspot"], wifi.visible_ssids(_example))

_orig_cur, _orig_visible, _orig_run = wifi.current_ssid, wifi.visible_ssids, wifi._run
_calls: list[list[str]] = []


def _fake_run(args):
    _calls.append(list(args))
    if args[:3] == ["netsh", "wlan", "connect"]:
        wifi.current_ssid = lambda: "NFU"
    return ""


try:
    wifi.current_ssid = lambda: "PhoneHotspot"
    wifi._run = _fake_run

    wifi.visible_ssids = lambda text=None: ["Redmi K40"]
    _calls.clear()
    ok, why = _real_ensure_connected("NFU", wait_s=0.5, scan_s=0)
    expect("不在信号范围 → 不切、报原因", (not ok) and "不在信号范围" in why, why)
    expect("不在信号范围 → 连 connect 都不发",
           not any(c[:3] == ["netsh", "wlan", "connect"] for c in _calls), _calls)

    wifi.visible_ssids = lambda text=None: ["NFU"]
    _calls.clear()
    ok, why = _real_ensure_connected("NFU", wait_s=3.0)
    expect("在信号范围 → 切换并确认 SSID", ok is True, why)
    expect("只发一次 connect",
           sum(1 for c in _calls if c[:3] == ["netsh", "wlan", "connect"]) == 1, _calls)

    wifi.current_ssid = lambda: "NFU"
    _calls.clear()
    ok, why = _real_ensure_connected("NFU", wait_s=0.5)
    expect("已经在目标 SSID → 什么都不做", ok is True and not _calls, (ok, why, _calls))

    ok, why = _real_ensure_connected("", wait_s=0.5)
    expect("ssid 为空 = 不管理 WiFi", ok is True and not _calls, (ok, why))
finally:
    wifi.current_ssid, wifi.visible_ssids, wifi._run = _orig_cur, _orig_visible, _orig_run


server.shutdown()

print()
print("=" * 62)
if _fails:
    print(f"✗ {len(_fails)} 条未通过：")
    for f in _fails:
        print("   -", f)
    sys.exit(1)
print("✓ 全部通过")
