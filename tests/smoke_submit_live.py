"""「抢到」路径的**线上级**离线回归 —— 真 ZfClient / 真 HTTP / 真 Runner 打模拟教务。

为什么要有这个脚本
--------------------------------------------------------------------------
抓包全程只读，mock 的写接口原来只能回「满员」—— 于是 submit 的**成功分支**
（flag="1" 判胜、flag="6" 判「写超时但实际生效」）离线从来无法回归：
FakeClient 层（smoke_e2e）证明的是引擎语义，真 `client.submit()` 怎么解析
真实成功响应体、runner 怎么落 WON，只有 `e2e_grab --go` 真实占课位才能验证。

2026-10-24 起 mock 有了提交结果控制口（`/__mock__/submit-result`），
这条路径可以离线钉死了。三种结果档各跑一轮：

    full            → FAILED（终态，只打一发，不重试）
    success         → WON（真「抢到」）
    already_in_class→ WON（flag=6 = 该班已在名下，唯一的「超时但生效」发现路径）

全程离线：只打 mock_server 起的本地假教务，不碰真实教务、不需要浏览器。

    python tests/smoke_submit_live.py
"""

import json
import os
import sys
import tempfile
import time
import urllib.request

sys.path.insert(0, ".")

# 必须在 import ui.* 之前设好（与 smoke_serial_live 同理由）
os.environ["XK_STATE_DIR"] = tempfile.mkdtemp(prefix="xk_submit_state_")

from mock_server import start_mock  # noqa: E402

CAP = "captures/2026-09-29-open2"
#: Tab0「主修课程」在这份抓包里没有课程行，用 Tab1「板块课(大学体育（一））」。
TAB = 1

_fails: list[str] = []


def expect(label, cond, detail=""):
    print(("  OK   " if cond else "  FAIL ") + label + ("" if cond else f"  → {detail}"))
    if not cond:
        _fails.append(label)


httpd, port = start_mock(CAP, port=0)
os.environ["XK_SCHOOL_URL"] = f"http://127.0.0.1:{port}/jwglxt/"
CTRL = f"http://127.0.0.1:{port}/__mock__/submit-result"


def set_submit_result(result: str) -> None:
    req = urllib.request.Request(
        CTRL, data=json.dumps({"result": result}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5) as r:
        body = json.loads(r.read().decode())
    assert body.get("ok"), body


from core.client import ZfClient  # noqa: E402
from core.config import Credential  # noqa: E402
from engine import GrabbingRunner, Plan, PlanItem, TaskState  # noqa: E402
from engine.events import EventType  # noqa: E402
from ui.state import _school_from_env  # noqa: E402

print("=" * 62)
print(f"① 真客户端建会话（模拟教务 {CAP} @ :{port}）")
print("=" * 62)

cred = Credential(cookie_header="JSESSIONID=mock; route=mock", source="mock")
main = ZfClient(cred, _school_from_env())
expect("init 真打了 http 并拿到上下文", bool(main.init(force=True)))
expect("模拟教务处于「已开放」", main.is_open is True)

main.switch_tab(main.tabs[TAB])
rows, _meta = main.query_courses("", tab_index=TAB)
expect("查到课程列表", bool(rows))
kch = rows[0].get("kch_id") or ""
kcmc = rows[0].get("kcmc") or "测试课"
print(f"   课程：{kcmc}  kch_id={kch}")

cls = main.query_classes(kch, tab_index=TAB)
expect("查到教学班且带一次性令牌", bool(cls) and all(c.do_id for c in cls))
real_do_id = cls[0].do_id if cls else ""
real_jxb_id = cls[0].jxb_id if cls else ""


def run_one(result: str, label: str):
    """用一个全新 item + 全新 runner 跑一轮，返回 (events, plan)。"""
    set_submit_result(result)
    events: list = []
    item = PlanItem(
        kch_id=kch, kcmc=kcmc, xf="1.0",
        do_id=real_do_id, jxb_id=real_jxb_id,
        tab_index=TAB, kklxdm="06",
        token_at=time.monotonic(),
        precheck=True,          # 顺带过一遍预检（mock 桩按「无冲突」放行）
        max_attempts=3, interval_ms=50,
    )
    plan = Plan()
    plan.add(item)
    runner = GrabbingRunner(main, plan, on_event=events.append)
    runner.run()
    types = [e.type.value for e in events]
    submits = [e for e in events if e.type.value == "attempt"]
    print(f"   [{label}] 提交 {len(submits)} 发，事件 {types[-4:]}")
    return events, plan, types


print()
print("=" * 62)
print("② 默认 full：满员 → 终态失败，只打一发")
print("=" * 62)
events, plan, types = run_one("full", "full")
expect("full → FAILED", plan.items[0].state is TaskState.FAILED,
       f"实际 {plan.items[0].state.value}")
expect("full 只打一发（满员不重试）", len([t for t in types if t == "attempt"]) == 1)
expect("失败消息带服务端人数（铁律 #10）", "46" in (plan.items[0].last_msg or ""),
       f"实际 {plan.items[0].last_msg!r}")

print()
print("=" * 62)
print("③ success：真「抢到」→ WON")
print("=" * 62)
events, plan, types = run_one("success", "success")
expect("success → WON", plan.items[0].state is TaskState.WON,
       f"实际 {plan.items[0].state.value}")
expect("事件里有 success", "success" in types)
expect("success 是第一次提交就中（不浪费配额）",
       len([t for t in types if t == "attempt"]) == 1)

print()
print("=" * 62)
print("④ already_in_class：flag=6 → 「写超时但实际生效」判 WON")
print("=" * 62)
events, plan, types = run_one("already_in_class", "already")
expect("flag=6 → WON（不能把已选上报成失败）", plan.items[0].state is TaskState.WON,
       f"实际 {plan.items[0].state.value} / msg={plan.items[0].last_msg!r}")
expect("事件里有 success", "success" in types)

# 收尾：恢复默认档，免得影响别的用例对 mock 默认行为的假设
set_submit_result("full")

print()
if _fails:
    print(f"submit 成功路径: ✗（{len(_fails)} 条未过）")
    sys.exit(1)
print("submit 成功路径: ✓ 全部通过")
