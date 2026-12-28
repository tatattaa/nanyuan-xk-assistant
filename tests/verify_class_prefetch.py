# -*- coding: utf-8 -*-
"""验收：搜索课程后自动预取「所有课程的教学班」并落盘（2026-12-28）。

两段：
  A. 单元 —— ClassPrefetcher 用一个假客户端跑 5 门课，断言 5 门都被落盘，
     且间隔节流、去重、TTL 跳过、抢课忙时暂停都按预期工作。
  B. 集成 —— 真起一个 `serve.py --mock2 --port 8731`（第二个模拟教务），
     调 `/api/courses` 后轮询 classes.json，断言后台预取确实把教学班补进去了。

运行：& ".venv\\Scripts\\python.exe" tests\\verify_class_prefetch.py
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

ok_count = 0


def ok(msg: str) -> None:
    global ok_count
    ok_count += 1
    print(f"  [PASS] {msg}")


def fail(msg: str) -> None:
    print(f"  [FAIL] {msg}")
    raise SystemExit(1)


def wait_until(cond, timeout=15.0, interval=0.1):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(interval)
    return False


# ---------------------------------------------------------------------------
# A. 单元：假客户端
# ---------------------------------------------------------------------------
def part_a() -> None:
    print("A) ClassPrefetcher 单元（假客户端）")
    tmp = tempfile.mkdtemp(prefix="xk_prefetch_")
    os.environ["XK_STATE_DIR"] = tmp
    from ui import state  # 依赖 XK_STATE_DIR，必须在设好后再 import
    import ui.app as appmod
    from ui.class_prefetch import ClassPrefetcher

    class FakeJxb:
        def __init__(self, kch_id: str, idx: int):
            self.kcmc = f"课程{kch_id}"
            self.jsxx = "1/张老师/"
            self.sksj = "星期一第1-2节{1-16周}"
            self.jxdd = "1号楼101"
            self.xf = "2.0"
            self.jxbrl = "30"
            self.yxzrs = "40"
            self.do_id = f"DO_{kch_id}_{idx}"
            self.jxb_id = f"JXB_{kch_id}_{idx}"
            self.kkxymc = "测试学院"
            self.is_full = False

    class FakeClient:
        is_open = True
        calls: list[str] = []

        def query_classes(self, kch_id, **kw):
            FakeClient.calls.append(kch_id)
            return [FakeJxb(kch_id, i) for i in range(3)]

    class FakeSess:
        client = FakeClient()

    sess = FakeSess()
    busy = {"v": False}
    logs: list[str] = []
    pf = ClassPrefetcher(
        get_session=lambda: sess,
        build_items=appmod._class_items,
        save_fn=state.save_classes_snapshot,
        invalidate_fn=lambda: None,
        log_fn=lambda msg, level="info": logs.append(msg),
        is_busy=lambda: busy["v"],
        interval_ms=1,
        ttl_s=600,
    )
    pf.start()

    # 抢课忙时：入队也不应真的查询（fatal 丢弃本轮）
    busy["v"] = True
    pf.submit([{"kch_id": "BUSY1", "kcmc": "忙时课", "kklxdm": "01"}], tab_index=0)
    time.sleep(0.4)
    if "BUSY1" in FakeClient.calls:
        fail("抢课忙时不应发起查询")
    ok("抢课进行中 → 暂停预取，不发请求")
    busy["v"] = False

    rows = [{"kch_id": f"K{i}", "kch": f"C{i}", "kcmc": f"课{i}", "kklxdm": "01"} for i in range(5)]
    n = pf.submit(rows, tab_index=0, kklxdm="01", kklxmc="主修课程")
    if n != 5:
        fail(f"应入队 5 门，实际 {n}")
    ok("submit 入队 5 门")

    # 重复提交应被去重
    n2 = pf.submit(rows, tab_index=0, kklxdm="01")
    if n2 != 0:
        fail(f"重复提交应去重为 0，实际 {n2}")
    ok("重复提交被去重（0 门）")

    got = {}
    if not wait_until(lambda: len(state.read_classes_snapshot().get("courses") or {}) >= 5, 10):
        fail("10s 内没有把 5 门课落盘")
    got = state.read_classes_snapshot()["courses"]
    if set(got.keys()) != {f"K{i}" for i in range(5)}:
        fail(f"落盘的课程号不对：{sorted(got)}")
    ok("5 门课程全部落盘")
    e = got["K0"]
    if e["count"] != 3 or len(e["items"]) != 3:
        fail(f"K0 应有 3 个教学班，实际 {e['count']}")
    if e["kklxmc"] != "主修课程":
        fail(f"kklxmc 应透传，实际 {e['kklxmc']!r}")
    ok("教学班条目结构正确（3 个班 + kklxmc 透传）")

    # TTL 内再搜索不应重复取
    FakeClient.calls.clear()
    n3 = pf.submit(rows, tab_index=0, kklxdm="01")
    if n3 != 0:
        fail(f"TTL 内应跳过，实际入队 {n3}")
    time.sleep(0.3)
    if FakeClient.calls:
        fail(f"TTL 内不应再查询，实际查询 {FakeClient.calls}")
    ok("TTL 内已落盘的课程被跳过")

    # 打开 TTL=0 的预取器应全部重取
    pf2 = ClassPrefetcher(
        get_session=lambda: sess,
        build_items=appmod._class_items,
        save_fn=state.save_classes_snapshot,
        invalidate_fn=lambda: None,
        log_fn=lambda *a, **k: None,
        is_busy=lambda: False,
        interval_ms=1,
        ttl_s=0,
    )
    pf2.start()
    n4 = pf2.submit(rows, tab_index=0, kklxdm="01")
    if n4 != 5:
        fail(f"TTL=0 应重取 5 门，实际 {n4}")
    if not wait_until(lambda: len(FakeClient.calls) >= 5, 10):
        fail("TTL=0 时没有重取")
    ok("TTL=0 时强制刷新全部")
    pf.stop()
    pf2.stop()
    shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# B. 集成：第二个模拟教务
# ---------------------------------------------------------------------------
def _get(url: str):
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))


def part_b() -> None:
    print("B) 集成：serve.py --mock2 端口 8731")
    port = 8731
    base = f"http://127.0.0.1:{port}"
    state_dir = os.path.join(ROOT, "state", "mock2", f"p{port}")
    shutil.rmtree(state_dir, ignore_errors=True)
    py = os.path.join(ROOT, ".venv", "Scripts", "python.exe")
    log = tempfile.NamedTemporaryFile(prefix="xk_prefetch_srv_", suffix=".log", delete=False)
    proc = subprocess.Popen(
        [py, "serve.py", "--mock2", "--port", str(port), "--no-browser", "--access-key", "none"],
        cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
    )
    try:
        up = wait_until(lambda: _safe(lambda: _get(base + "/api/state"), None) is not None, 25)
        if not up:
            fail("服务 25s 内没起来")
        st = _get(base + "/api/state")
        # mock2 的会话是 --mock2 直接挂上的，session_state 正常就是 "unverified"
        #（没走浏览器探活），真正要看到的是 has_session + inited + is_open。
        if not st.get("has_session") or not st.get("inited"):
            fail(f"mock2 会话没建立：{st.get('session_state')} has_session={st.get('has_session')} inited={st.get('inited')}")
        if not st.get("is_open"):
            fail("mock2 不在选课开放态，无法查教学班")
        ok("mock2 实例起来且会话已建立")

        tabs = _get(base + "/api/tabs").get("items") or []
        if not tabs:
            fail("没有课程 Tab")
        tab_index = 0
        kklxdm = tabs[0].get("kklxdm", "")
        r = _get(base + f"/api/courses?tab_index={tab_index}&size=200")
        rows = r.get("rows") or []
        if not rows:
            fail("搜索结果为空")
        kch_ids = {str(x.get("kch_id")) for x in rows if x.get("kch_id")}
        ok(f"搜索到 {len(rows)} 行课程（{len(kch_ids)} 个课程号）")
        if not kch_ids:
            fail("课程行里没有 kch_id，无法预取")

        snap = os.path.join(state_dir, "classes.json")

        def loaded():
            if not os.path.exists(snap):
                return False
            try:
                d = json.loads(open(snap, encoding="utf-8").read())
            except Exception:
                return False
            return bool(d.get("courses"))

        if not wait_until(loaded, 40, 0.3):
            fail("40s 内 classes.json 仍为空 —— 后台预取没生效")
        courses = json.loads(open(snap, encoding="utf-8").read())["courses"]
        bad = [k for k in courses if k not in kch_ids]
        if bad:
            fail(f"落盘了不属于本次搜索的课程号：{bad}")
        ok(f"后台预取落盘 {len(courses)} 门课的教学班：{sorted(courses)[:6]}…")
        total = sum(len(v.get('items') or []) for v in courses.values())
        if total <= 0:
            fail("落盘条目里没有教学班")
        ok(f"共落盘 {total} 个教学班条目")

        # 关键回归：/api/classes 的行内构建必须与后台预取落盘结构完全一致
        kid = sorted(courses)[0]
        one = _get(base + f"/api/classes?kch_id={kid}&tab_index={tab_index}&kklxdm={kklxdm}")
        if not one.get("items"):
            fail("/api/classes 返回空")
        want_keys = {
            "jxb_id", "do_id", "kcmc", "jsxx", "sksj", "jxdd", "jxbrl", "yxzrs",
            "kxkymc", "xf", "is_full", "teacher_text", "sksj_text", "jxdd_text",
            "jxdd_list", "slots",
        }
        got_keys = set(one["items"][0].keys())
        if got_keys != want_keys:
            fail(f"/api/classes item 字段与预期不符，差集={got_keys ^ want_keys}")
        if len(one["items"]) != courses[kid]["count"]:
            fail(f"/api/classes 与预取落盘条数不一致：{len(one['items'])} vs {courses[kid]['count']}")
        ok("GET /api/classes 与预取落盘结构/条数完全一致")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except Exception:
            proc.kill()
        log.close()
        shutil.rmtree(state_dir, ignore_errors=True)


def _safe(fn, default):
    try:
        return fn()
    except Exception:
        return default


if __name__ == "__main__":
    part_a()
    part_b()
    print(f"\n全部通过：{ok_count} 项断言")
