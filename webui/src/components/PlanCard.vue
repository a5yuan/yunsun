<!--
  目标计划卡（YS-19 / ADR-0020）：挂在目标卡下方，展示当前目标的执行计划。

  约束：
  - 六态 `ready / running / paused / done / failed / obsolete` 各有明确说法；
    显示触发原因、目标版本、已完成/总步数、下一步；
  - 无合格岗位时只显示排除原因，不展示空计划，也不暗示会自动放宽城市/薪资；
  - `obsolete` 明说因目标版本变化废弃，旧卡片是历史，不能继续执行；
  - 暂停 / 继续请求保存中禁用按钮，失败保留原状态并可重试；
  - 切换目标后清理上一目标的计划，迟到的旧回包整包丢弃。
-->
<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { api, type Goal, type GoalPlan } from "@/api";
import { GlassButton, GlassCard } from "@/ui";

const props = withDefaults(defineProps<{ goalId?: string }>(), { goalId: "" });

const goals = ref<Goal[]>([]);
const currentGoal = ref<Goal | null>(null);
const plan = ref<GoalPlan | null>(null);
const excluded = ref<string[]>([]);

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

const CAUSE_LABELS: Record<string, string> = {
  start: "首次开始",
  due: "计划到期",
  feedback: "有效反馈",
  upstream: "上游任务完成",
  version: "目标版本变化",
};

const activeGoalId = computed(() => props.goalId || currentGoal.value?.id || "");

function stateLabel(state: string | null | undefined): string {
  if (!state) return "未知状态";
  return STATE_LABELS[state] || state;
}

function causeLabel(cause: string | null | undefined): string {
  if (!cause) return "未记录";
  return CAUSE_LABELS[cause] || cause;
}

/** 排除原因可能是字符串或对象：只拼可读字段，不把对象渲染成 [object Object]。 */
function reasonText(item: unknown): string {
  if (item === null || item === undefined) return "";
  if (typeof item === "string") return item.trim();
  if (typeof item === "number" || typeof item === "boolean") return String(item);
  if (typeof item === "object") {
    const obj = item as Record<string, unknown>;
    const text = obj.text || obj.reason || obj.message || obj.error;
    if (typeof text === "string" && text.trim()) return text.trim();
    const code = typeof obj.code === "string" ? obj.code.trim() : "";
    const field = typeof obj.field === "string" ? obj.field.trim() : "";
    const value = obj.value !== undefined && obj.value !== null ? String(obj.value) : "";
    if (field || code) {
      return [code, field, value].filter(Boolean).join(" · ");
    }
  }
  try {
    return JSON.stringify(item);
  } catch {
    return String(item);
  }
}

function normalizeReasons(raw: unknown): string[] {
  if (!raw) return [];
  const list = Array.isArray(raw) ? raw : [raw];
  return list.map(reasonText).filter(Boolean);
}

/** 有结果且不是 pending/running/failed 视为该步已完成。 */
function stepDone(step: { result?: unknown }): boolean {
  const result = step.result;
  if (result === null || result === undefined || result === false) return false;
  if (typeof result === "string") {
    const t = result.trim().toLowerCase();
    return !!t && !["pending", "running", "queued", "failed"].includes(t);
  }
  if (typeof result === "object") {
    const obj = result as Record<string, unknown>;
    const status = obj.status ?? obj.state;
    if (typeof status === "string") {
      const s = status.trim().toLowerCase();
      if (["pending", "running", "queued", "failed", "error"].includes(s)) return false;
    }
    return true;
  }
  return true;
}

const steps = computed(() => plan.value?.steps || []);
const doneCount = computed(() => steps.value.filter((s) => stepDone(s)).length);
const totalCount = computed(() => steps.value.length);

const canPause = computed(
  () => !!plan.value && (plan.value.state === "ready" || plan.value.state === "running"),
);
const canResume = computed(() => !!plan.value && plan.value.state === "paused");
const isObsolete = computed(() => plan.value?.state === "obsolete");

