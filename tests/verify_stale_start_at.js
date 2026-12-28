// 无头浏览器验收：「清单里带着一个**已经过去**的 start_at」时，定时开抢还能不能开。
//
// 用户 2026-10-13 报的 bug（原话）：
//   「有一个bug，现在落盘清单加入后，无论定时怎么选都无法开始抢课」
//
// 根因（两层，都在前端 `ui/static/app.js::renderStartEcho`）：
//   `/api/state.schedule.start_at` 来自 **Plan.start_at**，而它是**落盘的**。
//   上一轮的定时时刻过了之后并不会被清掉 —— 「加载上次保存的数据」会把它原样
//   读回内存（`smoke_persist.py` 有意钉死了这条往返），于是后端一直在报一条
//   **过去时**的 start_at。
//   而 renderStartEcho 里那段「后端这条定时已经到点，就别亮黄字了」的守卫
//   写成了 `return false` —— 它**顺手把「按钮可用不可用」也一起否掉了**：
//       updateStartBtn: disabled = ... || (!!v && !usable)
//   → 只要清单里躺着一条过去的 start_at，用户此后**无论拨到哪个未来时刻**，
//     「开始抢课」都是灰的。而灰按钮又发不出那次能覆盖 start_at 的
//     `POST /api/plan` → **死锁**（这就是「无论定时怎么选」的字面来源）。
//   正解：那条守卫只该决定「要不要显示这条黄字」，可用性只由
//   **用户此刻拨的这个 v 是不是未来**决定。
//
// 这是**浏览器级**的验收：纯后端自检证明不了「按钮还是灰的」，
// 因为灰不灰是 `btnStart.disabled`，只在页面里存在。
//
// 前置：
//   · 界面实例在跑（本脚本自己铺清单、自己收尾，不碰 8720）：
//       XK_STATE_DIR=<临时目录> python serve.py --port 8721 --mock
//
// 用法：XK_BASE=http://127.0.0.1:8721 node tests/verify_stale_start_at.js
const http = require('http');
const path = require('path');
const os = require('os');
const { spawn } = require('child_process');

const CHROME = process.env.CHROME
  || 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe';
const DEBUG_PORT = Number(process.env.XK_CDP_PORT || 9793);
const BASE = (process.env.XK_BASE || 'http://127.0.0.1:8721').replace(/\/$/, '');
const PROFILE = path.join(os.tmpdir(), 'xk_verify_stale_start_profile');

// 构造「过去时」用的日期：写死一个很久以前的完整日期，永远成立。
// ⚠️ 必须用**完整日期**（`parse_when` 对完整日期不做过去校验；
//    而 "12:00:00" 那种今天简写一旦过去会被后端直接拒绝）。
const PAST_WHEN = '2020-01-01 00:00:00';

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const fails = [];
function check(name, cond, detail = '') {
  console.log((cond ? '   ✓ ' : '   ✗ ') + name + (cond ? '' : '   ' + detail));
  if (!cond) fails.push(name);
}

function urlReq(u, method = 'GET', body = null, headers = {}) {
  return new Promise((res) => {
    const uo = new URL(u);
    const r = http.request(
      {
        host: uo.hostname, port: uo.port, path: uo.pathname + uo.search,
        method, timeout: 20000, headers,
      },
      (x) => {
        let d = '';
        x.on('data', (c) => (d += c));
        x.on('end', () => res({ code: x.statusCode, body: d }));
      },
    );
    r.on('error', (e) => res({ code: 0, body: String(e.code || e) }));
    r.on('timeout', () => { r.destroy(); res({ code: 0, body: 'timeout' }); });
    if (body !== null) r.write(body);
    r.end();
  });
}

const jpost = (p, obj) => urlReq(`${BASE}${p}`, 'POST', JSON.stringify(obj),
  { 'Content-Type': 'application/json' });
const state = async () => JSON.parse((await urlReq(`${BASE}/api/state`)).body);

