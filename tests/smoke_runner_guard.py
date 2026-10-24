"""离线自检：runner 的两条兜底语义（2026-10-24 新增）。

A. 开火相撞 SESSION_EXPIRED → **整轮停**（与预热相对齐）
   原实现只中止当前项：剩余项会继续对着死会话逐个烧完尝试额度，
   每项再各推一条 NEED_LOGIN。修复后当前项 ABORTED、`_stop` 置位，
   drive 循环收尾（_mark_remaining），**一个多余的请求都不再发**。

B. run() 的兜底 except
   _run_inner 只接 XKError，跑出别的异常原本会线程静默死亡：
   PLAN_DONE 永不发出、项永远停在 RUNNING、SSE 的 done 帧永不满足。
   修复后异常转成显式失败收尾：LOG 说明原因 + 未终态项 ABORTED + PLAN_DONE 照发。

    python tests/smoke_runner_guard.py
"""
import sys

sys.path.insert(0, ".")

from core import XKError  # noqa: E402
from core.errors import FailureKind  # noqa: E402
from engine import GrabbingRunner, Plan, PlanItem, TaskState  # noqa: E402
from engine.events import Event, EventType  # noqa: E402

_fails = []


def expect(label, cond, detail=""):
    if cond:
        print(f"  OK   {label}")
    else:
        _fails.append(label)
        print(f"  FAIL {label} {detail}")


class FakeTab:
    kklxdm = "01"
    name = "主修课程"
    kcmc = "主修课程"


class DeadSessionClient:
    """init 正常、query_classes 一律「登录态失效」—— 复现开火相撞死会话。"""

    def __init__(self):
        self.tabs = [FakeTab()]
        self.query_calls = 0

    def close(self):
        pass

    def init(self, force=False):
        return {"_open": "1"}

    @property
    def is_open(self):
        return True

    @property
    def store_age_s(self):
        return 0.0

    def query_classes(self, *a, **kw):
        self.query_calls += 1
        raise XKError(FailureKind.SESSION_EXPIRED, "会话已失效，请重新登录")


class ExplodingClient:
    """init 直接抛非 XKError —— 复现「引擎内部错误」路径。"""

    tabs: list = []

    def close(self):
        pass

    def init(self, force=False):
        raise ValueError("模拟引擎外异常（编程错误/平台怪癖）")


def _plan(n: int) -> Plan:
    p = Plan()
    for i in range(n):
        p.add(PlanItem(kch_id=f"K{i}", kcmc=f"课程{i}", xf="2.0"))
    return p


# --- A. 会话失效整轮停 ------------------------------------------------------

client = DeadSessionClient()
events: list[Event] = []  # type: ignore[name-defined]
runner = GrabbingRunner(client, _plan(2), on_event=events.append)
plan = runner.run()  # 同步跑：必须自己结束，不许抛

expect("A1 run() 正常返回（线程不死）", runner.done and plan is not None)
expect("A2 只查了一次教学班（剩余项一个请求都没发）", client.query_calls == 1,
       f"实际 query_classes 调了 {client.query_calls} 次")
expect("A3 两项都不在 RUNNING 态",
       all(it.state in (TaskState.ABORTED, TaskState.FAILED) for it in plan.items),
       f"实际 {[it.state.value for it in plan.items]}")
need_login = [e for e in events if e.type is EventType.NEED_LOGIN]
expect("A4 NEED_LOGIN 只推一条（不是每项一条刷屏）", len(need_login) == 1,
       f"实际 {len(need_login)} 条")
expect("A5 PLAN_DONE 照常发出（SSE 的 done 帧条件不破）",
       any(e.type is EventType.PLAN_DONE for e in events))

# --- B. 引擎内部错误兜底 ----------------------------------------------------

events2: list[Event] = []  # type: ignore[name-defined]
runner2 = GrabbingRunner(ExplodingClient(), _plan(1), on_event=events2.append)
plan2 = runner2.run()  # 修复前：ValueError 直接炸出 run()，PLAN_DONE 不发

expect("B1 run() 吞掉内部异常并返回（不炸线程）", runner2.done and plan2 is not None)
expect("B2 项被显式标 ABORTED（不再永远停在 RUNNING）",
       plan2.items[0].state is TaskState.ABORTED,
       f"实际 {plan2.items[0].state.value}")
logmsgs = [e.message for e in events2 if e.type is EventType.LOG]
expect("B3 日志里写明了内部错误原因",
       any("引擎内部错误" in m and "ValueError" in m for m in logmsgs),
       f"实际日志 {logmsgs}")
expect("B4 PLAN_DONE 照常发出（界面/SSE 能收尾）",
       any(e.type is EventType.PLAN_DONE for e in events2))

print()
if _fails:
    print(f"runner 兜底: ✗（{len(_fails)} 条未过）")
    sys.exit(1)
print("runner 兜底: ✓ 全部通过")
