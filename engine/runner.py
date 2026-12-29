"""引擎层：抢课执行器。

把核心层的 4 个函数组合成一条可停止、可观测、有上限的抢课流水线。

两种执行模式
--------------------------------------------------------------------------
1) 立即模式（plan.start_at is None）
   逐项「解析 do_id → 预检 → 提交循环」，和最初的行为完全一致。

2) 定时模式（plan.start_at 有值）—— 这才是抢课的正确姿势
   实测本校单次请求 RTT ≈ 250 ms（复用连接）/ 410 ms（新建连接）。
   若等到 T0 才开始「切 Tab → 查课 → 查班 → 预检 → 提交」，那是 5 个请求
   ≈ 1.25 s，等于起跑就落后 5 个身位。所以拆成两相：

       预热相（T0 - warmup_s 起）：反复解析 do_id，直到全部就绪
       开火相（T0 - lead 起）    ：只剩一个 submit，一次往返定胜负

   预热阶段的采样间隔按 1.5 倍退避（1.5s → 8s 封顶）——因为开放前查不到教学班，
   密集轮询毫无收益还容易被服务端盯上；退避后采样天然向 T0 附近收拢。

   ⚠️ 预检刻意**留在开火相**而不是预热相：预检判的是「与已选课程是否冲突」，
   而抢到第一门之后已选就变了，早早预检的结果会过期（自己造出来的冲突漏判）。

两种派发方式（开火相内部）
--------------------------------------------------------------------------
`plan.retry_mode` 决定「下一个 tick 给谁」，两种模式共用同一套 tick 状态机：
    serial        一项打到终态才轮到下一项（默认，旧的严格串行）
    round_robin   每回合给每项发最多一个请求，不等上一发回来（治队头阻塞）
完整论证见下方「派发模式：serial / round_robin」注释块。

安全边界（对应设计铁律）：
    #2 预检零副作用：预热阶段只做 GET/POST 查询，不发任何 submit
    #5 盲提交有上限：max_attempts / budget_s / global_deadline_s 三道闸
    #6 严格单线程：任何时刻最多一个在途写请求，绝不并发提交
       （serial 与 round_robin 都满足；区别只是「谁先发下一发」，见下方长注释）
    #7 预检在前：开火前先查冲突，冲突则 SKIPPED
    #10 每次失败都推 GIVE_UP/RETRY_WAIT 事件，带上语义 kind 与文案

抢到一项后跳过哪些项（`_skip_after_win`，省配额的关键）
--------------------------------------------------------------------------
清单顺序 = 抢课优先顺序。某一项 WON 之后，清单里这些项立刻标记 SKIPPED、一项请求都不再发：

① **同一门课的其他班** —— 教务规定一门课只能选一个教学班，拿到一个班之后
   其余班再发只会换回「只能选一个教学班」。**抢课与蹲课都跳**。
   （清单允许同课押多班 = 多几个中签机会；「抢到一个就收手」由执行期收口。）

② **与它真的撞时间的其他课**（星期 + 节次 + **周次**三者都重叠）——
   这些课不可能同时上成，继续提交只会白烧配额、还可能招来「选课频率过高」的限流。
   只节次占位重叠、周次错开的（`is_soft_conflict`）**不算**，照常提交。
   ⚠️ **只有抢课跳**（2026-10-13 用户指定）：蹲课是小时级守候，
   不替用户放弃任何一门 —— 即便已经蹲到一门同时段的课。

本模块不认识界面，只通过 on_event 回调往外推 Event。
"""

from __future__ import annotations

import logging
import os
import random
import threading
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from enum import Enum

from core.client import ZfClient
from core.errors import KIND_LABEL, FailureKind, XKError
from engine.events import Event, EventType, TaskState
from engine.plan import (
    RETRY_ROUND_ROBIN,
    RETRY_SERIAL,
    Plan,
    PlanItem,
    normalize_retry_mode,
)

logger = logging.getLogger("xk.runner")

EventSink = Callable[[Event], None]

# 开火瞬间的忙等窗口：太短会因 sleep 粒度过冲，太长就是白烧 CPU
SPIN_WINDOW_S = 0.02

# ---------------------------------------------------------------------------
# 铁律 #5：令牌过期要重查刷新
#
# `do_jxb_id`（提交用的 `jxb_ids`）是**每次查询都会重新生成的一次性加密令牌**
# （2026-09-29 实测：连查 3 次已选列表，12 门课 36 个串，0/36 相同）。
# 所以「连续失败」不能一律当成「没抢到」——也可能是手里这个令牌已经不被接受了。
#
# 但**不能一失败就重查**，那会把请求量翻倍、还可能撞上「选课频率过高」限流。
# 关键在「失败的语义」：
#
#   CONFLICT / TOO_FREQUENT
#       → 服务端**正常处理了**这次请求，令牌是有效的，重查纯属浪费 → 不刷新
#   CONTEXT_INVALID（加密串错误）/ UNKNOWN
#       → 请求本身被拒，很可能就是令牌过期 → 值得重查
#
# ⚠️ `FULL`（满员）原本也在这个「不刷新」之列，但 2026-10-01 起它已经是
# **终态失败**（见 `core/errors.py::FailureKind.FULL`）→ 在 `_tick_submit` 的
# 「不可重试」那一步就 return 了，**根本走不到这张表**。留着这一行说明是为了
# 防止有人看到「满员不刷新」就去猜「那它肯定在重试」。
#
# 只有后一类连续失败到 `REFRESH_AFTER_STALE` 次，才去重查并换上新令牌。
# ---------------------------------------------------------------------------

#: 连续「请求被拒」多少次后重查刷新令牌。
#:
#: ⚠️ **2026-09-30 从 3 改成 1**，理由两条：
#:
#: ① 能走到这里的只有 `CONTEXT_INVALID`（`UNKNOWN` 不可重试，见 `_TOKEN_STALE_KINDS`），
#:    而「加密串错误」是**明确的状态问题**，不是网络抖动 —— 第一次遇到就该去刷，
#:    再撞两发纯属浪费（每发都占配额、还拖慢后面的课）；
#: ② 更重要的是：**刷新令牌这件事本身是有副作用的**（见下方「为什么不能并行」），
#:    所以「先打一发、失败即刷」必须严格串行，不能靠并行去省时间。
REFRESH_AFTER_STALE = 1

#: 一轮任务里最多重查几次（防止服务端一直报错时无限重查，把配额烧光）
MAX_TOKEN_REFRESH = 3

#: 「补齐教学班（do_id）」那一步自己的重试预算（2026-09-30）。
#:
#: ⚠️ **独立于 `item.attempts`**：后者是**提交**的次数额度，别让解析把它花光
#: （解析最多 3 次、每次 1 个请求，与提交是两回事）。
#: 为什么这一步也要重试：解析走的 `query_classes` 同样会撞网络抖动 / 超时；
#: 一次失败就判死的话，「网络类可重试」这条策略在这条路径上完全失效。
RESOLVE_TRIES_MAX = 3

#: 这些失败语义意味着「请求根本没被正常受理」，值得重查刷新令牌
#:
#: ⚠️ 注意 `UNKNOWN` **目前是不可达的**：UNKNOWN.retryable() 为 False，
#: `_tick_submit` 在「不可重试就 return」那一步（见 `不可重试：`）就已经终止，
#: 根本走不到累加 stale_streak 的地方。这里仍然列上它，是因为语义上「未识别」
#: 确实可能只是教务换了个措辞的令牌失效 —— 将来若把 UNKNOWN 放开为可重试，
#: 这条就会立刻生效，不用再回来改。
#:
#: ⚠️ `NETWORK`（网络超时/连接被拒）**刻意不在这里**（2026-09-30 拆分后）：
#: 它虽然可重试，但语义是「请求没走到教务」—— 跟令牌新旧毫无关系，
#: 触发重查只会白烧一个请求还作废手里的令牌。它走普通的退避重试就够了。
#:
#: 取舍（2026-09-29 用户确认）：**未知返回一律不重试、直接终止**。
#: 理由：未知错误重试通常毫无意义（教务已经明确告诉你原因了），
#: 白白重试到上限只会浪费配额、拖慢其它课程。
#: 例：教务返回「超过本学期最高选课学分限制，不可选！」→ 归 UNKNOWN →
#: 直接判 failed 并终止，这是**期望行为**，别为它加关键词规则。
#: （与 NETWORK 的区别要看清楚：前者是「教务说了话但没归类」，后者是「教务没说话」。）
_TOKEN_STALE_KINDS: frozenset[FailureKind] = frozenset(
    {FailureKind.CONTEXT_INVALID, FailureKind.UNKNOWN}
)


# ---------------------------------------------------------------------------
# P0：「陈旧上下文」是这条流水线最大的单点故障
#
# 2026-09-30 离线实证：**上午建会话 → 下午一键抢课 = 100% 全灭**。
# 根因是 `client.init()` 带快照缓存（`if self._inited and not force: return self.store`）——
# 第二次起一个请求都不发，直接把上午那份 xkkz_id / do_jxb_id 原样返回。
# 而教务上午（查课期）与下午（抢课期）之间夹着一段「未开放期」，上下文会失效。
#
# 用户观测到的现象与之完全同构：「不刷新浏览器，抢课按钮不会自动变回抢课，
# 点击依然无效，必须刷新一下才行」。
#
# 所以本模块的纪律是：
#   1) 计划一开始就 `init(force=True)`（真抓一次，不接受快照）；
#   2) 预热相**每一轮**先检查上下文岁龄，超龄就重抓 —— 教务一恢复开放，
#      下一轮立刻拿到真上下文，而不是等 T0 才第一次问；
#   3) 开火相**严格串行**：拿着手里的令牌先打一发，失败了才去重查换新令牌再重发
#      （见下方「为什么刷新令牌不能和打一发并行」—— 并行刷新会作废手里那个旧令牌）。
# ---------------------------------------------------------------------------

#: 上下文「超龄」阈值（秒）。超过就认为手里的 xkkz_id / do_jxb_id 可能已被作废。
#:
#: 45 秒的来历：实测单次请求 RTT 250 ms（复用）/ 410 ms（新建），一次完整重抓
#: （Index + Display）≈ 0.8 s。阈值定太小 → 反复 force init，白白给一台本来就
#: 吃紧的服务器加压；太大 → 教务恢复开放后还抱着旧上下文干等。
#: 45 s 是「预热相每轮至多重抓一次」与「最迟 45 秒内一定用上新上下文」的折中。
CONTEXT_MAX_AGE_S = 45.0


# ---------------------------------------------------------------------------
# 🔴 为什么「刷新令牌」不能和「打一发」并行（2026-09-30 用户指出）
#
# 教务的 `do_jxb_id` 是**一次性令牌**：每次查某门课的教学班，都会**重新下发**一个
# 新的，并**作废旧的**。所以「去刷新令牌」这个动作本身就带着副作用 ——
# 它会让手里那个旧令牌立刻失效。
#
# 于是有一个绕不过去的矛盾：
#
#     只要「刷新令牌」的请求比「用旧令牌提交」的那一发**先到服务器**，
#     旧令牌就已经是废的了 —— 那一发提交注定被拒，而且是被自己人废掉的。
#
# ⚠️ 这不是「概率小」的问题。曾经真的按「两队并行」写过：开火前先支起一支后台
# 侦察队去重查教学班（刷出新令牌备用），主线程同时拿旧令牌打一发，谁先成用谁。
# 那是**原理性错误**：
#   · 侦察队是在主线程发提交**之前**启动的，它天然先出网；
#   · 侦察队复用自己的客户端，从第二门课起上下文已是新鲜的，
#     `_grab_context` 零请求，它会**直奔** `query_classes`；
#   · 于是「谁先到服务器」纯看运气 —— 一旦刷新先到，主线程那一发就被自己人废了。
# 更糟的是它把一个**确定性**的东西变成了**随机**的：本来稳赢的一发，变成掷硬币。
#
# 结论：**「并行刷新」与「拿旧令牌打一发」在原理上互斥**，只能二选一。
# 而「先用旧令牌打一发」明显更划算：
#   · 命中就是 1 个请求结束战斗（省掉整个刷新周期 ≈ 1 s）；
#   · 打不着也才 250 ms，之后照样刷新；
#   · 反过来「先刷新」则永远多花一个刷新周期，还白白废掉一次命中机会。
#
# 所以最终形态是**严格串行**（也就是用户最初描述的那个模型）：
#
#     ① 拿着手里的令牌先打一发          ← 此刻没有任何人跟它抢令牌
#     └─ 成功 → 收工
#        └─ 令牌类失败 → ② 同步重查教学班换新令牌 → 用新令牌重发（回到 ① 的循环）
#
# 好处不止是正确性：**首发就成功时，一次刷新请求都不用发**。
#
# ⚠️ 别再想着「支一支后台队并行刷」把这点时间省回来 —— 那 250 ms 换来的是
# 首发命中率归零。整轮只有一条线程在发写请求（铁律 #6）。
# ---------------------------------------------------------------------------

