(() => {
  // 在聊天页定位要点的会话（只定位、不点击；点击由 CDP 坐标事件做）。
  // 三个前置判断分开报：把「页面不在聊天页」说成「会话列表为空」会让排查走死胡同
  // （2026-12-29 那 22 次失败全是这句，实际是在岗位详情页上找会话列表）。
  if (!(location.href || '').includes('/geek/chat')) {
    return JSON.stringify({ ok: false, reason: '不在聊天页', url: (location.href || '').slice(-40) });
  }
  const rows = Array.from(document.querySelectorAll('.user-list-content ul li'));
  if (!rows.length) return JSON.stringify({ ok: false, reason: '会话列表还没加载出来', rows: 0 });
  const hints = __HINTS__;
  const norm = el => (el.innerText || '').replace(/\s+/g, ' ');
  const hit = hints.length
    ? rows.find(r => hints.some(h => h && norm(r).includes(h)))
    : rows[0];
  // 有目标却匹配不上时不点第一条：那是别人的会话，招呼语会填进错的聊天窗。
  if (!hit) return JSON.stringify({ ok: false, reason: '会话列表里没有匹配的会话', rows: rows.length });
  hit.scrollIntoView({ block: 'center' });
  const r = hit.getBoundingClientRect();
  if (r.width < 20 || r.height < 10) {
    return JSON.stringify({ ok: false, reason: '会话条目不可见', rows: rows.length });
  }
  return JSON.stringify({
    ok: true,
    matched: !!hit,
    rows: rows.length,
    x: Math.round(r.left + r.width / 2),
    y: Math.round(r.top + r.height / 2),
    text: norm(hit).slice(0, 60),
  });
})()
