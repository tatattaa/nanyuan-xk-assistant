"""预热加速三项（2026-12-28 用户「做123」）回归。

1) 检测窗口：最后 5 秒按 250ms 一轮 —— 由 `smoke_schedule.py` 场景 E2 钉住。
2) 只热备命中 Tab：`init()` 收到 `prefer_kklxdm` = 清单真正用到的类别，
   不再先白备第一个 Tab（实测曾白备 01 主修 ~0.5s）。
3) 同 Tab 多课并发解析：解析耗时 ≈ 一次 RTT，而不是 N 次 RTT 相加。

不连真实教务：FakeClient 记录 init 的 prefer、切 Tab 次数、每次查班的起止时刻。
"""

import sys
import threading
import time

sys.path.insert(0, ".")

from core.client import Jxb, Tab
from engine.plan import Plan, PlanItem
from engine.runner import GrabbingRunner

_fails = []


def expect(label, cond, detail=""):
    if cond:
        print(f"  OK   {label}")
    else:
        _fails.append(label)
        print(f"  FAIL {label}  {detail}")


class FakeClock:
    def __init__(self, offset=0.0, uncertainty=0.25):
        self.offset = offset
        self.uncertainty = uncertainty
        self.synced = True
        self.rtt = 0.25

    def server_now(self):
        return time.time() + self.offset

    def monotonic_at(self, ts):
        return time.monotonic() + (ts - self.server_now())

    def lead_seconds(self, minimum=0.2, cap=1.5):
        return max(minimum, min(cap, round(self.uncertainty * 10) / 10 + 0.05))

    def describe(self):
        return "FakeClock"

    def as_dict(self):
        return {"synced": True, "offset_ms": 0.0}


class FakeClient:
    """模拟真实 client 的 Tab 语义：切 Tab 有代价（这里只是记一笔）。"""

    supports_prefer_tab = True

    def __init__(self, tabs, rtt=0.25):
        self.clock = FakeClock()
        self.tabs = tabs
        self.rtt = rtt
        self._cur_tab = None
        self.init_calls = []      # 每次 init 收到的 prefer_kklxdm
        self.switch_calls = []    # 每次切 Tab 的 kklxdm
        self.query_windows = []   # (kch_id, t0, t1)

    # 让 _context_suspect() 判「需要重抓」，否则预热相一次 init 都不会调
    @property
    def store_age_s(self):
        return 99999.0

    def init(self, force=False, *, prefer_kklxdm=None):
        self.init_calls.append(prefer_kklxdm)
        # 真实 client 的步骤 2：按 prefer 选 Tab（找不到退回第一个）
        t = None
        if prefer_kklxdm:
            t = next((x for x in self.tabs if x.kklxdm == prefer_kklxdm), None)
        if t is None and self.tabs:
            t = self.tabs[0]
        if t is not None:
            self.switch_calls.append(t.kklxdm)
            self._cur_tab = t
        return {"_open": "1"}

    @property
    def is_open(self):
        return True

    def tab_at(self, i):
        return self.tabs[i] if 0 <= i < len(self.tabs) else None

    def find_tab(self, kklxdm):
        return next((t for t in self.tabs if t.kklxdm == kklxdm), None)

    def _ensure_tab(self, tab):
        if tab is None:
            return self._cur_tab
        if self._cur_tab is None or (
            self._cur_tab.kklxdm,
            self._cur_tab.xkkz_xh,
        ) != (tab.kklxdm, tab.xkkz_xh):
            self.switch_calls.append(tab.kklxdm)
            self._cur_tab = tab
        return tab

    def query_classes(self, kch_id, *, tab=None, kklxdm=None, cxbj="0", fxbj="0", **kw):
        t0 = time.monotonic()
        time.sleep(self.rtt)          # 模拟一次真实 RTT
        t1 = time.monotonic()
        self.query_windows.append((kch_id, t0, t1))
        return [
            Jxb(
                jxb_id=f"j-{kch_id}",
                do_id=f"do-{kch_id}",
                kcmc=f"课{kch_id}",
                jsxx="张老师",
                sksj="星期三第3-4节",
                jxbrl="60",
                yxzrs="10",
            )
        ]

    def precheck_conflict(self, kch_id, do_id):
        return {}

    def submit(self, kch_id, do_id, **kw):
        return {"success": True, "flag": "1", "msg": "", "kind": None}

    def sync_clock(self, samples=4):
        return self.clock

    def close(self):
        pass


