"""离线自检：**清单不会被「空清单同步」悄悄清掉**（2026-10-12 修的真实事故）。

事故原文（用户）：「为什么现在抢课清单的数据反而查看不了了」

查到的链条：
  1. 用户要求「启动不自动恢复清单」⇒ 页面打开后**内存里的清单是空的**，
     磁盘上那份（当时 3 项）还躺着，只当「上次保存的数据」素材；
  2. 前端 `syncPlan()` 无条件把内存那份 POST 上去；
  3. 后端 `_persist_plan()` 的语义是「**空清单 = 把落盘文件删掉**」；
  ⇒ 于是任何一次「内存为空时的同步」（撤掉最后一门课 / 界面空着点一下）都会
     把用户攒的清单**悄悄删掉**：不备份、不记日志，连什么时候没的都查不出来。
  证据：23:17 启动横幅还写着「磁盘快照：有 3 项」，23:23 就变成「无」；
      `state/` 目录 mtime 停在 23:20:55；回收站里零命中（`unlink()` 是硬删）。

修法（本套用例钉的就是它）：
  · `POST /api/plan` 传空清单 → **只让内存变空，磁盘一个字节都不动**；
  · 真正清盘只有显式入口 `POST /api/plan/clear`（= 界面「清空」+ 二次确认）；
  · 撤盘一律先挪成 `plan.json.bak`（能救回来）+ 记一条日志（能查原因）；
  · 覆盖成**更少的项数**也要留一条 warning（防「3 项悄悄变 1 项」）；
  · 蹲课清单 `wait.json` 同构（显式入口是 `POST /api/wait/clear`）。

要验三层：

A. 源码层
   · `ui/state.py`：撤盘走 `_discard_plan_file`（先 `os.replace(path, bak)` 再删名），
     且 `set_plan` 路径上的空清单分支写着「要清磁盘请走 clear_plan」；
   · `ui/app.py`：存在 `/api/plan/clear` 路由且它调 `RUNTIME.clear_plan()`；
   · `ui/static/app.js`：`syncPlan` 有 `if (!S.plan.length)` 护栏；
     「清空」按钮有 `confirm(` 且改走 `/api/plan/clear`；
     **本轮新加的两个按钮（✕ 取消查看 / 🔄 刷新）绝不碰清单**。
B. 端到端（真起一个 serve.py，隔离端口 + 临时 state 目录）
   空清单同步不动盘 → 显式 clear 才撤盘（且留 .bak + 日志）→ 写回 1 项 → 蹲课侧同构。

    python tests/smoke_plan_clear.py
    XK_PC_PORT=8791 python tests/smoke_plan_clear.py     # 换端口（默认 8758）
"""
import datetime
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, ".")

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable
_fails = []


def expect(label, cond, detail=""):
    if cond:
        print(f"  OK   {label}")
    else:
        _fails.append(label)
        print(f"  FAIL {label} {detail}")


def pick_port(start: int = 8758) -> int:
    """找一个没人占的端口（避开 8720 用户实例与其它验收脚本的端口）。"""
    for p in range(start, start + 12):
        if p in (8720, 8721, 8722, 8723, 8731, 8747, 8757):
            continue
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    raise SystemExit("找不到空闲端口")


print("=" * 62)
print("A. 源码层：清盘必须是**显式**动作")
print("=" * 62)

_state_src = (ROOT / "ui" / "state.py").read_text(encoding="utf-8")
_app_src = (ROOT / "ui" / "app.py").read_text(encoding="utf-8")
_js_src = (ROOT / "ui" / "static" / "app.js").read_text(encoding="utf-8")

expect("撤盘先备份（把原文件挪成 .bak，而不是 unlink 销毁）",
       "_discard_plan_file(path, reason)" in _state_src
       and "os.replace(path, bak)" in _state_src)
expect("🔴 撤盘留日志（能回溯「什么时候、因为什么没的」）",
       "清单落盘文件已撤下" in _state_src)
expect("🔴 set_plan 的空清单分支写明「清磁盘请走 clear_plan」（内存空 ≠ 要清盘）",
       "要清磁盘请走 clear_plan" in _state_src)
expect("🔴 覆盖成更少的项数也留痕",
       "项 → %d 项（少了" in _state_src)
expect("蹲课侧同构（空清单不动 wait.json）",
       "要清磁盘请走 clear_wait_plan" in _state_src)

expect("后端有独立清空接口 /api/plan/clear",
       '@app.post("/api/plan/clear")' in _app_src)
expect("它调的是 Runtime.clear_plan（显式清空）",
       "RUNTIME.clear_plan()" in _app_src)
expect("/api/plan 的 handler 里**没有**任何「空清单就清盘」的后门",
       "clear_plan" not in _app_src.split('@app.post("/api/plan/clear")')[0]
       .rsplit('@app.post("/api/plan")', 1)[-1])
