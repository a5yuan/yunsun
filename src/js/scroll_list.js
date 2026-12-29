/* boss:scroll_list — 把岗位列表真正滚到底，触发懒加载。
 *
 * 实测（2026-12-29）：BOSS 搜索页首屏 15 张卡，下一页只在滚动到列表底部时
 * 才由页面自己发请求（search/joblist.json）。旧实现连发 8 次
 * scrollBy({top:100~180, behavior:'smooth'})：每次 smooth 动画都会打断上一次，
 * 位移互相抵消，2434px 的文档只推到 ~1100px，到不了底部（1834px）→ 列表永远
 * 只有 15 张，引擎把「没有新卡片」当成「列表到底」，50 条目标只采到 13 条。
 *
 * 现在：找到真正能滚的容器（卡片有可滚祖先就用它，否则文档滚动元素），
 * 同步分步直接设 scrollTop（不走 smooth 动画），保证最终停在底部。
 * JS 保持同步返回（不用 await），懒加载的等待交给引擎滚动后的延时。
 */
(() => {
  try {
    const CARD = '.job-card-box, .job-card-wrap';
    const doc = document.scrollingElement || document.documentElement || document.body;
    const styleOf = (node) => (typeof window.getComputedStyle === 'function'
      ? window.getComputedStyle(node) : null);
    const scrollable = (node) => {
      const s = styleOf(node);
      const ov = (s && s.overflowY) || '';
      return /(auto|scroll|overlay)/.test(ov)
        && node.scrollHeight > (node.clientHeight || 0) + 4;
    };

    // 列表卡片往上第一个能滚的祖先；没有就是文档滚动元素。
    let inner = null;
    const card = document.querySelector(CARD);
    let node = card ? card.parentElement : null;
    while (node && node !== document.body && node !== document.documentElement && node !== doc) {
      if (scrollable(node)) { inner = node; break; }
      node = node.parentElement;
    }

    const isDoc = !inner;
    const target = inner || doc;
    const viewport = window.innerHeight || doc.clientHeight || 0;
    const maxTop = Math.max(0, isDoc
      ? (doc.scrollHeight - viewport)
      : (target.scrollHeight - (target.clientHeight || 0)));
    const cur = () => Math.round(isDoc
      ? (window.scrollY || doc.scrollTop || 0)
      : (target.scrollTop || 0));
    const setTop = (y) => {
      if (isDoc) {
        if (typeof window.scrollTo === 'function') window.scrollTo(0, y);
        doc.scrollTop = y; // scrollTo 被覆盖/不可用时的兜底
      } else {
        target.scrollTop = y;
      }
    };
    const before = cur();

    const STEPS = 8;
    for (let i = 1; i <= STEPS; i += 1) {
      setTop(Math.round(before + ((maxTop - before) * i) / STEPS));
    }
    const after = cur();
    return JSON.stringify({
      ok: true,
      scroller: isDoc ? 'window' : 'inner',
      before,
      after,
      maxTop,
      atBottom: after >= maxTop - 2,
      cards: document.querySelectorAll('.job-card-box').length
        || document.querySelectorAll('.job-card-wrap').length,
    });
  } catch (e) {
    return JSON.stringify({ ok: false, reason: String(e) });
  }
})()
