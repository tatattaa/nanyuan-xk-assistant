"""离线自检：抢课 / 蹲课任务互斥（2026-10-24 新增）。

背景：两个任务共用同一个 `sess.client`，而 ZfClient 的 store / tabs /
一次性令牌全是无锁共享状态 —— 蹲课一侧的重查会刷废抢课一侧正拿在手里的
do_jxb_id（反之亦然），引擎层「任一时刻最多一个在途写请求」的不变式只在
单个 runner 内成立。所以入口层必须互斥：任一方在跑，另一方 `start` 直接
拒绝（RuntimeError → /api/start 翻成 400 带原因返回界面）。

本文件不打一个真实请求：用最小 stub 假装「任务在跑」（`running` 只看
runner 的 stopped/done 两个属性，见 ui/state.py），钉死四条规则：

    python tests/smoke_mutex.py
"""
import os
import sys
import tempfile

sys.path.insert(0, ".")

# 必须在 import ui.state 之前把落盘目录指到临时目录（与 smoke_persist 同理由）
os.environ["XK_STATE_DIR"] = tempfile.mkdtemp(prefix="xk_mutex_")

import ui.state as S  # noqa: E402
from engine.plan import Plan, PlanItem  # noqa: E402

_fails = []


def expect(label, cond, detail=""):
    if cond:
        print(f"  OK   {label}")
    else:
        _fails.append(label)
        print(f"  FAIL {label} {detail}")


class BusyRunner:
    """最小「任务在跑」替身：stopped=False 且 done=False 即视为 running。"""

    stopped = False
    done = False


def _plan(tag: str) -> Plan:
    p = Plan()
    p.add(PlanItem(kch_id=f"K{tag}", kcmc=f"课程{tag}", xf="2.0"))
    return p


def _must_reject(label, fn, want_words):
    try:
        fn()
    except RuntimeError as e:
        expect(label, all(w in str(e) for w in want_words), f"实际消息：{e}")
    else:
        expect(label, False, "没有抛 RuntimeError，互斥失效！")


rt = S.Runtime()

# ① 抢课在跑 → 拒绝启动蹲课
rt._runner = BusyRunner()
_must_reject(
    "① 抢课运行中 → start_wait 被拒且说清原因",
    lambda: rt.start_wait(_plan("W")),
    ("抢课", "请先停止"),
)

# ② 蹲课在跑 → 拒绝启动抢课
rt._runner = None
rt._wait_runner = BusyRunner()
_must_reject(
    "② 蹲课运行中 → start 被拒且说清原因",
    lambda: rt.start(_plan("G")),
    ("蹲课", "请先停止"),
)

# ③ 同类任务自身的互斥没被破坏（原有语义）
_must_reject(
    "③ 蹲课运行中 → 再启蹲课仍被拒（原有互斥保持）",
    lambda: rt.start_wait(_plan("W")),
    ("蹲课任务",),
)
rt._wait_runner = None
rt._runner = BusyRunner()
_must_reject(
    "④ 抢课运行中 → 再启抢课仍被拒（原有互斥保持）",
    lambda: rt.start(_plan("G")),
    ("抢课任务",),
)

# ⑤ 互斥放行后的下一站是「没会话」，不是别的错 —— 证明新检查已通过
rt._runner = None
try:
    rt.start(_plan("G"))
except RuntimeError as e:
    expect("⑤ 无任务在跑时 start 不再被互斥挡下（走到会话检查）",
           "凭据" in str(e) or "Cookie" in str(e), f"实际消息：{e}")
else:
    expect("⑤ 无任务在跑时 start 不再被互斥挡下（走到会话检查）",
           False, "竟然直接成功了（没有会话不该成功）")

print()
if _fails:
    print(f"任务互斥: ✗（{len(_fails)} 条未过）")
    sys.exit(1)
print("任务互斥: ✓ 全部通过")