expect("蹲课侧本来就有独立清空接口 /api/wait/clear",
       '@app.post("/api/wait/clear")' in _app_src)


def _fn_body(src: str, name: str) -> str:
    """按大括号配对切出函数体（源码级断言要用）。"""
    for pat in (f"async function {name}(", f"function {name}("):
        i = src.find(pat)
        if i < 0:
            continue
        j = src.find("{", i)
        depth = 0
        k = j
        while k < len(src):
            if src[k] == "{":
                depth += 1
            elif src[k] == "}":
                depth -= 1
                if depth == 0:
                    return src[i:k + 1]
            k += 1
    return ""


_sync_body = _fn_body(_js_src, "syncPlan")
_guard_at = _sync_body.find("if (!S.plan.length)")
_post_at = _sync_body.find("POST', '/api/plan'")
expect("前端 syncPlan 有「空清单不发请求」护栏",
       len(_sync_body) > 200 and _guard_at >= 0, f"函数体长度 {len(_sync_body)}")
expect("  护栏在 POST **之前**（是当场返回，不是照发出去）",
       _guard_at >= 0 and _post_at > _guard_at, f"guard@{_guard_at} post@{_post_at}")
expect("「清空」按钮有二次确认（confirm）",
       "confirm(" in _js_src.split("$('btnClearPlan').onclick")[1][:600])
expect("「清空」按钮改走显式接口 /api/plan/clear",
       "/api/plan/clear" in _js_src)
expect("「清空」按钮不再靠 syncPlan 去删盘",
       "syncPlan()" not in _js_src.split("$('btnClearPlan').onclick")[1][:900])

# 本轮新增的两个按钮：绝不能碰清单（这是当时用户的直接怀疑）
for _fn in ("exitSnapshotView", "refreshCourseSearch", "doSearch",
            "reopenExpanded", "expandedKchIds", "renderSnapExitBtn"):
    _b = _fn_body(_js_src, _fn)
    _bad = [w for w in ("syncPlan", "commitPlan", "/api/plan", "S.plan",
                        "btnClearPlan", "removeFromPlan", "addToPlan") if w in _b]
    expect(f"新按钮函数 {_fn} 不碰清单", len(_b) > 100 and not _bad, f"命中 {_bad}")

print()
print("=" * 62)
print("B. 端到端：真起一个实例（隔离端口 + 临时 state 目录）")
print("=" * 62)

PORT = int(os.environ.get("XK_PC_PORT") or 0) or pick_port()
BASE = f"http://127.0.0.1:{PORT}"
TMP = Path(tempfile.mkdtemp(prefix="xk_planclear_"))
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

PLAN_3 = {
    "serial": 1, "retry_mode": "round_robin", "stop_on_first_win": False,
    "global_deadline_s": 0, "start_at": "", "warmup_s": 0, "warmup_interval_ms": 300,
    "warmup_backoff": 1.5, "warmup_max_interval_ms": 3000, "fire_lead_s": 0.2,
    "version": 2, "saved_at": time.time(), "semester": "2026-2027|1",
    "items": [
        {"kch_id": "PC-A", "kcmc": "课A", "jxb_id": "", "kklxdm": "", "tab_index": -1, "priority": 0},
        {"kch_id": "PC-B", "kcmc": "课B", "jxb_id": "", "kklxdm": "", "tab_index": -1, "priority": 1},
        {"kch_id": "PC-C", "kcmc": "课C", "jxb_id": "", "kklxdm": "", "tab_index": -1, "priority": 2},
    ],
}
plan_file = TMP / "plan.json"
bak_file = TMP / "plan.json.bak"
wait_file = TMP / "wait.json"
wait_bak = TMP / "wait.json.bak"


def write_json(p: Path, obj: dict):
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def n_items(p: Path) -> int:
    if not p.exists():
        return -1
    return len(json.loads(p.read_text(encoding="utf-8")).get("items") or [])


