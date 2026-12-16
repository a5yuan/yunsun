import test from 'node:test';
import assert from 'node:assert/strict';
import { el, makeDocument } from './dom.mjs';
import { runProbe } from './run.mjs';

const PROBE = 'xhs_filter.js';
const subs = label => ({ '__XHS_TIME_LABEL__': JSON.stringify(label) });

function tag(label, active = false) {
  const node = el('div', {
    className: active ? 'tags active' : 'tags',
    children: [el('span', { text: label })],
  });
  node.clicked = 0;
  node.click = () => { node.clicked += 1; };
  return node;
}

function group(name, tags) {
  return el('div', {
    className: 'filters',
    children: [el('span', { text: name }),
      el('div', { className: 'tag-container', children: tags })],
  });
}

function panel() {
  const close = el('div', { className: 'operation', children: [el('span', { text: '收起' })] });
  close.clicked = 0;
  close.click = () => { close.clicked += 1; };
  return el('div', {
    className: 'filter-panel',
    children: [
      group('排序依据', [tag('综合', true), tag('最新')]),
      group('发布时间', [tag('不限', true), tag('一天内'), tag('一周内'), tag('半年内')]),
      close,
    ],
  });
}

test('面板没开：点 .filter 按钮并返回 stage=opened', () => {
  const btn = el('div', { className: 'filter', children: [el('span', { text: '筛选' })] });
  let clicks = 0;
  btn.click = () => { clicks += 1; };
  const document = makeDocument([btn]);

  const result = runProbe(PROBE, { document, subs: subs('一天内') });

  assert.equal(result.ok, true);
  assert.equal(result.stage, 'opened');
  assert.equal(clicks, 1);
});

test('面板已开：点「发布时间 → 一天内」并收起面板', () => {
  const p = panel();
  const document = makeDocument([p]);
  const tagEls = p.querySelectorAll('.tags');
  const yitian = tagEls.find(t => t.innerText.trim() === '一天内');
  const close = p.querySelectorAll('.operation')[0];

  const result = runProbe(PROBE, { document, subs: subs('一天内') });

  assert.equal(result.ok, true);
  assert.equal(result.stage, 'picked');
  assert.equal(result.applied, true);
  assert.equal(result.label, '一天内');
  assert.equal(yitian.clicked, 1);
  assert.equal(close.clicked, 1);
});

test('已是目标值（active）：不点选项，返回 applied=false', () => {
  const p = panel();
  const document = makeDocument([p]);
  const tagEls = p.querySelectorAll('.tags');
  const buxian = tagEls.find(t => t.innerText.trim() === '不限');

  const result = runProbe(PROBE, { document, subs: subs('不限') });

  assert.equal(result.ok, true);
  assert.equal(result.stage, 'picked');
  assert.equal(result.applied, false);
  assert.equal(result.already, true);
  assert.equal(buxian.clicked, 0);
});

test('找不到「发布时间」组：返回 no_time_group', () => {
  const p = el('div', {
    className: 'filter-panel',
    children: [group('排序依据', [tag('综合', true)])],
  });
  const document = makeDocument([p]);

  const result = runProbe(PROBE, { document, subs: subs('一天内') });

  assert.equal(result.ok, false);
  assert.equal(result.reason, 'no_time_group');
});

test('选项文案不匹配：返回 no_option 并带出实际选项', () => {
  const p = panel();
  const document = makeDocument([p]);

  const result = runProbe(PROBE, { document, subs: subs('三天内') });

  assert.equal(result.ok, false);
  assert.equal(result.reason, 'no_option');
  assert.deepEqual(result.options, ['不限', '一天内', '一周内', '半年内']);
});

test('没有 .filter 按钮：返回 no_filter_button', () => {
  const document = makeDocument([]);

  const result = runProbe(PROBE, { document, subs: subs('一天内') });

  assert.equal(result.ok, false);
  assert.equal(result.reason, 'no_filter_button');
});