#: ⭐ **轮流发送**模式下的未开放耐心（秒）。
#:
#: 为什么不能一次就判死：`submit()` 的 NOT_OPEN 现在由 `source` 区分 ——
#: `local_gate` 是本地闸门给的（一个请求都没发），`server_body` 是教务在响应里
#: 明确回了「未开放」。前者说明「手里的上下文还**认为**没开放」，后者说明
#: 教务确实还没开；两种都可能在这一刻刚开放，所以都不能一次判死。
#: 判死等于把「卡在开放瞬间」这种情况整项丢掉 —— 而那恰恰是最常见的一种失手：
#: 用户提前一段时间点了「开始抢课」，教务到点才开。
#:
#: ⚠️ 为什么按**时间**而不是按次数：这里的判据本质是「还要等多久教务才开放」，
#: 而节奏由 `NOT_OPEN_RETRY_WAIT_S` 决定 —— 用次数当上限，实际时长会跟着等待
#: 节拍一起漂。
#:
#: ⭐ **2026-10-13 用户拍板：按派发方式分开取**（原话：「串行模式保留旧方案，
#:   轮流模式用现改的这个」）：
#:
#:   | 模式 | 耐心 | 为什么 |
#:   |---|---|---|
#:   | `serial`      | **37.5 秒**（`SERIAL_NOT_OPEN_GRACE_S`） | 一项一项来；按 31×1.2 上限取，最慢也由耐心先收口 |
#:   | `round_robin` | **120 秒**（本常量）                 | 各项目标同一时刻到点，整轮也就 ≈120 秒；且轮流的耐心**不吃额度**，可以给足 |
#:
#: 🔴 改这个数时**必须同时**确认「未开放是否吃 `item.max_attempts`」那条不变式
#:   （见 `_tick_submit` 顶部的按模式分支）—— 两者是**配套**的，单改一边会静默截短：
#:   · 串行（吃额度）：上限 31 × **最大**节拍 1.2 秒 = 37.2 秒 ≤ 耐心 37.5 秒 → 最慢也是耐心先到期。
#:     ⚠️ 这条不等式就是「串行上限为什么从 20 提到 31」的由来（节拍 2→1 秒后 20×1=20 < 30）。
#:     → 改串行节拍/抖动幅度/耐心时，`plan::MAX_ATTEMPTS` 要一起核算。
#:   · 轮流（不吃额度）：耐心是**唯一**收口判据，所以 120 秒就是 120 秒。
NOT_OPEN_GRACE_S = 120.0

#: ⭐ **串行**模式下的未开放耐心（秒）—— 旧方案原值，不动。
#: 它是「次数闸在前」那套的配套值：见 `NOT_OPEN_GRACE_S` 的说明与 `_tick_submit`。
#: ⭐ 2026-12-29 用户定：串行耐心 = 31 次 × 单轮最大 1.2 秒 = 37.2 秒，再加 0.3 秒
#:   浮点/调度余量 → 37.5 秒。这样即使每轮都抖到 1.2 秒上限，也仍由「耐心」而非
#:   「次数」先说收口。若某些轮次更快，次数闸仍可能先到 —— 用户已确认这无所谓
#:   （2026-12-29：「耐心被次数闸砍掉无所谓」），不为此再改额度语义。
SERIAL_NOT_OPEN_GRACE_S = 37.5


def not_open_grace_for_mode(mode: object) -> float:
    """这个派发方式下的「未开放」耐心（秒）。

    ⚠️ 写成函数（而不是在调用点写 if）是为了**只有一处口径**：
       现在 `_tick_submit` 与 `_tick_resolve` 的日志都从它取。
    """
    return (NOT_OPEN_GRACE_S
            if normalize_retry_mode(mode) == RETRY_ROUND_ROBIN
            else SERIAL_NOT_OPEN_GRACE_S)


def not_open_wait_for_mode(mode: object) -> float:
    """这个派发方式下「未开放」每一轮的等待（秒）。

    轮流模式不吃额度 → 可以压到 0.3 秒，发现开放更快；
    串行模式吃额度 → 基值保持 1 秒；两档都在基值上做有界抖动（2026-12-29 用户定）：
    轮流 0.2～0.35 秒，串行 0.8～1.2 秒（±0.2）。
    """
    if normalize_retry_mode(mode) == RETRY_ROUND_ROBIN:
        if not JITTER_ENABLED:
            return NOT_OPEN_RETRY_WAIT_S
        return _jitter_range(0.2, 0.35)
    return _jitter_s(SERIAL_NOT_OPEN_WAIT_S, 0.2)


#: ⭐ **蹲课专属的「探开放」节拍（秒）**（2026-12-29 用户指定）。
#:
#: 蹲课是按时间框定的小时级任务，但在选课未开放时提交毫无意义（只会被本地闸门
#: 挡下）。所以在**每一发之前**先看 `client.is_open`：未开放就按这个节拍重抓一次
#: 上下文再探，直到开放才转入正常蹲课。1.3 秒是用户明确要求的粒度。
#: 与 `max_attempts <= 0`（蹲课按时间不按次数）配套：抢课仍走原来的 30/120 秒耐心。
WAIT_OPEN_PROBE_S = 1.3

#: ⭐ **预热相尾段**（2026-10-13 用户要求「最后 3 秒固定 1 秒」；
#:   2026-12-28 用户要求「做 1/2/3」后加密为「尾段 250ms 一轮」，再按用户要求收到「最后 2 秒」）。
#:
#: 预热相本身是**退避**的（`Plan::warmup_interval_ms` 1.5 s → ×`warmup_backoff` 1.5
#: → 封顶 `warmup_max_interval_ms` 8 s），退避的理由是「开放前教学班查不到，
#: 密集轮询既无收益又招眼」。但那个理由**在 T0 附近不成立**：
#: 教务常常就在开抢那一刻才开放，而封顶 8 秒会让「最后一次采样」落在 T0−8 s 附近 ——
#: 到点开火时手里那份上下文还是 8 秒前的，甚至一次都没探到已经开放。
#: 所以在最后这几秒改成固定加密节拍，让「T0 前」与「T0 后」的探测粒度接得上。
#:
#: ⭐ 2026-12-28 实测结论：1 秒节拍 + 一次 Index GET 的往返，使「发现已开放」
#:    最坏要 ~2 s（13:00:00 那次还没开、13:00:02 才探到）。改为尾段每
#:    250 ms 一轮后，发现延迟的下界从「最多 1 s 的等」压到「约一次 RTT」。
#:    250 ms 已明显小于单发 Index 的往返（~0.3–0.6 s），再密也只是排在 RTT 后面。
#:    2026-12-28 用户复盘后要求把加密窗口由 5 s 收到 3 s、2026-12-28 晚再收到 2 s：临点前的收益主要来自
#:    「最后一次采样别落在 T0−8 s」，2 s 已足够覆盖（实测迟到约 2 s）；窗口再长只是多排几发无效 GET。
#:
#: ⚠️ 只在这几秒内加密 —— 未开放期多花的请求极其有限（约 8 个 GET），
#:    不会变成「整段预热相都在密集轮询」。
PREWARM_TAIL_S = 2.0
PREWARM_TAIL_INTERVAL_S = 0.25

#: 「未开放」每一轮重抓上下文之间的等待（秒）—— **轮流模式**用的值。
#:
#: 这个数直接等于「教务开放后多久这边才发现」的**上界** —— 因为探测开放靠的就是
#: NOT_OPEN 分支里那次无条件重抓（`_grab_context(force=True)`），没有别的通路。
#:
#: 2026-10-13 用户要求 2 秒 → 1 秒；2026-12-28 再要求压到 0.3 秒（T0 后更快发现
#: 「刚好晚开」）。0.3 秒 ≈ 单发 Index 往返（0.3–0.6 s）量级，再低就只是排连接。
NOT_OPEN_RETRY_WAIT_S = 0.3

#: 串行模式的未开放重抓节拍（秒）—— **故意保持 1 秒，不跟轮流一起降**。
#:
#: 🔴 串行模式未开放的每一轮照旧吃 `item.max_attempts`；耐心按「抖到上限」核算：
#:   `31 × 1.2 = 37.2 ≤ SERIAL_NOT_OPEN_GRACE_S (37.5)`，保证最慢情况下仍是耐心先收口。
#:   节拍降到 0.3 后 31 × 0.3 = 9.3，次数闸会抢先 —— 所以串行单独一个值。
SERIAL_NOT_OPEN_WAIT_S = 1.0

#: ⭐ 「未开放」重抓节拍的抖动开关（2026-12-29 用户要求）。
#:
#: 目的：多客户端/多进程同时按固定 0.3 秒（或 1 秒）探开放会形成同步尖峰，
#: 把瞬时 QPS 叠成梳状。给每轮等待加有界随机扰动即可把相位打散，**均值不变**。
#:
#: 约束（这批数一个都不能动）：
#:   · 只在「未开放重抓等待」上加抖动；开火 `_wait_until(deadline)` 与预热尾段
#:     `PREWARM_TAIL_INTERVAL_S` 绝不抖 —— 它们的关系到毫秒级命中率。
#:   · `waited_closed` 累计的是**抖动后的实际等待**，所以 120/37.5 秒仍是真实墙钟。
#:   · `XK_JITTER=0` 可完全关闭（测试/复现用）。
JITTER_ENABLED = os.environ.get("XK_JITTER", "1").strip().lower() not in (
    "0",
    "false",
    "no",
    "off",
)

#: 独立随机源：不碰系统全局 `random`，避免被别处 `seed()` 影响、也避免影响别处。
_RNG = random.Random()


def _jitter_s(base: float, spread: float, *, floor_s: float = 0.02) -> float:
    """把 `base` 按 `base×(1±spread)` 均匀抖动；关闭时原样返回。"""
    if not JITTER_ENABLED or base <= 0:
        return base
    return max(floor_s, base * (1.0 + _RNG.uniform(-spread, spread)))


def _jitter_range(lo: float, hi: float, *, floor_s: float = 0.02) -> float:
    """把 `[lo, hi]` 区间均匀抖动（用于非对称区间）；关闭时返回中点。"""
    if not JITTER_ENABLED:
        return (lo + hi) / 2.0
    return max(floor_s, _RNG.uniform(lo, hi))


# ---------------------------------------------------------------------------
# 派发模式：serial / round_robin（2026-10-01）
#
# 起因（用户实测痛点）：教务高峰期很卡，一个 submit 可能迟迟不回。旧的「强化串行」
# 是「一项跑到终态（抢到 / 判死）才轮到下一项」，于是一发卡住的请求会把后面**所有**
# 课一起冻住 —— 典型的队头阻塞。定量算一下：单请求最坏 30 s（`requests` 的
# connect/read 各算一次 15 s）× 每项的尝试次数上限（`plan.MAX_ATTEMPTS`），
# 两项清单最坏能拖十几分钟，
# 而且 `global_deadline_s` 还拦不住（它原先只在「项与项之间」检查一次）。
#
# 解法：把「推进一项一轮」拆成**每次最多发一个请求**的原语（`GrabbingRunner._tick`），
# 于是可以有两种派发方式：
#
#   serial       （默认）一项一项来。第 1 项打到终态才轮到第 2 项 —— 旧的严格串行语义。
#                优点：火力集中于第一优先项，命中即收工。
#   round_robin  轮流来。第 1 项发一个请求 → 第 2 项发一个请求 → … → 回头再第 1 项。
#                优点：**不等任何一发回来**，每个课程申请都能在最短时间内先提交一遍；
#                某一发卡死时，别的课照样在推进（队头阻塞消失）。
#
# ⭐⭐ 两种模式都**严格保持单线程同步**，任何时候最多只有一个在途请求。
# 这不是偷懒，而是「响应必须与课程正确配对」这条要求的实现方式：
# 同步调用里 `submit()` 的返回值**天然属于当前正在 tick 的那一项** ——
# 从发出到收回之间我们压根没发过别人的请求，所以不存在「这个响应是 A 的还是 B 的」
# 这种问题。任何异步 / 并发都会凭空造出这个错配风险（而且 `do_jxb_id` 是一次性令牌，
# 并发刷新还会作废别人手里的令牌），所以这里**明确禁止**（铁律 #6）。
#
# 「每一项自己的进度」放在 `_Tick` 里（尝试次数、连续被拒、已重查次数、下次可 tick 时刻），
# 与 `PlanItem` 上的 `attempts/state` 一起构成这一项的完整状态 —— 轮流派发时
# A、B 两家的状态各记各的，不会串。
# ---------------------------------------------------------------------------

#: NETWORK 类失败（超时/连接被拒）的阶梯退避上限（秒）。
#:
#: 为什么单独给网络类加退避：它跟「教务拒绝了这次请求」不一样 —— 它表示**这次没问到**。
#: 而「没问到」的常见原因是教务正被挤爆，此时密集重发只会火上浇油（还容易吃限流）。
#: 阶梯退避（1× → 2× → 4× → 8× 封顶）让它在最 congested 的时刻主动让路。
NETWORK_BACKOFF_MAX_S = 8.0


class _Phase(Enum):
    """一项在开火相里的推进阶段（阶段之间是一条单向链）。"""

    RESOLVE = "resolve"      # 解析 do_id（预热没解析出来的走这条）
    PRECHECK = "precheck"    # 时间冲突预检（零副作用）
    SUBMIT = "submit"        # 提交（写请求）
    DONE = "done"


#: `_tick*` 的三种收尾方式
_NEXT = 1      # 本 tick 到此为止（发了请求 / 或要等退避）—— 下次再来
_ADVANCE = 2   # 零请求，可以立刻推进到下一相位
_FINISH = 3    # 这一项到终态了


