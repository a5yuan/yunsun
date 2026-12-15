<!--
  首页（YS-20 / ADR-0020 决策 00、08、16）：只回答三个问题 —— 有哪些岗位、
  什么需要确认、目前做到哪里。

  三条硬约束（每一条都对应一个验收项，别在改动时悄悄放宽）：

  1. **进来不发写请求、不调模型、不碰平台**。加载只走 `GET /api/goals` 和
     `GET /api/workspace/snapshot`，两个都是只读；`assistant=false` 时只提示
     「未配置模型，手动结果仍可用」，绝不弹配置弹窗（YS-20「无模型时不展示配置弹窗」）。
  2. **迟到回包一律丢弃**。切目标或连点重试时用 `createRequestGuard()` 的序号 +
     `snapshotMatchesGoal()` 双判定，旧回包到了不落地 —— 否则会出现「切到 B 却
     显示 A 的岗位」。
  3. **单区失败不拖垮整页**。后端每区独立 `SAVEPOINT`，失败进 `errors`；这里按
     `section` 标出「该区读取失败，可重试」，另外两区照常显示。
-->
<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import { api, type Goal } from "@/api";
import { useNav } from "@/composables/useNav";
import HomeFlight from "./HomeFlight.vue";
import {
  createRequestGuard,
  normalizeSnapshot,
  snapshotMatchesGoal,
  type WorkspaceSnapshot,
} from "@/utils/homeWorkspace";

const { setPage } = useNav();

const goals = ref<Goal[]>([]);
/** 空串 = 手动视图（未归类结果），和后端 `goalId` 空串口径一致 */
const activeGoalId = ref("");
const snapshot = ref<WorkspaceSnapshot | null>(null);
const loading = ref(false);
const loadError = ref("");
const goalError = ref("");

const guard = createRequestGuard();

const activeGoal = computed(
  () => goals.value.find((g) => g.id === activeGoalId.value) || null,
);

const sectionFailed = (section: string) =>
  (snapshot.value?.errors || []).some((e) => e.section === section);

const sectionError = (section: string) =>
  (snapshot.value?.errors || []).find((e) => e.section === section) || null;

