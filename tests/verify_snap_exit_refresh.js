// 无头浏览器验收：「✕ 取消查看」+「🔄 刷新」（2026-10-12 用户要求）。
//
// 需求原文：
//   ① 增加「取消查看」按钮 —— **取消查看后，搜索课程清空**；
//   ② 增加「刷新」按钮 —— **只刷新「搜索课程」这一张卡**；
//      **只要刷新到实时教学班数据，「搜索课程」就回到正常使用状态**，
//      不再是「查看落盘数据」；**课程类别 / 教学班也要同步刷新**。
//
// 为什么分两段测：
//   · 第 ①～② 段走**真实链路**（迷你假教务 + 真实落盘快照）—— 进入离线、点按钮退出；
//   · 第 ③ 段给 `window.api` 装一层桩：假教务复刻不了「开放期真能查出课」，
//     而本按钮的**核心语义**恰恰是「刷新到实时数据就切回正常态」，
//     必须能在确定的数据下断言，不能靠假教务碰运气。
//     ⚠️ 桩只改数据来源，**不改被测逻辑**：doSearch / clearSnapCtx / reopenExpanded
//        走的还是页面里那份真代码。
//
// 前置：
//   · python tests/mini_fake_jw.py 8799
//   · XK_STATE_DIR=<有 courses.json 的目录> XK_SCHOOL_URL=http://127.0.0.1:8799/jwglxt/ \
//       python serve.py --port 8723 --no-browser
//
// 用法：XK_BASE=http://127.0.0.1:8723 XK_FAKE=http://127.0.0.1:8799 node tests/verify_snap_exit_refresh.js
const http = require('http');
const path = require('path');
const os = require('os');
const { spawn } = require('child_process');

const CHROME = process.env.CHROME
  || 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe';
const DEBUG_PORT = Number(process.env.XK_CDP_PORT || 9791);
const BASE = (process.env.XK_BASE || 'http://127.0.0.1:8723').replace(/\/$/, '');
const FAKE = (process.env.XK_FAKE || 'http://127.0.0.1:8799').replace(/\/$/, '');
const PROFILE = path.join(os.tmpdir(), 'xk_verify_snapexit_profile');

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

async function setPeriod(closed) {
  const r = await urlReq(`${FAKE}${closed ? '/__close' : '/__open'}`);
  await urlReq(`${BASE}/api/session/check`);
  return r.body.trim();
}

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

/* 一次取全三个按钮的状态。
   ⚠️ 全部用**结构判据**（在不在、可见不可见、父节点是谁、列表里有没有东西），
      不断言界面文案 —— 文案改一个字测试就红的那种教训本项目踩过两次。
   ⚠️ `S` 是 `const S`（**顶级 const，不挂在 window 上**）→ 只能按裸标识符求值，
      写 `window.S` 恒 undefined。 */
const PROBE = `(() => {
  const g = (id) => document.getElementById(id);
  const vis = (b) => !!(b && b.style.display !== 'none' && b.getBoundingClientRect().width > 0);
  const refresh = g('btnCoursesRefresh');
  const exit = g('btnSnapExit');
  const snap = g('btnCoursesSnap');
  const hdr = refresh ? refresh.parentElement : null;
  const card = hdr ? hdr.parentElement : null;
  const snapCats = g('snapCats');
  const hint = g('courseHint');
  const sOk = (typeof S !== 'undefined') && S;
  return {
    hasRefresh: !!refresh, hasExit: !!exit,
    refreshShown: vis(refresh), exitShown: vis(exit), snapShown: vis(snap),
    refreshInCard: !!(hdr && hdr.tagName === 'HEADER'
                      && card && card.classList.contains('card')
                      && card.querySelector
                      && card.querySelector('#kw, #btnSearch')),
    snapBucket: !sOk ? 'no-S' : (S.snapBucket === null ? null : 'set'),
    itemCount: document.querySelectorAll('#courseList .item').length,
    emptyText: (() => { const e = document.querySelector('#courseList .empty');
                        return e ? e.textContent.trim() : ''; })(),
    kw: g('kw') ? g('kw').value : null,
    snapCatsShown: vis(snapCats), hintShown: vis(hint),
    countText: g('courseCount') ? g('courseCount').textContent : null,
    tabOpts: g('tabSel') ? g('tabSel').options.length : -1,
    expanded: (!sOk || !S.expanded) ? -1 : S.expanded.size,
    loadedBoxes: Array.from(document.querySelectorAll('#courseList .classes'))
      .filter((e) => e.dataset.loaded === '1').length,
  };
})()`;

