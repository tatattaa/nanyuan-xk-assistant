#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把在线教务（运行中的 serve.py --real 实例）里能只读拿到的**全部选课数据**
爬下来，整理成一份「数据驱动版模拟教务」的数据集 `state/mock2/dataset.json`。

为什么这么绕（走 HTTP API 而不是 cookie 直连）：
  · 真实会话（Cookie）只活在 serve.py 进程内存里，磁盘上不落盘，没有 CDP 调试端口，
    外面拿不到 cookie；
  · 但那个进程已经开了只读 API：/api/tabs /api/courses /api/classes /api/selected
    /api/personal-timetable /api/academic /api/credit /api/state。用它们就能在
    **进程内、带真实会话**地把数据全量取回，且都是只读接口。

⚠️ 副作用：/api/courses、/api/classes 会把结果顺手落盘覆盖 state/<port>/courses.json、
   classes.json（这是应用自己的「上次搜索快照」）。所以本脚本**先备份、跑完再原样恢复**，
   保证不动用户当前实例的落盘快照。

用法：
    python tools/dump_mock2.py                 # 默认打 8721，写 state/mock2/dataset.json
    python tools/dump_mock2.py --base http://127.0.0.1:8722 --out state/mock2/dataset.json
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BASE = "http://127.0.0.1:8721"
DEFAULT_OUT = ROOT / "state" / "mock2" / "dataset.json"
PAGE_SIZE = 10          # 与真实教务分页步长一致（kspage/jspage 是页号，不是行偏移）
MAX_PAGES = 80


def _get(base: str, path: str, timeout: float = 90.0, retries: int = 3):
    url = base.rstrip("/") + path
    last = None
    for i in range(retries):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as r:
                raw = r.read()
            return json.loads(raw.decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.2 * (i + 1))
    raise RuntimeError(f"GET {path} 失败: {last}")


def _backup_state(base: str) -> tuple[Path | None, list[Path]]:
    """备份当前实例的 courses.json / classes.json（若有），返回 (备份目录, 被备份文件)。"""
    port = urllib.parse.urlparse(base).port or 0
    st = ROOT / "state" / f"p{port}"
    files = [st / "courses.json", st / "classes.json"]
    exist = [p for p in files if p.exists()]
    if not exist:
        return None, []
    dst = ROOT / "state" / f"_backup_pre_mock2_p{port}_{time.strftime('%Y%m%d_%H%M%S')}"
    dst.mkdir(parents=True, exist_ok=True)
    for p in exist:
        shutil.copy2(p, dst / p.name)
    return dst, exist


def _restore_state(bk: Path | None, exist: list[Path]):
    if not bk:
        return
    for p in exist:
        src = bk / p.name
        if src.exists():
            shutil.copy2(src, p)