TAB01 = Tab(kklxdm="01", xkkz_id="X01", njdm_id="2024", zyh_id="117",
            xkkz_xh="H01", name="主修课程")
TAB09 = Tab(kklxdm="09", xkkz_id="X09", njdm_id="2024", zyh_id="117",
            xkkz_xh="H09", name="特殊课程")

ck = FakeClock()
cli = FakeClient([TAB01, TAB09], rtt=0.30)

events = []


def sink(ev):
    events.append(ev.type.value)


plan = Plan(start_at=ck.server_now() + 1.6, warmup_s=10.0, global_deadline_s=10.0)
# 两门课都在 09 特殊课程，且必须走 tab_index=1（真实清单的形态）
for i, kch in enumerate(("K1", "K2")):
    it = PlanItem(kch_id=kch, kcmc=f"课{kch}", kklxdm="09", tab_index=1, priority=i)
    plan.add(it)

runner = GrabbingRunner(cli, plan, on_event=sink)
th = threading.Thread(target=runner.run, daemon=True)
th.start()
th.join(12.0)

print(f"   init prefer 记录 = {cli.init_calls}")
print(f"   切 Tab 记录 = {cli.switch_calls}")
print(f"   查班窗口 = {[(k, round(t1 - t0, 3)) for k, t0, t1 in cli.query_windows]}")

# --- ① 只热备命中 Tab：init 拿到 prefer=09，且从未白切 01 ---
expect("init 收到 prefer_kklxdm='09'（清单命中的类别）",
       bool(cli.init_calls) and cli.init_calls[0] == "09",
       f"{cli.init_calls}")
expect("⭐ 预热期从未白备 01 主修（省掉一次 Display 加载）",
       "01" not in cli.switch_calls, f"{cli.switch_calls}")
expect("每次切 Tab 都命中 09（计划开始 init + 预热 init 各一次，均不碰 01）",
       bool(cli.switch_calls) and set(cli.switch_calls) == {"09"},
       f"{cli.switch_calls}")

# --- ② 同 Tab 并发：两门课的查班窗口必须重叠，总跨度 ≈ 1 个 RTT ---
wins = sorted(cli.query_windows, key=lambda w: w[1])
overlap = len(wins) == 2 and wins[1][1] < wins[0][2]
span = (max(w[2] for w in wins) - min(w[1] for w in wins)) if wins else 0.0
print(f"   并发重叠={overlap}，两门合计跨度={span:.3f}s（串行应 ≈0.60s）")
expect("两门课的查班确实并发（窗口重叠）", overlap, f"windows={wins}")
expect("⭐ 合计跨度 < 0.55s（≈1 个 RTT，证明不是串行 2×0.30s）",
       span < 0.55, f"{span:.3f}s")

# --- ③ 预热结果不被并发破坏：两项都拿到令牌、都抢到 ---
expect("两项都在预热期拿到 do_id",
       all(it.do_id == f"do-{it.kch_id}" for it in plan.items),
       f"{[(it.kch_id, it.do_id) for it in plan.items]}")
expect("两项都抢到", len(plan.won) == 2, f"{len(plan.won)}")

print()
if _fails:
    print(f"=== 预热加速自检失败 {len(_fails)} 项：{_fails} ===")
    raise SystemExit(1)
print("=== 预热加速（命中 Tab / 并发解析）自检全部通过 ===")