(async () => {
  console.log(`界面实例：${BASE}`);
  console.log(`迷你假教务：${FAKE}`);
  console.log('='.repeat(62));
  try {
    const cs0 = JSON.parse((await urlReq(`${BASE}/api/state`)).body).courses_snapshot || {};
    if (!cs0.exists) {
      check('前置：磁盘上有课程快照（courses.json）', false,
        '这个实例的落盘目录里没有 courses.json —— 换个 XK_STATE_DIR');
    }
    console.log(`   假教务选课期：${await setPeriod(true)}`);
    const sr = await urlReq(`${BASE}/api/session`, 'POST',
      JSON.stringify({ cookie: 'JSESSIONID=fake; route=fake' }),
      { 'Content-Type': 'application/json' });
    check('前置：会话已建立', sr.code === 200, `${sr.code} ${sr.body.slice(0, 160)}`);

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
    });

    await send('Page.navigate', { url: `${BASE}/` });
    const ev = async (expr) => {
      const r = await send('Runtime.evaluate', { expression: expr, returnByValue: true });
      return r.result && r.result.result ? r.result.result.value : undefined;
    };
    async function waitFor(pred, secs = 15) {
      let info = null;
      for (let i = 0; i < secs * 2; i++) {
        info = await ev(PROBE);
        if (info && pred(info)) return info;
        await sleep(500);
      }
      return info;
    }
    await sleep(1500);

    // ---- ① 按钮就该在那儿 ----
    console.log('\n① 两个按钮都挂上了，且「🔄 刷新」是常驻的');
    // ⭐ 后端的 `force` 参数必须单独钉一次：第 ③ 段给 `window.api` 装了桩，
    //    请求根本到不了后端 —— 桩测得了「前端传了 force」，测不了「后端认不认」。
    //    拿 FastAPI 自己暴露的 openapi 核，是这条契约唯一的真相来源。
    const oa = JSON.parse((await urlReq(`${BASE}/openapi.json`)).body);
    const post = ((oa.paths || {})['/api/init'] || {}).post || {};
    const params = (post.parameters || []).map((p) => p.name);
    console.log(`   POST /api/init 的查询参数：${JSON.stringify(params)}`);
    check('⭐⭐ 后端 /api/init 支持 force（不支持则「刷新」只会复用当日缓存 = 没刷）',
      params.indexOf('force') >= 0, JSON.stringify(params));

    let info = await ev(PROBE);
    check('⭐ 「🔄 刷新」按钮存在', info.hasRefresh === true, JSON.stringify(info));
    check('⭐ 「✕ 取消查看」按钮存在', info.hasExit === true, JSON.stringify(info));
    check('⭐ 「🔄 刷新」挂在「搜索课程」这张卡的标题栏里（卡片里装着搜索框）',
      info.refreshInCard === true, JSON.stringify(info));
    check('⭐ 「🔄 刷新」是**常驻**的（未开放期也看得见 —— 不如用户根本没法刷）',
      info.refreshShown === true, JSON.stringify(info));
    check('⭐ 「✕ 取消查看」初始是**隐藏**的（没在看落盘数据，就不该出现）',
      info.exitShown === false, JSON.stringify(info));

    // ---- ② 进入离线 → 「✕ 取消查看」→ 搜索课程清空 ----
    console.log('\n② 点「📂 上次数据」进入离线，再点「✕ 取消查看」');
    info = await waitFor((i) => i.snapShown === true);
    check('前置：未开放期「📂 上次数据」露面', info.snapShown === true, JSON.stringify(info));
    await ev(`document.getElementById('btnCoursesSnap').click()`);
    info = await waitFor((i) => i.itemCount > 0 && i.exitShown === true);
    console.log(`   列表 ${info.itemCount} 门课；snapBucket=${info.snapBucket}；`
      + `取消查看 shown=${info.exitShown}；快照类别条 shown=${info.snapCatsShown}`);
    check('⭐ 进入离线查看：课程列表有内容', info.itemCount > 0, JSON.stringify(info));
    check('⭐ 进入离线查看：S.snapBucket 已被设上（执行路径靠它拿 tab_index）',
      info.snapBucket === 'set', JSON.stringify(info));
    check('⭐ 进入离线查看：「✕ 取消查看」露面', info.exitShown === true, JSON.stringify(info));

    // 顺手记下这一桶的课程号，第 ③ 段要用它验「教学班同步刷新」
    const kch0 = await ev(`(S.courses[0] || {}).kch_id || ''`);
    const kcmc0 = await ev(`(S.courses[0] || {}).kcmc || ''`);
    await ev(`document.getElementById('kw').value = '留个字看看会不会被清掉'`);
    await ev(`document.getElementById('btnSnapExit').click()`);
    info = await waitFor((i) => i.exitShown === false && i.snapBucket === null);
    console.log(`   取消后：列表 ${info.itemCount} 门；空态文案「${info.emptyText}」；`
      + `kw="${info.kw}"；快照类别条 shown=${info.snapCatsShown}；提示条 shown=${info.hintShown}`);
    check('⭐⭐ 取消查看 → S.snapBucket 归零（离线上下文作废，不会再拿旧类别去执行）',
      info.snapBucket === null, JSON.stringify(info));
    check('⭐⭐ 取消查看 → 课程列表清空', info.itemCount === 0, JSON.stringify(info));
    check('⭐ 取消查看 → 关键词输入框也清空', info.kw === '', JSON.stringify(info));
    check('⭐ 取消查看 → 结果计数跟着清空',
      (info.countText || '') === '', JSON.stringify(info.countText));
    check('⭐ 取消查看 → 「快照类别」条收起', info.snapCatsShown === false, JSON.stringify(info));
    check('⭐ 取消查看 → 「这是上次保存的数据」提示条收起',
      info.hintShown === false, JSON.stringify(info));
    check('⭐ 取消查看 → 它自己也收起来（没在看落盘数据了）',
      info.exitShown === false, JSON.stringify(info));

    // ---- ③ 刷新：拿到实时数据 → 自动退出落盘查看 + 类别/教学班同步刷新 ----
    console.log('\n③ 再进离线，然后点「🔄 刷新」（给 window.api 装桩，模拟教务已开放）');
    await ev(`document.getElementById('btnCoursesSnap').click()`);
    info = await waitFor((i) => i.snapBucket === 'set' && i.itemCount > 0);
    check('前置：已回到「查看落盘数据」状态',
      info.snapBucket === 'set' && info.itemCount > 0, JSON.stringify(info));

    // ⭐ 先在离线状态下**展开一门课** —— 刷新后要验证它被「用实时数据重新展开」
    await ev(`(() => { const b = document.querySelector('button[data-act="expand"][data-i="0"]');
                       if (b) b.click(); })()`);
    info = await waitFor((i) => i.loadedBoxes >= 1, 10);
    console.log(`   刷新前：展开的教学班格子数 = ${info.loadedBoxes}，S.expanded=${info.expanded}`);
    check('前置：离线状态下能展开教学班（落盘数据）', info.loadedBoxes >= 1, JSON.stringify(info));

    // 装桩：只替换数据来源，被测逻辑（doSearch / clearSnapCtx / reopenExpanded）不动
    const rows = [
      { kch_id: kch0 || 'K1', kch: '0001', kcmc: kcmc0 || '测试课', kklxdm: '01',
        jxb_count: 2, xf: '2.0', cxbj: '0', fxbj: '0' },
      { kch_id: 'K2', kch: '0002', kcmc: '第二门课', kklxdm: '01',
        jxb_count: 1, xf: '1.0', cxbj: '0', fxbj: '0' },
    ];
    const classes = [
      { jxb_id: 'J1', do_id: 'D1', kcmc: kcmc0 || '测试课', jsxx: '张三', sksj: '星期一第1-2节{1-16周}',
        jxdd: '1教101', jxbrl: '50', yxzrs: '50', kxkymc: '', xf: '2.0', is_full: false,
        teacher_text: '张三', sksj_text: '周一 1-2节', jxdd_text: '1教101', jxdd_list: ['1教101'], slots: [] },
    ];
    await ev(`(() => {
      window.__xkOrigApi = window.api;
      window.__xkCalls = [];
      window.__xkRows = ${JSON.stringify(rows)};
      window.__xkClasses = ${JSON.stringify(classes)};
      window.api = async function (m, p, b) {
        window.__xkCalls.push(m + ' ' + p);
        if (p.indexOf('/api/init') === 0) {
          return { ok: true, is_open: true, field_count: 210, tabs: 2,
                   semester: '2026-2027|1', tabs_cached: false };
        }
        if (p.indexOf('/api/tabs') === 0) {
          return { cached: false, items: [{ kklxdm: '01', name: '主修课程' },
                                          { kklxdm: '06', name: '大学体育' }] };
        }
        if (p.indexOf('/api/state') === 0) {
          const s = await window.__xkOrigApi(m, p, b);
          s.inited = true; s.is_open = true; s.session_state = 'ok';
          return s;
        }
        if (p.indexOf('/api/courses?') === 0) {
          return { rows: window.__xkRows, meta: { kklxdm: '01', kklxmc: '主修课程' },
                   count: window.__xkRows.length };
        }
        if (p.indexOf('/api/classes?') === 0) return { items: window.__xkClasses };
        return window.__xkOrigApi(m, p, b);
      };
      return true;
    })()`);

    await ev(`document.getElementById('btnCoursesRefresh').click()`);
    info = await waitFor((i) => i.snapBucket === null && i.itemCount === rows.length, 25);
    console.log(`   刷新后：snapBucket=${info.snapBucket}；列表 ${info.itemCount} 门；`
      + `类别下拉 ${info.tabOpts} 项；取消查看 shown=${info.exitShown}；`
      + `提示条 shown=${info.hintShown}；展开格子 ${info.loadedBoxes}`);
    check('⭐⭐ 刷新到实时数据 → 自动退出「查看落盘数据」（S.snapBucket 归零）',
      info.snapBucket === null, JSON.stringify(info));
    check('⭐⭐ 刷新到实时数据 → 显示的是**实时**课程列表，不再是落盘快照',
      info.itemCount === rows.length, JSON.stringify(info));
    check('⭐ 刷新到实时数据 → 「✕ 取消查看」自动收起（已不在离线状态）',
      info.exitShown === false, JSON.stringify(info));
    check('⭐ 刷新到实时数据 → 「这是上次保存的数据」提示条收起',
      info.hintShown === false, JSON.stringify(info));
    check('⭐ 课程类别下拉**同步刷新**了（loadTabs 真跑了）',
      info.tabOpts === 2, JSON.stringify(info.tabOpts));
    check('⭐⭐ 教学班**同步刷新**了（刷新前展开的那门课被用实时数据重新展开）',
      info.loadedBoxes >= 1 && info.expanded >= 1, JSON.stringify(info));

    // ⚠️ 记录串形如 `POST /api/init?force=1` —— 方法名在前，所以只能用
    //    `indexOf(...) >= 0` 判包含，**不能**用 `=== 0` 判开头（这里踩过一次）。
    const calls = await ev(`JSON.stringify(window.__xkCalls)`);
    const list = JSON.parse(calls || '[]');
    const hit = (frag) => list.some((c) => c.indexOf(frag) >= 0);
    check('⭐ 刷新真的走了 force（复用当日缓存等于没刷新）',
      list.some((c) => c.indexOf('/api/init') >= 0 && c.indexOf('force') >= 0),
      list.filter((c) => c.indexOf('/api/init') >= 0).join(' | '));
    check('⭐ 刷新确实重新查了课程（不是只刷个状态）',
      hit('/api/courses?'), list.join(' | ').slice(0, 220));
    check('⭐ 刷新确实重新查了教学班（刷新前展开过的那门课）',
      hit('/api/classes?'), list.join(' | ').slice(0, 220));

    // 边界：**刷新函数自己不碰「已选课程」**（那边有自己的「刷新」按钮）。
    // ⚠️ 为什么用源码级断言而不是看调用列表：重展开教学班时 `expandClasses` 为了
    //    判「时间冲突」会顺手读一次已选 —— 那是**既有行为**（用户本来就要
    //    「教学班同步刷新」），和「刷新按钮去刷已选」是两回事，用调用列表分不开。
    //    所以直接把「refreshCourseSearch 的函数体」切出来看它到底调了什么。
    const appjs = (await urlReq(`${BASE}/static/app.js`)).body;
    // ⚠️ 切段用**函数名 → 下一个函数的注释锚点**。
    //    别拿 `$('btnCoursesRefresh')` 当结束标记 —— 函数体**第一行**就是
    //    `const btn = $('btnCoursesRefresh');`，拿它切只会切出 19 个字符（踩过）。
    const seg = String(appjs).split('async function refreshCourseSearch')[1]
      .split('function groupByCourse')[0] || '';
    console.log(`   refreshCourseSearch 函数体长度 = ${seg.length}`);
    check('  ⭐ 边界：刷新函数体里**没有** loadSelected（不越界去刷已选课程）',
      seg.length > 100 && !seg.includes('loadSelected'));
    check('  ⭐ 边界：刷新函数体里**没有** loadAcademic（学业情况同理）',
      seg.length > 100 && !seg.includes('loadAcademic'));
    check('  ⭐ 边界：它确实管着「搜索课程」该管的四件事（init / 类别 / 状态 / 课程）',
      seg.includes('/api/init') && seg.includes('loadTabs')
      && seg.includes('refreshState') && seg.includes('doSearch'));

    check('全程没有未捕获异常', errors.length === 0, errors.slice(0, 2).join(' | '));
    ws.close();
  } catch (e) {
    check('脚本自身执行', false, String((e && e.stack) || e).slice(0, 300));
  } finally {
    try { chrome.kill(); } catch (_) {}
    try { await setPeriod(true); } catch (_) {}
  }

  console.log('\n' + '='.repeat(62));
  if (fails.length) {
    console.log(`✗ ${fails.length} 条未通过：`);
    fails.forEach((f) => console.log('   -', f));
    process.exit(1);
  }
  console.log('✓ 全部通过');
})();
