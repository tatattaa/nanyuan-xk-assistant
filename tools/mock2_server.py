"""第二个模拟教务（数据驱动）。

与旧的 ``mock_server.py``（抓包回放）不同：本模块完全由 ``state/mock2/dataset.json``
里的真实数据驱动，按「正方教务 V-9.0」的路径与响应形状动态生成。

只要把某个真实实例（如 :8721）的全部数据爬进 dataset.json，就能起一个
独立的假教务，供抢课助手以 ``--school-url`` / ``XK_SCHOOL_URL`` 指向它进行
端到端演练，而无需再碰真教务。

用法::

    python tools/mock2_server.py --dataset state/mock2/dataset.json --port 8722

数据契约见 core/client.py：Index 页需含 iskxk=1 + 学分隐藏域 + Tab 锚点；
课程/教学班/已选/个人课表/学业各自返回相应 JSON 形状。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse


# --------------------------------------------------------------------------- #
# 数据集
# --------------------------------------------------------------------------- #
def _fmt_num(v) -> str:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    return str(int(f)) if f == int(f) else str(f)


def _esc(v) -> str:
    return (
        str(v)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


class Dataset:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        with self.path.open(encoding="utf-8") as fh:
            data = json.load(fh)
        self.meta = data.get("meta") or {}
        self.tabs = data.get("tabs") or []
        self.courses = data.get("courses") or {}
        self.classes = data.get("classes") or {}
        self.personal = data.get("personal") or {}
        self.academic = data.get("academic") or {}

        # 运行期「选课是否开放」开关（控制面 /__mock2__/open|close 可切）。
        # 初始值也可由环境变量 XK_MOCK2_CLOSED=1 或命令行 --closed 指定。
        self.closed = os.environ.get("XK_MOCK2_CLOSED", "").strip().lower() in (
            "1", "true", "yes", "on",
        )

        # 给每个 Tab 合成稳定的 xkkz_id / xkkz_xh（Index 锚点要 5 个参数）
        for t in self.tabs:
            t.setdefault("_xkkz_id", "MOCK2KZ" + str(t.get("kklxdm", "")))
            t.setdefault("_xkkz_xh", "MOCK2XH" + str(t.get("kklxdm", "")))

        # 运行时可变状态（选课/退课会改动，reset 时从快照恢复）
        self._lock = threading.Lock()
        self._selected_snapshot = list(data.get("selected") or [])
        self.selected = list(self._selected_snapshot)
        self.requests: dict[str, int] = {}
        self.submit_log: list[dict] = []

    # ---- 查询辅助 ----
    def tab_by_kklxdm(self, kklxdm: str) -> dict | None:
        for t in self.tabs:
            if str(t.get("kklxdm")) == str(kklxdm):
                return t
        return None

    def course_rows(self, kklxdm: str) -> list[dict]:
        return list(self.courses.get(str(kklxdm)) or [])

    def class_items(self, kch_id: str) -> list[dict]:
        rec = self.classes.get(str(kch_id))
        if not rec:
            return []
        if isinstance(rec, dict):
            return list(rec.get("items") or [])
        return list(rec)

    def reset(self):
        with self._lock:
            self.selected = list(self._selected_snapshot)
            self.submit_log = []
            self.requests = {}

    def counts(self) -> dict:
        return {
            "tabs": len(self.tabs),
            "courses": sum(len(v) for v in self.courses.values()),
            "classes": sum(len(self.class_items(k)) for k in self.classes),
            "selected": len(self.selected),
            "personal_slots": len(self.personal.get("kbList") or []),
        }


# --------------------------------------------------------------------------- #
# HTML 生成
# --------------------------------------------------------------------------- #
def build_index_html(ds: Dataset) -> str:
    meta = ds.meta
    cr = meta.get("credit") or {}
    year = meta.get("year") or ""
    term = str(meta.get("term") or "")
    student = meta.get("student") or ""
    t0 = ds.tabs[0] if ds.tabs else {}

    time_text = cr.get("time_text") or ""
    if " - " in time_text:
        start, end = time_text.split(" - ", 1)
    else:
        start = end = ""

    closed = bool(getattr(ds, "closed", False))
    hidden = {
        "iskxk": "0" if closed else "1",
        "xm": student,
        "xkxnm": (year.split("-")[0] if year else "2026"),
        "xkxqm": term,
        "xkxnmc": year,
        "xkxqmc": term,
        "xklcmc": cr.get("round") or "第1轮",
        "zxfs": _fmt_num(cr.get("used", 0)),
        "xkzgxf": _fmt_num(cr.get("max", 0)),
        "xkkssj": start,
        "xkjssj": end,
        "xkxfqzfs": _fmt_num(cr.get("min", 0)),
        # DISPLAY_FIELDS / QUERY_FIELDS 常见项，保证 switch_tab 后 store 完整
        "rwlx": "1",
        "xkly": "0",
        "bklx_id": "0",
        "kkbk": "0",
        "kkbkdj": "0",
        "txbsfrl": "0",
        "xszxzt": "1",
        "jg_id": "117",
        "zyh_id": str(t0.get("zyh_id") or ""),
        "njdm_id": str(t0.get("njdm_id") or ""),
        "zyfx_id": "",
        "bh_id": "",
        "xz": "4",
        "ccdm": "1",
        "xqh_id": "2",
    }
    inputs = "".join(
        f'<input type="hidden" id="{_esc(k)}" name="{_esc(k)}" value="{_esc(v)}"/>'
        for k, v in hidden.items()
    )

    anchors = []
    for t in ds.tabs:
        k = str(t.get("kklxdm") or "")
        xid = str(t.get("_xkkz_id") or "")
        xh = str(t.get("_xkkz_xh") or "")
        nj = str(t.get("njdm_id") or "")
        zy = str(t.get("zyh_id") or "")
        label = str(t.get("name") or k)
        anchors.append(
            '<a href="javascript:void(0);" onclick="queryCourse(this,'
            f"'{k}','{xid}','{nj}','{zy}','{xh}')\">{_esc(label)}</a>"
        )

    min_s, max_s, used_s = (
        _fmt_num(cr.get("min", 0)),
        _fmt_num(cr.get("max", 0)),
        _fmt_num(cr.get("used", 0)),
    )
    scope = (
        '<div id="xkxfqk">本学期选课要求：总学分最低 '
        f'<font id="zxdxf">{min_s}</font> 分，最高 '
        f'<font id="zdxf">{max_s}</font> 分，已选 '
        f'<font id="yxdxf">{used_s}</font> 分。</div>'
    )
    body_scope = (
        '<div id="xkqk">当前不属于选课阶段</div>' if closed else scope
    )
    return (
        "<html><head><meta charset='utf-8'><title>自主选课</title></head><body>"
        f"{inputs}{body_scope}"
        f'<div id="kklxdmList">{"".join(anchors)}</div>'
        "</body></html>"
    )


def build_display_html(ds: Dataset, tab: dict | None) -> str:
    cr = ds.meta.get("credit") or {}
    time_text = cr.get("time_text") or ""
    if " - " in time_text:
        start, end = time_text.split(" - ", 1)
    else:
        start = end = ""
    hidden = {
        "rzcs": "0",
        "rwlx": "1",
        "xkly": "0",
        "bklx_id": "0",
        "kkbk": "0",
        "kkbkdj": "0",
        "txbsfrl": "0",
        "xkkz_id": str((tab or {}).get("_xkkz_id") or ""),
        "xklcmc": cr.get("round") or "",
        "xkkssj": start,
        "xkjssj": end,
        "xkzgxf": _fmt_num(cr.get("max", 0)),
        "zxfs": _fmt_num(cr.get("used", 0)),
    }
    inputs = "".join(
        f'<input type="hidden" id="{_esc(k)}" name="{_esc(k)}" value="{_esc(v)}"/>'
        for k, v in hidden.items()
    )
    return f"<html><head><meta charset='utf-8'></head><body>{inputs}</body></html>"


def build_kb_index_html(ds: Dataset) -> str:
    meta = ds.meta
    year = meta.get("year") or "2026-2027"
    term = str(meta.get("term") or "2")
    xnm0 = year.split("-")[0] if year else "2026"
    # 学期代码：1→3, 2→12, 3→16；这里默认选中当前学期对应值
    xqm_map = {"1": "3", "2": "12", "3": "16"}
    cur = xqm_map.get(term, "12")
    xnm_opts = "".join(
        f'<option value="{y}"{" selected" if str(y) == xnm0 else ""}>{y}-{int(y)+1}</option>'
        for y in range(2022, 2029)
    )
    xqm_opts = "".join(
        f'<option value="{v}"{" selected" if v == cur else ""}>{label}</option>'
        for v, label in (("3", "第一学期"), ("12", "第二学期"), ("16", "第三学期"))
    )
    return (
        "<html><head><meta charset='utf-8'><title>个人课表</title></head><body>"
        f'<select id="xnm" name="xnm">{xnm_opts}</select>'
        f'<select id="xqm" name="xqm">{xqm_opts}</select>'
        "</body></html>"
    )


def build_userinfo_html(ds: Dataset) -> str:
    name = ds.meta.get("student") or "模拟学生"
    return (
        "<html><head><meta charset='utf-8'></head><body>"
        f'<span id="xm">{_esc(name)}</span>'
        f'<div class="user-name">{_esc(name)}</div>'
        "</body></html>"
    )


# --------------------------------------------------------------------------- #
# HTTP 处理
# --------------------------------------------------------------------------- #
class Mock2Handler(BaseHTTPRequestHandler):
    dataset: Dataset = None  # type: ignore[assignment]
    server_version = "Mock2Jwxt/1.0"

    # ---- 基础发送 ----
    def _send(self, code: int, body, ctype: str = "application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        raw = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj):
        self._send(200, obj)

    def _html(self, html: str):
        self._send(200, html, "text/html; charset=utf-8")

    def log_message(self, fmt, *args):  # 静默
        pass

    # ---- 入口 ----
    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def _dispatch(self, method: str):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        low = path.lower()
        body_raw = b""
        if method == "POST":
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            if n:
                body_raw = self.rfile.read(n)
        form = parse_qs(body_raw.decode("utf-8", "replace"), keep_blank_values=True)
        flat = {k: v[-1] for k, v in form.items()} if form else {}

        ds = self.dataset
        with ds._lock:
            key = path
            ds.requests[key] = ds.requests.get(key, 0) + 1
        self._log(method, path, flat)

        # 控制面
        if low.startswith("/__mock2__/"):
            return self._control(low[len("/__mock2__/"):], method)
        if low.endswith("/favicon.ico"):
            return self._send(204, b"", "image/x-icon")

        # 路由（按优先级，注意 display 与 partdisplay / chooseddisplay 的前后缀关系）
        if low.endswith("zzxkyzb_cxzzxkyzbindex.html"):
            return self._html(build_index_html(ds))
        if low.endswith("chooseddisplay.html"):
            return self._json(list(ds.selected))
        if low.endswith("partdisplay.html"):
            return self._courses(flat)
        if low.endswith("zzxkyzb_cxzzxkyzbdisplay.html"):
            tab = ds.tab_by_kklxdm(flat.get("kklxdm", ""))
            return self._html(build_display_html(ds, tab))
        if "cxjxbwithkch" in low:
            return self._json(ds.class_items(flat.get("kch_id", "")))
        if "cxctkczy" in low:  # 冲突查询：无冲突
            return self._json({"flag": "1", "msg": ""})
        if "xkbczyzzxkyzb" in low:
            return self._submit(flat)
        if "tuikbczzxkyzb" in low:
            # client.cancel() 期望**纯字符串**："1" 成功
            return self._send(200, "1", "text/html; charset=utf-8")
        if "xskbcx_cxxskbcxindex" in low:
            return self._html(build_kb_index_html(ds))
        if "/kbcx/" in low:
            return self._json(
                {
                    "kbList": (ds.personal.get("kbList") or []),
                    "xsxx": {"XM": ds.meta.get("student", "")},
                }
            )
        if "xyyj_cxjhyqkcxzlist" in low:
            return self._json({"kcxzList": (ds.academic.get("kcxzList") or [])})
        if "xyyj_cxxsxyqkglindex" in low:
            items = ds.academic.get("items") or []
            return self._json({"items": items, "totalCount": len(items)})
        if "index_cxyhxxindex" in low or "index_initmenu" in low or "login_slogin" in low:
            return self._html(build_userinfo_html(ds))

        return self._send(404, {"flag": "0", "msg": "mock2 未实现的路径: " + path})

    # ---- 业务实现 ----
    def _courses(self, flat: dict):
        ds = self.dataset
        kklxdm = str(flat.get("kklxdm") or "")
        rows = ds.course_rows(kklxdm)
        kw = (flat.get("filter_list[0]") or "").strip()
        if kw:
            rows = [
                r
                for r in rows
                if kw in str(r.get("kcmc", "")) or kw in str(r.get("kch", ""))
            ]

        def _int(v, default):
            try:
                return int(str(v))
            except (TypeError, ValueError):
                return default

        # client 约定：kspage = offset+1, jspage = offset+page_size
        sp = _int(flat.get("kspage"), 1)
        jp = _int(flat.get("jspage"), len(rows) or 1)
        start = max(sp - 1, 0)
        end = max(jp, start)
        page_rows = rows[start:end]
        return self._json({"flag": "1", "tmpList": page_rows, "sfxsjc": "0"})

    def _submit(self, flat: dict):
        ds = self.dataset
        do_id = str(flat.get("jxb_ids") or flat.get("do_jxb_id") or "")
        kch_id = str(flat.get("kch_id") or "")
        record = {
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "kklxdm": flat.get("kklxdm"),
            "kch_id": kch_id,
            "kcmc": flat.get("kcmc"),
            "jxb_ids": do_id,
        }
        with ds._lock:
            ds.submit_log.append(record)
            # 幂等：同一 do_jxb_id 重复提交 → flag 6（已选中）
            already = any(
                str(r.get("do_jxb_id")) == do_id for r in ds.selected
            )
            if already:
                return self._json({"flag": "6", "msg": "该教学班已选中"})
            # 找到对应教学班行补进已选（尽量用真实行，找不到就合成）
            row = None
            for it in ds.class_items(kch_id):
                if str(it.get("do_jxb_id")) == do_id:
                    row = dict(it)
                    break
            if row is None:
                row = {"do_jxb_id": do_id, "kch_id": kch_id, "kcmc": flat.get("kcmc", "")}
            ds.selected.append(row)
        return self._json({"flag": "1", "msg": "选课成功（模拟）"})

    def _control(self, sub: str, method: str):
        ds = self.dataset
        if sub.startswith("panel"):
            cur = "未开放（iskxk=0）" if ds.closed else "已开放（iskxk=1）"
            page = (
                "<!doctype html><meta charset='utf-8'><title>模拟教务 · 选课开关</title>"
                "<body style='font:16px/1.7 system-ui;padding:24px;max-width:520px'>"
                "<h3>模拟教务 · 选课开关</h3>"
                f"<p>当前状态：<b style='color:{'#b45309' if ds.closed else '#15803d'}'>{cur}</b></p>"
                "<p><button onclick=\"f('open')\" style='padding:8px 18px;margin-right:8px'>切到「已开放」</button>"
                "<button onclick=\"f('close')\" style='padding:8px 18px'>切到「未开放」</button></p>"
                "<p style='color:#666;font-size:13px'>切换后，抢课助手会在下一轮探测（轮流 0.3 秒 / 串行 1 秒）内发现并继续。</p>"
                "<script>async function f(a){await fetch('/__mock2__/'+a,{method:'POST'});location.reload()}</script>"
            )
            return self._html(page)
        if sub.startswith("state"):
            return self._json({"ok": True, "closed": bool(ds.closed)})
        if sub.startswith("close"):
            ds.closed = True
            return self._json({"ok": True, "closed": True})
        if sub.startswith("open"):
            ds.closed = False
            return self._json({"ok": True, "closed": False})
        if sub.startswith("health"):
            return self._json(
                {
                    "ok": True,
                    "dataset": str(ds.path),
                    "closed": bool(ds.closed),
                    "counts": {
                        "tabs": len(ds.tabs),
                        "courses": sum(len(v) for v in ds.courses.values()),
                        "classes": sum(len(ds.class_items(k)) for k in ds.classes),
                        "selected": len(ds.selected),
                        "personal_slots": len(ds.personal.get("kbList") or []),
                    },
                    "requests": ds.requests,
                    "submit_log": ds.submit_log,
                }
            )
        if sub.startswith("reset"):
            ds.reset()
            return self._json({"ok": True, "reset": True})
        return self._send(404, {"ok": False, "msg": "unknown control: " + sub})

    def _log(self, method: str, path: str, flat: dict):
        log_path = os.environ.get("XK_MOCK2_LOG")
        if not log_path:
            return
        try:
            rec = {
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "method": method,
                "path": path,
                "params": {k: str(v)[:60] for k, v in flat.items()},
            }
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass


def serve(dataset_path: str | Path, host: str = "127.0.0.1", port: int = 8722):
    ds = Dataset(dataset_path)
    handler = type("BoundMock2Handler", (Mock2Handler,), {"dataset": ds})
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    return httpd, ds


def start(dataset_path: str | Path, host: str = "127.0.0.1", port: int = 0):
    """非阻塞启动：后台线程跑 serve_forever，返回 (httpd, ds)。port=0 自动分配。"""
    httpd, ds = serve(dataset_path, host, port)
    t = threading.Thread(target=httpd.serve_forever, name="mock2-http", daemon=True)
    t.start()
    return httpd, ds


def main(argv: list[str] | None = None) -> int:
    root = Path(__file__).resolve().parent.parent
    ap = argparse.ArgumentParser(description="第二个模拟教务（数据驱动）")
    ap.add_argument(
        "--dataset",
        default=str(root / "state" / "mock2" / "dataset.json"),
        help="dataset.json 路径",
    )
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8722)
    ap.add_argument(
        "--closed", action="store_true",
        help="以「选课未开放」状态启动（iskxk=0，页面提示当前不属于选课阶段）",
    )
    args = ap.parse_args(argv)

    if args.closed:
        os.environ["XK_MOCK2_CLOSED"] = "1"
    httpd, ds = serve(args.dataset, args.host, args.port)
    n_courses = sum(len(v) for v in ds.courses.values())
    n_classes = sum(len(ds.class_items(k)) for k in ds.classes)
    print(f"[mock2] dataset = {ds.path}")
    print(
        f"[mock2] tabs={len(ds.tabs)} courses={n_courses} classes={n_classes} "
        f"selected={len(ds.selected)} personal={len(ds.personal.get('kbList') or [])}"
    )
    print(f"[mock2] listening on http://{args.host}:{args.port}/  (Ctrl+C 停止)")
    sys.stdout.flush()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[mock2] bye")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
