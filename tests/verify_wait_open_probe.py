"""蹲课「每一发之前先探选课是否开放」自检（2026-12-29）。

用户要求：蹲课在每次请求前先探查「抢课是否开启」，未开启就每隔 1.3 秒探一次，
直到开启再正常蹲。本文件全程离线（假客户端），验四件事：

  A. 未开放期：**一个 submit 都不发**，只按 ~1.3 秒节拍反复 init 探测；
  B. 探测间隔确实 ≈1.3 秒（不是抢课的 30/60 秒耐心，也不是旧的 0.3 秒）；
  C. 一旦 is_open 翻绿：自动转入正常蹲课并提交，不误判死；
  D. 服务端在响应里回「未开放」（source=server_body）：蹲课**永不**按 60 秒耐心判死，
     保持 1.3 秒节拍继续探（抢课仍按原耐心收口）。

    PYTHONIOENCODING=utf-8 .venv\\Scripts\\python.exe tests\\verify_wait_open_probe.py
"""

import sys
import threading
import time

sys.path.insert(0, ".")

import engine.runner as R  # noqa: E402
from core import XKError  # noqa: E402
from core.errors import FailureKind  # noqa: E402
from engine import GrabbingRunner, Plan, PlanItem, TaskState  # noqa: E402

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
    xkkz_id = "K1"
    xkkz_xh = "E1"
    njdm_id = "2024"
    zyh_id = "117"


class FakeClock:
    synced = True

    def describe(self):
        return "FakeClock"

    def as_dict(self):
        return {}

    def server_now(self):
        return time.time()

    def monotonic_at(self, ts):
        return time.monotonic() + (ts - time.time())

    def lead_seconds(self, minimum=0.2, cap=1.5):
        return minimum


class ProbeClient:
    """open_ 由 init 次数控制：第 opens_at 次 init 起翻绿。"""

    def __init__(self, *, opens_at=None, submit_result=None):
        self.opens_at = opens_at
        self._inits = 0
        self._open = open_at_none = opens_at is None
        self.tabs = [FakeTab()]
        self.store_at = 0.0
        self.clock = FakeClock()
        self.init_times: list[float] = []
        self.submits: list[float] = []
        self.submit_result = submit_result or {"success": True, "flag": "1",
                                               "msg": "", "kind": None}
        self.max_inflight = 0
        self._inflight = 0

    def init(self, force=False, prefer_kklxdm=None):
        self._inits += 1
        self.store_at = time.monotonic()
        self.init_times.append(self.store_at)
        if self.opens_at is not None and self._inits >= self.opens_at:
            self._open = True
        return {"_open": "1" if self._open else "0"}

    @property
    def is_open(self):
        return self._open

    @property
    def store_age_s(self):
        return None if not self.store_at else time.monotonic() - self.store_at

    def sync_clock(self, samples=4):
        return self.clock

    def tab_at(self, i):
        return self.tabs[i] if 0 <= i < len(self.tabs) else None

    def find_tab(self, kklxdm):
        return next((t for t in self.tabs if t.kklxdm == kklxdm), None)

    def query_classes(self, kch_id, **kw):
        if not self._open:
            raise XKError(FailureKind.NOT_OPEN, "当前不属于选课阶段")
        return []

    def precheck_conflict(self, kch_id, do_id):
        return {}

    def submit(self, kch_id, do_id, *, kcmc="", **kw):
        if not self._open:
            return {"success": False, "flag": "", "msg": "未开放",
                    "kind": FailureKind.NOT_OPEN, "source": "local_gate"}
        self._inflight += 1
        self.max_inflight = max(self.max_inflight, self._inflight)
        self.submits.append(time.monotonic())
        self._inflight -= 1
        return dict(self.submit_result)


def wait_plan(*, deadline_s=30.0, item_kw=None):
    p = Plan(retry_mode="round_robin", global_deadline_s=deadline_s)
    kw = {"kch_id": "W1", "do_id": "D1", "kcmc": "蹲课甲", "precheck": False,
          "max_attempts": -1, "interval_ms": 800, "budget_s": 0.0}
    kw.update(item_kw or {})
    p.add(PlanItem(**kw))
    return p


def run(client, plan, timeout):
    events = []
    runner = GrabbingRunner(client, plan, on_event=events.append)
    th = threading.Thread(target=runner.run, daemon=True)
    th.start()
    th.join(timeout)
    runner.stop()
    return runner, events


def logs(events):
    return "\n".join(e.message or "" for e in events if e.type is R.EventType.LOG)


