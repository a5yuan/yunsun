import test from "node:test";
import assert from "node:assert/strict";
import { sortByScoreDesc } from "../../webui/src/pages/review/helpers.ts";

const job = (id, title = id) => ({ encrypt_job_id: id, title });

const titles = (jobs) => jobs.map((j) => j.title);

test("sortByScoreDesc 按 AI 分降序", () => {
  const jobs = [job("a"), job("b"), job("c")];
  const aiItems = {
    a: { score: 40 },
    b: { score: 88 },
    c: { score: 65 },
  };
  assert.deepEqual(titles(sortByScoreDesc(jobs, aiItems)), ["b", "c", "a"]);
});

test("sortByScoreDesc 没打分的排最后，非数字也算没分", () => {
  const jobs = [job("a"), job("b"), job("c"), job("d")];
  const aiItems = {
    a: { score: 50 },
    b: {}, // 没分数
    c: { score: "80" }, // 字符串不是分数
    d: { score: 70 },
  };
  assert.deepEqual(titles(sortByScoreDesc(jobs, aiItems)), ["d", "a", "b", "c"]);
});

test("sortByScoreDesc 同分 / 都没分时保持原顺序（稳定）", () => {
  const jobs = [job("a"), job("b"), job("c"), job("d"), job("e")];
  const aiItems = {
    a: { score: 60 },
    b: { score: 60 },
    c: { score: 90 },
    d: { score: 60 },
  };
  assert.deepEqual(titles(sortByScoreDesc(jobs, aiItems)), ["c", "a", "b", "d", "e"]);

  const noScore = [job("x"), job("y"), job("z")];
  assert.deepEqual(titles(sortByScoreDesc(noScore, {})), ["x", "y", "z"]);
});

test("sortByScoreDesc 空 map / 空列表不改动顺序也不炸", () => {
  const jobs = [job("a"), job("b")];
  assert.deepEqual(titles(sortByScoreDesc(jobs, {})), ["a", "b"]);
  assert.deepEqual(sortByScoreDesc([], {}), []);
});

test("sortByScoreDesc 不改动输入数组，主键优先 encryptJobId", () => {
  const jobs = [job("a"), job("b")];
  const before = titles(jobs);
  // 只有 security_id 的记录也能按分数排（keyOf 兜底）
  const aiItems = {
    b: { score: 99 },
    a: { score: 10 },
  };
  const sorted = sortByScoreDesc(jobs, aiItems);
  assert.deepEqual(titles(jobs), before);
  assert.deepEqual(titles(sorted), ["b", "a"]);
});
