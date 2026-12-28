"""对第二个模拟教务做一次端到端契约冒烟。

用法::

    python tools/smoke_mock2.py http://127.0.0.1:59422/jwglxt/

会直接驱动 core.client.ZfClient：init → 查课 → 查教学班 → 已选 →
个人课表 → 学业 → 选课(成功) → 重复选课(ALREADY) → 退课，逐项打印。
"""

from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.client import ZfClient  # noqa: E402
from core.config import DEFAULT_SCHOOL, Credential  # noqa: E402


def main() -> int:
    if len(sys.argv) < 2:
        print("用法: python tools/smoke_mock2.py http://127.0.0.1:PORT/jwglxt/")
        return 2
    base = sys.argv[1]
    school = replace(DEFAULT_SCHOOL, base_url=base, name="第二个模拟教务")
    cli = ZfClient(Credential(cookie_header="JSESSIONID=smoke; route=smoke", source="mock2"), school=school)

    store = cli.init(force=True)
    print(f"[init] open={cli.is_open} fields={len(store)} tabs={[(t.kklxdm, t.name) for t in cli.tabs]}")
    import dataclasses as _dc; print(f"[credit] {_dc.asdict(cli.credit)}")

    total = 0
    seen_kch = []
    for t in cli.tabs:
        page = 1
        while True:
            rows, meta = cli.query_courses(tab=t, page=page, page_size=10)
            total += len(rows)
            for r in rows:
                kid = str(r.get("kch_id") or "")
                if kid and kid not in seen_kch:
                    seen_kch.append(kid)
            if len(rows) < 10:
                break
            page += 1
    print(f"[courses] 行合计={total} 不同课程={len(seen_kch)}")

    child = None
    for kid in seen_kch:
        items = cli.query_classes(kid)
        if items:
            child = (kid, items[0])
            break
    assert child, "没有任何教学班"
    kch_id, first = child
    do_id = first.do_id
    print(f"[classes] kch_id={kch_id} do_id 前12={do_id[:12]} kcmc={first.kcmc} 容量={first.jxbrl} 已选={first.yxzrs}")

    sel = cli.query_selected()
    print(f"[selected] {len(sel)} 门")

    kb = cli.query_personal_timetable()
    print(f"[personal] {len(kb)} 段；首段 sksj={kb[0].get('sksj') if kb else None}")

    acad = cli.query_academic()
    print(f"[academic] kcxz={len(acad.get('kcxz', []))} students={len(acad.get('students', []))}")

    r1 = cli.submit(kch_id, do_id, kcmc=first.kcmc, kklxdm="01")
    print(f"[submit#1] success={r1.get('success')} flag={r1.get('flag')} msg={r1.get('msg')}")
    r2 = cli.submit(kch_id, do_id, kcmc=first.kcmc, kklxdm="01")
    print(f"[submit#2 重复] success={r2.get('success')} flag={r2.get('flag')} msg={r2.get('msg')}")

    rc = cli.cancel(kch_id, do_id)
    print(f"[cancel] {rc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())