def crawl(base: str, out: Path) -> dict:
    base = base.rstrip("/")
    print(f"[1/6] 读取状态 / Tab / 学分 …  ({base})")
    state = _get(base, "/api/state")
    tabs_raw = _get(base, "/api/tabs")
    credit = _get(base, "/api/credit")

    student = (state.get("student") or {}).get("name") or ""
    semester = ""
    if credit:
        y, t = str(credit.get("year") or ""), str(credit.get("term") or "")
        if y and t:
            semester = f"{y}|{t}"

    tabs = []
    for idx, t in enumerate(tabs_raw.get("items") or []):
        tabs.append({
            "kklxdm": str(t.get("kklxdm") or ""),
            "name": str(t.get("name") or ""),
            "njdm_id": str(t.get("njdm_id") or ""),
            "zyh_id": str(t.get("zyh_id") or ""),
            "tab_index": idx,
        })
    print(f"      Tab: {[(t['kklxdm'], t['name']) for t in tabs]}  学期={semester}  学生={student}")

    # ---- 只读附属数据 ----
    print("[2/6] 已选 / 个人课表 / 学业 …")
    sel = _get(base, "/api/selected")
    selected_rows = sel.get("rows") or []
    pt = _get(base, "/api/personal-timetable")
    academic = _get(base, "/api/academic")
    print(f"      已选 {len(selected_rows)} 行；个人课表 {pt.get('count')} 段；学业学生 {len(academic.get('students') or [])} 名")

    # ---- 课程：逐 Tab 全量翻页 ----
    print("[3/6] 全量爬课程列表（逐 Tab 翻页）…")
    courses: dict[str, list] = {}
    course_meta: dict[str, dict] = {}   # kch_id -> {kch,kcmc,kklxdm,tab_index,cxbj,fxbj}
    for t in tabs:
        kklxdm, ti = t["kklxdm"], t["tab_index"]
        bucket: list = []
        seen_jxb: set[str] = set()
        for page in range(1, MAX_PAGES + 1):
            q = urllib.parse.urlencode({"kklxdm": kklxdm, "tab_index": ti, "page": page, "size": PAGE_SIZE})
            d = _get(base, f"/api/courses?{q}")
            rows = d.get("rows") or []
            for r in rows:
                jid = str(r.get("jxb_id") or "") or (str(r.get("kch_id") or "") + "|" + str(r.get("jxbmc") or ""))
                if jid in seen_jxb:
                    continue
                seen_jxb.add(jid)
                bucket.append(r)
                kch_id = str(r.get("kch_id") or "")
                if kch_id and kch_id not in course_meta:
                    course_meta[kch_id] = {
                        "kch": str(r.get("kch") or ""),
                        "kcmc": str(r.get("kcmc") or ""),
                        "kklxdm": kklxdm,
                        "tab_index": ti,
                        "cxbj": str(r.get("cxbj") or "0"),
                        "fxbj": str(r.get("fxbj") or "0"),
                    }
            print(f"      Tab {kklxdm} 第 {page} 页 → {len(rows)} 行（累计 {len(bucket)}）")
            if len(rows) < PAGE_SIZE:
                break
        courses[kklxdm] = bucket
    print(f"      课程行合计 {sum(len(v) for v in courses.values())}，不同课程 {len(course_meta)}")

    # ---- 教学班：逐课程 ----
    print("[4/6] 全量爬教学班（逐课程）…")
    classes: dict[str, dict] = {}
    n = len(course_meta)
    for i, (kch_id, m) in enumerate(course_meta.items(), 1):
        q = urllib.parse.urlencode({
            "kch_id": kch_id, "kklxdm": m["kklxdm"], "tab_index": m["tab_index"],
            "kch": m["kch"], "kcmc": m["kcmc"],
        })
        try:
            d = _get(base, f"/api/classes?{q}")
            items = d.get("items") or []
        except Exception as e:  # noqa: BLE001
            print(f"      ! {kch_id} {m['kcmc']} 失败：{e}")
            items = []
        # 还原成 client.query_classes 期望的「上游原始行」形状
        raw_items = []
        for it in items:
            jxdd = it.get("jxdd_text")
            if not jxdd:
                jl = it.get("jxdd") or []
                jxdd = ",".join(str(x) for x in jl) if isinstance(jl, list) else str(jl or "")
            raw_items.append({
                "do_jxb_id": str(it.get("do_id") or ""),
                "jxb_id": str(it.get("jxb_id") or ""),
                "kcmc": str(it.get("kcmc") or m["kcmc"]),
                "jsxx": str(it.get("jsxx") or ""),
                "sksj": str(it.get("sksj") or ""),
                "jxdd": str(jxdd or ""),
                "jxbrl": str(it.get("jxbrl") or ""),
                "yxzrs": str(it.get("yxzrs") or ""),
                "kkxymc": str(it.get("kxkymc") or ""),
                "xf": str(it.get("xf") or ""),
            })
        classes[kch_id] = {
            "kch": m["kch"], "kcmc": m["kcmc"], "kklxdm": m["kklxdm"],
            "tab_index": m["tab_index"], "items": raw_items,
        }
        if i % 10 == 0 or i == n:
            print(f"      {i}/{n} 门课程已展开")

    # ---- 个人课表：把「翻译后的行」反推回上游原始 kbList 形状 ----
    print("[5/6] 反推个人课表原始 kbList …")
    wd_back = {"一": "1", "二": "2", "三": "3", "四": "4", "五": "5", "六": "6", "日": "7"}
    kb_list = []
    for r in (pt.get("rows") or []):
        sksj = str(r.get("sksj") or "")
        jsxx = str(r.get("jsxx") or "")
        name = jsxx.strip("/")
        kch = str(r.get("kch") or r.get("kch_id") or "")
        xf = str(r.get("xf") or "")
        cdmc = str(r.get("jxdd") or "")
        kcmc = str(r.get("kcmc") or "")
        for seg in re.split(r"\s*/\s*", sksj):
            seg = seg.strip()
            if not seg:
                continue
            m = re.match(r"星期(.)第(.+?)节", seg)
            if not m:
                continue
            xqj = wd_back.get(m.group(1), m.group(1))
            jcs = m.group(2)
            zcd = ""
            zm = re.search(r"\{([^}]*)\}", seg)
            if zm:
                zcd = zm.group(1).replace("周", "")
            kb_list.append({
                "xqj": xqj, "jcs": jcs, "zcd": zcd, "kcmc": kcmc,
                "xm": name, "cdmc": cdmc, "kch": kch, "xf": xf,
            })

    # ---- 学业：还原两个上游响应 ----
    kcxz_list = [
        {"KCXZMC": k.get("name"), "KCXZDM": k.get("code"), "XXXF": k.get("require"), "RN": k.get("rn")}
        for k in (academic.get("kcxz") or [])
    ]

    dataset = {
        "meta": {
            "captured_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "captured_from": base,
            "student": student,
            "semester": semester,
            "year": str(credit.get("year") or ""),
            "term": str(credit.get("term") or ""),
            "credit": credit,
        },
        "tabs": tabs,
        "courses": courses,
        "classes": classes,
        "selected": selected_rows,
        "personal": {"kbList": kb_list},
        "academic": {"kcxzList": kcxz_list, "items": academic.get("students") or []},
        "counts": {
            "tabs": len(tabs),
            "course_rows": sum(len(v) for v in courses.values()),
            "courses": len(course_meta),
            "classes": sum(len(c["items"]) for c in classes.values()),
            "selected": len(selected_rows),
            "personal_slots": len(kb_list),
            "academic_students": len(academic.get("students") or []),
        },
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(dataset, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[6/6] 已写出 {out}")
    print("      统计:", json.dumps(dataset["counts"], ensure_ascii=False))
    return dataset


def main(argv=None):
    ap = argparse.ArgumentParser(description="爬取在线教务全部选课数据，生成模拟教务数据集")
    ap.add_argument("--base", default=DEFAULT_BASE, help="运行中的 serve.py 实例地址")
    ap.add_argument("--out", default=str(DEFAULT_OUT), help="输出 dataset.json 路径")
    ap.add_argument("--no-restore", action="store_true", help="不恢复实例快照（默认恢复）")
    a = ap.parse_args(argv)

    bk, exist = _backup_state(a.base)
    if bk:
        print(f"已备份实例快照 → {bk}")
    try:
        crawl(a.base, Path(a.out))
    finally:
        if not a.no_restore:
            _restore_state(bk, exist)
            if bk:
                print(f"已恢复实例快照（原样）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