@dataclass
class _Tick:
    """一项的**分步推进进度**。

    与 `PlanItem` 的分工：`PlanItem` 存「用户意图 + 对外可见的结果」（落盘、给界面看），
    `_Tick` 存「这一次派发过程中的中间态」（纯运行期、不落盘、重启即丢）。
    """

    phase: _Phase = _Phase.RESOLVE
    #: 下次允许 tick 这一项的最早时刻（单调钟）。退避等待靠它，而不是睡在项里 ——
    #: 轮流模式下「等」必须是可以让出去的：A 在退避，B 要能继续发。
    ready_at: float = 0.0
    started_at: float = 0.0     # 第一次 tick 的时刻（算 `budget_s` 用）
    resolve_tries: int = 0      # 解析教学班已试几次（独立预算，不吃 attempts）
    stale_streak: int = 0       # 连续「请求被拒」次数（铁律 #5）
    net_streak: int = 0         # 连续网络异常次数（阶梯退避用）
    refreshes: int = 0          # 已重查刷新令牌几次
    ctx_refreshes: int = 0      # 已「重抓上下文再试」几次（未开放耐心，只作日志）
    waited_closed: float = 0.0  # 已在「教务未开放」里耗了多少秒
    wait_open_logged: bool = False  # 蹲课探开放：是否已记过「尚未开放」那条日志
    finished: bool = False