# ===========================================================================
print("=" * 66)
print("A/B/C  未开放期只探不发；≈1.3 秒节拍；翻绿后自动开蹲")
print("=" * 66)
cli = ProbeClient(opens_at=3)          # 第 3 次 init 才开放
plan = wait_plan()
t0 = time.monotonic()
runner, ev = run(cli, plan, timeout=8.0)

gaps = [b - a for a, b in zip(cli.init_times, cli.init_times[1:])]
open_at = cli.init_times[2] if len(cli.init_times) >= 3 else None
submits_before_open = [t for t in cli.submits if open_at and t < open_at]

print(f"   init 次数={len(cli.init_times)} 提交次数={len(cli.submits)}")
print(f"   探测间隔={[round(g, 3) for g in gaps]}")
expect("A1 未开放期一个 submit 都没发", not submits_before_open,
       f"{len(submits_before_open)} 次")
# 第 1 个间隔是「启动 init → 立即第一次探测」≈0，属预期；看后续探测节拍。
_probe_gaps = gaps[1:]
expect("B1 探测间隔 ≈1.3 秒（1.1–1.7）",
       len(_probe_gaps) >= 1 and all(1.1 <= g <= 1.7 for g in _probe_gaps),
       str([round(g, 3) for g in _probe_gaps]))
expect("C1 开放后自动提交并抢到",
       plan.items[0].state is TaskState.WON and len(cli.submits) >= 1,
       f"{plan.items[0].state} submits={len(cli.submits)}")
expect("C2 全程只有一个在途请求", cli.max_inflight <= 1, str(cli.max_inflight))
_lg = logs(ev)
expect("C3 日志有「尚未开放…每 1.3 秒探测」", "每 1.3 秒探测一次" in _lg, _lg[-200:])
expect("C4 日志有「已开放…转入正常循环」", "蹲课转入正常循环" in _lg, _lg[-200:])

# ===========================================================================
print()
print("=" * 66)
print("D  服务端回「未开放」(server_body)：蹲课不判死，保持 1.3 秒节拍")
print("=" * 66)
NOT_OPEN_RES = {"success": False, "flag": "", "msg": "选课未开始",
                "kind": FailureKind.NOT_OPEN, "source": "server_body"}
cli2 = ProbeClient(opens_at=None, submit_result=NOT_OPEN_RES)
cli2._open = True
plan2 = wait_plan(deadline_s=60.0)
runner2, ev2 = run(cli2, plan2, timeout=5.0)
gaps2 = [b - a for a, b in zip(cli2.submits, cli2.submits[1:])]
print(f"   提交次数={len(cli2.submits)} 间隔={[round(g, 3) for g in gaps2]}")
expect("D1 持续按节拍重探（>=3 发）", len(cli2.submits) >= 3, str(len(cli2.submits)))
expect("D2 间隔 ≈1.3 秒（1.1–1.7）",
       len(gaps2) >= 2 and all(1.1 <= g <= 1.7 for g in gaps2[:3]),
       str([round(g, 3) for g in gaps2]))
expect("D3 5 秒内**没有**被 60 秒耐心判死",
       plan2.items[0].state is not TaskState.FAILED, str(plan2.items[0].state))
expect("D4 日志不含「耐心上限」判死文案", "耐心上限" not in logs(ev2), logs(ev2)[-200:])

# ===========================================================================
print()
print("=" * 66)
print("E  多门蹲课共用探测节拍：3 项 × 3 秒只 init ~3 次（不是 3×3 次）")
print("=" * 66)
cli3 = ProbeClient(opens_at=None)      # 永不开放
cli3._open = False
plan3 = Plan(retry_mode="round_robin", global_deadline_s=30.0)
for i in range(3):
    plan3.add(PlanItem(kch_id=f"W{i}", do_id=f"D{i}", kcmc=f"蹲{i}",
                       precheck=False, max_attempts=-1, interval_ms=800, budget_s=0.0))
runner3, _ = run(cli3, plan3, timeout=3.6)
print(f"   3 项 3.6 秒内 init 次数={len(cli3.init_times)} 提交次数={len(cli3.submits)}")
expect("E1 探测共用：init 次数明显少于「每项各探」的 9 次",
       len(cli3.init_times) <= 5, str(len(cli3.init_times)))
expect("E2 未开放期仍是一个 submit 都不发", len(cli3.submits) == 0,
       str(len(cli3.submits)))

print()
print("=" * 66)
if _fails:
    print(f"❌ 未通过：{_fails}")
    sys.exit(1)
print("✓ 蹲课探开放 自检全部通过")
