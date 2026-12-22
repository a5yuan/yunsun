/* xhs:login — 登录态探针（DOM 侧）。

   只报页面能给出的证据，不再「没看到登录框就算已登录」：
   - 非小红书页面 / 登录拦截页（/website-login、oia App 墙）→ login
   - 可见的 .login-container → login（隐藏的残留节点不算）
   - 页面状态里有登录用户（__INITIAL_STATE__.user.loggedIn / userInfo）或侧栏用户入口 → in
   - 什么都没有（页面还在加载 / 结构变了）→ unknown，由调用方重试或结合 cookie 判断

   注意：真正的登录凭证 web_session / id_token 是 httpOnly，这里读不到，
   由适配器通过 CDP Network.getAllCookies 兜底。 */
(() => {
  function unwrap(v) {
    if (v && typeof v === 'object') {
      if ('_rawValue' in v) return v._rawValue;
      if ('value' in v) return v.value;
    }
    return v;
  }
  try {
    const url = (location.href || '').toLowerCase();
    if (!url.includes('xiaohongshu.com')) {
      return JSON.stringify({ state: 'unknown', source: 'not_xiaohongshu' });
    }
    if (url.includes('/website-login')) {
      return JSON.stringify({ state: 'login', source: 'website_login' });
    }
    // App 拦截页（oia.xiaohongshu.com/oia，「下载 App / 在 App 内打开」）：
    // 没有二维码、没有内容，是「需要登录但被 App 墙挡住」的状态，不是已登录。
    // 早先漏判成 in，会跳过扫码直接去搜索 → 必然 0 条。只认 host 避免误伤笔记 URL。
    if (url.includes('oia.xiaohongshu.com')) {
      return JSON.stringify({ state: 'login', source: 'app_wall' });
    }
    const lc = document.querySelector('.login-container');
    if (lc) {
      // 登录浮层必须真的可见：残留的隐藏节点（display:none / 宽高为 0）不算未登录
      let hidden = false;
      if (typeof lc.getBoundingClientRect === 'function') {
        const r = lc.getBoundingClientRect();
        hidden = !r || (r.width === 0 && r.height === 0);
      }
      if (!hidden) {
        return JSON.stringify({ state: 'login', source: 'login_container' });
      }
    }
    const state = (typeof window !== 'undefined' && window.__INITIAL_STATE__) || {};
    const user = state.user || {};
    const loggedIn = unwrap(user.loggedIn);
    const info = unwrap(user.userInfo);
    if (loggedIn === true || (info && typeof info === 'object' && info.userId && info.guest !== true)) {
      return JSON.stringify({ state: 'in', source: 'user_state' });
    }
    if (document.querySelector('li.user, .side-bar-component .user')) {
      return JSON.stringify({ state: 'in', source: 'sidebar_user' });
    }
    return JSON.stringify({ state: 'unknown', source: 'no_signal' });
  } catch (e) {
    return JSON.stringify({ state: 'unknown', source: 'error' });
  }
})()
