<!--
  目标计划卡（YS-19 / ADR-0020）：挂在目标卡下方，展示当前目标的执行计划。

  字段以真实后端 `server/routes_plans.py` + `src/planner_service.py:_plan()` 为准：
  `{id, goalId, goalVersion, eventId, state, createdAt, dueAt, steps[], rationale, runs}`；
  步骤是 `{id, skill, skillVersion, jobId, after[]}`，`runs` 是 `步骤 id → 任务 id` 的映射。
  后端**没有** `cause` / `next` / `excluded_reasons`：卡片不编造这些字段，
  触发看 `eventId`，下一步从 `state` + `steps` / `runs` 推出来。

  约束：
  - 六态 `ready / running / paused / done / failed / obsolete` 各有明确说法；
    显示目标版本（`goalVersion`）、已启动/总步数（按 `runs` 计）、下一步与任务映射；
  - `obsolete` 明说因目标版本变化废弃，旧卡片是历史，不能继续执行；
  - 暂停 / 继续请求保存中禁用按钮，失败保留原状态并可重试；
  - 切换目标后清理上一目标的计划，迟到的旧回包整包丢弃。
-->
<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { api, type Goal, type GoalPlan } from "@/api";
import { GlassButton, GlassCard } from "@/ui";

const props = withDefaults(defineProps<{ goalId?: string }>(), { goalId: "" });

const goals = ref<Goal[]>([]);
const currentGoal = ref<Goal | null>(null);
const plan = ref<GoalPlan | null>(null);

const loading = ref(false);
const loadError = ref("");
const busy = ref(false);
const actionError = ref("");
const retryAction = ref<"pause" | "resume" | null>(null);

let loadToken = 0;
let actionToken = 0;

const STATE_LABELS: Record<string, string> = {
  ready: "等待触发",
  running: "执行中",
  paused: "已暂停",
  done: "已完成",
  failed: "需处理",
  obsolete: "已废弃",
};

const activeGoalId = computed(() => props.goalId || currentGoal.value?.id || "");

function stateLabel(state: string | null | undefined): string {
  if (!state) return "未知状态";
  return STATE_LABELS[state] || state;
}

const steps = computed(() => plan.value?.steps || []);

/** 步骤 ID → 任务 ID 映射（后端 runs）；没有映射 = 该步还没启动过。 */
const runs = computed<Record<string, string>>(() => {
  const r = plan.value?.runs;
  return r && typeof r === "object" ? r : {};
});

function taskIdOf(stepId: string): string {
  return runs.value[stepId] || "";
}

/** 进度按 runs 计：已启动步数 / 总步数（不是「已完成」，runs 里不记成败）。 */
const runCount = computed(
  () => steps.value.filter((s) => !!s.id && !!runs.value[s.id]).length,
);
const totalCount = computed(() => steps.value.length);

/** 下一步从真实字段推导：第一个还没启动的步骤；否则看状态。 */
const nextText = computed(() => {
  const p = plan.value;
  if (!p) return "";
  if (p.state === "obsolete") return "旧计划不再执行。";
  const pending = steps.value.find((s) => !!s.id && !runs.value[s.id]);
  if (pending) {
    const job = pending.jobId ? ` · 岗位 ${pending.jobId}` : "";
    return `${pending.skill}${job}`;
  }
  if (p.state === "done") return "计划已完成。";
  if (p.state === "failed") return "请处理失败步骤或转手动复核。";
  if (p.state === "paused") return "计划已暂停，继续后从下一步接着跑。";
  return "等待调度器安排。";
});

const canPause = computed(
  () => !!plan.value && (plan.value.state === "ready" || plan.value.state === "running"),
);
const canResume = computed(() => !!plan.value && plan.value.state === "paused");
const isObsolete = computed(() => plan.value?.state === "obsolete");

function clearPlanState() {
  plan.value = null;
  loadError.value = "";
  actionError.value = "";
  retryAction.value = null;
  busy.value = false;
  actionToken += 1;
}

function planGoalId(p: GoalPlan): string {
  return String(p.goalId || (p as Record<string, unknown>).goal_id || "");
}

