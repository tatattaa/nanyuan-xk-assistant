// 验收：「设好定时再停止 / 载入带未来 start_at 的落盘清单」后，下面那块提示
//       不能一直跳闪（#startEcho 与 #schedHint 抢同一个位置）。
//
// 用户 2026-12-28 报：设置好定时再停止后、以及使用落盘数据清单后，
//   「⚠ 拨到的 … 已经过去了…」与「将在 … 开抢 · … 到点前会先预热…」两条来回闪。
//
// 根因：tickCountdown(200ms) 只要 S.schedule.start_at 在未来就点亮 #schedHint、
//       隐藏 #startEcho；而 refreshState(3s)→renderPlan→updateStartBtn→renderStartEcho
//       又按拨轮值把 #startEcho 显示回来。Plan.start_at 是落盘的，停止/载入旧清单后
//       它依然是未来时刻但 running=false —— 于是两条路径打架 → 一闪一灭。
// 修法：只有 running ∧ 未来 才由 #schedHint 接管；其余交给拨轮预览。
//
// 用法：XK_BASE=http://127.0.0.1:8723 node tests/verify_start_echo_no_flicker.js
const http = require('http');
const path = require('path');
const os = require('os');
const { spawn } = require('child_process');

const CHROME = process.env.CHROME || 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe';
const DEBUG_PORT = Number(process.env.XK_CDP_PORT || 9797);
const BASE = (process.env.XK_BASE || 'http://127.0.0.1:8723').replace(/\/$/, '');
const PROFILE = path.join(os.tmpdir(), 'xk_verify_echo_flicker_profile');

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const fails = [];
function check(name, cond, detail = '') {
  console.log((cond ? '   ✓ ' : '   ✗ ') + name + (cond ? '' : '   ' + detail));
  if (!cond) fails.push(name);
}
function urlReq(u, method = 'GET', body = null, headers = {}) {
  return new Promise((res) => {
    const uo = new URL(u);
    const r = http.request({ host: uo.hostname, port: uo.port, path: uo.pathname + uo.search, method, timeout: 20000, headers }, (x) => {
      let d = ''; x.on('data', (c) => (d += c)); x.on('end', () => res({ code: x.statusCode, body: d }));
    });
    r.on('error', (e) => res({ code: 0, body: String(e.code || e) }));
    r.on('timeout', () => { r.destroy(); res({ code: 0, body: 'timeout' }); });
    if (body !== null) r.write(body);
    r.end();
  });
}
const jpost = (p, obj) => urlReq(`${BASE}${p}`, 'POST', JSON.stringify(obj), { 'Content-Type': 'application/json' });
const state = async () => JSON.parse((await urlReq(`${BASE}/api/state`)).body);

async function connect(wsUrl) {
  const ws = new WebSocket(wsUrl);
  await new Promise((res, rej) => { ws.onopen = res; ws.onerror = () => rej(new Error('ws error')); });
  let id = 0;
  const send = (method, params) => new Promise((res) => {
    const mid = ++id;
    const onMsg = (ev) => { const m = JSON.parse(ev.data); if (m.id === mid) { ws.removeEventListener('message', onMsg); res(m); } };
    ws.addEventListener('message', onMsg);
    ws.send(JSON.stringify({ id: mid, method, params }));
  });
  return { ws, send };
}
const chrome = spawn(CHROME, [
  '--headless=new', `--remote-debugging-port=${DEBUG_PORT}`, '--remote-debugging-address=127.0.0.1',
  '--remote-allow-origins=*', `--user-data-dir=${PROFILE}`, '--no-first-run', '--no-default-browser-check',
  '--disable-gpu', '--hide-scrollbars', '--proxy-server=direct://', '--proxy-bypass-list=*',
  '--window-size=1420,1100', 'about:blank',
], { stdio: 'ignore' });

