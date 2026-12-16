/* xhs:filter — 在搜索页「筛选」面板里把「发布时间」设成指定选项。

   实测 DOM：.filter 按钮开合 .filter-panel；每组选项是 .filter-panel .filters，
   组名在第一个 <span> 里（「发布时间」），选项是 .tag-container 下的 .tags，
   选中态带 active 类。

   面板是异步渲染的，但这里**不用 async/setTimeout 轮询**：后台标签页会把
   setTimeout 节流到 1 秒/次，30 次轮询直接拖过 30 秒 CDP 超时（实测）。
   所以改成「一步一调用」：面板没开就点开并返回 stage=opened，由 Python 侧
   sleep 后再次调用；面板已开就点选项并收起，返回 stage=picked。 */
(() => {
  try {
    const label = __XHS_TIME_LABEL__;
    const panel = document.querySelector('.filter-panel');
    if (!panel) {
      const btn = document.querySelector('.filter');
      if (!btn) return JSON.stringify({ ok: false, reason: 'no_filter_button' });
      btn.click();
      return JSON.stringify({ ok: true, stage: 'opened' });
    }
    const groups = Array.from(panel.querySelectorAll('.filters'));
    const grp = groups.find((g) => {
      const s = g.querySelector('span');
      return s && (s.innerText || '').trim() === '发布时间';
    });
    if (!grp) return JSON.stringify({ ok: false, reason: 'no_time_group' });
    const tags = Array.from(grp.querySelectorAll('.tags'));
    const tag = tags.find((t) => (t.innerText || '').trim() === label);
    if (!tag) {
      return JSON.stringify({
        ok: false,
        reason: 'no_option',
        options: tags.map((t) => (t.innerText || '').trim()),
      });
    }
    const already = (tag.className || '').includes('active');
    if (!already) tag.click();
    // 收起面板，避免遮挡列表卡片
    const ops = Array.from(panel.querySelectorAll('.operation'));
    const close = ops.find((o) => (o.innerText || '').includes('收起'));
    if (close) close.click();
    return JSON.stringify({ ok: true, stage: 'picked', applied: !already, already, label });
  } catch (e) {
    return JSON.stringify({ ok: false, reason: String(e) });
  }
})()