async function connect(wsUrl) {
  const ws = new WebSocket(wsUrl);
  await new Promise((res, rej) => {
    ws.onopen = res;
    ws.onerror = () => rej(new Error('ws error'));
  });
  let id = 0;
  const send = (method, params) => new Promise((res) => {
    const mid = ++id;
    const onMsg = (ev) => {
      const m = JSON.parse(ev.data);
      if (m.id === mid) { ws.removeEventListener('message', onMsg); res(m); }
    };
    ws.addEventListener('message', onMsg);
    ws.send(JSON.stringify({ id: mid, method, params }));
  });
  return { ws, send };
}

const chrome = spawn(CHROME, [
  '--headless=new',
  `--remote-debugging-port=${DEBUG_PORT}`,
  '--remote-debugging-address=127.0.0.1',
  '--remote-allow-origins=*',
  `--user-data-dir=${PROFILE}`,
  '--no-first-run', '--no-default-browser-check', '--disable-gpu', '--hide-scrollbars',
  '--proxy-server=direct://', '--proxy-bypass-list=*',
  '--window-size=1420,1100',
  'about:blank',
], { stdio: 'ignore' });

// ⚠️ 这个模板串里**不能出现反引号**（CDP 的老坑：外层就是反引号）。
const PROBE = `(() => {
  const b = document.getElementById('btnStart');
  const e = document.getElementById('startEcho');
  const s = document.getElementById('startAt');
  const vis = !!e && e.style.display !== 'none' && e.offsetParent !== null;
  return {
    btnDisabled: !!b && !!b.disabled,
    startAt: s ? s.value : null,
    day: (typeof schedDay === 'undefined') ? null : schedDay,
    echoVisible: vis,
    echoText: e ? e.textContent.replace(/\\s+/g, ' ').trim().slice(0, 120) : '',
    planLen: (typeof S !== 'undefined' && Array.isArray(S.plan)) ? S.plan.length : -1,
    running: (typeof S === 'undefined') ? null : !!S.running,
    schedStartAt: (typeof S === 'undefined' || !S.schedule) ? null : S.schedule.start_at,
    serverNow: (typeof serverNow === 'function') ? serverNow() : null,
  };
})()`;

