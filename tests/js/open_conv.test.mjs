import test from 'node:test';
import assert from 'node:assert/strict';
import { el, makeDocument } from './dom.mjs';
import { runProbe } from './run.mjs';

const HINTS = '["甲公司","张先生"]';
const CHAT_URL = 'https://www.zhipin.com/web/geek/chat';

function listDoc(rows, { visible = true } = {}) {
  const items = rows.map(({ text, width = 300, height = 60 }) => el('li', {
    text,
    rect: { left: 0, top: 10, width, height },
  }));
  return makeDocument([
    el('div', { className: 'user-list-content', children: [el('ul', { children: items })] }),
  ]);
}

test('不在聊天页：明说不在聊天页，而不是「会话列表为空」', () => {
  const result = runProbe('open_conv.js', {
    document: listDoc([{ text: '张先生 甲公司 HR' }]),
    href: 'https://www.zhipin.com/job_detail/abc.html',
    subs: { __HINTS__: HINTS },
  });
  assert.equal(result.ok, false);
  assert.equal(result.reason, '不在聊天页');
});

test('聊天页但列表还没渲染：报「还没加载出来」（调用方据此轮询等待）', () => {
  const result = runProbe('open_conv.js', {
    document: makeDocument([el('div', { className: 'user-list-content' })]),
    href: CHAT_URL,
    subs: { __HINTS__: HINTS },
  });
  assert.equal(result.ok, false);
  assert.equal(result.reason, '会话列表还没加载出来');
  assert.equal(result.rows, 0);
});

test('按公司名匹配到会话：返回坐标', () => {
  const result = runProbe('open_conv.js', {
    document: listDoc([
      { text: '李女士 别的公司 HR 你好' },
      { text: '张先生 甲公司 HR 在吗' },
    ]),
    href: CHAT_URL,
    subs: { __HINTS__: HINTS },
  });
  assert.equal(result.ok, true);
  assert.equal(result.matched, true);
  assert.equal(result.rows, 2);
  assert.equal(result.x, 150);
  assert.equal(result.y, 40);
});

test('有目标却匹配不上：不返回坐标（绝不点第一条别人的会话）', () => {
  const document = listDoc([{ text: '李女士 别的公司 HR 你好' }]);
  const result = runProbe('open_conv.js', {
    document,
    href: CHAT_URL,
    subs: { __HINTS__: HINTS },
  });
  assert.equal(result.ok, false);
  assert.equal(result.reason, '会话列表里没有匹配的会话');
  assert.equal(result.x, undefined);
  // 第一条没有被 scrollIntoView
  assert.equal(document.querySelector('.user-list-content ul li').scrolledIntoView, 0);
});

test('没有 hints 时才退回第一条', () => {
  const result = runProbe('open_conv.js', {
    document: listDoc([{ text: '第一条 会话' }, { text: '第二条 会话' }]),
    href: CHAT_URL,
    subs: { __HINTS__: '[]' },
  });
  assert.equal(result.ok, true);
  assert.equal(result.matched, true);
  assert.match(result.text, /第一条/);
});

test('匹配到但条目不可见（尺寸为 0）：报不可见', () => {
  const result = runProbe('open_conv.js', {
    document: listDoc([{ text: '张先生 甲公司 HR', width: 0, height: 0 }]),
    href: CHAT_URL,
    subs: { __HINTS__: HINTS },
  });
  assert.equal(result.ok, false);
  assert.equal(result.reason, '会话条目不可见');
});
