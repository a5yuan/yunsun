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
import { GlassButton, GlassCard } from "@/ui";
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
const goalsLoaded = ref(false);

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
    goalsLoaded.value = true;
  } catch (e) {
    // 目标读不到不影响手动视图：首页仍要能看未归类结果
    goals.value = [];
    goalsLoaded.value = true;
    loadError.value = e instanceof Error ? e.message : String(e);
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
  void loadGoals().then(() => loadSnapshot());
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
</script>

<template>
  <div class="flex h-full w-full flex-col gap-4 overflow-y-auto p-4" data-testid="home-page">
    <!-- 页头：目标名 + 版本 + 最近更新时间；没有目标就明说手动视图 -->
    <GlassCard data-testid="home-header">
      <div class="flex flex-wrap items-baseline gap-3">
        <h1 class="text-base font-semibold text-fg">首页</h1>
        <span v-if="activeGoal" class="text-xs text-fg-muted" data-testid="home-goal">
          {{ activeGoal.title }} · v{{ activeGoal.version }}
        </span>
        <span v-else class="text-xs text-fg-muted" data-testid="home-manual">
          未设目标，显示未归类的手动结果
        </span>
        <span class="text-xs text-fg-subtle" data-testid="home-asof">
          快照时间 {{ localTime(snapshot?.asOf) }}
        </span>
        <span class="flex-1" />
        <select
          v-if="goals.length > 1"
          class="rounded-md bg-bg-raised px-2 py-1 text-xs text-fg"
          data-testid="home-goal-select"
          :value="activeGoalId"
          @change="selectGoal(($event.target as HTMLSelectElement).value)"
        >
          <option value="">手动结果（未归类）</option>
          <option v-for="g in goals" :key="g.id" :value="g.id">
            {{ g.title }} · v{{ g.version }}
          </option>
        </select>
      </div>

      <!-- 无模型：说清楚能做/不能做，不开配置弹窗（YS-20） -->
      <p
        v-if="snapshot && snapshot.assistant === false"
        class="mt-2 text-xs text-fg-subtle"
        data-testid="home-no-model"
      >
        未配置模型，手动结果仍可用。智能推荐会为空，手动岗位、待确认和进展照常显示。
      </p>
      <p
        v-if="snapshot && snapshot.versionStale"
        class="mt-2 text-xs text-amber-500"
        data-testid="home-version-stale"
      >
        目标已被修改，已按最新版本 v{{ snapshot.version }} 重新读取。
      </p>

      <p
        v-if="loadError"
        class="mt-2 flex items-center gap-2 text-xs text-rose-500"
        role="alert"
        data-testid="home-error"
      >
        <span>{{ loadError }}</span>
        <GlassButton size="sm" variant="ghost" data-testid="home-retry" @click="retry">
          重试
        </GlassButton>
      </p>
      <p v-else-if="loading" class="mt-2 text-xs text-fg-subtle" data-testid="home-loading">
        读取中…
      </p>
    </GlassCard>

    <!-- 三区：推荐岗位 / 待确认 / 进展 -->
    <div class="grid gap-4 lg:grid-cols-3">
      <!-- 推荐岗位 -->
      <GlassCard data-testid="home-jobs">
        <div class="flex items-baseline gap-2">
          <h2 class="text-sm font-semibold text-fg">推荐岗位</h2>
          <span class="text-xs text-fg-subtle">{{ snapshot?.jobs.length || 0 }} 个</span>
          <span class="flex-1" />
          <GlassButton size="sm" variant="ghost" data-testid="home-jobs-all" @click="openJobs">
            查看全部岗位
          </GlassButton>
        </div>
        <p
          v-if="sectionFailed('jobs')"
          class="mt-2 text-xs text-rose-500"
          data-testid="home-jobs-error"
        >
          岗位区读取失败（{{ sectionError("jobs")?.code }}），其它区仍可用
        </p>
        <p v-else-if="!loading && !snapshot?.jobs.length" class="mt-2 text-xs text-fg-subtle">
          没有匹配岗位。手动找到的岗位也会出现在这里。
        </p>
        <ul class="mt-2 flex flex-col gap-2">
          <li
            v-for="job in snapshot?.jobs || []"
            :key="job.jobId"
            class="cursor-pointer rounded-md px-2 py-1 hover:bg-bg-raised"
            data-testid="home-job-row"
            @click="openJobs"
          >
            <div class="flex items-baseline gap-2">
              <span class="truncate text-xs text-fg">{{ job.title || job.jobId }}</span>
              <span class="text-[11px] text-fg-subtle">{{ sourceLabel(job.source) }}</span>
              <span class="flex-1" />
              <span class="text-[11px] text-fg-subtle">{{ job.platform || "—" }}</span>
            </div>
            <div class="flex items-baseline gap-2 text-[11px] text-fg-subtle">
              <span>{{ statusLabel(job) }}</span>
              <span v-if="typeof job.score === 'number'">匹配 {{ job.score }}</span>
            </div>
          </li>
        </ul>
      </GlassCard>

      <!-- 待确认 -->
      <GlassCard data-testid="home-pending">
        <div class="flex items-baseline gap-2">
          <h2 class="text-sm font-semibold text-fg">待确认</h2>
          <span class="text-xs text-fg-subtle">{{ snapshot?.pending.length || 0 }} 项</span>
          <span class="flex-1" />
          <GlassButton size="sm" variant="ghost" data-testid="home-pending-all" @click="openReview">
            去复核页
          </GlassButton>
        </div>
        <p
          v-if="sectionFailed('pending')"
          class="mt-2 text-xs text-rose-500"
          data-testid="home-pending-error"
        >
          待确认区读取失败（{{ sectionError("pending")?.code }}），其它区仍可用
        </p>
        <p v-else-if="!loading && !snapshot?.pending.length" class="mt-2 text-xs text-fg-subtle">
          没有待确认事项。
        </p>
        <!-- 首页不提供批量同意：点一行只是跳到原任务 -->
        <ul class="mt-2 flex flex-col gap-2">
          <li
            v-for="item in snapshot?.pending || []"
            :key="item.approvalId"
            class="cursor-pointer rounded-md px-2 py-1 hover:bg-bg-raised"
            data-testid="home-pending-row"
            @click="openReview"
          >
            <div class="flex items-baseline gap-2">
              <span class="truncate text-xs text-fg">{{ item.reason }}</span>
              <span class="flex-1" />
              <span class="text-[11px] text-fg-subtle">{{ localTime(item.createdAt) }}</span>
            </div>
            <div class="flex items-baseline gap-2 text-[11px] text-fg-subtle">
              <span v-if="item.target">{{ item.target }}</span>
              <span v-if="item.expired" class="text-amber-500">已失效，需重新确认</span>
            </div>
          </li>
        </ul>
      </GlassCard>

      <!-- 进展 -->
      <GlassCard data-testid="home-progress">
        <div class="flex items-baseline gap-2">
          <h2 class="text-sm font-semibold text-fg">进展</h2>
          <span class="text-xs text-fg-subtle">{{ snapshot?.progress.length || 0 }} 个任务</span>
          <span class="flex-1" />
          <GlassButton size="sm" variant="ghost" data-testid="home-progress-all" @click="openOperation">
            看任务
          </GlassButton>
        </div>
        <p
          v-if="sectionFailed('progress')"
          class="mt-2 text-xs text-rose-500"
          data-testid="home-progress-error"
        >
          进展区读取失败（{{ sectionError("progress")?.code }}），其它区仍可用
        </p>
        <p v-else-if="!loading && !snapshot?.progress.length" class="mt-2 text-xs text-fg-subtle">
          还没有进行中的任务。
        </p>
        <ul class="mt-2 flex flex-col gap-2">
          <li
            v-for="task in snapshot?.progress || []"
            :key="task.taskId"
            class="cursor-pointer rounded-md px-2 py-1 hover:bg-bg-raised"
            data-testid="home-progress-row"
            @click="openOperation"
          >
            <div class="flex items-baseline gap-2">
              <span class="truncate text-xs text-fg">{{ task.taskId }}</span>
              <span class="text-[11px] text-fg-subtle">{{ stateLabel(task.state) }}</span>
              <span class="flex-1" />
              <span class="text-[11px] text-fg-subtle">
                已提交 {{ task.done }} / {{ task.total }}
              </span>
            </div>
            <div v-if="task.blockedReason" class="text-[11px] text-amber-500">
              阻塞：{{ task.blockedReason }}
            </div>
          </li>
        </ul>
      </GlassCard>
    </div>
  </div>
</template>