async function loadForGoal(goalId?: string) {
  const token = ++loadToken;
  actionToken += 1;
  const requestedGoal = goalId || props.goalId || "";
  loading.value = true;
  plan.value = null;
  loadError.value = "";
  actionError.value = "";
  retryAction.value = null;
  busy.value = false;
  try {
    let gid = requestedGoal;
    if (!gid) {
      const goalsRes = await api.getGoals();
      if (token !== loadToken) return;
      if (!goalsRes || goalsRes.ok === false) {
        throw new Error((goalsRes && goalsRes.error) || "目标读取失败");
      }
      goals.value = goalsRes.goals || [];
      const current =
        goals.value.find((g) => g.status === "active") || goals.value[0] || null;
      currentGoal.value = current;
      gid = current?.id || "";
    }
    if (!gid) return;

    const res = await api.getGoalPlans(gid);
    // 切目标后旧回包必须整包丢弃，不能画到新目标下。
    if (token !== loadToken || gid !== (props.goalId || currentGoal.value?.id || gid)) {
      return;
    }
    if (!res || res.ok === false) {
      throw new Error((res && res.error) || "计划读取失败");
    }
    const plans = (res.plans || []).filter((p) => {
      const pg = planGoalId(p);
      return !pg || pg === gid;
    });
    const active = plans.find((p) =>
      ["ready", "running", "paused"].includes(p.state),
    );
    const chosen =
      active ||
      plans
        .slice()
        .sort((a, b) => Number(b.createdAt || 0) - Number(a.createdAt || 0))[0] ||
      null;
    plan.value = chosen;
  } catch (e) {
    if (token !== loadToken) return;
    plan.value = null;
    loadError.value = `计划读取失败：${e instanceof Error ? e.message : String(e)}`;
  } finally {
    if (token === loadToken) loading.value = false;
  }
}

async function act(action: "pause" | "resume") {
  const target = plan.value;
  if (!target || busy.value) return;
  const token = ++actionToken;
  const loadAtStart = loadToken;
  const goalAtStart = activeGoalId.value;
  busy.value = true;
  actionError.value = "";
  retryAction.value = null;
  try {
    const res =
      action === "pause"
        ? await api.pausePlan(target.id)
        : await api.resumePlan(target.id);
    // 目标已切换 / 计划已重载 / 已有新动作：迟到回包丢弃。
    if (token !== actionToken || loadAtStart !== loadToken) return;
    if (goalAtStart !== activeGoalId.value || plan.value?.id !== target.id) return;
    if (!res || res.ok === false) {
      throw new Error((res && res.error) || "计划状态未保存");
    }
    if (!res.plan) throw new Error("后端没有返回更新后的计划");
    if (res.plan.id && res.plan.id !== target.id) {
      throw new Error("返回的计划与当前计划不一致");
    }
    plan.value = res.plan;
  } catch (e) {
    if (token !== actionToken || loadAtStart !== loadToken) return;
    if (goalAtStart !== activeGoalId.value || plan.value?.id !== target.id) return;
    // 失败保留原状态，绝不提前说成已暂停 / 已继续。
    actionError.value =
      `未能${action === "pause" ? "暂停" : "继续"}：` +
      `${e instanceof Error ? e.message : String(e)}。` +
      `计划仍是「${stateLabel(target.state)}」。`;
    retryAction.value = action;
  } finally {
    if (token === actionToken) busy.value = false;
  }
}

function retry() {
  if (retryAction.value) void act(retryAction.value);
}

watch(
  () => props.goalId,
  (next, prev) => {
    if (next !== prev) {
      clearPlanState();
      void loadForGoal(next || undefined);
    }
  },
);

function onGoalSavedElsewhere() {
  // v-show 常驻：目标新建/升版后要重读计划，否则一直显示旧目标/空计划。
  void loadForGoal(props.goalId || undefined);
}

onMounted(() => {
  window.addEventListener("boss:goal-saved", onGoalSavedElsewhere);
  void loadForGoal(props.goalId || undefined);
});
onBeforeUnmount(() => {
  window.removeEventListener("boss:goal-saved", onGoalSavedElsewhere);
});

defineExpose({ loadForGoal, retry });
</script>

