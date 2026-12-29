import test from 'node:test';
import assert from 'node:assert/strict';
import { el, makeDocument } from './dom.mjs';
import { runProbe } from './run.mjs';

const PROBE = 'scroll_list.js';

function makeWindow(innerHeight, extra = {}) {
  return {
    innerHeight,
    scrollY: 0,
    scrollTo(x, y) { this.scrollY = y; },
    ...extra,
  };
}

function card() {
  return el('li', { className: 'job-card-box' });
}

test('文档滚动：一次推到列表最底（旧实现 smooth 分步只走到一半）', () => {
  const document = makeDocument([card(), card()]);
  document.body.scrollHeight = 2434;
  const scrolls = [];
  const win = makeWindow(600, {
    scrollTo(x, y) { scrolls.push(y); this.scrollY = y; },
  });

  const result = runProbe(PROBE, { state: {}, document, windowExtras: win });

  assert.equal(result.ok, true);
  assert.equal(result.scroller, 'window');
  // 2434 的文档 / 600 的视口 → 最底就是 1834，必须真的落到这里
  assert.equal(result.maxTop, 1834);
  assert.equal(result.after, 1834);
  assert.equal(result.atBottom, true);
  assert.equal(scrolls[scrolls.length - 1], 1834);
  assert.equal(result.cards, 2);
});

test('已经贴着底部：仍返回 atBottom，不再往前走', () => {
  const document = makeDocument([card()]);
  document.body.scrollHeight = 2434;
  const win = makeWindow(600);
  win.scrollY = 1834;

  const result = runProbe(PROBE, { state: {}, document, windowExtras: win });

  assert.equal(result.ok, true);
  assert.equal(result.before, 1834);
  assert.equal(result.after, 1834);
  assert.equal(result.atBottom, true);
  assert.equal(win.scrollY, 1834);
});

test('卡片在一个可滚祖先里时滚那个祖先，不动窗口', () => {
  const list = el('div', { className: 'job-list' });
  list.clientHeight = 400;
  const document = makeDocument([list]);
  list.append(card());
  list.scrollHeight = 5000;

  const win = makeWindow(600, {
    getComputedStyle: node => ({ overflowY: node === list ? 'auto' : 'visible' }),
  });

  const result = runProbe(PROBE, { state: {}, document, windowExtras: win });

  assert.equal(result.ok, true);
  assert.equal(result.scroller, 'inner');
  assert.equal(result.maxTop, 4600);
  assert.equal(list.scrollTop, 4600);
  assert.equal(win.scrollY, 0);
});

test('页面结构变了（没有卡片）：仍滚到文档底部并返回 ok', () => {
  const document = makeDocument([]);
  document.body.scrollHeight = 1000;
  const win = makeWindow(600);

  const result = runProbe(PROBE, { state: {}, document, windowExtras: win });

  assert.equal(result.ok, true);
  assert.equal(result.after, 400);
  assert.equal(result.cards, 0);
});

test('滚动抛异常时返回 ok:false 而不是抛出', () => {
  const document = makeDocument([card()]);
  document.body.scrollHeight = 2434;
  const win = makeWindow(600, { scrollTo() { throw new Error('boom'); } });

  const result = runProbe(PROBE, { state: {}, document, windowExtras: win });

  assert.equal(result.ok, false);
  assert.match(result.reason, /boom/);
});