/** UTC 整数秒 → 本地时间（工单：「时间戳用 UTC 整数秒，界面按本地时间显示」） */
function localTime(seconds: number | null | undefined): string {
  if (!seconds) return "—";
  const d = new Date(seconds * 1000);
  if (Number.isNaN(d.getTime())) return "—";
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(
    d.getHours(),
  )}:${pad(d.getMinutes())}`;
}

const sourceLabel = (source: string) =>
  source === "assistant" ? "智能推荐" : "手动找到";

const statusLabel = (job: { submitted?: boolean; drafted?: boolean }) =>
  job.submitted ? "已投递" : job.drafted ? "草稿（未投递）" : "未投递";

const stateLabel = (state: string) =>
  ({
    running: "进行中",
    paused: "已暂停",
    blocked: "被阻塞",
    failed: "失败",
    done: "已完成",
    pending: "待开始",
  })[state] || state || "未知";

async function loadGoals() {
  try {
    const res = await api.getGoals();
    if (!res.ok) throw new Error(res.error || "目标读取失败");
    goals.value = res.goals || [];
    goalError.value = "";
  } catch (e) {
    // 目标读不到不影响手动视图：首页仍要能看未归类结果
    goals.value = [];
    goalError.value = e instanceof Error ? e.message : String(e);
  }
}

async function loadSnapshot(goalId = activeGoalId.value) {
  const seq = guard.begin();
  loading.value = true;
  loadError.value = "";
  const version =
    goals.value.find((g) => g.id === goalId)?.version ?? null;
  try {
    const payload = await api.getWorkspaceSnapshot({
      goalId: goalId || undefined,
      version: version ?? undefined,
      limit: 20,
    });
    // 双判定：不是最近一次请求、或目标已经换了 → 丢弃，不进入界面
    if (!guard.isLatest(seq)) return;
    const next = normalizeSnapshot(payload, version);
    if (!snapshotMatchesGoal(next, goalId)) return;
    if (payload && payload.ok === false) {
      loadError.value = payload.error || "首页读取失败";
      snapshot.value = null;
      return;
    }
    snapshot.value = next;
  } catch (e) {
    if (!guard.isLatest(seq)) return;
    snapshot.value = null;
    loadError.value =
      e instanceof Error ? e.message : String(e) || "连接中断";
  } finally {
    if (guard.isLatest(seq)) loading.value = false;
  }
}

/** 切目标：先清空旧内容再取新内容，迟到回包由 guard 丢掉 */
async function selectGoal(goalId: string) {
  if (goalId === activeGoalId.value) return;
  activeGoalId.value = goalId;
  snapshot.value = null;
  await loadSnapshot(goalId);
}

function retry() {
  loadError.value = "";
  if (goalError.value) void refreshHome();
  else void loadSnapshot();
}

function openJobs() {
  setPage("jobs");
}
function openReview() {
  setPage("review");
}
function openOperation() {
  setPage("operation");
}

async function refreshHome() {
  await loadGoals();
  const current =
    goals.value.find((g) => g.id === activeGoalId.value) ||
    goals.value.find((g) => g.status === "active") ||
    goals.value[0] ||
    null;
  activeGoalId.value = current ? current.id : "";
  await loadSnapshot(activeGoalId.value);
}

function onGoalSavedElsewhere() {
  // 首页用 v-show 保活；对话里确认目标后必须重读快照，否则仍是旧版本/旧条件。
  void refreshHome();
}

onMounted(async () => {
  window.addEventListener("boss:goal-saved", onGoalSavedElsewhere);
  await refreshHome();
});
onBeforeUnmount(() => {
  window.removeEventListener("boss:goal-saved", onGoalSavedElsewhere);
});

const nextStep = computed(() => {
  const data = snapshot.value;
  if (!data && loadError.value) return { title: "暂时无法读取首页", label: "重新读取", run: retry };
  if (!data || loading.value) return null;
  if (sectionFailed("jobs")) return { title: "暂时无法读取岗位", label: "重新读取", run: retry };
  if (!data.jobs.length) return { title: "还没有匹配的岗位", label: "去找岗位", run: openOperation };

  const recommended = data.jobs.filter(job => job.source === "assistant").length;
  const title = data.assistant && recommended
    ? `为你推荐了 ${recommended} 个岗位`
    : `找到 ${data.jobs.length} 个岗位`;
  if (!data.assistant) return { title, label: "继续找岗位", run: openOperation };
  if (!sectionFailed("pending") && data.pending.length) return { title, label: "去确认", run: openReview };
  return { title, label: "查看岗位", run: openJobs };
});
</script>

<template>
  <div class="home" data-testid="home-page">
    <div class="workspace">
      <header data-testid="home-header">
        <div class="toolbar">
          <strong>首页</strong>
          <select v-if="goals.length" aria-label="切换求职目标" data-testid="home-goal-select"
            :value="activeGoalId" @change="selectGoal(($event.target as HTMLSelectElement).value)">
            <option value="">手动结果（未归类）</option>
            <option v-for="g in goals" :key="g.id" :value="g.id">{{ g.title }} · v{{ g.version }}</option>
          </select>
          <span data-testid="home-asof">快照时间 {{ localTime(snapshot?.asOf) }}</span>
        </div>
        <div class="hero">
          <HomeFlight class="flight" />
          <div class="copy" aria-live="polite">
            <p v-if="activeGoal" class="goal" data-testid="home-goal">
              求职目标：{{ activeGoal.title }}{{ activeGoal.city ? ' · ' + activeGoal.city : '' }} · v{{ activeGoal.version }}
            </p>
            <p v-else-if="snapshot" data-testid="home-manual">未设目标，显示未归类的手动结果</p>
            <template v-if="nextStep">
              <h1>{{ nextStep.title }}</h1>
              <p v-if="snapshot && snapshot.assistant === false" data-testid="home-no-model">未配置模型，手动结果仍可用。</p>
              <button class="primary" @click="nextStep.run()">{{ nextStep.label }}</button>
            </template>
            <h1 v-else data-testid="home-loading">读取中…</h1>
          </div>
        </div>
        <p v-if="snapshot?.versionStale" class="warning" data-testid="home-version-stale">
          目标已被修改，已按最新版本 v{{ snapshot.version }} 重新读取。
        </p>
        <p v-if="loadError || goalError" class="warning" role="alert" data-testid="home-error">
          {{ loadError || goalError }} <button data-testid="home-retry" @click="retry">重试</button>
        </p>
      </header>

      <div class="columns">
        <section data-testid="home-jobs">
          <div class="heading">
            <h2>推荐岗位</h2>
            <span v-if="snapshot && !sectionFailed('jobs')">{{ snapshot.jobs.length }} 个</span>
            <button data-testid="home-jobs-all" @click="openJobs">查看全部岗位</button>
          </div>
          <p v-if="sectionFailed('jobs')" class="warning" data-testid="home-jobs-error">
            岗位区读取失败（{{ sectionError("jobs")?.code }}） <button @click="retry">重试</button>
          </p>
          <div v-else-if="snapshot && !snapshot.jobs.length" class="empty">
            <svg width="46" height="46" viewBox="0 0 48 48" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true">
              <rect x="5" y="12" width="35" height="26" rx="5" />
              <path d="M16 12V9q0-3 3-3h7q3 0 3 3v3M5 21q13 5 21 3M21 22v5" />
              <circle cx="34" cy="32" r="8" /><path d="m40 38 6 6" />
            </svg>
            <p>手动找到的岗位也会出现在这里。</p>
            <button @click="openOperation">去找岗位</button>
          </div>
          <ul v-else>
            <li v-for="job in snapshot?.jobs" :key="job.jobId">
              <button class="entry job" data-testid="home-job-row" @click="openJobs">
                <span class="details">
                  <strong :title="job.title || job.jobId">{{ job.title || job.jobId }}</strong>
                  <span>{{ [job.company, job.platform, sourceLabel(job.source)].filter(Boolean).join(' · ') }}</span>
                </span>
                <span class="score">{{ typeof job.score === 'number' ? '匹配 ' + job.score : '' }}</span>
                <span :class="{ success: job.submitted }">{{ statusLabel(job) }}</span>
              </button>
            </li>
          </ul>
        </section>
        <aside>
          <section data-testid="home-pending">
            <div class="heading">
              <h2>待确认</h2>
              <span v-if="snapshot && !sectionFailed('pending')">{{ snapshot.pending.length }} 项</span>
              <button data-testid="home-pending-all" @click="openReview">去复核页</button>
            </div>
            <p v-if="sectionFailed('pending')" class="warning" data-testid="home-pending-error">
              待确认区读取失败（{{ sectionError("pending")?.code }}） <button @click="retry">重试</button>
            </p>
            <p v-else-if="snapshot && !snapshot.pending.length" class="quiet">没有待确认事项。</p>
            <ul v-else>
              <li v-for="item in snapshot?.pending" :key="item.approvalId">
                <button class="entry" data-testid="home-pending-row" @click="openReview">
                  <strong>{{ item.reason }}</strong>
                  <span v-if="item.target">{{ item.target }}</span>
                  <span>{{ localTime(item.createdAt) }}</span>
                  <span v-if="item.expired" class="warning">已失效，需重新确认</span>
                </button>
              </li>
            </ul>
          </section>
          <section data-testid="home-progress">
            <div class="heading">
              <h2>进展</h2>
              <span v-if="snapshot && !sectionFailed('progress')">{{ snapshot.progress.length }} 个任务</span>
              <button data-testid="home-progress-all" @click="openOperation">看任务</button>
            </div>
            <p v-if="sectionFailed('progress')" class="warning" data-testid="home-progress-error">
              进展区读取失败（{{ sectionError("progress")?.code }}） <button @click="retry">重试</button>
            </p>
            <p v-else-if="snapshot && !snapshot.progress.length" class="quiet">还没有进行中的任务。</p>
            <ul v-else>
              <li v-for="task in snapshot?.progress" :key="task.taskId">
                <button class="entry" data-testid="home-progress-row" @click="openOperation">
                  <strong class="task" :title="task.taskId">{{ task.taskId }}</strong>
                  <span>{{ stateLabel(task.state) }} · 已提交 {{ task.done }} / {{ task.total }}</span>
                  <progress v-if="task.total > 0" :value="task.done" :max="task.total" aria-label="提交进度" />
                  <span v-if="task.blockedReason" class="warning">阻塞：{{ task.blockedReason }}</span>
                </button>
              </li>
            </ul>
          </section>
        </aside>
      </div>
    </div>
  </div>
</template>

<style scoped>
.home {
  --paper: #fff;
  --ink: #26332F;
  --muted: #62736d;
  --line: #e3ece8;
  --mint: #F0FBF6;
  --accent: #197455;
  --warn: #a25118;
  container-type: inline-size;
  height: 100%;
  width: 100%;
  overflow-y: auto;
  background: var(--paper);
  color: var(--ink);
  font-size: 13px;
  font-variant-numeric: tabular-nums;
  overflow-wrap: anywhere;
}
.dark .home {
  --paper: #182320;
  --ink: #eff9f5;
  --muted: #abc1b9;
  --line: #334a42;
  --mint: #223d35;
  --accent: #86debc;
  --warn: #ffc187;
  color-scheme: dark;
}
.dark .flight { opacity: .72; }
.workspace { max-width: 1240px; margin: auto; padding: 16px clamp(16px, 3cqw, 40px) 36px; }
.toolbar, .heading { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; color: var(--muted); font-size: 12px; }
.toolbar { margin-bottom: 14px; }
.toolbar strong, h2 { font-size: 17px; color: var(--ink); font-weight: 650; }
.toolbar span, .heading button { margin-left: auto; }
select { max-width: 48%; background: var(--paper); border: 1px solid var(--line); border-radius: 7px; padding: 5px 8px; color: var(--ink); }
button { color: var(--accent); cursor: pointer; font-weight: 550; padding: 5px 0; }
button:hover { text-decoration: underline; }
:is(button, select):focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.hero { display: grid; grid-template-columns: 55% 45%; background: var(--mint); border-radius: 18px; overflow: hidden; }
.flight { grid-area: 1 / 2; align-self: end; width: 100%; height: 100%; min-height: 0; }
.copy { grid-area: 1 / 1; align-self: center; padding: 24px 0 24px clamp(20px, 3.5cqw, 46px); color: var(--muted); }
h1 { color: var(--ink); font-weight: 650; font-size: clamp(23px, 3cqw, 34px); margin: 6px 0; line-height: 1.35; }
.primary { background: #6BCBA6; color: #16362b; font-size: 14px; font-weight: 650; padding: 9px 23px; border-radius: 9px; margin-top: 13px; }
.primary:hover { background: #80d9b7; text-decoration: none; }
.columns { display: grid; grid-template-columns: minmax(0, 1.65fr) minmax(250px, 1fr); gap: 4cqw; margin-top: 24px; }
.heading { border-bottom: 1px solid var(--line); padding-bottom: 10px; }
aside section + section { margin-top: 22px; }
.quiet, .empty { color: var(--muted); padding: 20px 0; }
.empty { display: grid; justify-items: center; gap: 9px; padding-top: 38px; }
.empty svg { color: #64b79b; }
li + li { border-top: 1px solid var(--line); }
.entry, .details { display: grid; gap: 5px; min-width: 0; }
.entry { width: 100%; padding: 14px 4px; text-align: left; font-size: 12px; font-weight: 400; color: var(--muted); }
.entry:hover { background: var(--mint); text-decoration: none; }
.entry strong { color: var(--ink); font-size: 14px; font-weight: 600; }
.job { grid-template-columns: minmax(0, 1fr) 72px 86px; align-items: center; text-align: right; }
.details { text-align: left; }
.details strong { font-size: 15px; }
.details > *, .task { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.score, .success { color: var(--accent); font-weight: 600; }
.warning { color: var(--warn); padding-top: 6px; }
progress { width: 100%; height: 6px; accent-color: #55bc96; }
@container (max-width: 720px) {
  .columns { grid-template-columns: minmax(0, 1fr); }
  .hero { grid-template-columns: 62% 38%; }
}
@container (max-width: 460px) {
  .hero { grid-template-columns: 1fr; }
  .flight { grid-area: 2 / 1; width: 62%; justify-self: end; }
  .copy { padding: 18px 18px 0; }
  .job { grid-template-columns: minmax(0, 1fr) auto; }
  .details { grid-row: span 2; }
}
</style>
