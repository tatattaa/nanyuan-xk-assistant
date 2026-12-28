"""真实 HTTP 层校验「预热加速」：起一个 mock2 假教务（随机端口，不碰 8724），
用真实 ZfClient + GrabbingRunner 跑一次 3 门课（同 Tab 09）的定时开抢，验证：

  · init 按清单热备 Tab：日志出现「按清单热备 Tab → [09] …（跳过 主修课程）」
  · 预热期把 3 门课的教学班全部解析出来
  · T0 一到立即 submit，3 门全部抢到（flag=1）

⚠️ mock2 是本地回环、几乎没有 RTT，所以这里**不**证并发加速
   （并发加速由 tests/verify_prewarm_fast.py 用 0.3s RTT 的替身证明）。
"""

import importlib.util
import logging
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

_fails = []


def expect(label, cond, detail=""):
    if cond:
        print(f"  OK   {label}")
    else:
        _fails.append(label)
        print(f"  FAIL {label}  {detail}")


_spec = importlib.util.spec_from_file_location(
    "mock2_server", os.path.join(ROOT, "tools", "mock2_server.py")
)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)  # type: ignore[union-attr]
httpd, ds = _mod.start(os.path.join(ROOT, "state", "mock2", "dataset.json"), port=0)
port = httpd.server_address[1]
os.environ["XK_SCHOOL_URL"] = f"http://127.0.0.1:{port}/jwglxt/"
print(f"mock2 on 127.0.0.1:{port}  counts={ds.counts()}")

from core.client import ZfClient  # noqa: E402
from core.config import Credential  # noqa: E402
from engine.plan import Plan, PlanItem  # noqa: E402
from engine.runner import GrabbingRunner  # noqa: E402
from ui.state import _school_from_env  # noqa: E402

try:
    cred = Credential(cookie_header="JSESSIONID=mock2; route=mock2", source="mock2")
    cli = ZfClient(cred, _school_from_env())
    cli.init()
    expect("mock2 会话建立，选课已开放", cli.is_open)
    expect("解析到 2 个课程类别", len(cli.tabs) == 2,
           str([(t.kklxdm, t.name) for t in cli.tabs]))

    # 从 09 桶里挑 3 门有教学班的课
    rows = (ds.courses or {}).get("09") or []
    kchs = []
    for r in rows:
        k = str(r.get("kch_id"))
        if k in (ds.classes or {}) and k not in kchs:
            kchs.append(k)
    kchs = kchs[:3]
    expect("数据集里凑到 3 门有教学班的课", len(kchs) == 3, f"{kchs}")

    # 抓 xk.client 的 INFO 日志（init 步骤2 的「按清单热备 Tab」就在这里）
    class _Grab(logging.Handler):
        def __init__(self):
            super().__init__()
            self.msgs = []

        def emit(self, rec):
            self.msgs.append(rec.getMessage())

    grab = _Grab()
    lg = logging.getLogger("xk.client")
    lg.setLevel(logging.INFO)
    lg.addHandler(grab)

    clock = cli.sync_clock(samples=1)
    start = clock.server_now() + 6.0
    plan = Plan(start_at=start, warmup_s=30.0, global_deadline_s=25.0)
    for i, k in enumerate(kchs):
        plan.add(PlanItem(kch_id=k, kcmc=f"课{k}", kklxdm="09", tab_index=1, priority=i))

    logs = []

    def sink(ev):
        msg = getattr(ev, "msg", "") or getattr(ev, "message", "") or ""
        if msg:
            logs.append(msg)

    t0 = time.monotonic()
    GrabbingRunner(cli, plan, on_event=sink).run()
    elapsed = time.monotonic() - t0
    all_msgs = grab.msgs + logs

    print("---- 关键日志 ----")
    for m in all_msgs:
        if any(k in m for k in ("热备", "query_classes", "开放")):
            print("  •", m)

    expect("⭐ init 按清单热备 Tab 09（跳过 01 主修）",
           any("按清单热备 Tab" in m and "09" in m for m in all_msgs),
           "未见热备日志")
    expect("预热期解析出全部 3 门课的教学班",
           len([m for m in all_msgs if "query_classes(" in m]) >= 3,
           f"{len([m for m in all_msgs if 'query_classes(' in m])} 条")
    expect("⭐ 3 门课全部抢到", len(plan.won) == 3, f"{len(plan.won)}/3")
    expect("整轮耗时贴着 T0（预热不拖到开火后才完成）",
           elapsed < 6.0 + 3.0, f"{elapsed:.2f}s")
finally:
    httpd.shutdown()

print()
if _fails:
    print(f"=== 预热加速（真实 HTTP / mock2）失败 {len(_fails)} 项：{_fails} ===")
    raise SystemExit(1)
print("=== 预热加速（真实 HTTP / mock2）校验通过 ===")
