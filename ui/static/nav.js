/* ==========================================================================
   南苑抢课助手 · 外壳交互（侧栏折叠 / 页面切换 / 导航角标）
   ------------------------------------------------------------------------
   只做「外壳层」的事，不改 app.js 的任何业务逻辑：
     · 侧边导航切换 .page 面板（每个导航项对应一个 data-page）
     · 折叠 / 展开侧栏（记忆在 localStorage）
     · 给抢课清单 / 蹲课两个导航项挂实时数量角标
     · 切回「仪表盘」时重渲染一次课表（课表用 DOM 实测高度排版，
       隐藏状态下测量会失真，所以必须等它可见时重排）
   依赖：app.js 已在前面加载；全局函数 renderTimetable 等可用。
   ========================================================================== */
(function () {
  var STORE_PAGE = 'qk.ui.page';
  var STORE_COLLAPSE = 'qk.ui.collapsed';

  var shell = document.getElementById('mainApp');
  var contentArea = document.getElementById('contentArea');
  var btnToggle = document.getElementById('btnSidebarToggle');
  var navItems = Array.prototype.slice.call(document.querySelectorAll('.nav-item[data-page]'));
  var pages = Array.prototype.slice.call(document.querySelectorAll('.page[data-page]'));

  function pageEl(name) {
    for (var i = 0; i < pages.length; i++) if (pages[i].dataset.page === name) return pages[i];
    return null;
  }

  function showPage(name, persist) {
    if (!pageEl(name)) name = 'courses';
    pages.forEach(function (p) { p.classList.toggle('active', p.dataset.page === name); });
    navItems.forEach(function (b) { b.classList.toggle('active', b.dataset.page === name); });
    if (persist !== false) { try { localStorage.setItem(STORE_PAGE, name); } catch (e) {} }
    // 切页时收起任何还展开着的玻璃下拉（面板挂在 body 下，不会随页面隐藏）
    try { document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' })); } catch (e) {}

    // 课表靠实测 DOM 高度排版：切到含课表的页面时重排一次
    var tt = document.getElementById('timetable');
    var host = pageEl(name);
    if (tt && host && host.contains(tt) && typeof window.renderTimetable === 'function') {
      try { window.renderTimetable(); } catch (e) { /* 数据未就绪时忽略 */ }
    }

    // 学业情况页：首次进入时按需拉取「学分统计（选课名单）」
    if (name === 'academic' && typeof window.qkLoadRosterStats === 'function') {
      try { window.qkLoadRosterStats(false); } catch (e) { /* 未登录/未就绪时忽略 */ }
    }

    // 校园网页面：内嵌面板按需打开 / 离开时收起并停止轮询
    var netDlg = document.getElementById('netDialog');
    if (name === 'net') {
      if (typeof window.qkNetOpen === 'function') { try { window.qkNetOpen(); } catch (e) {} }
    } else {
      if (netDlg && !netDlg.classList.contains('as-modal') && netDlg.getAttribute('open') !== null) {
        netDlg.removeAttribute('open');
      }
      if (typeof window.stopNetPolling === 'function') { try { window.stopNetPolling(); } catch (e) {} }
    }
    // 「实时进度」卡片：只在「抢课清单」「蹲课」页底部显示；其余页面收进隐藏容器
    var rtp = document.getElementById('rtProgressCard');
    var rtpHolder = document.getElementById('rtProgressHolder');
    if (rtp) {
      if ((name === 'plan' || name === 'wait') && host) {
        var foot = host.querySelector(':scope > .page-footer');
        host.insertBefore(rtp, foot || null);
      } else if (rtpHolder) {
        rtpHolder.appendChild(rtp);
      }
    }

    if (contentArea) contentArea.scrollTop = 0;
  }

  navItems.forEach(function (b) {
    b.addEventListener('click', function () { showPage(b.dataset.page); });
  });

  if (btnToggle) {
    btnToggle.addEventListener('click', function () {
      var collapsed = shell.classList.toggle('collapsed');
      try { localStorage.setItem(STORE_COLLAPSE, collapsed ? '1' : '0'); } catch (e) {}
    });
  }

  // 恢复上次的页面与折叠状态
  var savedPage = 'courses';
  var savedCollapse = '0';
  try {
    savedPage = localStorage.getItem(STORE_PAGE) || 'courses';
    savedCollapse = localStorage.getItem(STORE_COLLAPSE) || '0';
  } catch (e) {}
  // 窄屏默认收起
  if (window.innerWidth < 900) savedCollapse = '1';
  if (savedCollapse === '1') shell.classList.add('collapsed');
  showPage(savedPage, false);

  // 导航角标：抢课清单 / 蹲课 的实时项数
  function setBadge(id, n) {
    var el = document.getElementById(id);
    if (!el) return;
    if (n > 0) { el.textContent = n > 99 ? '99+' : String(n); el.style.display = ''; }
    else { el.style.display = 'none'; }
  }
  function txt(id) { var el = document.getElementById(id); return el ? (el.textContent || '') : ''; }
  function firstNum(s) { var m = String(s == null ? '' : s).match(/\d+/); return m ? parseInt(m[0], 10) : null; }
  // 导航角标从 app.js 已经维护好的计数文本里取，避免依赖 S 的作用域
  function refreshBadges() {
    try {
      var planN = firstNum(txt('planCount'));
      var waitN = firstNum(txt('waitCount'));
      setBadge('navPlanBadge', planN == null ? 0 : planN);
      setBadge('navWaitBadge', waitN == null ? 0 : waitN);
    } catch (e) {}
  }
  setInterval(refreshBadges, 1200);
  refreshBadges();

  // 右侧抽屉式课表：收起只露箭头；展开时重排一次课表（隐藏态测量会失真）
  var ttDrawer = document.getElementById('ttDrawer');
  var ttToggle = document.getElementById('ttDrawerToggle');
  function setTtDrawer(open) {
    if (!ttDrawer || !ttToggle) return;
    ttDrawer.classList.toggle('open', !!open);
    ttToggle.textContent = open ? '›' : '‹';
    ttToggle.title = open ? '收起课表' : '展开课表';
    try { localStorage.setItem('qk.ui.ttdrawer', open ? '1' : '0'); } catch (e) {}
    if (open && typeof window.renderTimetable === 'function') {
      try { window.renderTimetable(); } catch (e) {}
    }
    // 收起课表时，连同所有课程详情卡一起关闭
    if (!open && window.__ttCloseAllDetails) {
      try { window.__ttCloseAllDetails(); } catch (e) {}
    }
  }
  if (ttToggle) {
    ttToggle.addEventListener('click', function () {
      setTtDrawer(!ttDrawer.classList.contains('open'));
    });
  }
  var tto = '0';
  try { tto = localStorage.getItem('qk.ui.ttdrawer') || '0'; } catch (e) {}
  setTtDrawer(tto === '1');
  window.qkTtDrawer = setTtDrawer;

  // 抽屉课表：点击课程 → 可拖动信息卡
  //   · 可同时打开多张（每门课一张），后开的置顶
  //   · 只有点卡片上的「×」或收起右侧课表抽屉时才关闭；滚动/点别处都不关
  //   · 按住卡片标题栏可拖动
  var ttWrap = document.getElementById('timetable');
  var detailCards = [];
  var detailZ = 60;
  // 清掉可能残留的旧卡片
  document.querySelectorAll('.tt-detail').forEach(function (n) { n.remove(); });

  function closeAllDetails() {
    removeHover();
    detailCards.forEach(function (c) { if (c && c.parentNode) c.parentNode.removeChild(c); });
    detailCards = [];
  }
  window.__ttCloseAllDetails = closeAllDetails;

  function raiseCard(card) {
    detailZ += 1;
    card.style.zIndex = String(detailZ);
  }

  function openTtDetail(slot) {
    var txt = slot.getAttribute('data-detail') || '';
    if (!txt.trim()) return;
    // 同一门课（内容相同）已经开着 → 直接置顶，不再重复开
    for (var i = 0; i < detailCards.length; i++) {
      var c0 = detailCards[i];
      if (c0 && c0.dataset.key === txt && c0.parentNode) { raiseCard(c0); return; }
    }

    var card = document.createElement('div');
    card.className = 'tt-detail';
    card.dataset.key = txt;

    var head = document.createElement('div');
    head.className = 'tt-detail-head';
    var title = document.createElement('span');
    title.className = 'tt-detail-title';
    title.textContent = '课程详情';
    var x = document.createElement('button');
    x.type = 'button';
    x.className = 'tt-detail-x';
    x.setAttribute('aria-label', '关闭');
    x.textContent = '×';
    head.appendChild(title);
    head.appendChild(x);

    var body = document.createElement('div');
    body.className = 'tt-detail-body';
    body.textContent = txt;

    card.appendChild(head);
    card.appendChild(body);
    document.body.appendChild(card);
    detailCards.push(card);
    raiseCard(card);

    // 以课程色块为中心定位，再夹到视口内
    var r = slot.getBoundingClientRect();
    var pw = card.offsetWidth || 300, ph = card.offsetHeight || 200;
    var left = Math.min(Math.max(8, r.left + r.width / 2 - pw / 2), window.innerWidth - pw - 8);
    var top = Math.min(Math.max(8, r.top + r.height / 2 - ph / 2), window.innerHeight - ph - 8);
    card.style.left = left + 'px';
    card.style.top = top + 'px';

    x.addEventListener('click', function (ev) {
      ev.stopPropagation();
      var idx = detailCards.indexOf(card);
      if (idx >= 0) detailCards.splice(idx, 1);
      if (card.parentNode) card.parentNode.removeChild(card);
    });

    // 拖动：按住标题栏移动整张卡片
    var drag = null;
    head.addEventListener('pointerdown', function (ev) {
      if (ev.target === x) return;
      ev.preventDefault();
      raiseCard(card);
      var cr = card.getBoundingClientRect();
      drag = { dx: ev.clientX - cr.left, dy: ev.clientY - cr.top };
      try { head.setPointerCapture(ev.pointerId); } catch (e) {}
    });
    head.addEventListener('pointermove', function (ev) {
      if (!drag) return;
      var w = card.offsetWidth, h = card.offsetHeight;
      var nl = Math.min(Math.max(0, ev.clientX - drag.dx), window.innerWidth - w);
      var nt = Math.min(Math.max(0, ev.clientY - drag.dy), window.innerHeight - h);
      card.style.left = nl + 'px';
      card.style.top = nt + 'px';
    });
    function endDrag() { drag = null; }
    head.addEventListener('pointerup', endDrag);
    head.addEventListener('pointercancel', endDrag);

    // 点卡片任意处都置顶
    card.addEventListener('pointerdown', function () { raiseCard(card); });
  }

  if (ttWrap) {
    ttWrap.addEventListener('click', function (ev) {
      var t = ev.target;
      var slot = t && t.closest ? t.closest('.slot') : null;
      if (!slot) return;
      removeHover();
      openTtDetail(slot);
      ev.stopPropagation();
    });
  }

  // 悬停预览：鼠标在课程色块上停留约半秒，也弹出课程详情
  //   · 移开鼠标 / 收起抽屉 即消失；点卡片上的 × 也可关
  //   · 已用「点击」固定住同一门课的卡片时不再重复弹
  var hoverCard = null, hoverTimer = null, hoverSlot = null;

  function removeHover() {
    if (hoverTimer) { clearTimeout(hoverTimer); hoverTimer = null; }
    if (hoverCard && hoverCard.parentNode) hoverCard.parentNode.removeChild(hoverCard);
    hoverCard = null;
    hoverSlot = null;
  }

  function buildHoverCard(txt) {
    var card = document.createElement('div');
    card.className = 'tt-detail tt-detail-hover';
    card.dataset.key = txt;
    var head = document.createElement('div');
    head.className = 'tt-detail-head';
    var title = document.createElement('span');
    title.className = 'tt-detail-title';
    title.textContent = '课程详情';
    var x = document.createElement('button');
    x.type = 'button';
    x.className = 'tt-detail-x';
    x.setAttribute('aria-label', '关闭');
    x.textContent = '×';
    head.appendChild(title);
    head.appendChild(x);
    var body = document.createElement('div');
    body.className = 'tt-detail-body';
    body.textContent = txt;
    card.appendChild(head);
    card.appendChild(body);
    x.addEventListener('click', function (ev) { ev.stopPropagation(); removeHover(); });
    card.addEventListener('mouseenter', function () { if (hoverTimer) { clearTimeout(hoverTimer); hoverTimer = null; } });
    card.addEventListener('mouseleave', function () { removeHover(); });
    return card;
  }

  function showHover(slot) {
    if (!slot) return;
    var txt = slot.getAttribute('data-detail') || '';
    if (!txt.trim()) return;
    // 已有「点击」固定的同内容卡片 → 不再重复弹
    for (var i = 0; i < detailCards.length; i++) {
      if (detailCards[i] && detailCards[i].dataset.key === txt && detailCards[i].parentNode) return;
    }
    removeHover();
    hoverCard = buildHoverCard(txt);
    document.body.appendChild(hoverCard);
    var r = slot.getBoundingClientRect();
    var pw = hoverCard.offsetWidth || 300, ph = hoverCard.offsetHeight || 200;
    var left = r.right + 10;
    if (left + pw > window.innerWidth - 8) left = r.left - pw - 10;
    left = Math.min(Math.max(8, left), window.innerWidth - pw - 8);
    var top = Math.min(Math.max(8, r.top), window.innerHeight - ph - 8);
    hoverCard.style.left = left + 'px';
    hoverCard.style.top = top + 'px';
    hoverSlot = slot;
  }

  if (ttWrap) {
    ttWrap.addEventListener('mouseover', function (ev) {
      var slot = ev.target && ev.target.closest ? ev.target.closest('.slot') : null;
      if (!slot || slot === hoverSlot) return;
      if (hoverTimer) clearTimeout(hoverTimer);
      hoverTimer = setTimeout(function () { if (hoverSlot === slot || hoverSlot === null) showHover(slot); }, 480);
      hoverSlot = slot;
    });
    ttWrap.addEventListener('mouseout', function (ev) {
      var slot = ev.target && ev.target.closest ? ev.target.closest('.slot') : null;
      if (!slot) return;
      if (ev.relatedTarget && slot.contains(ev.relatedTarget)) return;
      if (hoverTimer) { clearTimeout(hoverTimer); hoverTimer = null; }
      if (hoverCard) removeHover();
      if (hoverSlot === slot) hoverSlot = null;
    });
  }

  // 供调试 / 其它脚本跳页
  window.qkShowPage = showPage;
})();

/* ---------- 课程类别：液态玻璃「展开列表」选择器 ----------
   把原生 <select id="tabSel"> 隐藏，外面套一个玻璃触发器 + 展开面板，
   面板列出全部课程类别（主修课程 / 板块课 / 公共选修课 …）。
   选中后同步回原生 select 并派发 change，app.js 原有逻辑完全不变。 */
/* ---------- 侧边栏底部头像：显示学生「姓」 ----------
   姓名优先取后端 /api/state 的 student 字段（来自教务首页 xm）。
   真实教务若首页拿不到姓名，则回退到 /api/academic 的 students[0].XM
   （同一登录态下的学业情况数据，属于教务真实数据），保证头像不空。 */
(function () {
  var avatar = document.getElementById('sfAvatar');
  var userEl = document.getElementById('sfUser');
  if (!avatar) return;
  var busy = false;
  var fallbackName = '';
  var lastAcademicTry = 0;
  var COMPOUND = ['欧阳','司马','上官','诸葛','东方','皇甫','尉迟','公孙','慕容','长孙','宇文','司徒','司空','夏侯','令狐','钟离','闾丘','子车','端木','拓跋','南宫','西门','独孤','轩辕','公良','乐正','壤驷','漆雕'];

  function surnameOf(name) {
    name = (name || '').trim();
    if (!name) return '';
    return COMPOUND.indexOf(name.slice(0, 2)) >= 0 ? name.slice(0, 2) : name.slice(0, 1);
  }

  function paint(name) {
    if (avatar) avatar.textContent = surnameOf(name) || '\u00b7';
    if (userEl) userEl.title = '退出登录';
  }

  // 真实教务兜底：/api/academic 返回 students[0].XM；30s 内最多试一次，成功后不再打。
  function fetchAcademicName(logged) {
    if (!logged || fallbackName) return;
    var now = Date.now();
    if (now - lastAcademicTry < 30000) return;
    lastAcademicTry = now;
    fetch('/api/academic', { cache: 'no-store' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (a) {
        var list = (a && a.students) || [];
        var nm = ((list[0] && list[0].XM) || '').trim();
        if (nm) { fallbackName = nm; paint(nm); }
      })
      .catch(function () {});
  }

  function render(st) {
    var info = (st && st.student) || {};
    var name = (info.name || '').trim();
    var logged = st && st.session_state && st.session_state !== 'none';
    if (!name && fallbackName) name = fallbackName;
    if (name) { paint(name); return; }
    if (avatar) avatar.textContent = logged ? '\u00b7' : '\u2014';
    if (userEl) userEl.title = name ? '退出登录' : '未登录';
    fetchAcademicName(!!logged);
  }

  function poll() {
    if (busy) return;
    busy = true;
    fetch('/api/state', { cache: 'no-store' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (st) { if (st) render(st); })
      .catch(function () {})
      .then(function () { busy = false; });
  }

  poll();
  setInterval(poll, 4000);
})();

/* ---------- 派发方式：液态玻璃「展开列表」选择器（与课程类别同款） ----------
   把原生 <select id="optRetryMode"> 隐藏，外面套玻璃触发器 + 展开面板；
   选中后写回原生 select 并派发 change，app.js 原有保存逻辑完全不变。 */
(function () {
  function initGlassSelect(o) {
    var sel = document.getElementById(o.sel);
    var wrap = document.getElementById(o.wrap);
    var trig = document.getElementById(o.trig);
    var label = document.getElementById(o.label);
    var panel = document.getElementById(o.panel);
    if (!sel || !wrap || !trig || !panel) return;
    document.body.appendChild(panel);   // portal，避免被卡片 overflow 裁切

    function optText(op) { return op ? (op.textContent || '').replace(/\s+/g, ' ').trim() : ''; }
    function currentLabel() { return optText(sel.options[sel.selectedIndex]) || (o.placeholder || ''); }
    function syncLabel() { if (label) label.textContent = currentLabel(); }
    function isOpen() { return panel.style.display !== 'none'; }
    function close() {
      panel.style.display = 'none';
      wrap.classList.remove('open');
      trig.setAttribute('aria-expanded', 'false');
    }
    function positionPanel() {
      var r = trig.getBoundingClientRect();
      var pw = Math.max(r.width, 240);
      panel.style.position = 'fixed';
      panel.style.width = pw + 'px';
      panel.style.right = 'auto';
      panel.style.zIndex = '99999';
      var maxLeft = Math.max(8, window.innerWidth - pw - 8);
      panel.style.left = Math.min(Math.max(8, r.left), maxLeft) + 'px';
      panel.style.maxHeight = Math.min(330, window.innerHeight - 24) + 'px';
      var h = panel.offsetHeight || 0;
      var belowTop = r.bottom + 6;
      var aboveTop = r.top - 6 - h;
      var top;
      if (belowTop + h <= window.innerHeight - 8) top = belowTop;
      else if (aboveTop >= 8) top = aboveTop;
      else top = Math.max(8, window.innerHeight - h - 8);
      panel.style.top = top + 'px';
    }
    function build() {
      panel.innerHTML = '';
      var head = document.createElement('div');
      head.className = 'gs-head';
      head.textContent = o.head || '';
      panel.appendChild(head);
      Array.prototype.forEach.call(sel.options, function (op, i) {
        var b = document.createElement('button');
        b.type = 'button';
        b.className = 'gs-item' + (i === sel.selectedIndex ? ' on' : '');
        b.setAttribute('role', 'option');
        b.setAttribute('data-i', String(i));
        b.setAttribute('aria-selected', i === sel.selectedIndex ? 'true' : 'false');
        var t = document.createElement('span');
        t.className = 'gs-t';
        t.textContent = optText(op);
        b.appendChild(t);
        if (i === sel.selectedIndex) {
          var ck = document.createElement('span');
          ck.className = 'gs-ck';
          ck.textContent = '✓';
          b.appendChild(ck);
        }
        b.addEventListener('click', function () {
          sel.selectedIndex = i;
          try { sel.dispatchEvent(new Event('change', { bubbles: true })); } catch (e) {}
          syncLabel();
          close();
        });
        panel.appendChild(b);
      });
    }
    function open() {
      if (isOpen()) { positionPanel(); return; }
      panel.style.display = 'block';
      panel.style.visibility = 'hidden';
      build();
      positionPanel();
      panel.style.visibility = '';
      wrap.classList.add('open');
      trig.setAttribute('aria-expanded', 'true');
    }
    trig.addEventListener('click', function (e) {
      e.stopPropagation();
      if (isOpen()) close(); else open();
    });
    document.addEventListener('pointerdown', function (e) {
      if (!isOpen()) return;
      if (wrap.contains(e.target) || panel.contains(e.target)) return;
      close();
    }, true);
    document.addEventListener('click', function (e) {
      if (!isOpen()) return;
      if (wrap.contains(e.target) || panel.contains(e.target)) return;
      close();
    });
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape' && isOpen()) close();
    });
    var pRaf = 0;
    function schedulePos() {
      if (!isOpen() || pRaf) return;
      pRaf = requestAnimationFrame(function () { pRaf = 0; if (isOpen()) positionPanel(); });
    }
    window.addEventListener('resize', schedulePos);
    window.addEventListener('scroll', function (e) {
      if (!isOpen()) return;
      if (panel.contains(e.target)) return;
      schedulePos();
    }, true);
    sel.addEventListener('change', syncLabel);
    // app.js 会把服务端落盘的 retry_mode 回填到 select.value —— 拦截赋值同步触发器文案
    try {
      var d = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value');
      if (d && d.get && d.set) {
        Object.defineProperty(sel, 'value', {
          configurable: true,
          get: function () { return d.get.call(this); },
          set: function (v) { d.set.call(this, v); syncLabel(); }
        });
      }
    } catch (e) {}
    try {
      new MutationObserver(function () {
        syncLabel();
        if (isOpen()) { build(); positionPanel(); }
      }).observe(sel, { childList: true, subtree: true });
    } catch (e) {}
    syncLabel();
  }

  initGlassSelect({
    sel: 'optRetryMode', wrap: 'retryModeWrap', trig: 'retryModeTrigger',
    label: 'retryModeLabel', panel: 'retryModePanel',
    head: '派发方式', placeholder: '轮流发送'
  });
  initGlassSelect({
    sel: 'tabSel', wrap: 'tabSelWrap', trig: 'tabSelTrigger',
    label: 'tabSelLabel', panel: 'tabSelPanel',
    head: '课程类别', placeholder: '— 请先建立会话 —'
  });
  initGlassSelect({
    sel: 'weekFilter', wrap: 'weekFilterWrap', trig: 'weekFilterTrigger',
    label: 'weekFilterLabel', panel: 'weekFilterPanel',
    head: '周次', placeholder: '全部'
  });
})();

/* ---------- 顶栏随滚动上收 / 下滑出 ----------
   内容在 #contentArea 内滚动；向下滚超过阈值时给顶栏加 .tb-collapsed
   （margin-top 负值 + 淡出，带 cubic-bezier 过渡），向上滚或回顶时恢复。 */
(function () {
  var top = document.getElementById('topbar');
  var sc = document.getElementById('contentArea');
  if (!top || !sc) return;

  function measure() {
    var h = top.offsetHeight;
    if (h > 0) top.style.setProperty('--tb-h', h + 'px');
  }
  measure();
  window.addEventListener('resize', measure);

  var last = sc.scrollTop || 0;
  var TH = 6;                  // 忽略微小抖动
  var lockUntil = 0;

  function setCollapsed(hide) {
    var isHidden = top.classList.contains('tb-collapsed');
    if (hide === isHidden) return;
    top.classList.toggle('tb-collapsed', hide);
    // 顶栏收起/展开会改变内容区可达高度，浏览器可能夹紧 scrollTop 并回传
    // scroll 事件。过渡期间忽略这些回传，避免「收起—展开」自激闪烁。
    lockUntil = performance.now() + 480;
  }

  sc.addEventListener('scroll', function () {
    var y = sc.scrollTop;
    var now = performance.now();
    if (now < lockUntil) { last = y; return; }
    if (y <= 2) {
      setCollapsed(false);
      last = y;
      return;
    }
    var dy = y - last;
    if (Math.abs(dy) < TH) return;
    if (dy > 0 && y > 40) {
      setCollapsed(true);
    } else if (dy < 0) {
      setCollapsed(false);
    }
    last = y;
  }, { passive: true });

  // 切换页面时内容会回到顶部：顺带把顶栏放出来
  var origShow = window.qkShowPage;
  if (typeof origShow === 'function') {
    window.qkShowPage = function () {
      top.classList.remove('tb-collapsed');
      last = 0;
      return origShow.apply(this, arguments);
    };
  }
})();
