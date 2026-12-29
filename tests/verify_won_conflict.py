# -*- coding: utf-8 -*-
"""已抢到（本轮 WON）也要算进冲突判定 —— 自检。

背景（2026-12-29 用户）：
    「与已选时间冲突 · 周一一 8-9节 ←→ 已选「数据资源管理」…这里补充一个判定，
      已抢冲突时间也算上。」
    清单里已经抢到的项（TaskState.WON）同样实打实占着课表，新候选撞上它
    必须按硬冲突处理，并在明细里写明是「已抢」而不是「清单/待选」。

覆盖：
    1. Runtime.known_entries() 给 WON 项打 source="won"，PENDING 项仍是 "pending"；
    2. find_conflicts() 撞 WON 项 → level="hard"，source_cn="已抢"；
    3. 明细 detail 里出现「已抢」字样；
    4. 同处的 PENDING 项语义不变（source_cn="清单"）。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from types import SimpleNamespace  # noqa: E402

from core.schedule import ScheduleEntry, Slot, find_conflicts  # noqa: E402
from engine.events import Event, EventType, TaskState  # noqa: E402
from engine.plan import Plan, PlanItem  # noqa: E402
from ui.state import RUNTIME, Runtime  # noqa: E402

WEEKS = tuple(range(1, 18))
FAILED = 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global FAILED
    if cond:
        print(f"  ✓ {name}")
    else:
        FAILED += 1
        print(f"  ✗ {name} {extra}")


def main() -> int:
    cand = Slot(1, 8, 9, WEEKS, "周一 8-9节 · 1-17周")
    won_slot = Slot(1, 8, 10, WEEKS, "周一 8-10节 · 1-17周")

    r = Runtime()
    r._session = None  # 不看已选缓存，只验证清单里的 WON 项
    r._plan = Plan(items=[
        PlanItem(kch_id="WON1", kcmc="数据资源管理", slots=[won_slot],
                 state=TaskState.WON),
        PlanItem(kch_id="PEND1", kcmc="另一门待选", slots=[Slot(1, 9, 10, WEEKS)],
                 state=TaskState.PENDING),
    ])

    known = {e.kch_id: e for e in r.known_entries()}
    check("WON 项进入已知集合", "WON1" in known)
    check("WON 项 source=won", known["WON1"].source == "won",
          f"实际={known.get('WON1').source!r}")
    check("PENDING 项 source=pending", known["PEND1"].source == "pending",
          f"实际={known.get('PEND1').source!r}")

    hits = [h for h in find_conflicts([cand], list(known.values()))
            if h.level == "hard"]
    by_src = {h.source: h for h in hits}
    check("撞 WON 项判为 hard", "won" in by_src and by_src["won"].level == "hard")
    check("WON 命中文案是「已抢」",
          "won" in by_src and by_src["won"].source_cn == "已抢",
          f"实际={by_src.get('won').source_cn if 'won' in by_src else '缺'}")
    check("WON 明细含「已抢」",
          "won" in by_src and "已抢" in by_src["won"].detail,
          f"实际={by_src['won'].detail if 'won' in by_src else '缺'}")
    check("PENDING 明细仍是「清单」",
          "pending" in by_src and by_src["pending"].source_cn == "清单")

    # 已选缓存里 can_drop=True 的行 = 已抢到手（教务给了退课按钮）→ 归到 won
    r2 = Runtime()
    r2._session = SimpleNamespace(selected=[
        ScheduleEntry(kch_id="SEL_WON", kcmc="数据资源管理",
                      slots=[won_slot], source="selected", can_drop=True),
        ScheduleEntry(kch_id="SEL_LOCK", kcmc="系统调整课",
                      slots=[Slot(2, 1, 2, WEEKS)], source="selected",
                      can_drop=False),
    ])
    r2._plan = None
    known2 = {e.kch_id: e for e in r2.known_entries()}
    check("已选可退课 → source=won", known2["SEL_WON"].source == "won",
          f"实际={known2['SEL_WON'].source!r}")
    check("已选不可退 → source=selected", known2["SEL_LOCK"].source == "selected",
          f"实际={known2['SEL_LOCK'].source!r}")
    hits2 = [h for h in find_conflicts([cand], list(known2.values()))
             if h.level == "hard"]
    check("撞已抢（已选可退）文案是「已抢」",
          any("已抢「数据资源管理」" in h.detail for h in hits2),
          f"实际={[h.detail for h in hits2]}")

    # 已抢后缓存必须作废：SUCCESS 事件 → invalidate_selected
    r3 = Runtime()
    r3._session = SimpleNamespace(selected=[ScheduleEntry(kch_id="X")])
    r3.push_event(Event(type=EventType.SUCCESS, message="选课成功：深度学习基础"))
    check("抢到后已选缓存作废", r3.selected is None)

    # /api/conflict 不负责拉已选：新鲜度由前端在「搜索 / 展开教学班」时保证，
    # 后端只读缓存。没有缓存时不得私自打教务（否则每个课程都触发一次外部请求）。
    import ui.app as uiapp
    from fastapi.testclient import TestClient

    class _FakeClient:
        def __init__(self):
            self.calls = 0

        def query_selected(self):
            self.calls += 1
            return []

    fake = _FakeClient()
    RUNTIME._session = SimpleNamespace(client=fake)
    RUNTIME._plan = None
    RUNTIME._selected = None
    # selected 属性读的是 session.selected；置空以模拟“没点过已选页”
    RUNTIME._session.selected = None
    c = TestClient(uiapp.create_app())
    resp = c.post("/api/conflict", json={"items": [
        {"key": "K", "kch_id": "K", "slots": [cand.as_dict()]}]})
    check("冲突接口无缓存也 200", resp.status_code == 200)
    check("冲突接口不主动打教务", fake.calls == 0, f"实际={fake.calls}")
    check("无缓存时 known=False", resp.json().get("known") is False,
          f"实际={resp.json().get('known')!r}")

    # 同课「已抢」不能被整门排除：搜索同一门课时必须报出来
    RUNTIME._session = SimpleNamespace(selected=[
        ScheduleEntry(kch_id="SAME", kcmc="深度学习基础",
                      slots=[won_slot], source="selected", can_drop=True)])
    RUNTIME._plan = None
    resp2 = c.post("/api/conflict", json={"items": [
        {"key": "SAME-K1", "kch_id": "SAME",
         "slots": [Slot(1, 8, 9, WEEKS).as_dict()]}]})
    d2 = resp2.json()["results"]["SAME-K1"]
    check("同课已抢也报冲突", d2["count"] == 1 and d2["vs"] == ["won"],
          f"实际={d2}")

    print()
    if FAILED:
        print(f"===== 失败 {FAILED} 项 =====")
        return 1
    print("===== 已抢冲突判定 自检全部通过 =====")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