const OBSERVE = `(async (ms) => {
  const e = document.getElementById('startEcho');
  const h = document.getElementById('schedHint');
  const t0 = Date.now();
  let prev = null, flips = 0, echoShown = 0, lastEcho = '', hintSeen = 0, samples = 0;
  return await new Promise((resolve) => {
    const mo = new MutationObserver(() => {
      const vis = (e.offsetParent !== null);
      if (prev !== null && vis !== prev) { flips++; if (vis) echoShown++; }
      prev = vis;
      lastEcho = e.textContent.replace(/\\s+/g, ' ').trim();
    });
    mo.observe(e, { attributes: true, attributeFilter: ['style', 'class'], childList: true, subtree: true, characterData: true });
    const iv = setInterval(() => { samples++; if ((h.offsetParent !== null)) hintSeen++; }, 100);
    // 先记一帧基线
    prev = (e.offsetParent !== null);
    setTimeout(() => { clearInterval(iv); mo.disconnect(); resolve({ flips, echoShown, lastEcho: lastEcho.slice(0, 90), hintSeen, samples, echoVisible: (e.offsetParent !== null) }); }, ms);
  });
})`;

(async () => {
  console.log(`界面实例：${BASE}`);
  console.log('='.repeat(64));
  try {
    let ver = null;
    for (let i = 0; i < 40; i++) {
      const r = await urlReq(`http://127.0.0.1:${DEBUG_PORT}/json/version`);
      if (r.code === 200) { ver = JSON.parse(r.body); break; }
      await sleep(500);
    }
    if (!ver) throw new Error('调试端口没起来');
    const tab = JSON.parse((await urlReq(`http://127.0.0.1:${DEBUG_PORT}/json/new?about:blank`, 'PUT')).body);
    const { ws, send } = await connect(tab.webSocketDebuggerUrl);
    await send('Page.enable'); await send('Runtime.enable');
    const errors = [];
    ws.addEventListener('message', (ev) => {
      const m = JSON.parse(ev.data);
      if (m.method === 'Runtime.exceptionThrown') errors.push(JSON.stringify(m.params.exceptionDetails).slice(0, 240));
    });
    const ev = async (expr) => { const r = await send('Runtime.evaluate', { expression: expr, returnByValue: true, awaitPromise: true }); return r.result && r.result.result ? r.result.result.value : undefined; };

    // 造现场：清单带一个**未来** start_at、但 running=false（等价于「设好定时后再停止 / 载入落盘清单」）
    // ⚠️ 必须用**本地**墙上时间（后端 parse_when / mktime 按本地时区解析）。
    //    用 toISOString() 会得到 UTC，再当本地时间解析会整体偏 8 小时（变成过去）。
    const p2 = (n) => String(n).padStart(2, '0');
    const localWhen = (h) => { const d = new Date(Date.now() + h * 3600 * 1000); return `${d.getFullYear()}-${p2(d.getMonth() + 1)}-${p2(d.getDate())} ${p2(d.getHours())}:${p2(d.getMinutes())}:${p2(d.getSeconds())}`; };
    const when = localWhen(2);
    const rp = await jpost('/api/plan', { items: [
      { kch_id: 'FLK1', kcmc: '闪烁验收甲', do_id: 'doFLK1', max_attempts: 2, interval_ms: 200 },
      { kch_id: 'FLK2', kcmc: '闪烁验收乙', do_id: 'doFLK2', max_attempts: 2, interval_ms: 200 },
    ], retry_mode: 'round_robin', start_at: when });
    check('前置：写入带未来 start_at 的清单', rp.code === 200 && JSON.parse(rp.body).scheduled === true, `${rp.code} ${rp.body.slice(0, 120)}`);
    const st0 = await state();
    check('🔴 前置：state.schedule.start_at 是未来、且 running=false',
      !!(st0.schedule && st0.schedule.start_at > st0.clock.server_now && st0.running === false),
      JSON.stringify(st0.schedule) + ' running=' + st0.running);

    await send('Page.navigate', { url: `${BASE}/` });
    let ready = false;
    for (let i = 0; i < 60; i++) {
      ready = await ev(`(() => typeof S!=='undefined' && Array.isArray(S.plan) && S.plan.length===2 && !!S.schedule)()`);
      if (ready) break; await sleep(300);
    }
    check('前置：页面加载完成（清单 2 项 + schedule 已进页面）', ready);
    // 切到「抢课清单」页（开抢时刻控件所在页）——否则该页 display:none，
    // offsetParent 为 null，可见性判据会假阴性。
    await ev(`(() => { const b=document.querySelector('.nav-item[data-page="plan"]'); if(b) b.click(); return true; })()`);
    await sleep(200);

    // ---- A：拨轮拨到一个**过去**时刻（用户的「⚠ 已经过去了」那条） ----
    console.log('\nA. running=false + 拨轮=过去时刻：应稳定显示黄字，「跳闪」次数为 0');
    await ev(`(() => { schedDay='0'; const d=new Date(Date.now()-2*3600*1000);
      setWheel(WHEELS.wH,d.getHours()); setWheel(WHEELS.wM,d.getMinutes()); setWheel(WHEELS.wS,d.getSeconds());
      syncStartAt(); return true; })()`);
    await sleep(300);
    const A = await ev(`${OBSERVE}(6500)`);
    console.log(`   flips=${A.flips} echoShown=${A.echoShown} hintSeen=${A.hintSeen}/${A.samples} echoVisible=${A.echoVisible}`);
    console.log(`   echo="${A.lastEcho}"`);
    check('⭐ 提示不再一闪一灭（display 翻转为 0）', A.flips === 0, `flips=${A.flips}`);
    check('   黄字稳定可见', A.echoVisible && /已经过去/.test(A.lastEcho), JSON.stringify(A));
    check('   并且没有误挂「目标开抢时刻」倒计时（hint 不该出现）', A.hintSeen <= 1, `hintSeen=${A.hintSeen}`);

    // ---- B：拨轮拨到一个**未来**时刻（用户的「将在 … 开抢」那条） ----
    console.log('\nB. running=false + 拨轮=未来时刻：应稳定显示 info，「跳闪」次数为 0');
    await ev(`(() => { schedDay='0'; const d=new Date(Date.now()+2*3600*1000);
      setWheel(WHEELS.wH,d.getHours()); setWheel(WHEELS.wM,d.getMinutes()); setWheel(WHEELS.wS,d.getSeconds());
      syncStartAt(); return true; })()`);
    await sleep(300);
    const B = await ev(`${OBSERVE}(6500)`);
    console.log(`   flips=${B.flips} echoShown=${B.echoShown} hintSeen=${B.hintSeen}/${B.samples} echoVisible=${B.echoVisible}`);
    console.log(`   echo="${B.lastEcho}"`);
    check('⭐ 提示不再一闪一灭（display 翻转为 0）', B.flips === 0, `flips=${B.flips}`);
    check('   info 稳定可见', B.echoVisible && /将在/.test(B.lastEcho), JSON.stringify(B));
    check('   不该出现「目标开抢时刻」倒计时', B.hintSeen <= 1, `hintSeen=${B.hintSeen}`);

    // ---- C：真的开跑后（running=true）应由 #schedHint 数倒计时、#startEcho 让位 ----
    console.log('\nC. running=true 的定时任务：由 #schedHint 数倒计时，#startEcho 让位且不闪');
    await jpost('/api/start', {});
    // 等开跑这一刻的「一次性交接」结束（#startEcho 从 info 让位给 #schedHint），
    // 再开始观测稳定期——那一次显示→隐藏是正常的交接，不算跳闪。
    await sleep(1600);
    const C = await ev(`${OBSERVE}(4500)`);
    const stc = await state();
    console.log(`   running=${stc.running} flips=${C.flips} echoVisible=${C.echoVisible} hintSeen=${C.hintSeen}/${C.samples}`);
    check('   已开跑（running=true）', stc.running === true, `running=${stc.running}`);
    check('   #startEcho 让位（不可见）', C.echoVisible === false, JSON.stringify(C));
    check('   #schedHint 一直在数倒计时', C.hintSeen > C.samples * 0.8, `hintSeen=${C.hintSeen}/${C.samples}`);
    check('   也没有跳闪', C.flips === 0, `flips=${C.flips}`);

    // 收尾
    await jpost('/api/stop', {}); await sleep(500);
    await jpost('/api/plan', { items: [] }); await sleep(200);

    console.log('\nD. JS 异常');
    check('全程没有 JS 异常', errors.length === 0, errors.slice(0, 3).join(' | '));

    ws.close();
  } catch (e) {
    check('脚本未抛异常', false, String(e && e.message || e));
  } finally {
    chrome.kill();
    console.log('\n' + '='.repeat(64));
    if (fails.length) { console.log(`✗ ${fails.length} 条未通过：`); fails.forEach((f) => console.log('   - ' + f)); process.exit(1); }
    console.log('✓ 「定时停止/载入落盘清单后提示不跳闪」 浏览器验收全部通过');
    process.exit(0);
  }
})();


