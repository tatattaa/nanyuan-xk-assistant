"""搜索结果后，后台串行预取「所有课程的教学班」并顺手落盘。

背景（2026-12-28 用户要求）：
    原来教学班数据只在用户**手动展开某门课**时才落盘（`GET /api/classes`），
    于是未开放期回看时往往只有点开过的那一两门有教学班。改成：**每次搜索课程后，
    自动把本次结果里所有课程的教学班都预取一遍**，把 classes.json 补全。
    不加按钮、不改前端，纯后端行为。

设计约束（都很重要）：
    ① **不阻塞搜索响应** —— 预取跑在单独的后台线程，`/api/courses` 立即返回。
    ② **单线程串行 + 间隔节流** —— 同一时刻只有一个请求在打教务；默认每门间隔
       250ms（`XK_CLASS_PREFETCH_MS` 可调，下限 50），避免把教务打爆/触发风控。
    ③ **去重** —— 同一门课（kch_id）在队列里或正在取时不重复入队；翻页/重复搜索
       不会叠加。
    ④ **新鲜度** —— 已经落盘且 `saved_at` 在 TTL（默认 600s）内的不再重复取，
       减少无谓流量（`XK_CLASS_PREFETCH_TTL_S` 可调，0 = 每次都刷新）。
    ⑤ **安全守卫** —— 无会话 / 教务未开放 → 直接放弃本轮；抢课正在跑 → 暂停
       预取（同一个 Session 客户端不能被两处并发使用）；连续失败 5 次 → 判定
       环境异常，放弃本轮，避免 26 门全部超时干等。
    ⑥ 落盘复用 `ui.state.save_classes_snapshot`（原子写 + 上限 + 空结果不覆盖）。
"""

from __future__ import annotations

import logging
import os
import queue
import random
import threading
import time

from core.errors import FailureKind, XKError

logger = logging.getLogger("xk.ui.prefetch")