class GrabbingRunner:
    """执行一个 Plan。支持后台线程运行 + 手动停止。"""

    def __init__(
        self,
        client: ZfClient,
        plan: Plan,
        on_event: EventSink | None = None,
    ):
        self.client = client
        self.plan = plan
        self._sink = on_event
        self._stop = threading.Event()
        self._finished = threading.Event()
        self._thread: threading.Thread | None = None
        # 每项的分步推进进度（见 `_Tick`）。key 用 `id(item)`（对象身份）——
        # ⚠️ 不能用 `item.key`（= kch_id）：蹲课允许「同课不同班」（2026-10-01），
        # 同一门课会在清单里出现多个班，kch_id 相同 → key 撞车 → 两个班共享同一个
        # _Tick，第一个班推进到终态后第二个班被误判 finished、从此不再提交。
        # `id(item)` 在单次 runner 生命周期内稳定且唯一，规避同课多班撞键。
        self._ticks: dict[int, _Tick] = {}
        # ⭐ 同一门课押了多个班时（2026-10-13 起**抢课清单也允许**了，此前只有蹲课），
        #    日志/事件前缀必须能分辨「是哪个班」：`PlanItem.key` 只有课程号，
        #    三个班的三条 GIVE_UP 会长得一模一样 —— 等于「日志解释不了为什么没抢到
        #    这门课的这个班」（铁律 #10）。只有**真的**同课多班时才补后缀，
        #    单班清单的前缀保持干净。
        self._dup_kch = {
            c for c, n in Counter(it.kch_id for it in plan.items if it.kch_id).items() if n > 1
        }
        # 本轮开始时刻（单调钟）。`global_deadline_s` 现在**在 tick 内部**也检查，
        # 就是为了「一发卡住拖穿总时限」这件事不再可能。
        self._t0: float = 0.0
        # ⭐ 蹲课的全局节流：两条提交请求之间的最小间隔（单调钟时刻）。
        # 抢课 round_robin 是「一轮内所有项背靠背各发一发」（T0 火力摊开，刻意同时）；
        # 蹲课要的是「发完一门隔 interval_ms 再发下一门」，项与项之间也要错开。
        # 为 0 时表示不节流（抢课）。蹲课由 `_dispatch` 依据 `max_attempts <= 0` 打开。
        self._global_interval_s: float = 0.0
        self._global_ready_at: float = 0.0
        # 蹲课「探开放」的全局节拍：所有蹲课项**共用**同一个探测时刻，避免同一轮里
        # 每项各 init 一遍（N 项 × 每 1.3 秒 = N 倍上下文请求）。探测结果在共享
        # 客户端上，一次 init 就够所有项看到 `is_open`。
        self._last_wait_probe: float = 0.0
        # ⚠️ 整轮只有一个客户端、一条线程在跑写请求。
        # 曾有过「侦察队专用客户端」（`fork()`）用来并行刷令牌，2026-09-30 已删除 ——
        # 刷新令牌会作废手里的旧令牌，跟「先用旧令牌打一发」互斥，见文件头的长注释。


    # -- 事件 ---------------------------------------------------------------

    def _emit(self, ev: Event) -> None:
        if self._sink:
            try:
                self._sink(ev)
            except Exception:  # 界面回调异常不能拖垮引擎
                logger.exception("事件回调异常")
        elif ev.type is EventType.SUCCESS:
            logger.info("[%s] %s", ev.item_key, ev.message)

    def _key_of(self, item: PlanItem) -> str:
        """事件/日志里这一项的标识。

        `PlanItem.key` 只有课程号。同课押多班时（2026-10-13 起允许）
        同一门课会有多项共用这个前缀，日志就分不清是哪個班 ——
        所以**只有这门课真的押了多个班**时，才补一小段 `jxb_id`（8 位）区分。
        两个 id 都缺失（手填清单）只能退回课程号，那也比不给前缀强。
        """
        k = item.key
        if item.jxb_id and item.kch_id in self._dup_kch:
            return f"{k}/{item.jxb_id[:8]}"
        return k

    def _log(self, ev_type: EventType, item: PlanItem | None, msg: str, **kw) -> None:
        self._emit(
            Event(
                type=ev_type,
                item_key=self._key_of(item) if item else "",
                message=msg,
                **kw,
            )
        )

    # -- 生命周期 -----------------------------------------------------------

    def start_background(self) -> threading.Thread:
        """在后台线程跑，立即返回。界面层用它保持不阻塞。"""
        self._thread = threading.Thread(target=self.run, name="xk-runner", daemon=True)
        self._thread.start()
        return self._thread

    def stop(self) -> None:
        """请求停止（下一轮循环检查后退出）。"""
        self._stop.set()

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    @property
    def done(self) -> bool:
        """整轮是否已经跑完（抢完 / 放弃 / 中止都算）。

        与 `stopped` 的区别：`stopped` 只表示「被要求停止」，而抢到全部目标、
        或达到上限自然结束时 `stopped` 仍为 False。UI 的「是否还在忙」必须看
        `done`，否则一轮跑完后按钮会永远停在禁用态。
        """
        return self._finished.is_set()

    # -- 主循环 -------------------------------------------------------------

    def run(self) -> Plan:
        """同步执行整个计划，返回执行后的 plan。"""
        try:
            return self._run_inner()
        except Exception as e:  # noqa: BLE001
            # 兜底：_run_inner 内部只接 XKError，跑出别的异常（编程错误 / 替身
            # 行为不符 / 平台怪癖）原本会**线程静默死亡** —— `_finished` 在
            # finally 里照常置位，但 PLAN_DONE 永不发出、若干项永远停在
            # RUNNING，SSE 的 done 帧条件（要求所有项到终态）永不满足，
            # 日志流会一直挂着。2026-10-24 起把异常转成显式失败收尾：
            # 未到终态的项全部标 ABORTED，PLAN_DONE 照发，界面能看到原因。
            self._log(
                EventType.LOG,
                None,
                f"引擎内部错误，本轮强制收尾：{e.__class__.__name__}: {e}",
            )
            self._mark_remaining(TaskState.ABORTED)
            self._emit(
                Event(
                    type=EventType.PLAN_DONE,
                    message=f"计划异常终止：成功 {len(self.plan.won)} / 共 {len(self.plan.items)}",
                )
            )
            return self.plan
        finally:
            # 无论正常结束还是异常退出，都要让上层知道「这一轮完了」
            self._finished.set()

    def _run_inner(self) -> Plan:
        t0 = time.monotonic()
        self._t0 = t0
        self._log(EventType.PLAN_START, None, f"开始执行计划：{len(self.plan.items)} 项")

        # 统一 init。⚠️ **必须 force=True**（P0）：
        # `client.init()` 带快照缓存，不带 force 时第二次起**一个请求都不发**，
        # 直接把上午那份上下文原样返回 —— 那正是「上午建会话 → 下午一键抢课
        # 100% 全灭」的根因。这里宁可多花 2 个请求，也要拿到当下这一刻的上下文。
        try:
            # ⭐ 计划开始这次也带上「清单命中的 Tab」，与预热相同口径：
            #    否则一上来先白备第一个 Tab，等预热再切过去，白花一次 Display 加载。
            self._grab_context(
                force=True,
                reason="计划开始",
                prefer_kklxdm=self._prewarm_prefer(self.plan.sorted_items()),
            )
        except XKError as e:
            self._handle_fatal(e)
            return self.plan
        self._log(
            EventType.LOG,
            None,
            f"上下文就绪：选课{'已开放' if self.client.is_open else '未开放'}"
            f"（{len(getattr(self.client, 'tabs', []) or [])} 个课程类别，"
            f"抓取于 {self._age_text()}）",
        )

        if self.plan.start_at:
            self._run_scheduled(t0)
        else:
            self._run_immediate(t0)

        elapsed = int((time.monotonic() - t0) * 1000)
        self._emit(
            Event(
                type=EventType.PLAN_DONE,
                message=f"计划结束：成功 {len(self.plan.won)} / 共 {len(self.plan.items)}",
                elapsed_ms=elapsed,
            )
        )
        return self.plan

    # -- 上下文新鲜度（P0）--------------------------------------------------

    def _store_age(self) -> float | None:
        """当前客户端「上次真实抓取上下文」距现在多少秒；不支持则该字段为 None。"""
        try:
            return self.client.store_age_s
        except Exception:
            return None

    def _age_text(self) -> str:
        age = self._store_age()
        if age is None:
            return "未知"
        return f"{age:.0f} 秒前" if age >= 1 else "刚刚"

    @staticmethod
    def _client_suspect(cli) -> bool:
        """这个客户端手里的上下文是否可疑（未开放 / 超龄）。详见 `_context_suspect`。"""
        try:
            if not cli.is_open:
                return True
            age = cli.store_age_s
        except Exception:
            # 测试替身没有这两个属性 → 不下判断，当作「不可疑」。
            # 把「不知道」当成「可疑」会让每轮都白抓一遍上下文。
            return False
        return age is not None and age > CONTEXT_MAX_AGE_S

    def _context_suspect(self) -> bool:
        """手里的上下文「可能已经不新鲜」—— 值得重新抓一遍。

        判据两条，任一成立即算可疑：
          · `not is_open`：教务处于未开放期（或本地闸门还没放开）。此时手里的
            do_jxb_id 是上一阶段拿到的，多半已经不被受理；
          · 岁龄 > `CONTEXT_MAX_AGE_S`：上下文抓得太久，轮次/令牌都可能过期。

        ⚠️ **岁龄未知（None）不算可疑**。None 只出现在「客户端不支持该字段」或
        「从没抓过上下文」两种情形：前者（测试替身）不该被强行重抓，后者
        `init()` 本来就会真抓一次。
        """
        return self._client_suspect(self.client)

    def _grab_context(
        self,
        *,
        reason: str = "",
        force: bool = False,
        prefer_kklxdm: str | None = None,
        quiet: bool = False,
    ) -> bool:
        """把选课上下文刷成「当下这一刻的」。返回 True 表示确实重抓了。

        `force=False` 时只在**上下文可疑**时才真抓（未开放 / 超龄），
        所以正常开放、刚抓过的情况下调用它是零请求的 —— 可以放心地每轮都调。

        `prefer_kklxdm`：透传给 `init()`，让步骤 2 直接热备命中的 Tab。
        只在预热相用；其它调用方传空 = 沿用旧行为。客户端不支持该能力
        （如测试里的假客户端）时自动降级，不会 TypeError。

        只把 `SESSION_EXPIRED` 上抛：登录态没了是**不可自愈**的，必须让上层
        立刻停下来提示重新登录；其它错误（网络抖动、临时的加密串错误）在预热相
        下一轮再试就是了，没必要整轮判死。

        `quiet=True`：不推「重抓选课上下文」的日志。蹲课每 1.3 秒探一次开放时，
        每次成功/失败都记一条会把日志刷屏，改由调用方只在「转入/转出等待」时记。
        """
        if not force and not self._context_suspect():
            return False

        try:
            if prefer_kklxdm and getattr(self.client, "supports_prefer_tab", False):
                self.client.init(force=True, prefer_kklxdm=prefer_kklxdm)
            else:
                self.client.init(force=True)
        except XKError as e:
            if e.kind is FailureKind.SESSION_EXPIRED:
                raise
            if not quiet:
                self._log(
                    EventType.LOG,
                    None,
                    f"重抓选课上下文失败（{e.kind.value}）：{e} —— 沿用现有上下文",
                )
            return False

        if not quiet:
            self._log(
                EventType.LOG,
                None,
                f"重抓选课上下文（{reason or '超龄'}）："
                f"选课{'已开放' if self.client.is_open else '未开放'}，"
                f"{len(getattr(self.client, 'tabs', []) or [])} 个课程类别",
            )
        return True

    # -- 模式 1：立即执行（原行为，逐项 解析→预检→提交）----------------------

    def _run_immediate(self, t0: float) -> None:
        self._dispatch(self.plan.sorted_items())

    # -- 模式 2：定时开抢（预热相 → 倒计时 → 开火相）------------------------

    def _run_scheduled(self, t0: float) -> None:
        clock = self.client.clock
        plan = self.plan

        # 时钟没校准就先补采几次 —— 卡点全靠它，宁可在 T0 前多花 1 秒
        if not clock.synced:
            self._log(EventType.CLOCK, None, "时钟尚未校准，先主动采样…")
            try:
                self.client.sync_clock(4)
            except Exception as e:  # 采样失败不致命，退化为按本地挂钟推进
                logger.warning("主动时钟采样失败：%s", e)
        self._emit(
            Event(
                type=EventType.CLOCK,
                message=clock.describe(),
                extra=clock.as_dict(),
            )
        )
        if not clock.synced:
            self._log(
                EventType.LOG,
                None,
                "⚠️ 时钟未校准（服务器未回 Date 头？），只能按本地挂钟推进，"
                "误差可能达数秒",
            )

        lead = plan.fire_lead_s if plan.fire_lead_s is not None else clock.lead_seconds()
        target = plan.start_at - lead
        deadline = clock.monotonic_at(target)
        self._log(
            EventType.LOG,
            None,
            f"定时开抢：目标服务器时刻 {_fmt_server(target)}，"
            f"提前 {lead * 1000:.0f} ms 开火（校准不确定度决定的保守量）",
        )

        # --- 预热相 ---
        warm_start_mono = max(
            time.monotonic(), clock.monotonic_at(plan.start_at - plan.warmup_s)
        )
        self._emit(
            Event(
                type=EventType.PREWARM_START,
                message=f"进入预热：在 {_fmt_delta(deadline - time.monotonic())} 内解析全部教学班",
                extra={"deadline_monotonic": deadline},
            )
        )
        self._prewarm(warm_start_mono, deadline)
        if self._stop.is_set():
            self._mark_remaining(TaskState.ABORTED)
            return

        # --- 倒计时 ---
        self._wait_until(deadline)
        if self._stop.is_set():
            self._mark_remaining(TaskState.ABORTED)
            return

        # --- 开火相 ---
        self._emit(
            Event(
                type=EventType.FIRE,
                message=f"开火（服务器时刻 {_fmt_server(clock.server_now())}，"
                        f"已就绪 {len(plan.ready)}/{len(plan.items)} 项，"
                        f"派发方式 {'轮流发送' if plan.retry_mode == 'round_robin' else '串行'}）",
            )
        )
        self._dispatch(plan.sorted_items())

    def _prewarm(self, start_mono: float, deadline: float) -> None:
        """反复尝试解析 do_id，直到全部就绪或到点。

        采样间隔按 warmup_backoff 退避（首轮 warmup_interval_ms，封顶
        warmup_max_interval_ms）。开放前教学班查不到，密集轮询既无收益又招眼，
        退避后采样点自然向 T0 收拢。

        ⭐ **但最后 `PREWARM_TAIL_S` 秒改成固定 `PREWARM_TAIL_INTERVAL_S`**
        （2026-10-13 用户要求）：退避在 T0 附近不成立 —— 见那两个常量的说明。
        没有它的话，8 秒的封顶会让最后一次采样停在 T0−8 s，尾段一次都不探。

        ⭐ **每一轮都先把上下文刷成当下的**（P0）：这是「教务一恢复开放就能立刻
        用上真上下文」的唯一保证 —— 否则整段预热相都在拿上午那份上下文空转，
        到 T0 才第一次真问服务器，等于把 3 跳 ≈ 0.9 s 的刷新挂在开火后面。
        """
        plan = self.plan
        items = plan.sorted_items()
        interval = plan.warmup_interval_ms / 1000.0
        rounds = 0
        announced_closed = False

        while not self._stop.is_set():
            now = time.monotonic()
            if now >= deadline:
                break
            if now < start_mono:  # 还没到预热起点（warmup_s 比剩余时间还长）
                self._sleep_until(min(start_mono, deadline))
                continue

            rounds += 1

            # ① 上下文刷成当下的。教务一恢复开放，这一轮就拿到真上下文。
            #    ⭐ 只热备命中 Tab：把清单真正用到的 kklxdm 传下去，
            #    省掉「先切第一个 Tab、再切到目标 Tab」的那次白跑（~0.5s）。
            try:
                self._grab_context(
                    reason="预热", prefer_kklxdm=self._prewarm_prefer(items)
                )
            except XKError as e:
                self._handle_fatal(e)
                self._stop.set()
                return

            # ② 未开放期**不去查教学班**：查了也会被本地闸门挡下（零请求），
            #    只会刷一屏没有信息量的失败日志。安静等下一轮。
            if not self.client.is_open:
                if not announced_closed:
                    announced_closed = True
                    self._log(
                        EventType.LOG,
                        None,
                        "教务尚未开放选课，预热相转为「静候开放」：每轮重抓一次上下文，"
                        "一开放立刻解析教学班",
                    )
            else:
                if announced_closed:
                    announced_closed = False
                    self._log(EventType.LOG, None, "教务已开放选课，开始解析教学班")

                # 「待解析」= 没有令牌的；**手里的令牌可疑的也要重解析** ——
                # 清单可能是上午建的，那个 do_jxb_id 到下午已经躺了好几个小时。
                pending = [it for it in items if self._token_suspect(it)]
                if not pending:
                    self._emit(
                        Event(
                            type=EventType.PREWARM_READY,
                            message=f"预热完成：{len(items)} 项教学班全部就绪，静候到点",
                            extra={"rounds": rounds},
                        )
                    )
                    return

                # ⭐ 按 Tab 分组解析：切 Tab 串行（一组一次），组内并发查班。
                self._resolve_pending(pending, deadline)
                if self._stop.is_set():
                    return

                if all(it.do_id for it in items):
                    self._emit(
                        Event(
                            type=EventType.PREWARM_READY,
                            message=f"预热完成：{len(items)} 项教学班全部就绪，静候到点",
                            extra={"rounds": rounds},
                        )
                    )
                    return

            # 退避等待（可被 stop 打断），但不越过 deadline。
            #
            # ⭐ **临近开火改成固定节拍**（2026-10-13 用户要求「最后 3 秒固定 1 秒」）。
            #    为什么需要：退避是为了「离 T0 还远时少打扰教务」，但**越接近 T0 越需要密** ——
            #    教务常常就在开抢那一刻才开放，这时采样越稀，越容易「到点了还以为没开」。
            #    而封顶 8 秒意味着：若上一次采样落在 T0−8.2 s，下一觉会直接睡到 T0
            #    （`min(deadline, …)` 把它夹住了）→ **尾段一次都不探**。
            #    所以这里不只是「尾段改用 1 秒」，还要**保证不睡过尾段起点**（下面那个 min）。
            remain = deadline - time.monotonic()
            if remain <= 0:
                break
            if remain <= PREWARM_TAIL_S:
                wait = PREWARM_TAIL_INTERVAL_S
            else:
                # 最多睡到「尾段起点」，别一觉睡进尾段里 —— 否则上面那条分支根本没机会执行。
                wait = min(interval, remain - PREWARM_TAIL_S)
            if self._sleep_until(min(deadline, time.monotonic() + wait)):
                return  # 被 stop 打断
            interval = min(
                interval * plan.warmup_backoff,
                plan.warmup_max_interval_ms / 1000.0,
            )

        left = [it.label for it in items if not it.do_id]
        if left:
            self._log(
                EventType.LOG,
                None,
                f"预热结束，仍有 {len(left)} 项未取到教学班（{', '.join(left)}），"
                f"开火时再试一次",
            )

    # -- 预热期：只热备命中 Tab + 同 Tab 并发解析（2026-12-28）---------------

    def _prewarm_prefer(self, items: list["PlanItem"]) -> str | None:
        """预热期优先热备哪个 kklxdm：取「待解析项最多」的那个 Tab。

        目的：让 `init()` 的步骤 2 直接落在清单命中的 Tab 上，免掉
        「先切第一个 Tab、再切回目标 Tab」的 ~0.5s 浪费（2026-12-28 实测：
        清单只有 09 特殊课程，却白备了 01 主修）。同票取清单顺序靠前者，稳定可复现。
        """
        counter: Counter[str] = Counter()
        for it in items:
            if self._token_suspect(it) and it.kklxdm:
                counter[it.kklxdm] += 1
        if not counter:
            return None
        return counter.most_common(1)[0][0]

    def _resolve_pending(self, pending: list["PlanItem"], deadline: float) -> None:
        """解析一批待解析项：按 Tab 分组，每组只切一次 Tab，组内并发查班。

        为什么分组：`query_classes` 依赖当前 Tab 的 rwlx / xkly / xkkz_xh，
        切 Tab 会改写 `client.store` —— 必须串行。组内「同一 Tab」的查询
        不再触发切 Tab（`_ensure_tab` 命中当前 Tab 直接返回），是纯只读请求，
        因此可以安全地并发，把 N 次串行 RTT 压成约 1 次。
        """
        groups: dict[tuple[str, str], list[PlanItem]] = {}
        for it in pending:
            tab = self._tab_for(it)
            key = (tab.kklxdm, tab.xkkz_xh) if tab is not None else ("", "")
            groups.setdefault(key, []).append(it)

        for its in groups.values():
            if self._stop.is_set() or time.monotonic() >= deadline:
                return
            tab = self._tab_for(its[0])
            if tab is not None:
                try:
                    self.client._ensure_tab(tab)
                except XKError as e:
                    if e.kind is FailureKind.SESSION_EXPIRED:
                        self._handle_fatal(e)
                        self._stop.set()
                        return
                    for it in its:
                        self._log(EventType.LOG, it,
                                  f"预热未取到教学班（{e.kind.value}），稍后重试")
                    continue

            def _one(item: PlanItem, _tab=tab) -> None:
                if self._stop.is_set():
                    return
                try:
                    self._resolve_on_tab(item, _tab)
                except XKError as e:
                    if e.kind is FailureKind.SESSION_EXPIRED:
                        self._handle_fatal(e)
                        self._stop.set()
                        return
                    self._log(EventType.LOG, item,
                              f"预热未取到教学班（{e.kind.value}），稍后重试")
                else:
                    if item.do_id:
                        self._log(EventType.LOG, item, f"预热就绪：{item.label}")

            if len(its) == 1:
                _one(its[0])
            else:
                with ThreadPoolExecutor(
                    max_workers=min(4, len(its)), thread_name_prefix="xk-resolve"
                ) as ex:
                    list(ex.map(_one, its))

    def _resolve_on_tab(self, item: "PlanItem", tab) -> None:
        """在**已经切好的** Tab 上解析 do_id（本函数不切 Tab，可并发调用）。"""
        classes = self.client.query_classes(
            item.kch_id, tab=tab, cxbj=item.cxbj, fxbj=item.fxbj
        )
        picked, note = _pick_class(classes, want_jxb_id=item.jxb_id)
        if picked is None:
            return
        item.do_id = picked.do_id
        item.jxb_id = picked.jxb_id
        item.token_at = time.monotonic()
        item.jsxx = item.jsxx or picked.jsxx
        self._log(
            EventType.LOG,
            item,
            f"已解析教学班（{note}）：{picked.sksj or ''} {picked.jsxx or ''} "
            f"({picked.yxzrs}/{picked.jxbrl})",
        )

    def _wait_until(self, deadline: float) -> None:
        """等到单调钟 deadline。最后 SPIN_WINDOW_S 忙等，避免 sleep 粒度过冲。"""
        last_announced: int | None = None
        while not self._stop.is_set():
            remain = deadline - time.monotonic()
            if remain <= 0:
                break
            if remain <= SPIN_WINDOW_S:
                while time.monotonic() < deadline:
                    pass  # 忙等：这是唯一能把精度压到毫秒的办法
                return

            sec = int(remain)
            if sec != last_announced and (sec <= 10 or sec % 30 == 0):
                last_announced = sec
                self._emit(
                    Event(
                        type=EventType.COUNTDOWN,
                        message=f"距开火还有 {sec} 秒",
                        extra={"remain_s": round(remain, 1)},
                    )
                )
            # 留出忙等窗口，剩下的时间交给 sleep
            if remain > 1.0:
                self._sleep_until(min(deadline - SPIN_WINDOW_S, time.monotonic() + 1.0))
            else:
                self._sleep_until(deadline - SPIN_WINDOW_S)

    def _sleep_until(self, target: float) -> bool:
        """睡到单调钟 target。返回 True 表示被 stop 打断。"""
        remain = target - time.monotonic()
        return self._stop.wait(remain) if remain > 0 else False

    def _mark_remaining(self, state: TaskState) -> None:
        for it in self.plan.items:
            if it.state in (TaskState.PENDING, TaskState.RUNNING):
                it.state = state

    # -- 派发：把 tick 串起来 -------------------------------------------------
    #
    # ⭐ 这一段是 2026-10-01 改造的重点。原来 `_fire_item` 里那个
    #       while item.attempts < item.max_attempts and not self._stop.is_set():
    # 是「一项跑到死」的循环 —— 只要一发 submit 卡住（教务高峰期是常态），
    # 后面**所有**课都得干等它，而且没有任何时间预算能把这一项撬开（队头阻塞）。
    #
    # 现在拆成「tick 原语 + 派发策略」两层：
    #   · `_tick(item)`：推进这一项**最多发一个请求**，然后立刻交还控制权；
    #   · `_drive_serial` / `_drive_round_robin`：决定下一个 tick 给谁。
    #
    # 两种模式**共用同一批 tick 实现**，所以判定、日志、状态全部一致，
    # 差别只在「谁先发下一发」。因此换模式不会改变「什么算抢到、什么算失败」。

    def _dispatch(self, items: list[PlanItem]) -> None:
        """开火相 / 立即模式的统一入口：按 `plan.retry_mode` 选派发方式。"""
        mode = normalize_retry_mode(self.plan.retry_mode)
        if mode != self.plan.retry_mode:
            # 落盘 / API 里可能有旧值或别名，这里统一一次，并**如实说**改成了什么
            self._log(
                EventType.LOG,
                None,
                f"派发方式“{self.plan.retry_mode}”无法识别，按“{mode}”执行",
            )
            self.plan.retry_mode = mode
        if len(items) > 1:
            self._log(
                EventType.LOG,
                None,
                "派发方式：轮流发送（每项每回合发 1 个请求，不等上一发回来）"
                if mode == "round_robin"
                else "派发方式：串行（一项打到终态才轮到下一项）",
            )
        if mode == "round_robin":
            # ⭐ 蹲课（所有项 max_attempts <= 0）→ 打开全局节流：发完一门隔
            # interval_ms 再发下一门，而不是一轮内背靠背全发。用户明确要求
            # 「一节课发完隔 1s/0.8s 再发第二节课，而不是按批次来」。
            # 抢课 round_robin 保持原样（T0 火力摊开，刻意同时发）。
            if items and all(it.max_attempts <= 0 for it in items):
                self._global_interval_s = (items[0].interval_ms or 1000) / 1000.0
            self._drive_round_robin(items)
        else:
            self._drive_serial(items)

    def _drive_serial(self, items: list[PlanItem]) -> None:
        """串行：一项打到终态，才轮到下一项（旧的严格串行语义）。"""
        for item in items:
            if self._stop.is_set():
                break
            if self._over_round_deadline():
                self._log(EventType.LOG, item, "已达总时限，停止")
                break
            tk = self._tick_of(item)
            while not self._tick(item):
                # 这一项在等自己的退避间隔（或等教务开放）—— 串行模式下就老实等
                if not self._idle_until(self._tick_of(item).ready_at):
                    break
                if self._over_round_deadline():
                    break
            if not tk.finished:
                # 兜底：被 stop / 总时限打断在中间
                self._give_up(
                    item,
                    tk,
                    "用户中止" if self._stop.is_set() else "已达总时限，停止",
                )
            if self.plan.stop_on_first_win and item.state is TaskState.WON:
                self._log(EventType.LOG, None, "已抢到目标，按策略停止剩余项")
                break
        if self._stop.is_set():
            self._mark_remaining(TaskState.ABORTED)

    def _drive_round_robin(self, items: list[PlanItem]) -> None:
        """轮流发送：每回合给每一项发**最多一个请求**，谁都不等谁。

        ⭐ 这就是「队头阻塞」的解药：某项那一发卡住（教务高峰常态），本回合它反正
        已经交还控制权了，下一项立刻发自己的那一发。于是「每个课程申请都能在最短
        时间内先提交一遍」。

        ⚠️ 代价（如实说明，不藏着）：T0 那一刻不再是「只发一个请求而是连发 N 个」——
        火力被摊开了。所以两种模式各有用处：
          · 清单里只有一门势在必得 → `serial`：火力集中，命中即收工；
          · 清单里好几门都想抢、怕被一发卡住 → `round_robin`：先普遍占一遍位。

        ⭐ 蹲课（`_global_interval_s > 0`）走**节流轮转**：发完一门隔 interval_ms
        再发下一门（用户「发一门隔 1s/0.8s 再发下一门，不是按批次」），而不是一轮
        内背靠背全发。用轮转指针保证 A→B→C→A 的公平顺序，而不是排前面的项独占。
        """
        alive = [it for it in items if it.state in (TaskState.PENDING, TaskState.RUNNING)]
        if self._global_interval_s:
            self._drive_throttled(alive)
            return
        rounds = 0
        while alive and not self._stop.is_set():
            if self._over_round_deadline():
                for it in alive:
                    self._give_up(it, self._tick_of(it), "已达总时限，停止")
                break
            rounds += 1
            progressed = False
            for item in list(alive):
                if self._stop.is_set():
                    # 一回合连发 N 发的路径必须逐发检查：上一发撞出「整轮停」
                    # （会话失效，2026-10-24 起 _tick_* 会置 _stop）时，同一回合里
                    # 排在后面的项不许再发 —— 否则死会话还要白吃 N-1 个请求。
                    break
                tk = self._tick_of(item)
                if tk.finished or item.state not in (TaskState.PENDING, TaskState.RUNNING):
                    alive.remove(item)      # 已被互斥跳过 / 已在别处判死
                    continue
                if time.monotonic() < tk.ready_at:
                    continue                # 还在自己的退避里 → 先让别人发，不阻塞
                progressed = True
                if self._tick(item):
                    alive.remove(item)
                    if self.plan.stop_on_first_win and item.state is TaskState.WON:
                        self._log(EventType.LOG, None, "已抢到目标，按策略停止剩余项")
                        return
            if not alive or self._stop.is_set():
                break
            if not progressed:
                # 全体都在退避：睡到最早那个之前（此刻没有任何请求在飞，不会误事）
                nxt = min(self._tick_of(it).ready_at for it in alive)
                if not self._idle_until(nxt):
                    break
        if self._stop.is_set():
            self._mark_remaining(TaskState.ABORTED)

    def _drive_throttled(self, alive: list[PlanItem]) -> None:
        """蹲课专用：**全局节流**的轮流发送。

        发一门课的请求后，隔 `interval_ms` 再发下一门课（不管是不是同一门）。
        用轮转指针保证公平：A→B→C→A→B→C，谁都不独占。

        与抢课 round_robin 的区别：抢课要「T0 火力摊开、一轮内背靠背全发」；
        蹲课是小时级长任务，密集连发只会吃「选课频率过高」限流，还让日志糊成
        一坨（同一秒多条）。所以这里**每一发之间都严格隔 interval_ms**。
        """
        idx = 0  # 轮转指针：下一发优先看 alive[idx]
        while alive and not self._stop.is_set():
            if self._over_round_deadline():
                for it in alive:
                    self._give_up(it, self._tick_of(it), "已达总时限，停止")
                break
            # 清理已到终态的项（互斥跳过 / 判死），避免它们一直占着轮转位
            alive = [it for it in alive
                     if not self._tick_of(it).finished
                     and it.state in (TaskState.PENDING, TaskState.RUNNING)]
            if not alive:
                break
            n = len(alive)
            idx %= n
            now = time.monotonic()
            chosen = None
            # 从 idx 起轮转一圈，找第一个「自己的退避已到、且全局节流也到」的项
            for step in range(n):
                item = alive[(idx + step) % n]
                tk = self._tick_of(item)
                if now < tk.ready_at:
                    continue
                if now < self._global_ready_at:
                    continue
                chosen = (item, (idx + step) % n)
                break
            if chosen is None:
                # 这一圈没有能发的：睡到最近的「退避结束」或「全局节流结束」
                targets = [self._tick_of(it).ready_at for it in alive]
                targets.append(self._global_ready_at)
                if not self._idle_until(min(targets)):
                    break
                continue
            item, pos = chosen
            if self._tick(item):
                # 这一项到终态了 → 从 alive 摘掉，指针回拨到它原来的位置
                alive.remove(item)
                idx = pos % len(alive) if alive else 0
            else:
                idx = (pos + 1) % n
            # ⭐ 这一发打出去了，下一发（不管哪门）都要再隔 interval_ms
            self._global_ready_at = time.monotonic() + self._global_interval_s
        if self._stop.is_set():
            self._mark_remaining(TaskState.ABORTED)

    def _idle_until(self, target: float) -> bool:
        """分段睡到单调钟 target。返回 False = 被打断（停止 / 已达总时限）。

        ⚠️ 为什么要分段而不是一把 `_stop.wait(remain)`：总时限必须在**等待期间**
        也能生效。旧代码只在「项与项之间」检查总时限，于是一发卡住的请求能把
        `global_deadline_s` 拖穿（实测：两项清单最坏十几分钟）。
        """
        while True:
            if self._stop.is_set():
                return False
            now = time.monotonic()
            remain = target - now
            if remain <= 0:
                return True
            if self.plan.global_deadline_s:
                left = self.plan.global_deadline_s - (now - self._t0)
                if left <= 0:
                    return False
                remain = min(remain, left)
            if self._stop.wait(remain):
                return False

    # -- tick：一项一次，最多一个请求 -----------------------------------------

    def _tick_of(self, item: PlanItem) -> _Tick:
        """取（必要时建）这一项的分步进度。"""
        tk = self._ticks.get(id(item))
        if tk is None:
            tk = self._ticks[id(item)] = _Tick(started_at=time.monotonic())
        return tk

    def _over_round_deadline(self) -> bool:
        d = self.plan.global_deadline_s
        return bool(d) and self._t0 > 0 and (time.monotonic() - self._t0) > d

    def _tick(self, item: PlanItem) -> bool:
        """推进一项。返回 True = 这一项已到终态（抢到 / 失败 / 跳过 / 中止）。

        **保证：一次调用最多发一个请求**（唯一的例外是「教务未开放」那条路要重抓
        上下文，一次 Index+Display ≈ 2 个请求 —— 它本身就是「读一遍最新状态」，
        拆成两半反而会拿半个上下文去发请求）。这条保证是轮流发送能成立的前提：
        每一项每回合只占一个 RTT，卡住也只会卡一个 RTT。
        """
        tk = self._tick_of(item)
        if tk.finished:
            return True
        if item.state not in (TaskState.PENDING, TaskState.RUNNING):
            # 已经被「互斥跳过」（同时间段别的课先抢到了）/ 已在别处判死 ——
            # 一项请求都不发，这才是省服务端配额的地方
            tk.finished = True
            return True

        now = time.monotonic()
        if now < tk.ready_at:
            return False

        # 单项时间预算（0 = 不限）。防的是「一项在卡顿里反复超时，把整轮时间吃光」：
        # max_attempts 只数次数，不数时间，而卡顿时一次尝试最坏 6 s
        # （TIMEOUT_CRITICAL 的 2 + 4），跑满上限就是好几分钟。
        if item.budget_s and (now - tk.started_at) > item.budget_s:
            self._give_up(item, tk, f"单项时限 {item.budget_s:g} 秒内未抢到")
            return True
        # 整轮总时限：在 tick 内部也查（不再是「项与项之间」才查）
        if self._over_round_deadline():
            self._give_up(item, tk, "已达总时限，停止")
            return True

        # 🔴 蹲课（按时间不按次数）专属：**每一发之前先探「选课是否已开放」**。