function clearPlanState() {
  plan.value = null;
  excluded.value = [];
  loadError.value = "";
  actionError.value = "";
  retryAction.value = null;
  busy.value = false;
  actionToken += 1;
}

async function loadForGoal(goalId?: string) {
  const token = ++loadToken;
  actionToken += 1;
  const requestedGoal = goalId || props.goalId || "";
  loading.value = true;
  plan.value = null;
  excluded.value = [];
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
    const plans = (res.plans || []).filter((p) => !p.goal_id || p.goal_id === gid);
    const active = plans.find((p) =>
      ["ready", "running", "paused"].includes(p.state),
    );
    const chosen =
      active ||
      plans
        .slice()
        .sort((a, b) => Number(b.created_at || 0) - Number(a.created_at || 0))[0] ||
      null;

    const reasons = normalizeReasons(
      res.excluded_reasons ?? chosen?.excluded_reasons ?? [],
    );
    excluded.value = reasons;

    // 无合格岗位：只展示排除原因，不显示空计划（零步计划没有可执行内容）。
    if (chosen && reasons.length > 0 && !(chosen.steps || []).length) {
      plan.value = null;
      return;
    }
    plan.value = chosen;
  } catch (e) {
    if (token !== loadToken) return;
    plan.value = null;
    excluded.value = [];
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

onMounted(() => {
  void loadForGoal(props.goalId || undefined);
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
            目标版本 v{{ plan.version }}
          </span>
          <span class="text-xs text-fg-muted" data-testid="plan-cause">
            触发原因：{{ causeLabel(plan.cause) }}
          </span>
          <span class="text-xs text-fg-muted" data-testid="plan-progress">
            已完成 {{ doneCount }} / {{ totalCount }} 步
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
          <template v-if="isObsolete">下一步：旧计划不再执行。</template>
          <template v-else-if="plan.next">下一步：{{ plan.next }}</template>
          <template v-else-if="plan.state === 'done'">下一步：计划已完成。</template>
          <template v-else-if="plan.state === 'failed'">下一步：请处理失败步骤或转手动复核。</template>
          <template v-else>下一步：等待调度器安排。</template>
        </p>

        <ul
          v-if="steps.length"
          class="grid gap-1 text-xs text-fg-muted"
          data-testid="plan-steps"
        >
          <li
            v-for="step in steps"
            :key="step.seq"
            class="flex items-center gap-2 flex-wrap"
            :data-testid="`plan-step-${step.seq}`"
          >
            <span class="text-fg-subtle">#{{ step.seq }}</span>
            <span class="font-medium text-fg">{{ step.skill }}</span>
            <span v-if="step.task_id" class="text-fg-subtle">任务 {{ step.task_id }}</span>
            <span
              class="text-[11px] px-1.5 py-0.5 rounded-full bg-bg-raised text-fg-muted"
            >
              {{ stepDone(step) ? "已完成" : "待执行" }}
            </span>
          </li>
        </ul>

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

      <div
        v-else-if="excluded.length"
        class="rounded-xl border border-border bg-bg-raised/40 p-3 flex flex-col gap-1.5"
        data-testid="plan-excluded"
      >
        <h3 class="text-xs font-semibold text-fg">没有合格岗位，未生成空计划</h3>
        <ul class="text-xs text-fg-muted list-disc pl-4 grid gap-1">
          <li v-for="(reason, idx) in excluded" :key="`excl-${idx}`">
            {{ reason }}
          </li>
        </ul>
        <p class="text-[11px] text-fg-subtle">
          不会自动放宽城市或薪资；调整目标硬条件后按新版本重新匹配。
        </p>
      </div>

      <p v-else class="text-xs text-fg-muted" data-testid="plan-empty">
        还没有执行计划：首次开始、计划到期、有效反馈或上游任务完成时由调度器生成。
      </p>
    </div>
  </GlassCard>
</template>