def req(method: str, path: str, body=None, timeout=8):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    r = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with opener.open(r, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        return None, f"{type(e).__name__}: {e}"


write_json(plan_file, PLAN_3)
write_json(wait_file, dict(PLAN_3, items=[dict(PLAN_3["items"][0], kch_id="PC-W", kcmc="蹲课W")]))

env = dict(os.environ)
env["XK_STATE_DIR"] = str(TMP)
env.pop("XK_SCHOOL_URL", None)
log_path = TMP / "serve.log"
log = open(log_path, "w", encoding="utf-8", errors="replace")
proc = subprocess.Popen(
    [PY, str(ROOT / "serve.py"), "--port", str(PORT), "--no-browser"],
    cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT,
)
try:
    up = False
    for _ in range(160):
        st, _b = req("GET", "/api/state", timeout=2)
        if st == 200:
            up = True
            break
        time.sleep(0.25)
    expect(f"实例起来了（127.0.0.1:{PORT}，落盘目录已是临时目录）", up,
           (log_path.read_text(encoding="utf-8", errors="replace")[-400:] if not up else ""))

    def log_text() -> str:
        return log_path.read_text(encoding="utf-8", errors="replace")

    st, body = req("GET", "/api/state")
    snap = json.loads(body).get("snapshot") or {}
    expect("现场：磁盘 3 项、内存 0 项（启动不自动恢复）",
           snap.get("count") == 3, f"实际 {snap}")

    print("\n--- ① 空清单同步：**不许**碰磁盘 ---")
    st, body = req("POST", "/api/plan", {"items": []})
    expect("POST /api/plan {items: []} → 200（不报错，只是不清盘）", st == 200, f"{st} {body[:200]}")
    expect("⭐⭐ 磁盘那份**原样还在**（3 项）—— 这就是本次事故的根因，现在堵死了",
           n_items(plan_file) == 3, f"实际 {n_items(plan_file)}")
    expect("  也没有顺手留个 .bak（没删就没备份，符合预期）", not bak_file.exists())
    expect("  日志里交代了「磁盘那份保持不动」", "保持不动" in log_text())

    print("\n--- ② 显式清空：才撤盘，且留备份 + 日志 ---")
    st, body = req("POST", "/api/plan/clear")
    expect("POST /api/plan/clear → 200", st == 200, f"{st} {body[:200]}")
    rev = (json.loads(body).get("plan_rev") if st == 200 else None)
    expect("  回传新版本号（前端乐观锁要跟上，否则下次提交 409）",
           isinstance(rev, int), f"实际 {rev}")
    expect("⭐⭐ 这时文件才被撤下", not plan_file.exists())
    expect("⭐⭐ .bak 里完整躺着那 3 项（改回 plan.json 就能救回来）",
           n_items(bak_file) == 3, f"实际 {n_items(bak_file)}")
    expect("  日志记了「已撤下」与原因", "清单落盘文件已撤下" in log_text())

    print("\n--- ③ 写回清单：照常能用，且「缩水」要留痕 ---")
    _three = [{"kch_id": c, "kcmc": "课" + c, "jxb_id": "", "priority": i}
              for i, c in enumerate(("PC-A", "PC-B", "PC-C"))]
    st, body = req("POST", "/api/plan", {"items": _three, "retry_mode": "round_robin"})
    expect("POST /api/plan（3 项）→ 200", st == 200, f"{st} {body[:200]}")
    expect("  文件又出现了，且是 3 项", n_items(plan_file) == 3, f"实际 {n_items(plan_file)}")
    st, body = req("POST", "/api/plan", {"items": [{"kch_id": "PC-A", "kcmc": "课A",
                                                    "jxb_id": "", "priority": 0}],
                                        "retry_mode": "round_robin"})
    expect("POST /api/plan（1 项）→ 200", st == 200, f"{st} {body[:200]}")
    expect("  文件变成 1 项", n_items(plan_file) == 1, f"实际 {n_items(plan_file)}")
    expect("⭐ 从 3 项缩到 1 项 → 记了一条 warning（防「悄悄缩水」）",
           "少了" in log_text())

    print("\n--- ④ 蹲课清单同构 ---")
    # 蹲课接口要求「必须有结束时刻」，所以不能真的空着发；这里给一个 1 小时后的时刻。
    _dl = (datetime.datetime.now() + datetime.timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    st, body = req("POST", "/api/wait/plan", {"items": [], "deadline_at": _dl,
                                              "interval_ms": 800})
    expect("POST /api/wait/plan {items: []} → 200", st == 200, f"{st} {body[:160]}")
    expect("⭐ 空蹲课清单同步**不动** wait.json", n_items(wait_file) == 1,
           f"实际 {n_items(wait_file)}")
    st, body = req("POST", "/api/wait/clear")
    expect("POST /api/wait/clear → 200", st == 200, f"{st} {body[:160]}")
    expect("⭐ 显式清空才撤 wait.json（且留 .bak）",
           not wait_file.exists() and n_items(wait_bak) == 1,
           f"实际 文件={wait_file.exists()} bak={n_items(wait_bak)}")
finally:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except Exception:  # noqa: BLE001
        proc.kill()
    log.close()
    shutil.rmtree(TMP, ignore_errors=True)

print()
print(f"===== 通过 {len(_fails) == 0 and '全部' or ('有 ' + str(len(_fails)) + ' 条未通过')} =====")
if _fails:
    for f in _fails:
        print("   -", f)
sys.exit(1 if _fails else 0)