#   未开放时提交只会被本地闸门挡下、再按 120 秒耐心判死 —— 那是抢课口径；
        #   蹲课是小时级守候，应当一直按 1.3 秒节拍探到开放为止（2026-12-29 用户要求）。
        #   探开放 = 重抓一次上下文（Index+Display），与抢课预热同一套判据 `is_open`。
        if item.max_attempts <= 0 and not getattr(self.client, "is_open", True):
            if not tk.wait_open_logged:
                self._log(
                    EventType.LOG,
                    item,
                    f"教务尚未开放选课：蹲课先每 {WAIT_OPEN_PROBE_S:g} 秒探测一次，开放后自动开始",
                )
                tk.wait_open_logged = True
            # 全局共用一个探测节拍：多门蹲课同处未开放期时，每 1.3 秒只 init 一次。
            now_probe = time.monotonic()
            if now_probe - self._last_wait_probe >= WAIT_OPEN_PROBE_S:
                self._last_wait_probe = now_probe
                try:
                    self._grab_context(force=True, reason="蹲课探测开放", quiet=True)
                except XKError as e:
                    self._handle_fatal(e)
                    if e.kind is FailureKind.SESSION_EXPIRED:
                        self._stop.set()
                    item.state = TaskState.ABORTED
                    return True
            if not self.client.is_open:
                tk.ready_at = max(
                    time.monotonic(), self._last_wait_probe + WAIT_OPEN_PROBE_S
                )
                return False
            # 刚翻成「已开放」：清零旧账，回到解析→预检→提交流程
            tk.wait_open_logged = False
            tk.waited_closed = 0.0
            tk.phase = _Phase.RESOLVE
            tk.ready_at = 0.0
            self._log(EventType.LOG, item, "教务已开放选课，蹲课转入正常循环")
            # 上下文刚翻绿，手里的 do_jxb_id 是上一阶段（可能几小时前）的，必须换成
            # 当下这一刻的新令牌 —— 按 jxb_id 回绑同一个班，绝不擅自改用户选的班。
            if item.do_id:
                try:
                    self._refresh_do_id(item)
                except XKError as e:
                    self._log(
                        EventType.LOG,
                        item,
                        f"开放后刷新令牌失败：{e} —— 交给正常重试",
                    )

        item.state = TaskState.RUNNING
        while True:
            phase = tk.phase
            if phase is _Phase.RESOLVE:
                r = self._tick_resolve(item, tk)
            elif phase is _Phase.PRECHECK:
                r = self._tick_precheck(item, tk)
            elif phase is _Phase.SUBMIT:
                r = self._tick_submit(item, tk)
            else:
                tk.finished = True
                return True

            if r is _FINISH:
                tk.finished = True
                return True
            if r is _NEXT:
                return False
            # _ADVANCE：这一相位零请求走完，立刻进入下一相位
            # ⚠️ 每个 _ADVANCE 都必须把 tk.phase 改成**新的**相位，
            #    否则这里会原地打转（曾经想过用 for 循环限制次数，但那是治标 ——
            #    真正的不变式是「_ADVANCE 必换相位」，写在这里当契约）。

    def _tick_resolve(self, item: PlanItem, tk: _Tick) -> int:
        """相位 1：补齐 do_id（预热没成功 / 立即模式下必走这条路）。

        单独相位 + 独立重试预算（`RESOLVE_TRIES_MAX`）：解析走 `query_classes`，
        同样会撞网络抖动，**不能**让它一次失败就判死（那会让「网络类可重试」
        在这条路径上完全失效），也不能让它吃掉 `item.attempts`（那是留给提交的
        额度）—— 理由沿自旧 `_ensure_do_id`（2026-10-01 起被本相位机取代，
        2026-10-24 删除，避免两处真相）。
        """
        if item.do_id:
            tk.phase = _Phase.PRECHECK
            return _ADVANCE

        tk.resolve_tries += 1
        try:
            self._resolve_do_id(item)
        except XKError as e:
            label = KIND_LABEL.get(e.kind, e.kind.value)
            if e.kind is FailureKind.SESSION_EXPIRED:
                # 登录态没了不可自愈 → 立刻停（上层会提示重新登录）。
                # ⚠️ 必须 `_stop.set()`：预热相撞会话失效就是整轮停（见 _prewarm），
                # 开火相原本却只中止当前项 —— 剩下的项会继续对着死会话逐个烧完
                # 尝试额度，每项再各推一条 NEED_LOGIN，除了刷屏什么也换不回来。
                # 2026-10-24 起与预热相对齐：当前项 ABORTED，剩余项由 drive 循环
                # 收尾（_mark_remaining），一个多余的请求都不再发。
                self._handle_fatal(e)
                self._stop.set()
                item.state = TaskState.ABORTED
                return _FINISH
            if e.kind is FailureKind.NOT_OPEN:
                # 「提前点了开始」的**常态**，不是失败：带着空令牌进提交相位。
                # ⚠️ 安全性：NOT_OPEN 只可能在未开放时抛出，此刻 `is_open` 必为 False，
                # 所以下一相位里的 submit 会被本地闸门挡下（**零请求**），不会盲发。
                # 之后靠 `_tick_submit` 的 NOT_OPEN 分支每轮重抓上下文，教务一开放
                # 就会自己把教学班解析出来（空 do_id 必被判为「令牌可疑」）。
                self._log(
                    EventType.LOG,
                    item,
                    "教务尚未开放，先带着空令牌进提交循环等它开放"
                    "（开放后会自动解析教学班）",
                )
                tk.phase = _Phase.PRECHECK
                return _ADVANCE
            if not e.kind.retryable() or tk.resolve_tries >= RESOLVE_TRIES_MAX:
                if e.kind.retryable():
                    item.state = TaskState.SKIPPED
                    self._log(
                        EventType.GIVE_UP,
                        item,
                        f"试了 {tk.resolve_tries} 次仍未解析到教学班（{label}），"
                        f"放弃该项：{e}",
                        kind=e.kind,
                    )
                else:
                    self._handle_fatal(e)
                    item.state = TaskState.ABORTED
                return _FINISH
            self._log(
                EventType.LOG,
                item,
                f"解析教学班没成功（{label}，第 {tk.resolve_tries}/{RESOLVE_TRIES_MAX} 次），"
                f"稍后重试：{e}",
            )
            tk.ready_at = time.monotonic() + item.interval_ms / 1000.0
            return _NEXT

        if item.do_id:
            tk.phase = _Phase.PRECHECK
            return _ADVANCE
        if tk.resolve_tries >= RESOLVE_TRIES_MAX:
            item.state = TaskState.SKIPPED
            self._log(
                EventType.GIVE_UP,
                item,
                "未解析到可用教学班（可能已选满，或本轮该类别没有可选班级）",
                kind=FailureKind.NOT_OPEN,
            )
            return _FINISH
        self._log(
            EventType.LOG,
            item,
            f"这次没挑到可用教学班（第 {tk.resolve_tries}/{RESOLVE_TRIES_MAX} 次），稍后重试",
        )
        tk.ready_at = time.monotonic() + item.interval_ms / 1000.0
        return _NEXT

    def _tick_precheck(self, item: PlanItem, tk: _Tick) -> int:
        """相位 2：时间冲突预检（零副作用，铁律 #2/#7）。

        刻意留在开火相而不是预热相：预检判的是「与**已选**是否冲突」，而抢到第一门
        之后已选就变了，早早预检的结果会过期（自己造出来的冲突漏判）。
        """
        # ⚠️ do_id 为空时**不发预检**：预检 body 要带 jxb_ids，空令牌打过去只会
        # 换回一个「加密串错误」，白白吃掉开火瞬间的一个 RTT —— 而这一刻每一跳都值钱。
        # （旧写法这里会盲发一发、必然失败、再降级成直接提交，白烧一个请求。）
        if not item.precheck or not item.do_id:
            tk.phase = _Phase.SUBMIT
            return _ADVANCE

        try:
            ct = self.client.precheck_conflict(item.kch_id, item.do_id)
            if _conflict(ct):
                item.state = TaskState.SKIPPED
                self._log(
                    EventType.GIVE_UP, item, "时间冲突，跳过该项", kind=FailureKind.CONFLICT
                )
                return _FINISH
        except XKError as e:
            # 预检失败不致命，降级为直接提交
            self._log(EventType.LOG, item, f"预检失败，改为直接提交：{e}")
        tk.phase = _Phase.SUBMIT
        return _NEXT

    def _emit_attempt(self, item: PlanItem) -> None:
        """报一条「第 N 次尝试」——**只在真的会发出去时**才调。

        ⚠️ 单独抽出来是因为两种派发模式对「什么时候算一次尝试」判断不同
        （见 `_tick_submit` 里那段按模式分支），但**报的内容必须一模一样**，
        所以文案只有这一处。
        """
        self._emit(
            Event(
                type=EventType.ATTEMPT,
                item_key=self._key_of(item),
                message=(f"第 {item.attempts} 次尝试"
                         if item.max_attempts <= 0
                         else f"第 {item.attempts}/{item.max_attempts} 次尝试"),
                attempt=item.attempts,
            )
        )

    def _tick_submit(self, item: PlanItem, tk: _Tick) -> int:
        """相位 3：提交（写请求）。一次 tick 只发这一发。

        ---- 严格串行 / 轮流派发共同的前提 ----
        教务的 `do_jxb_id` 是**一次性令牌**：查一次教学班就重新下发一个、作废旧的。
        所以「刷新令牌」这个动作本身带着副作用（会当场废掉手里那个），
        绝不能和「用旧令牌打一发」并行（文件头有完整论证）。

        本相位遵守的纪律（两种派发模式下**完全一致**）：
          ① 先拿手里的令牌打一发（此刻没人和它抢令牌）；
          ② 只有这一发被打回来（且属于「请求被拒」语义）才去重查换新令牌；
          ③ 首发就成功时，一个刷新请求都不用发。

        ⭐ 响应与课程的配对：本方法是**同步调用** —— `submit()` 返回时就地判定，
        期间没有第二个在途请求，所以这个响应**一定**属于 `item`（就是正在 tick 的这一项）。
        轮流派发靠的是「tick 之间让出控制权」，不是「多个请求并行」，因此不会出现
        「响应回来了不知道是哪门课的」这种错配。
        """
        # 🔴 **闸门顺序按派发方式分开**（2026-10-13 用户拍板）。
        #
        #   serial（串行）—— **旧方案原样保留**：次数闸在前，未开放的每一轮也照样
        #     吃一次额度。它是「按项各等」的场景，靠额度收口更踏实
        #     （31 次 × 1 s = 31 s > 30 s 耐心，所以耐心先到期，判死原因不会说反）。
        #     ⚠️ 这条不等式是**脆的**：它同时被 `plan::MAX_ATTEMPTS`、
        #        `NOT_OPEN_RETRY_WAIT_S`、`SERIAL_NOT_OPEN_GRACE_S` 三个数决定，
        #        动任何一个都要重新核算（2026-10-13 节拍 2→1 秒就是这么把上限顶到 31 的）。
        #
        #   round_robin（轮流）—— **闸门在前**：「教务未开放」时 `submit()` 是被
        #     **本地闸门**挡下的，一个请求都没发；没发出去的请求不该消耗