def _env_int(name: str, default: int, *, lo: int, hi: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return max(lo, min(hi, int(raw)))
    except ValueError:
        return default


class ClassPrefetcher:
    """一个后台工作线程：把「课程行」排队 → 逐门查教学班 → 落盘。

    参数全部是回调，避免本模块反向依赖 `ui.app` / `ui.state` 的具体实现：
        get_session()   -> Session | None        取当前会话（可能随时被换/清）
        build_items(kch_id, jxb_list) -> list[dict]   把 Jxb 列表转成落盘/前端同构的 items
        save_fn(**kwargs) -> bool                落盘（就是 save_classes_snapshot）
        invalidate_fn() -> None                  落盘后作废摘要缓存
        log_fn(message: str, level: str = "info") -> None   往事件流推一条日志
        is_busy() -> bool                        抢课是否正在跑（跑时暂停预取）
    """

    def __init__(
        self,
        *,
        get_session,
        build_items,
        save_fn,
        invalidate_fn,
        log_fn,
        is_busy,
        interval_ms: int | None = None,
        ttl_s: int | None = None,
        max_courses: int = 300,
        max_consecutive_failures: int = 5,
    ) -> None:
        self._get_session = get_session
        self._build_items = build_items
        self._save_fn = save_fn
        self._invalidate = invalidate_fn
        self._log = log_fn
        self._is_busy = is_busy
        self._interval_ms = (
            interval_ms
            if interval_ms is not None
            else _env_int("XK_CLASS_PREFETCH_MS", 250, lo=50, hi=10000)
        )
        self._ttl_s = (
            ttl_s
            if ttl_s is not None
            else _env_int("XK_CLASS_PREFETCH_TTL_S", 600, lo=0, hi=86400)
        )
        self._max_courses = max_courses
        self._max_consecutive_failures = max_consecutive_failures

        self._q: "queue.Queue[dict]" = queue.Queue()
        self._lock = threading.Lock()
        self._pending: set[str] = set()  # 已入队 / 正在取 的 kch_id
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._stats = {"queued": 0, "saved": 0, "skipped": 0, "failed": 0, "rounds": 0}
        self._round_saved = 0  # 本轮（队列清空前）成功落盘的门数，用于合并成一条摘要日志

    # -- 生命周期 ---------------------------------------------------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="class-prefetch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._drain_queue()  # 唤醒可能阻塞在 get() 的线程

    def stats(self) -> dict:
        with self._lock:
            return dict(self._stats)

    # -- 入队 -------------------------------------------------------------
    def submit(
        self, rows: list[dict], *, tab_index: int = -1, kklxdm: str = "", kklxmc: str = ""
    ) -> int:
        """把一次搜索结果的课程行排进预取队列，返回本次新入队的门数。

        `rows` 就是 `/api/courses` 返回的原始行（含 kch_id/kch/kcmc/kklxdm）。
        同一门课只会入队一次；已落盘且在 TTL 内的直接跳过。
        """
        if not rows:
            return 0
        # TTL 内已存过的课号 —— 一次性读摘要，避免逐门读文件
        fresh: set[str] = set()
        if self._ttl_s > 0:
            try:
                from ui.state import read_classes_snapshot

                now = time.time()
                for kch_id, entry in (read_classes_snapshot().get("courses") or {}).items():
                    if isinstance(entry, dict) and (now - float(entry.get("saved_at") or 0)) < self._ttl_s:
                        fresh.add(str(kch_id))
            except Exception:  # 读不到就当没有，全部照取
                fresh = set()

        added = 0
        with self._lock:
            for r in rows:
                if not isinstance(r, dict):
                    continue
                kch_id = str(r.get("kch_id") or "").strip()
                if not kch_id or kch_id in self._pending or kch_id in fresh:
                    continue
                if len(self._pending) >= self._max_courses:
                    break
                self._pending.add(kch_id)
                self._q.put(
                    {
                        "kch_id": kch_id,
                        "kch": str(r.get("kch") or ""),
                        "kcmc": str(r.get("kcmc") or ""),
                        "kklxdm": str(r.get("kklxdm") or kklxdm or ""),
                        "kklxmc": str(kklxmc or ""),
                        "tab_index": int(tab_index),
                    }
                )
                added += 1
            if added:
                self._stats["queued"] += added
                self._stats["rounds"] += 1
        if added:
            logger.info("教学班后台预取：新入队 %d 门（队列 %d）", added, self._q.qsize())
        return added

    # -- 工作线程 ---------------------------------------------------------
    def _loop(self) -> None:
        consecutive_fail = 0
        while not self._stop.is_set():
            try:
                job = self._q.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                if self._stop.is_set():
                    break
                ok, fatal = self._run_one(job)
                if fatal:
                    self._abort_round(job["kch_id"], "环境不可用，放弃本轮剩余预取")
                    consecutive_fail = 0
                    continue
                if ok:
                    consecutive_fail = 0
                else:
                    consecutive_fail += 1
                    if consecutive_fail >= self._max_consecutive_failures:
                        self._abort_round(job["kch_id"], f"连续 {consecutive_fail} 门失败，放弃本轮剩余预取")
                        consecutive_fail = 0
                if self._q.empty() and self._round_saved:
                    # 队列已清空 → 把本轮的战果合并成一条日志，别一门一条刷屏
                    try:
                        self._log(f"教学班后台预取完成：本轮补全 {self._round_saved} 门课程", "info")
                    except Exception:
                        pass
                    self._round_saved = 0
                self._sleep_interval()
            finally:
                with self._lock:
                    self._pending.discard(job["kch_id"])
                self._q.task_done()

    def _run_one(self, job: dict) -> tuple[bool, bool]:
        """取一门课的教学班。返回 (是否成功, 是否致命环境错误)。"""
        sess = self._get_session()
        if not sess:
            return False, True
        if self._is_busy():
            # 抢课正在跑：同一个客户端不能并发用，直接放弃本轮，稍后搜索会再触发
            return False, True
        client = sess.client
        if not getattr(client, "is_open", False):
            return False, True
        try:
            lst = client.query_classes(
                job["kch_id"],
                tab_index=job["tab_index"] if job["tab_index"] >= 0 else None,
                kklxdm=job["kklxdm"] or None,
            )
        except XKError as e:
            self._stats["failed"] += 1
            if e.kind in (FailureKind.NOT_OPEN, FailureKind.SESSION_EXPIRED):
                logger.info("教学班预取中止：%s（%s）", job["kch_id"], e)
                return False, True
            logger.debug("教学班预取失败：%s %s", job["kch_id"], e)
            return False, False
        except Exception as e:  # 网络抖动等
            self._stats["failed"] += 1
            logger.debug("教学班预取异常：%s %s", job["kch_id"], e)
            return False, False

        items = self._build_items(job["kch_id"], lst)
        if not items:
            self._stats["skipped"] += 1
            return True, False
        try:
            saved = self._save_fn(
                kch_id=job["kch_id"],
                kch=job["kch"],
                kcmc=job["kcmc"],
                kklxdm=job["kklxdm"],
                kklxmc=job.get("kklxmc") or "",
                tab_index=job["tab_index"],
                items=items,
                semester="",
            )
        except Exception as e:
            logger.warning("教学班预取落盘失败：%s %s", job["kch_id"], e)
            saved = False
        if saved:
            self._stats["saved"] += 1
            self._round_saved += 1
            try:
                self._invalidate()
            except Exception:
                pass
            logger.info("教学班已预取落盘：%s（%s）%d 个班", job["kch_id"], job["kcmc"] or "-", len(items))
        return True, False

    def _sleep_interval(self) -> None:
        # 加一点抖动，避免固定节奏太像脚本
        ms = self._interval_ms * (0.8 + 0.4 * random.random())
        self._stop.wait(ms / 1000.0)

    def _abort_round(self, current_kch: str, reason: str) -> None:
        n = self._drain_queue()
        logger.info("教学班预取：%s（丢弃 %d 门）", reason, n)
        try:
            self._log(f"教学班预取暂停：{reason}", "warn")
        except Exception:
            pass
        with self._lock:
            self._pending.discard(current_kch)

    def _drain_queue(self) -> int:
        n = 0
        while True:
            try:
                job = self._q.get_nowait()
            except queue.Empty:
                break
            with self._lock:
                self._pending.discard(job.get("kch_id") or "")
            self._q.task_done()
            n += 1
        return n
