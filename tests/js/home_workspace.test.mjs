/**
 * YS-20 首页 / YS-28 策略面板的纯逻辑探针。
 *
 * 跑法：`node --experimental-strip-types --test tests/js/home_workspace.test.mjs`
 * （tests/test_ys20_home_ui.py 会这么做）。直接 import TS 源文件，所以这里只写
 * 可擦除语法；组件 DOM 不在这层测（那要浏览器，见 docs/evidence 截图）。
 */
import test from "node:test";
import assert from "node:assert/strict";

import {
  STRATEGY_ORDER,
  STRATEGY_RANGES,
  createRequestGuard,
  isStrategyName,
  isVersionConflict,
  normalizeSnapshot,
  previewStrategyImpact,
  snapshotMatchesGoal,
} from "../../webui/src/utils/homeWorkspace.ts";

// 真后端（src/workspace_service.py）返回的裸快照形状
const BARE = {
  goalId: "g1",
  version: 3,
  asOf: 1797206400,
  assistant: false,
  jobs: [
    { jobId: "j1", source: "manual", title: "测试工程师", score: 30 },
    { jobId: "j2", source: "assistant", title: "后端工程师", score: 72 },
    { jobId: "j3", source: "manual", title: "前端工程师", score: null },
  ],
  pending: [
    { approvalId: "a1", taskId: "t1", reason: "核对草稿", createdAt: 1797200000 },
  ],
  progress: [{ taskId: "t1", done: 2, total: 3, state: "paused" }],
  errors: [],
};

test("裸快照（真实后端）原样认下来，三区不缺", () => {
  const snap = normalizeSnapshot(BARE, 3);
  assert.equal(snap.goalId, "g1");
  assert.equal(snap.version, 3);
  assert.equal(snap.asOf, 1797206400);
  assert.equal(snap.assistant, false);
  assert.equal(snap.jobs.length, 3);
  assert.equal(snap.pending.length, 1);
  assert.equal(snap.progress.length, 1);
  assert.deepEqual(snap.errors, []);
  assert.equal(snap.versionStale, false);
});

test("工单契约的 {ok, snapshot} 包装也认", () => {
  const snap = normalizeSnapshot({ ok: true, snapshot: BARE }, 3);
  assert.equal(snap.goalId, "g1");
  assert.equal(snap.jobs.length, 3);
});

test("请求版本过期 → versionStale，界面提示刷新而不是混新老数据", () => {
  const snap = normalizeSnapshot({ ...BARE, version: 5 }, 3);
  assert.equal(snap.version, 5);
  assert.equal(snap.versionStale, true);
});

test("坏回包不崩：非对象 / 空错误 / 缺字段", () => {
  assert.deepEqual(normalizeSnapshot(null).jobs, []);
  assert.deepEqual(normalizeSnapshot("oops").pending, []);
  const partial = normalizeSnapshot({ goalId: "g1", version: 1, errors: "bad" });
  assert.deepEqual(partial.jobs, []);
  assert.deepEqual(partial.errors, []);
  assert.equal(partial.assistant, false);
});

test("迟到回包：只认最近一次请求的序号", () => {
  const guard = createRequestGuard();
  const first = guard.begin();
  const second = guard.begin();
  assert.equal(guard.isLatest(first), false);
  assert.equal(guard.isLatest(second), true);
  const third = guard.begin();
  assert.equal(guard.isLatest(second), false);
  assert.equal(guard.isLatest(third), true);
});

test("切目标后旧目标的回包必须被拒", () => {
  assert.equal(snapshotMatchesGoal(normalizeSnapshot(BARE, 3), "g1"), true);
  assert.equal(snapshotMatchesGoal(normalizeSnapshot(BARE, 3), "g2"), false);
  // 手动视图：空串对空串
  const manual = normalizeSnapshot({ ...BARE, goalId: null }, null);
  assert.equal(snapshotMatchesGoal(manual, ""), true);
  assert.equal(snapshotMatchesGoal(manual, "g1"), false);
});

test("三档影响预览：候选 / 待核实 / 低于门槛 加起来等于总数", () => {
  const broad = previewStrategyImpact(BARE.jobs, "broad");
  assert.equal(broad.total, 3);
  assert.equal(broad.unknown, 1); // j3 没有分数 → 待核实
  assert.equal(broad.candidate, 2); // 门槛 0，有分数的都算候选
  assert.equal(broad.excluded, 0);

  const balanced = previewStrategyImpact(BARE.jobs, "balanced");
  assert.equal(balanced.minScore, 50);
  assert.equal(balanced.candidate, 1); // 只有 j2 = 72
  assert.equal(balanced.unknown, 1);
  assert.equal(balanced.excluded, 1); // j1 = 30 低于门槛

  const precise = previewStrategyImpact(BARE.jobs, "precise");
  assert.equal(precise.candidate, 1);

  for (const name of STRATEGY_ORDER) {
    const impact = previewStrategyImpact(BARE.jobs, name);
    assert.equal(
      impact.candidate + impact.unknown + impact.excluded,
      impact.total,
      `${name} 三堆之和必须等于总数`,
    );
  }
  // 同一批岗位：broad >= balanced >= precise（与后端 rank_jobs 同口径）
  assert.ok(
    previewStrategyImpact(BARE.jobs, "broad").candidate >=
      previewStrategyImpact(BARE.jobs, "balanced").candidate,
  );
  assert.ok(
    previewStrategyImpact(BARE.jobs, "balanced").candidate >=
      previewStrategyImpact(BARE.jobs, "precise").candidate,
  );
});

test("空岗位列表的预览是全 0，不是 NaN", () => {
  const impact = previewStrategyImpact([], "precise");
  assert.deepEqual(
    { total: impact.total, candidate: impact.candidate, unknown: impact.unknown },
    { total: 0, candidate: 0, unknown: 0 },
  );
});

test("三档名字与门槛只认这三个，不猜", () => {
  assert.equal(isStrategyName("balanced"), true);
  assert.equal(isStrategyName("loose"), false);
  assert.equal(isStrategyName(null), false);
  assert.deepEqual(STRATEGY_ORDER, ["broad", "balanced", "precise"]);
  assert.deepEqual(
    STRATEGY_ORDER.map((n) => STRATEGY_RANGES[n].minScore),
    [0, 50, 65],
  );
});

test("409 只认错误码 VERSION_CONFLICT，不认文案", () => {
  assert.equal(isVersionConflict({ ok: false, code: "VERSION_CONFLICT" }), true);
  assert.equal(
    isVersionConflict({ ok: false, code: "NOT_FOUND", error: "VERSION_CONFLICT" }),
    false,
  );
  assert.equal(isVersionConflict(null), false);
});