#     `max_attempts`（那道闸管的是**真打出去的写请求**）。于是 120 秒耐心
        #     是唯一的收口判据，不会被 `max_attempts` 静默截短。
        #     ⚠️ 不这么写就会重演那个坑：按额度收口且报「达尝试上限未成功」——
        #     把「教务还没开」说成了「次数用完了」。
        #
        #   两种判据都**完全同源**于 `client.is_open`（真实客户端里就是个 dict 取值）。
        serial_mode = normalize_retry_mode(self.plan.retry_mode) == RETRY_SERIAL
        gate_open = self.client.is_open

        # 🔴 **空令牌 + 闸门已开 = 上一轮补解析失败 → 退回解析相位，绝不盲发。**
        #
        # 不变式：进入提交相位时 `do_id` 为空 ⇒ `is_open` 必为 False ⇒ 下一句 `submit()`
        # 会被本地闸门挡下（**零请求**）。这正是「未开放时带着空令牌进提交循环」
        # （`_tick_resolve` 的 NOT_OPEN 分支）得以成立的前提。
        #
        # 破坏路径（窄，但真实）：NOT_OPEN 分支重抓上下文把 `is_open` 翻成 True 时，
        # 会顺手 `_resolve_do_id` 补令牌 —— 可那一发**恰好网络抖动失败**（只记一句
        # 「重解析教学班失败」）的话，`do_id` 仍是空的，下一轮就会带着空令牌发出
        # `submit()`：白吃一次额度、必然被教务拒，也违反「绝不盲发空 do_id」。
        #
        # 修法 = 退回解析相位。`_ADVANCE` 零请求、不吃额度；`_tick_resolve` 自带
        # `RESOLVE_TRIES_MAX` 预算，解析不到会自己判死，不会原地打转。
        if not item.do_id and gate_open:
            tk.phase = _Phase.RESOLVE
            return _ADVANCE

        # max_attempts <= 0 表示「不限次数」（蹲课按时间不按次数），跳过次数闸。
        if serial_mode:
            # 旧方案：次数闸只看额度，不看闸门
            if item.max_attempts > 0 and item.attempts >= item.max_attempts:
                self._give_up(item, tk, "达尝试上限未成功")
                return _FINISH
            item.attempts += 1
            self._emit_attempt(item)
        else:
            if item.max_attempts > 0 and gate_open and item.attempts >= item.max_attempts:
                self._give_up(item, tk, "达尝试上限未成功")
                return _FINISH
            if gate_open:
                # 只有**真会发出去**的提交才计一次、才报「第 N 次尝试」——
                # 否则未开放期间每 2 秒会重复刷一条「第 1/31 次尝试」，看着像卡了。
                item.attempts += 1
                self._emit_attempt(item)

        t_attempt = time.monotonic()
        try:
            # ⚠️ 闸门关着也照常调用、不在这里短路：让「未开放」这件事**仍然只出自
            #    `submit()` 这一个入口**（本地闸门全项目只有那一处实现），
            #    调用方计数与日志口径都不变。
            res = self.client.submit(item.kch_id, item.do_id, kcmc=item.kcmc)
        except XKError as e:
            res = {"success": False, "flag": "", "msg": str(e), "kind": e.kind}

        cost = int((time.monotonic() - t_attempt) * 1000)
        item.last_kind = res.get("kind")
        item.last_msg = res.get("msg", "")
        # 铁律 #10：满员时把服务端下发的真实人数写进消息，解释「为什么没抢到」。
        # ⚠️ 2026-10-01 起满员是**终态失败、只发这一发** —— 这条消息就是面板上
        # 用户能看到的**唯一**解释，所以更要写全（人数 + 本轮已选），不能只留原文。
        fi = res.get("full_info")
        if fi:
            item.last_msg = (
                f"教学班已满（已选 {fi['yxzrs']} 人"
                + (f"，本轮已选 {fi['blyxrs']}" if fi.get("blyxrs") else "")
                + "）"
            )

        if res.get("success"):
            return self._win(item, tk, cost)

        kind = res.get("kind")
        # `source` 是本轮 P0 新增的判据：`local_gate` = 请求根本没发（我们自己的闸门），
        # `server_body` = 请求已发出、教务在响应里明确回了「未开放」。
        # 两者都叫 NOT_OPEN，但处置与日志完全不同 —— 见下面的分支。
        source = str(res.get("source") or "")

        # ⭐⭐ 「该教学班已选中」（flag="6"）—— 这是**成功**，不是失败。
        #
        # 为什么必须单独拦下：`TIMEOUT_CRITICAL` 把提交超时压到 2+4 秒之后，
        # 「请求其实成功了、只是响应没及时回来」的概率明显上升。此时重试同一发，
        # 教务发现这个班已在名下，回的就是 6。
        # 旧代码把它归 ALREADY_TAKEN（不可重试）→ 判 FAILED → 界面对用户说「失败」，
        # 而课其实已经选上了 —— 撒谎，而且用户会去重复操作。
        #
        # 与「只能选一个教学班」（ALREADY_TAKEN）**必须分开**：后者说的是这门课
        # 已经有**别的**班了，本项并没有达成目标。两者只差一个字，结论正好相反。
        # 官方前端 `zzxkYzbChoosedZy.js:1367` 对 flag=6 的处理也是一句
        # 「该教学班已选中，刷新页面可见！」—— 根本不当作错误。
        if kind is FailureKind.ALREADY_IN_CLASS:
            # 把「凭什么判定抢到」写进 last_msg —— 界面与日志都读它。
            # ⚠️ 不能把这一句只放在事件消息里：last_msg 是**面板上显示的那一句**，
            # 只写原文（"0,J1,46,"）等于什么都没解释（铁律 #10）。
            item.last_msg = (
                f"教务回复「该教学班已选中」（flag=6）：该班已在你名下"
                + (f"（原文 {item.last_msg}）" if item.last_msg else "")
            )
            return self._win(item, tk, cost, note="教务确认该教学班已在你名下")

        # ⚠️ NOT_OPEN 单独一条路（P0 的最后一环）：由 `source` 分两种。
        #   · local_gate：本地闸门挡下，submit 一个请求都没发，只说明「手里的
        #     上下文还认为没开放」→ 必须重抓上下文再试；
        #   · server_body：请求已发出、教务明确回未开放 → 浏览页上下文本身没错，
        #     不必每轮重抓，保持节拍探测即可；并且这种业务态驳回不烧 max_attempts。
        # 两者都不能像其它不可重试错误那样直接判死：判死就等于把
        # 「卡在开放瞬间」这种情况整项丢掉。
        #
        # ⭐ 这就是「未开放」唯一的正解：**重新读一遍上下文**，而不是硬打一发赌它受理。
        #
        # 耐心按**时间**算，**值按派发模式取**（`not_open_grace_for_mode`）：