<template>
  <GlassCard class="mx-4 mt-3 plan-card" data-testid="plan-card">
    <div class="flex flex-col gap-3">
      <div class="flex items-baseline gap-2 flex-wrap">
        <h2 class="text-sm font-semibold text-fg">执行计划</h2>
        <span class="text-xs text-fg-subtle">
          首版只从本地岗位产生推荐，不开启沟通、不提交申请；没有合格岗位时不会自动放宽城市或薪资。
        </span>
      </div>

      <p
        v-if="loadError"
        class="flex items-center gap-2 text-xs text-rose-500"
        role="alert"
        data-testid="plan-error"
      >
        <span>{{ loadError }}</span>
        <GlassButton
          size="sm"
          variant="ghost"
          :disabled="loading"
          data-testid="plan-reload"
          @click="loadForGoal()"
        >
          重试
        </GlassButton>
      </p>

      <p v-else-if="loading" class="text-xs text-fg-subtle" data-testid="plan-loading">
        读取计划中…
      </p>

      <template v-else-if="plan">
        <div class="flex items-center gap-3 flex-wrap" data-testid="plan-summary">
          <span
            class="text-xs px-2 py-0.5 rounded-full bg-bg-raised text-fg-muted"
            data-testid="plan-state"
          >
            {{ stateLabel(plan.state) }}
          </span>
          <span class="text-xs text-fg-muted" data-testid="plan-version">
            目标版本 v{{ plan.goalVersion }}
          </span>
          <span
            v-if="plan.eventId"
            class="text-xs text-fg-muted"
            data-testid="plan-event"
          >
            触发事件：{{ plan.eventId }}
          </span>
          <span class="text-xs text-fg-muted" data-testid="plan-progress">
            已启动 {{ runCount }} / {{ totalCount }} 步
          </span>
          <span class="flex-1" />
          <GlassButton
            v-if="canPause"
            size="sm"
            variant="ghost"
            :disabled="busy"
            data-testid="plan-pause"
            @click="act('pause')"
          >
            {{ busy ? "保存中…" : "暂停" }}
          </GlassButton>
          <GlassButton
            v-if="canResume"
            size="sm"
            variant="ghost"
            :disabled="busy"
            data-testid="plan-resume"
            @click="act('resume')"
          >
            {{ busy ? "保存中…" : "继续" }}
          </GlassButton>
        </div>

        <p
          v-if="isObsolete"
          class="text-xs text-amber-600"
          data-testid="plan-obsolete-note"
        >
          目标版本已变化，这份旧计划已废弃并标为历史，不能继续执行；新版本会按新条件重新生成计划。
        </p>

        <p class="text-xs text-fg-muted" data-testid="plan-next">
          下一步：{{ nextText }}
        </p>

        <ul
          v-if="steps.length"
          class="grid gap-1 text-xs text-fg-muted"
          data-testid="plan-steps"
        >
          <li
            v-for="(step, idx) in steps"
            :key="step.id || idx"
            class="flex items-center gap-2 flex-wrap"
            :data-testid="`plan-step-${step.id || idx}`"
          >
            <span class="text-fg-subtle">#{{ idx + 1 }}</span>
            <span class="font-medium text-fg">{{ step.skill }}</span>
            <span v-if="step.jobId" class="text-fg-subtle">岗位 {{ step.jobId }}</span>
            <span v-if="taskIdOf(step.id)" class="text-fg-subtle">
              任务 {{ taskIdOf(step.id) }}
            </span>
            <span
              class="text-[11px] px-1.5 py-0.5 rounded-full bg-bg-raised text-fg-muted"
            >
              {{ taskIdOf(step.id) ? "已启动" : "待执行" }}
            </span>
          </li>
        </ul>

        <p
          v-if="plan.rationale"
          class="text-[11px] text-fg-subtle"
          data-testid="plan-rationale"
        >
          计划理由：{{ plan.rationale }}
        </p>

        <p
          v-if="actionError"
          class="text-xs text-rose-500"
          role="alert"
          data-testid="plan-error"
        >
          {{ actionError }}
        </p>
        <GlassButton
          v-if="retryAction"
          size="sm"
          variant="ghost"
          :disabled="busy"
          data-testid="plan-retry"
          @click="retry"
        >
          {{ retryAction === "pause" ? "重试暂停" : "重试继续" }}
        </GlassButton>
      </template>

      <p v-else class="text-xs text-fg-muted" data-testid="plan-empty">
        还没有执行计划：首次开始、计划到期、有效反馈或上游任务完成时由调度器生成。
      </p>
    </div>
  </GlassCard>
</template>