(async () => {
  console.log(`界面实例：${BASE}`);
  console.log('='.repeat(62));
  try {
    const st0 = await state();
    console.log(`   服务端视角：session_state=${st0.session_state} inited=${st0.inited}`
      + ` 教务目标=${st0.source}`);
    check('前置：实例有会话（否则前端拿不到状态）', !!st0.has_session, JSON.stringify(st0.source));

    // ---- 前置：造出「落盘清单带着一个过去的 start_at」这个现场 ----
    // ① 写一份清单并指定一个**很久以前**的开抢时刻 → 落盘（start_at 一起进 plan.json）
    const r1 = await jpost('/api/plan', {
      items: [
        { kch_id: 'ST1', kcmc: '验收甲课', do_id: 'doST1', max_attempts: 3, interval_ms: 200 },
        { kch_id: 'ST2', kcmc: '验收乙课', do_id: 'doST2', max_attempts: 3, interval_ms: 200 },
      ],
      retry_mode: 'round_robin',
      start_at: PAST_WHEN,
    });
    check('前置：带「过去时刻」的清单写入成功（落盘）',
      r1.code === 200 && JSON.parse(r1.body).scheduled === true,
      `${r1.code} ${r1.body.slice(0, 160)}`);
    // ② 把内存清单清空（磁盘那份**不动**）—— 复刻用户现场：
    //    「启动后内存本来是空的，磁盘那份是素材」
    const r2 = await jpost('/api/plan', { items: [] });
    check('前置：清空内存清单（磁盘那份保持不动）', r2.code === 200, `${r2.code}`);
    // ③ 用户点「加载查看」→ 磁盘那份（含过去的 start_at）进内存
    const r3 = await jpost('/api/plan/load', {});
    check('⭐ 前置：加载落盘清单成功', r3.code === 200 && JSON.parse(r3.body).count === 2,
      `${r3.code} ${r3.body.slice(0, 160)}`);

    const st1 = await state();
    // 🔴 **这条是整份验收的命根子**：后端下发的 schedule.start_at 必须是**过去时**，
    //    否则「落盘清单里躺着过期 start_at」这个前置条件根本没成立，
    //    后面的断言全都会「绿得没有意义」（离线自检抓不到这类失效）。
    const pastOk = st1.schedule && st1.schedule.start_at
      && st1.schedule.start_at < (st1.clock ? st1.clock.server_now : Date.now() / 1000);
    check('🔴 前置：/api/state.schedule.start_at 确实是**过去时**'
      + '（否则本用例测不到那个 bug）', !!pastOk, JSON.stringify(st1.schedule));
    console.log(`   start_at=${(st1.schedule || {}).start_at}`
      + ` server_now=${(st1.clock || {}).server_now}`);

    let ver = null;
    for (let i = 0; i < 40; i++) {
      const r = await urlReq(`http://127.0.0.1:${DEBUG_PORT}/json/version`);
      if (r.code === 200) { ver = JSON.parse(r.body); break; }
      await sleep(500);
    }
    if (!ver) throw new Error('调试端口没起来');

    const tab = JSON.parse((await urlReq(
      `http://127.0.0.1:${DEBUG_PORT}/json/new?about:blank`, 'PUT')).body);
    const { ws, send } = await connect(tab.webSocketDebuggerUrl);
    await send('Page.enable');
    await send('Runtime.enable');

    const errors = [];
    ws.addEventListener('message', (ev) => {
      const m = JSON.parse(ev.data);
      if (m.method === 'Runtime.exceptionThrown') {
        errors.push(JSON.stringify(m.params.exceptionDetails).slice(0, 300));
      }
      if (m.method === 'Runtime.consoleAPICalled' && m.params.type === 'error') {
        errors.push('console.error: ' + JSON.stringify(m.params.args).slice(0, 300));
      }
    });

    const ev = async (expr) => {
      const r = await send('Runtime.evaluate', { expression: expr, returnByValue: true });
      return r.result && r.result.result ? r.result.result.value : undefined;
    };
    // 等**页面初始化完成**（app.js 跑完），不是「HTML 解析到那个元素」：
    // 判据取「清单条数已从 /api/state 载入」。
    async function load() {
      await send('Page.navigate', { url: `${BASE}/` });
      for (let i = 0; i < 60; i++) {
        const ready = await ev(`(() => {
          return typeof S !== 'undefined' && Array.isArray(S.plan)
                 && S.plan.length === 2 && !!S.schedule;
        })()`);
        if (ready) return true;
        await sleep(300);
      }
      return false;
    }
    check('前置：页面加载完成（清单 2 项已进页面）', await load());
    // 切到「抢课清单」页：开抢时刻控件在此页，若该页 display:none，
    // PROBE 的 offsetParent 判据会假阴性（页面本身在另一个 nav 页）。
    await ev(`(() => { const b=document.querySelector('.nav-item[data-page="plan"]'); if(b) b.click(); return true; })()`);
    await sleep(200);

    const P0 = await ev(PROBE);
    console.log(`   页面视角：planLen=${P0.planLen} schedule.start_at=${P0.schedStartAt}`
      + ` serverNow=${P0.serverNow}`);
    check('🔴 前置：页面里的 S.schedule.start_at 也是过去时',
      !!(P0.schedStartAt && P0.serverNow && P0.schedStartAt < P0.serverNow),
      JSON.stringify(P0));

    // ---- ① 默认「立即开始」：拨轮不参与定时，按钮本就该可用 ----
    console.log('\n① 默认「立即开始」（v 为空串）');
    check('   列表非空时按钮可用（对照组：证明按钮本身是好的）',
      P0.btnDisabled === false, JSON.stringify(P0));

    // ---- ② 拨到「明天」→ v 是未来 → 按钮必须可用（这就是用户报的 bug） ----
    console.log('\n② 拨到「明天」：清单里那条过去的 start_at 不该把它拖灰');
    await ev(`(() => { schedDay = '1'; syncStartAt(); return true; })()`);
    await sleep(200);
    const P1 = await ev(PROBE);
    console.log(`   #startAt=${P1.startAt}（拨到明天） btnStart.disabled=${P1.btnDisabled}`);
    check('⭐ 拨到一个**未来**时刻 → 按钮可用（原 bug：这里被永久禁用）',
      P1.btnDisabled === false, JSON.stringify(P1));
    check('   而且这一刻确实是未来（否则上面那条是假通过）',
      !!P1.startAt && !!P1.serverNow
      && (new Date(P1.startAt.replace(/-/g, '/')).getTime() / 1000) > P1.serverNow,
      JSON.stringify(P1));

    // ---- ③ 对照组：真的拨到「过去」→ 按钮必须仍然是灰的 ----
    // 这一半是防「改过头」：不能为了修 ② 就把「拨到过去」这条正路一起放行。
    console.log('\n③ 对照：拨到今天 00:00:01（真的过去了）→ 按钮仍须是灰的');
    await ev(`(() => {
      schedDay = '0';
      setWheel(WHEELS.wH, 0); setWheel(WHEELS.wM, 0); setWheel(WHEELS.wS, 1);
      syncStartAt();
      return true;
    })()`);
    await sleep(200);
    const P2 = await ev(PROBE);
    console.log(`   #startAt=${P2.startAt}（今天 00:00:01） btnStart.disabled=${P2.btnDisabled}`
      + ` 黄字="${P2.echoText}"`);
    check('   拨到真·过去 → 按钮禁用（没有把这条正路改坏）',
      P2.btnDisabled === true, JSON.stringify(P2));
    check('   并且给出了「已经过去了」的提示（不是默默点不动）',
      P2.echoVisible && /已经过去/.test(P2.echoText), JSON.stringify(P2));

    // ---- ④ 端到端：按钮真的点得动，并且这一次真的提交上去了 ----
    console.log('\n④ 端到端：拨到明天后点一下「开始抢课」');
    await ev(`(() => { schedDay = '1'; syncStartAt(); return true; })()`);
    await sleep(200);
    const revBefore = (await state()).plan_rev;
    await ev(`(() => { document.getElementById('btnStart').click(); return true; })()`);
    await sleep(1500);
    const st2 = await state();
    // ⚠️ `/api/state` **没有**顶层 `scheduled` / `start_at` 字段（那是 `/api/plan`
    //    的响应才有）—— 这里只能读 `schedule` 这个字典。踩过一次。
    console.log(`   plan_rev ${revBefore} → ${st2.plan_rev}；`
      + `schedule.start_at ${st1.schedule.start_at} → ${st2.schedule.start_at}`);
    check('⭐ 点击真的发出了 POST /api/plan（清单版本号变大）',
      st2.plan_rev > revBefore, `${revBefore} → ${st2.plan_rev}`);
    check('⭐ 而且这一轮是**定时**开抢（start_at 被换成了刚拨的那个未来时刻）',
      st2.schedule.start_at !== st1.schedule.start_at
      && st2.schedule.start_at > st2.clock.server_now,
      JSON.stringify(st2.schedule));
    // 收尾：把这一轮停掉，别把「等明天」的任务留在实例上
    await jpost('/api/stop', {});
    await sleep(800);
    const st3 = await state();
    check('   收尾：这一轮已停（不把「等明天」的任务留在实例上）',
      st3.running === false, `running=${st3.running}`);

    console.log('\n⑤ JS 异常');
    check('全程没有 JS 异常', errors.length === 0, errors.slice(0, 3).join(' | '));

    ws.close();
  } catch (e) {
    check('脚本未抛异常', false, String(e && e.message || e));
  } finally {
    chrome.kill();
    console.log('\n' + '='.repeat(62));
    if (fails.length) {
      console.log(`✗ ${fails.length} 条未通过：`);
      fails.forEach((f) => console.log('   - ' + f));
      process.exit(1);
    }
    console.log('✓ 「过期的 start_at 不得禁用开始按钮」 浏览器验收全部通过');
    process.exit(0);
  }
})();

