/* Liquid Glass 交互（性能优化版）
   - 指针镜面高光：只更新当前悬停卡片，rAF 合帧，不碰 backdrop。
   - 「全效」开关：默认静止背景；需要动画光斑时调用 window.qkGlassFX('full')，
     或在控制台 localStorage.setItem('qk.ui.glassfx','full') 后刷新。
   参考：rdev/liquid-glass-react（7,023★）的镜面光/弹性思路（仅借用观感）。 */
(function () {
  'use strict';

  // 全效模式（动画背景）——默认关闭以省 GPU
  try {
    if (localStorage.getItem('qk.ui.glassfx') === 'full') {
      document.documentElement.setAttribute('data-lg-fx', 'full');
    }
  } catch (e) { /* 忽略 */ }
  window.qkGlassFX = function (mode) {
    try {
      if (mode === 'full') {
        localStorage.setItem('qk.ui.glassfx', 'full');
        document.documentElement.setAttribute('data-lg-fx', 'full');
      } else {
        localStorage.removeItem('qk.ui.glassfx');
        document.documentElement.removeAttribute('data-lg-fx');
      }
    } catch (e) { /* 忽略 */ }
  };

  // 指针镜面高光
  let raf = 0;
  let pending = null;
  function apply() {
    raf = 0;
    const p = pending;
    if (!p) return;
    p.card.style.setProperty('--lg-mx', p.x + '%');
    p.card.style.setProperty('--lg-my', p.y + '%');
  }
  document.addEventListener('pointermove', function (e) {
    const t = e.target;
    const card = t && t.closest ? t.closest('.card') : null;
    if (!card) return;
    const r = card.getBoundingClientRect();
    if (!r.width || !r.height) return;
    pending = {
      card,
      x: ((e.clientX - r.left) / r.width * 100).toFixed(1),
      y: ((e.clientY - r.top) / r.height * 100).toFixed(1),
    };
    if (!raf) raf = requestAnimationFrame(apply);
  }, { passive: true });
})();