#   串行 37.5 秒（= 31×1.2 上限 + 余量，与「次数闸在前」配套）/ 轮流 120 秒。
        # ⭐ 轮流模式下它是「未开放」**唯一**的收口判据 —— `max_attempts` 不参与
        #    （local_gate 零请求 / server_body 业务态驳回都不吃额度，见下面分支）。
        #    串行模式下次数闸仍在前，但因为 31 × 1 s = 31 s > 30 s，耐心照样先到期。
        #
        # ⚠️ **判死用的是「上一轮刚抓的那份」上下文，年龄 ≤ `NOT_OPEN_RETRY_WAIT_S`**：
        #    判死这一轮不再重抓（下面 `>= grace` 的分支在前），所以「最后一次重抓」与
        #    「判死」之间还隔着一个节拍 —— 教务若恰好落在那一秒里开放，这一项会被漏掉。
        #    窗口 = 1 秒，是刻意接受的代价：要归零就得让判死那轮再抓一次
        #    （每项多 1 个 GET，还白送 1 秒耐心），暂不做。
        #    历史教训：更早的写法按**次数**判死，最后一次重抓可能离判死很远，
        #    实测「提前 8.3 秒点、教务第 9 秒开」会被整项丢掉 ——
        #    所以口径必须是「按时间，且永远用最近一轮刚抓的那份」。
        if kind is FailureKind.NOT_OPEN:
            grace = not_open_grace_for_mode(self.plan.retry_mode)
            wait_s = not_open_wait_for_mode(self.plan.retry_mode)
            # 蹲课（max_attempts <= 0）：不做「耐心判死」，按 1.3 秒节拍一直探到开放。
            # 抢课仍按 30/120 秒耐心收口。
            is_wait = item.max_attempts <= 0
            if is_wait:
                wait_s = WAIT_OPEN_PROBE_S
            is_server_closed = source == "server_body"
            if not is_wait and tk.waited_closed >= grace:
                item.state = TaskState.FAILED
                who = "教务服务端" if is_server_closed else "教务"
                self._log(
                    EventType.GIVE_UP,
                    item,
                    f"等了 {tk.waited_closed:.0f} 秒（耐心上限 "
                    f"{grace:.0f} 秒）{who}仍未开放"
                    f"（重抓上下文 {tk.ctx_refreshes} 次），判定本项失败：{item.last_msg}",
                    kind=kind,
                )
                return _FINISH

            if is_server_closed:
                # 服务端明确回「未开放」：这一发**已经发出**，只是被业务驳回。
                #   ① 轮流模式下这种「业务态驳回」不该消耗 max_attempts
            #      （否则 30 次 × 1 秒会在 60 秒耐心之前先撞上限，把原因说错）；
                #   ② 浏览页上下文本来就是 open（iskxk=1），再 init 一遍也不会变，
                #      不必每轮重抓两跳，直接按节拍再探即可。
                if not serial_mode and item.attempts > 0:
                    item.attempts -= 1
                tk.waited_closed += wait_s
                tk.ready_at = time.monotonic() + wait_s
                if is_wait:
                    if not tk.wait_open_logged:
                        self._log(
                            EventType.LOG,
                            item,
                            f"教务服务端返回未开放：蹲课按 {WAIT_OPEN_PROBE_S:g} 秒节拍继续探测",
                        )
                        tk.wait_open_logged = True
                else:
                    self._log(
                        EventType.LOG,
                        item,
                        f"教务服务端返回未开放（请求已发出、被业务驳回），保持等待"
                        f"（还剩 {max(grace - tk.waited_closed, 0):.0f} 秒耐心）",
                    )
                return _NEXT

            tk.ctx_refreshes += 1
            if is_wait and not tk.wait_open_logged:
                # 蹲课：按 1.3 秒节拍重探，这条只记一次，避免每 1.3 秒刷屏
                self._log(
                    EventType.LOG,
                    item,
                    f"教务未开放：蹲课按 {WAIT_OPEN_PROBE_S:g} 秒节拍继续探测",
                )
                tk.wait_open_logged = True
            elif not is_wait:
                self._log(
                    EventType.LOG,
                    item,
                    f"提交被本地闸门挡下（教务未开放），重抓上下文后重试"
                    f"（第 {tk.ctx_refreshes} 次，还剩 "
                    f"{max(grace - tk.waited_closed, 0):.0f} 秒耐心）",
                )
            was_open = self.client.is_open
            # ⚠️ 手里这个上下文必须由**本线程自己**刷：闸门看的是
            # `self.client.is_open`，其它任何客户端刷出「已开放」都不等于我们这边开了。
            try:
                self._grab_context(
                    force=True, reason="提交被本地闸门挡下", quiet=is_wait
                )
            except XKError as e:
                # 与 _tick_resolve 的 SESSION_EXPIRED 分支同口径（2026-10-24）：
                # 会话失效不可自愈，整轮停而不是让剩余项对着死会话烧额度。
                self._handle_fatal(e)
                if e.kind is FailureKind.SESSION_EXPIRED:
                    self._stop.set()
                item.state = TaskState.ABORTED
                return _FINISH
            if self.client.is_open and not was_open:
                # 刚刚才翻成「已开放」→ 开放前攒的那些等待都是旧账，一笔勾销
                tk.waited_closed = 0.0
                tk.wait_open_logged = False
                self._log(
                    EventType.LOG,
                    item,
                    "教务已开放，耐心计时清零，转入正常抢课循环",
                )
            # ⚠️ 上下文刚由「未开放」翻成「已开放」时，手里那个令牌是上一阶段
            # 拿的（很可能就是上午的），必须顺手重解析一次 —— 否则下一发拿着
            # 旧令牌打过去，白白多烧一个来回才发现要刷新。
            if self.client.is_open and self._token_suspect(item):
                try:
                    self._resolve_do_id(item)
                except XKError as e:
                    self._log(EventType.LOG, item, f"重解析教学班失败：{e}")
            tk.waited_closed += wait_s
            tk.ready_at = time.monotonic() + wait_s
            return _NEXT

        # ⭐ 蹲课（max_attempts <= 0）下，满员**可重试**：蹲的恰恰就是「有人退课」
        #   腾出来的名额，所以 FULL 不是终态，而是「继续等下一发」。
        #   ⚠️ 与抢课（max_attempts > 0）严格区分：抢课里 FULL 是终态失败（名额不会
        #   在 800ms 内自己冒出来，重试白烧配额）；蹲课是按时间框定的长任务，
        #   满员正是它要持续试探的状态，必须走退避重试直到有人退课或到点。
        #   判据用 `item.max_attempts <= 0`：这是「蹲课按时间不按次数」的既有信号，
        #   与次数闸（上面第 1042 行）用同一个判据，不会引入第二个口径。
        if kind is FailureKind.FULL and item.max_attempts <= 0:
            self._emit(
                Event(
                    type=EventType.RETRY_WAIT,
                    item_key=self._key_of(item),
                    message=(item.last_msg or "教学班已满") + "，继续蹲退课名额",
                    attempt=item.attempts,
                    kind=kind,
                    elapsed_ms=cost,
                )
            )
            tk.ready_at = time.monotonic() + self._backoff_s(item, tk, kind)
            return _NEXT

        if kind is not None and not kind.retryable():
            item.state = TaskState.FAILED
            self._log(EventType.GIVE_UP, item, f"不可重试：{item.last_msg}", kind=kind)
            return _FINISH

        # 铁律 #5：连续「请求被拒」到阈值 → 重查刷新令牌
        #
        # 「教务正常回了话」的失败（冲突 / 频率过高）**不算数**（令牌没问题），
        # 所以先把 streak 清零，避免「拒了几十次 → 忽然去重查」这种无意义动作。
        # ⚠️ 满员走不到这里（终态失败已在上面 return）；别以为这里还替它清 streak。
        if kind in _TOKEN_STALE_KINDS:
            tk.stale_streak += 1
        else:
            tk.stale_streak = 0

        # 连续到阈值 → 同步重查教学班、换一个新令牌（铁律 #5）。
        # ⚠️ 这一步是**串行**的：它会产生新令牌、作废手里那个旧的，
        # 所以只能在「刚才那一发已经打出去了、并且被打回来了」之后做。
        if tk.stale_streak >= REFRESH_AFTER_STALE and tk.refreshes < MAX_TOKEN_REFRESH:
            streak = tk.stale_streak
            tk.refreshes += 1
            tk.stale_streak = 0
            self._log(
                EventType.LOG,
                item,
                f"连续 {streak} 次请求被拒（{item.last_msg or kind}），刷新令牌"
                f"（第 {tk.refreshes}/{MAX_TOKEN_REFRESH} 次）",
            )
            if not self._refresh_do_id(item):
                item.state = TaskState.FAILED
                self._log(
                    EventType.GIVE_UP,
                    item,
                    f"令牌刷新失败且无法重新解析教学班：{item.last_msg}",
                    kind=kind,
                )
                return _FINISH

        self._emit(
            Event(
                type=EventType.RETRY_WAIT,
                item_key=self._key_of(item),
                message=item.last_msg or "未成功，准备重试",
                attempt=item.attempts,
                kind=kind,
                elapsed_ms=cost,
            )
        )
        tk.ready_at = time.monotonic() + self._backoff_s(item, tk, kind)
        return _NEXT

    @staticmethod
    def _backoff_s(item: PlanItem, tk: _Tick, kind) -> float:
        """两次提交之间的等待（秒）。

        · 网络类（NETWORK）：阶梯退避 1× → 2× → 4× → 8× 封顶。
          理由见 `NETWORK_BACKOFF_MAX_S`：它表示「这次没问到」，而没问到的常见原因是
          教务正被挤爆 —— 此时密集重发只会火上浇油，还可能吃「选课频率过高」限流。
          这也是「轮流发送」不至于把教务打爆的安全带：N 项清单的自然节拍会被拉开。
        · 其它可重试失败（冲突 / 频率过高）：教务**正常回了话**，
          按用户设定的 `interval_ms` 走就行（不必刻意拉长）。
          满员不在此列 —— 它不重试，走不到这个函数。
        """
        base = item.interval_ms / 1000.0
        if kind is FailureKind.NETWORK:
            tk.net_streak += 1
            return min(base * (2 ** min(tk.net_streak - 1, 3)), NETWORK_BACKOFF_MAX_S)
        tk.net_streak = 0
        return base

    # -- 终态的收束 -----------------------------------------------------------

    def _win(self, item: PlanItem, tk: _Tick, cost_ms: int, *, note: str = "") -> int:
        """这一项抢到了（含「教务确认该班已在名下」这种情况）。"""
        item.state = TaskState.WON
        tk.finished = True
        if note:
            # 铁律 #10：日志要能解释「凭什么判定成抢到」——
            # 尤其是「提交超时后靠 flag=6 确认」这条路径，不写清楚就会像在瞎报成功。
            self._log(
                EventType.LOG,
                item,
                f"{note} —— 本项按「已抢到」处理，不再重发（避免重复占位）",
            )
        self._emit(
            Event(
                type=EventType.SUCCESS,
                item_key=self._key_of(item),
                message=(
                    f"选课成功（{note}）：{item.label}"
                    if note
                    else f"选课成功：{item.label}"
                ),
                attempt=item.attempts,
                elapsed_ms=cost_ms,
            )
        )
        self._skip_after_win(item)
        return _FINISH

    def _give_up(self, item: PlanItem, tk: _Tick, reason: str, *, kind=None) -> None:
        """把一项收成失败 / 中止。

        ⚠️ 「一次都没试过」的项**不标 FAILED**：那会说谎（它没失败，是根本没轮到）。
        保持 PENDING，只推一条日志说明为什么没轮到。
        """
        if tk.finished or item.state is TaskState.WON:
            return
        tk.finished = True
        if item.state in (TaskState.SKIPPED, TaskState.FAILED, TaskState.ABORTED):
            return
        if item.state is TaskState.PENDING and item.attempts == 0 and not self._stop.is_set():
            self._log(EventType.LOG, item, f"{reason}（本项尚未开始，保持待选）")
            return
        item.state = TaskState.ABORTED if self._stop.is_set() else TaskState.FAILED
        self._log(
            EventType.GIVE_UP,
            item,
            f"{reason}：{item.last_msg}" if item.last_msg else reason,
            kind=item.last_kind if kind is None else kind,
        )

    def _fire_item(self, item: PlanItem) -> None:
        """把**一项**一直推进到终态（旧接口）。

        内部已经换成 tick 状态机 —— 这里只是「只派发这一项」的串行模式，
        保留它是因为直接调它是最直观的「就抢这一门」用法。
        """
        self._drive_serial([item])

    # -- 辅助 ---------------------------------------------------------------

    @staticmethod
    def _is_wait_item(item: PlanItem) -> bool:
        """这一项是不是**蹲课**项（按时间不按次数）。

        判据 `max_attempts <= 0` 是全项目统一的既有信号，别另造一个：
          · `_dispatch` 用它打开蹲课的全局节流；
          · `_tick_submit` 用它跳过次数闸；
          · `_retry_delay` 用它让满员可重试（蹲的正是退课名额）。
        蹲课清单由 `POST /api/wait/plan` 强制把 `max_attempts` 设成 -1
        （`ui/app.py`），抢课清单则是 `max_attempts_for_mode()`（现为 31）。
        """
        try:
            return int(item.max_attempts) <= 0
        except (TypeError, ValueError):
            return False

    def _skip_after_win(self, winner: PlanItem) -> None:
        """抢到/蹲到一项后，把清单里**不该再发的**其他待选项跳过。

        ⭐ 两条规则（2026-10-13 用户拍板；此前只有规则 ②，规则 ① 是随
        「抢课清单也允许同课押多班」一起补上的）：

        ① **同课其余班 —— 抢课与蹲课都跳。**
           教务规定一门课只能选一个教学班。抢到（蹲到）一个班之后，同一门课
           的其他班再提交只会换回「只能选一个教学班」（`ALREADY_TAKEN`），
           纯属白烧配额。清单现在允许同课多班（各班名额分布不同，多押几个班
           = 多几个中签机会），所以这条必须由这里收口 —— 界面那边只管「能不能加」，
           「抢到一个就收手」只有执行期知道。
           判据用 `kch_id`（课程号），不是 `do_id`/`jxb_id`：教学班换了，
           课程还是同一门课，教务的这条限制是按**课程**算的。

        ② **时间真的互斥 —— 只有抢课跳。**
           口径 = `core.schedule.is_time_conflict`：星期 + 节次有交集 + **周次有交集**。
           周次必须一起看 —— `周二 3-5节{1-5周}` 与 `周二 3-5节{6-17周}` 永远不撞，
           抢到前者后把后者也跳过，等于白白放弃一门本来能上的课。
           真正互斥的两门课不可能同时上成，继续提交纯属白烧配额 —— 既可能触发
           「选课频率过高」的限流，也会挤占后续真正有机会的目标的提交窗口。
           ⚠️ **蹲课不跳**（2026-10-13 用户指定）：蹲课是小时级守候，
           不应该由程序替用户放弃任何一门 —— 即便已经蹲到一门同时段的课。
           （抢课是赌开抢那几秒，跳过互斥项是省配额；蹲课本来就在慢慢等，
           少发几发换不来任何东西，反而可能在用户改主意时已经错过窗口。）

        与界面标注同口径（`Plan.conflict_pairs`）。

        ⚠️ 判据必须是「**还没到终态**」（`pending` 或 `running`），**不能只看 `pending`**
        （2026-10-13 踩到的真坑）：轮流发送与蹲课的派发器会**先把每一项各推一个相位**
        （`_tick_precheck` 预检完 `return _NEXT`，把控制权交回去），于是
        「第一项抢到的那一刻，其余项早已是 `running`」—— 只看 `pending` 会一个都挑不出来，
        跳过规则**静默失效**（旧 `_skip_mutex` 就有这个隐患，只是抢课串行模式下被掩盖了）。
        已 WON / FAILED / SKIPPED / ABORTED 的项不动，当前 winner 自己也不动。
        """
        live = {
            id(o): o
            for o in self.plan.items
            if o is not winner
            and o.state in (TaskState.PENDING, TaskState.RUNNING)
        }
        losers: list[tuple[PlanItem, str]] = []
        picked: set[int] = set()

        # ① 同课其余班（抢课 / 蹲课都跳）
        for oid, o in live.items():
            if not o.kch_id or o.kch_id != winner.kch_id:
                continue
            losers.append((
                o,
                f"同一门课已经拿到另一个班（{winner.label}）—— 教务规定一门课"
                f"只能选一个教学班，本项不再提交",
            ))
            picked.add(oid)

        # ② 与 winner 时间真的互斥的其他课（只有抢课跳）
        if not self._is_wait_item(winner):
            for o in self.plan.conflicts_with(winner):
                if id(o) in live and id(o) not in picked:
                    losers.append((
                        o,
                        f"与「{winner.kcmc or winner.kch_id}」时间真的撞了，不再提交",
                    ))

        if not losers:
            return
        for o, reason in losers:
            o.state = TaskState.SKIPPED
            o.last_msg = reason
            # kind 分开给：同课那条是「一门课只能选一个教学班」（ALREADY_TAKEN），
            # 时间那条才是「时间冲突」（CONFLICT）。合并成一个会让界面的提示词撒谎。
            kind = (
                FailureKind.ALREADY_TAKEN
                if o.kch_id == winner.kch_id
                else FailureKind.CONFLICT
            )
            self._log(EventType.GIVE_UP, o, reason, kind=kind)
        self._log(
            EventType.LOG,
            None,
            f"拿到「{winner.label}」后跳过 {len(losers)} 项："
            + "、".join(o.kcmc or o.kch_id for o, _ in losers),
        )

    def _tab_for(self, item: "PlanItem"):
        """取 item 所属的 Tab：**下标优先**，kklxdm 只是兜底。

        `kklxdm` 会重复（我校两个「板块课」都是 06），只靠它永远命中第一个，
        加了大英一的课就会查到体育板块去。所以：

            tab_index >= 0  → tab_at(tab_index)  精确
            tab_index <  0  → find_tab(kklxdm)   兜底（可能命中同名 Tab 的第一个）

        下标越界也回退到 kklxdm —— 清单是跨会话恢复的（备份 JSON），
        教务这学期要是少了/多了个 Tab，下标会整体错位，此时宁可用 kklxdm 蒙一个，
        也不要直接返回 None 让整项抢不了。
        """
        if item.tab_index >= 0:
            tab = self.client.tab_at(item.tab_index)
            if tab is not None:
                return tab
            self._log(
                EventType.LOG,
                item,
                f"Tab 下标 {item.tab_index} 越界（本次会话只有 "
                f"{len(self.client.tabs)} 个板块），改按 kklxdm={item.kklxdm or '空'} 查找",
            )
        return self.client.find_tab(item.kklxdm) if item.kklxdm else None

    def _resolve_do_id(self, item: PlanItem) -> None:
        """给定 kch_id，取第一个未满的教学班作为 do_id。

        必须先按 item 的 Tab 切回对应板块 —— 每个 Tab 的 rwlx / xkly / bklx_id
        不同，且加密串不同，跨 Tab 查询会拿不到或拿错教学班。
        """
        tab = self._tab_for(item)
        self._resolve_on_tab(item, tab)

    def _refresh_do_id(self, item: PlanItem) -> bool:
        """重查教学班、给**同一个班**换上新令牌（铁律 #5），成功返回 True。

        为什么按 `jxb_id` 回绑、而不是重新挑一个班：
        `do_jxb_id` 每次都变，但 `jxb_id` 是稳定的。用户押的是那个班，
        重查只是为了让令牌变新 —— **不能顺手把目标换成别的班**，那等于
        擅自改了用户的选择。

        - 原班还在 → 换上它的新令牌，返回 True
        - 原班不见了（撤班/合并）→ 明确记日志，再按常规策略重新挑一个
        - 完全解析不到 → 返回 False，由调用方决定放弃

        ⚠️ 先刷上下文再重查（P0）：请求被拒的原因常常不是「令牌本身」，
        而是**上下文整个过期**（未开放期 / 跨轮次）。不先重抓的话，
        `query_classes` 会被本地闸门挡下（零请求、永远失败），
        看起来像「重查也没用」，实际是根本没查成。
        """
        try:
            self._grab_context(reason="刷新令牌前")
        except XKError as e:
            self._log(EventType.LOG, item, f"刷新令牌前重抓上下文失败（会话失效）：{e}")
            return False

        old = item.do_id
        try:
            tab = self._tab_for(item)
            classes = self.client.query_classes(
                item.kch_id, tab=tab, cxbj=item.cxbj, fxbj=item.fxbj
            )
        except XKError as e:
            self._log(EventType.LOG, item, f"重查教学班失败，继续用旧令牌重试：{e}")
            return False

        picked, note = _pick_class(classes, want_jxb_id=item.jxb_id)
        if picked is None:
            self._log(EventType.LOG, item, f"重查教学班返回空（{note}），继续用旧令牌重试")
            return False

        # 铁律 #10：日志要能解释「为什么没抢到」—— 得让看日志的人一眼看出
        # 「这次换令牌有没有偷偷换班」。所以**成功换令牌时也必须明说**，
        # 不能只在换班时才提一句（那样「日志里没提」是两种含义，没法读）。
        same_class = not item.jxb_id or picked.jxb_id == item.jxb_id
        if not same_class:
            self._log(
                EventType.LOG,
                item,
                f"原教学班（jxb_id={item.jxb_id}）已不在列表里，重新挑一个：{note}",
            )
        item.do_id = picked.do_id
        item.jxb_id = picked.jxb_id
        item.token_at = time.monotonic()
        changed = "令牌已换新" if item.do_id != old else "令牌串未变"
        self._log(
            EventType.LOG,
            item,
            f"令牌已刷新（{changed}，"
            + ("仍是原来那个教学班" if same_class else "已改挂新教学班")
            + f"）：{picked.sksj or ''} {picked.jsxx or ''} "
            f"({picked.yxzrs}/{picked.jxbrl})",
        )
        return True

    # -- 令牌新鲜度 -----------------------------------------------------------

    def _token_suspect(self, item: PlanItem) -> bool:
        """这一项**手里的令牌**可不可疑（值得重新解析一次）。

        三种情况算可疑：
          · 还没有令牌；
          · 教务现在显示未开放（令牌是上一阶段拿的）；
          · 令牌拿到的太久了（> `CONTEXT_MAX_AGE_S`）—— 清单可能是上午建的，
            那个 do_jxb_id 到下午已经躺了好几个小时。

        ⚠️ 「可疑」**不等于**「必须先刷新再用」：开火相的正解是**先拿它打一发**
        （见 `_fire_item` 的串行说明）—— 「刷新令牌」会作废手里这个旧令牌，
        所以只能在那一发已经打出去、并且被打回来之后才做。这个方法只用来决定：
          · 预热相要解析哪些项的令牌（`_prewarm`）；
          · 上下文刚由「未开放」翻成「已开放」时，要顺手重解析哪些（`_fire_item`）。
        """
        if not item.do_id:
            return True
        if not self.client.is_open:
            return True
        if not item.token_at:
            return True
        return (time.monotonic() - item.token_at) > CONTEXT_MAX_AGE_S

    def _handle_fatal(self, e: XKError) -> None:
        """处理致命错误（会话失效 / 维护）。"""
        ev_type = EventType.NEED_LOGIN if e.kind is FailureKind.SESSION_EXPIRED else EventType.LOG
        self._emit(Event(type=ev_type, message=f"{e}", kind=e.kind, extra={"raw": e.raw or ""}))



