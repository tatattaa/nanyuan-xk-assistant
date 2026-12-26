# captures/ —— 抓包存档（⚠️ 含真实选课流量，勿外传）

这里是**真实教务流量的抓包存档**，是离线测试（`core/replay.py`、`mock_server.py`）的唯一事实源。

## 🔴 敏感性说明

- `.gitignore` 已排除本目录 —— **永远不要**把它加回 git 或打包上传（GitHub / 网盘 / 群文件）。
- 历史抓包的 raw/ 响应正文里带**个人身份信息**（隐藏域 `xh_id` 学号、`xm` 姓名）。
  **2026-10-24 起已全部脱敏**（学号 → `2000000000`，姓名 → `某学生`，保形替换不影响回放）。
- 今后**新抓的包**入库前先跑一遍脱敏：

    ```bash
    python tests/desensitize_captures.py
    ```

- manifest.jsonl / summary.json 只含 Cookie **名字**（JSESSIONID / route），不含值；
  正文里的 `xkkz_id` 等会话加密串离开教务会话即失效。

## 目录

| 目录 | 内容 |
|---|---|
| `2026-09-29-open/` | 开放期全流程抓包（replay 对账用，README 称 31/31 全绿） |
| `2026-09-29-open2/` | 同上第二遍（`tests/compare_captures.py` 对账覆盖无遗漏） |
| `2026-09-30-retake/` | 重修报名期抓包（index/menu/display/phase_diff） |

抓包工具：`tests/capture_open_period.py`（全只读）。

## academic.json —— 学业情况统计（模块 N551247）

选课抓包不覆盖「学生学业情况统计查询」，所以单独放一份 `academic.json`，`mock_server.py`
启动时若发现它会优先回放，让「学业情况」页面离线也能出数。

- 形状对齐真实教务：`{"kcxzList":[{KCXZMC,KCXZDM,XXXF,RN}], "items":[学生行...], "totalCount":N}`
  （`client.query_academic()` 直接解析这两个接口的原始响应，不额外转换）。
- **已脱敏**：`XH` / `XH_ID` → `2000000000`，`XM` → `某学生`；其余学院/专业/班级等保形。
- 2026-12-10 从真实教务抓取后生成；换学校/换学期重新抓时同样先脱敏再覆盖。
