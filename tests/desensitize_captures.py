"""抓包存档（captures/）脱敏：把真实学号 / 姓名 替换成占位值。

为什么要有这个脚本
------------------
captures/ 的 raw/ 原始响应里带隐藏域 `xh_id`（真实学号）与 `xm`（真实姓名）。
`.gitignore` 挡住了 captures/ 不进 git，但这是「删一行配置就上 GitHub」的
一步之遥 —— 对账 / 交接 / 截图分享都可能把整目录打包。所以 PII 只在本地
保留一份脱敏后的存档是更稳的默认。

为什么脱敏**不会破坏回放 / mock**
--------------------------------
回放与 mock 的指纹匹配只用 manifest.jsonl 里存的 (method, URL, body) ——
实测 manifest/summary **不含**学号姓名（PII 只出现在 raw/ 的响应正文与
`index_retake_hidden.json`）。替换只动「响应正文」，运行时两边用的都是
同一份脱敏后的数据，指纹照样对得上（改完跑 `tests/smoke_replay.py` 验证）。

用法
----
    python tests/desensitize_captures.py            # 扫描 captures/，就地脱敏
    python tests/desensitize_captures.py 某目录      # 扫描指定目录

幂等：替换过一遍后再跑，报 0 处替换。占位值刻意**保形**：
学号 → 同长度的 `20000000xx`，姓名 → `某学生`，解析器不会因为长度/形状变化踩坑。
"""
import re
import sys
from pathlib import Path

# --- 识别 PII 值的模式（只认值，不在脚本里写死任何真实值）--------------------
ID_PATTERNS = [
    re.compile(r'xh_id"\s*value="(\d{6,12})"'),        # HTML 隐藏域
    re.compile(r'"xh_id"\s*:\s*"(\d{6,12})"'),          # JSON（index_retake_hidden.json）
    re.compile(r'[?&]xh_id=(\d{6,12})'),                # URL 查询串
]
NAME_PATTERNS = [
    re.compile(r'\bxm"\s*value="([^"&<>{}\s]{1,20})"'),   # HTML 隐藏域
    re.compile(r'"xm"\s*:\s*"([^"&<>{}\s]{1,20})"'),      # JSON
]
TEXT_SUFFIXES = {".txt", ".json", ".jsonl", ".html", ".md", ".htm"}
SKIP_PARTS = {"__pycache__"}


def _read(path: Path) -> str | None:
    for enc in ("utf-8", "gbk"):
        try:
            return path.read_text(encoding=enc)
        except UnicodeDecodeError:
            continue
        except OSError:
            return None
    return None  # 二进制 / 读不了 → 跳过


def collect_values(root: Path) -> tuple[set[str], set[str]]:
    ids: set[str] = set()
    names: set[str] = set()
    for p in root.rglob("*"):
        if not p.is_file() or p.suffix.lower() not in TEXT_SUFFIXES:
            continue
        if any(part in SKIP_PARTS for part in p.parts):
            continue
        text = _read(p)
        if text is None:
            continue
        for pat in ID_PATTERNS:
            ids.update(pat.findall(text))
        for pat in NAME_PATTERNS:
            names.update(pat.findall(text))
    return ids, names


def main() -> int:
    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("captures")
    if not root.is_dir():
        print(f"目录不存在：{root}")
        return 2

    ids, names = collect_values(root)
    # 已是占位值的不算（幂等）：学号占位 = 2 开头全 0，姓名占位 = 「某学生」，
    # 真实学号 / 姓名不会长成这样。
    ids = {v for v in ids if v != "2" + "0" * (len(v) - 1)}
    names = {v for v in names if v != "某学生"}
    if not ids and not names:
        print("没有识别到学号 / 姓名（可能已脱敏过）—— 无事可做")
        return 0

    # 占位值保形：学号同长度、以 2 开头全 0；姓名 → 「某学生」
    id_map = {v: "2" + "0" * (len(v) - 1) for v in ids}
    name_map = {v: "某学生" for v in names}

    print(f"识别到 {len(ids)} 个学号、{len(names)} 个姓名，开始替换…")
    for v in sorted(id_map) + sorted(name_map):
        masked = v[:2] + "*" * max(len(v) - 2, 0)
        print(f"  {masked} → {id_map.get(v) or name_map.get(v)}")

    files_touched = 0
    total = 0
    for p in root.rglob("*"):
        if not p.is_file() or p.suffix.lower() not in TEXT_SUFFIXES:
            continue
        if any(part in SKIP_PARTS for part in p.parts):
            continue
        text = _read(p)
        if text is None:
            continue
        new = text
        count = 0
        for old, repl in {**id_map, **name_map}.items():
            n = new.count(old)
            if n:
                new = new.replace(old, repl)
                count += n
        if count:
            p.write_text(new, encoding="utf-8")
            files_touched += 1
            total += count
            print(f"  {p}: {count} 处")

    print(f"\n完成：{total} 处替换，覆盖 {files_touched} 个文件。")
    print("回放完整性请跑：python tests/smoke_replay.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