def _pick_class(classes, *, want_jxb_id: str = "") -> tuple[object | None, str]:
    """从教学班列表里挑一个，优先认回 `want_jxb_id` 那个班。

    抽成模块级纯函数，是因为「首解析令牌」与「重查刷新令牌」必须同口径 ——
    两边各写一遍迟早会分叉（一边优先未满、一边优先原班），届时日志会自相矛盾。

    返回 `(Jxb | None, 说明)`。
    """
    if not classes:
        return None, "没有查到教学班"
    if want_jxb_id:
        same = [c for c in classes if c.jxb_id == want_jxb_id]
        if same:
            return same[0], f"认回原教学班（jxb_id={want_jxb_id}）"
    for c in classes:
        if not c.is_full:
            return c, f"挑了未满的班（{c.yxzrs}/{c.jxbrl}）"
    return classes[0], "所有教学班均已满，仍挑第一个提交一发"


def _conflict(data: dict) -> bool:
    """判断预检返回是否表示冲突（兼容不同返回形状）。"""
    if not isinstance(data, dict) or not data:
        return False
    for key in ("sfct", "hasConflict", "ct"):
        v = data.get(key)
        if v in (True, "1", 1, "true", "True"):
            return True
    flag = str(data.get("flag", ""))
    return flag not in ("", "1")


def _fmt_server(ts: float) -> str:
    """把服务器时刻格式化成「本地时区的墙上时间」。

    plan.start_at 由用户输入的裸时间经 mktime 得到，隐含假设「本地时区 == 学校时区」
    （国内场景成立）。因此这里用 localtime 显示，用户看到的和他输入的一致。
    """
    try:
        return time.strftime("%m-%d %H:%M:%S", time.localtime(ts))
    except (OverflowError, OSError, ValueError):
        return f"{ts:.3f}"


def _fmt_delta(seconds: float) -> str:
    """把秒数说成人话：'1 分 30 秒' / '800 毫秒'。"""
    if seconds <= 0:
        return "0 秒"
    if seconds < 1:
        return f"{seconds * 1000:.0f} 毫秒"
    if seconds < 60:
        return f"{seconds:.1f} 秒"
    m, s = divmod(int(seconds), 60)
    return f"{m} 分 {s} 秒"
