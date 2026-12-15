<!--
  求职策略三档（YS-28）：广泛探索 / 均衡推荐 / 精准匹配。

  两条必须写清的口径：

  1. **保存带 expected_version**。后端按目标版本事务比对，不一致回 409
     `VERSION_CONFLICT`；界面这时只提示「目标已被修改，请刷新」，**保留用户的选择**，
     不自动回退到旧值，也不假装保存成功。
  2. **影响预览是本地估算**，只按当前版本已有的评估分数分三堆（候选 / 待核实 /
     低于门槛），不调模型、不发请求。真实硬性排除以后端 `rank_jobs` 为准，
     目前没有 HTTP 排行端点，所以文案必须写「估算」，不能写成「已排除」。
-->
<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { api, type Goal, type StrategyName } from "@/api";
import { GlassButton, GlassCard } from "@/ui";
import {
  STRATEGY_ORDER,
  STRATEGY_RANGES,
  isStrategyName,
  isVersionConflict,
  normalizeSnapshot,
  previewStrategyImpact,
  type StrategyImpact,
  type WorkspaceJob,
} from "@/utils/homeWorkspace";

const props = withDefaults(defineProps<{ goalId?: string }>(), { goalId: "" });

const goalId = ref(props.goalId);
const goals = ref<Goal[]>([]);
const strategy = ref<StrategyName>("balanced");
const savedStrategy = ref<StrategyName>("balanced");
const version = ref<number | null>(null);
const jobs = ref<WorkspaceJob[]>([]);
const loading = ref(false);
const busy = ref(false);
const loadError = ref("");
const saveError = ref("");
const conflict = ref(false);
const reviewNotice = ref("");

const selected = (name: StrategyName) => {
  strategy.value = name;
  // 用户改了选择就不再挂着上次的错误，避免「改完还红着」
  saveError.value = "";
  conflict.value = false;
};

const impact = computed<StrategyImpact>(() =>
  previewStrategyImpact(jobs.value, strategy.value),
);

const dirty = computed(() => strategy.value !== savedStrategy.value);

function applyStrategyResult(res: {
  strategy?: StrategyName;
  version?: number;
  current_version?: number;
}) {
  if (isStrategyName(res.strategy)) {
    strategy.value = res.strategy;
    savedStrategy.value = res.strategy;
  }
  const v = typeof res.version === "number" ? res.version : res.current_version;
  if (typeof v === "number") version.value = v;
}

async function loadGoals() {
  try {
    const res = await api.getGoals();
    if (!res.ok) return;
    goals.value = res.goals || [];
    if (!goalId.value) {
      const current =
        goals.value.find((g) => g.status === "active") || goals.value[0] || null;
      goalId.value = current ? current.id : "";
    }
  } catch {
    /* 读不到目标就停在「手动模式」，不弹错误条（首页会报） */
  }
}

async function load() {
  if (!goalId.value) {
    version.value = null;
    jobs.value = [];
    return;
  }
  loading.value = true;
  loadError.value = "";
  try {
    const res = await api.getGoalStrategy(goalId.value);
    if (!res.ok) throw new Error(res.error || "策略读取失败");
    applyStrategyResult(res);
    await loadJobs();
  } catch (e) {
    loadError.value = e instanceof Error ? e.message : String(e);
  } finally {
    loading.value = false;
  }
}

/** 影响预览只看只读快照，不用评估端点、不触发任何模型调用。 */
async function loadJobs() {
  try {
    const payload = await api.getWorkspaceSnapshot({
      goalId: goalId.value,
      version: version.value ?? undefined,
      limit: 50,
    });
    const snap = normalizeSnapshot(payload, version.value);
    jobs.value = snap.jobs;
  } catch {
    // 预览读不到就退化成 0，不影响三档保存
    jobs.value = [];
  }
}

async function save() {
  if (!goalId.value || version.value === null || busy.value) return;
  busy.value = true;
  saveError.value = "";
  conflict.value = false;
  reviewNotice.value = "";
  try {
    const res = await api.putGoalStrategy(goalId.value, {
      expected_version: version.value,
      strategy: strategy.value,
    });
    if (res.ok) {
      const changed = res.changed !== false;
      applyStrategyResult({ strategy: res.strategy, version: res.version });
      if (changed && (res.review_required || (res.needs_review_plans || []).length)) {
        reviewNotice.value = `策略已改为「${STRATEGY_RANGES[savedStrategy.value].label}」，旧计划需复核（${
          (res.needs_review_plans || []).length
        } 个）`;
      } else if (changed) {
        reviewNotice.value = `策略已改为「${STRATEGY_RANGES[savedStrategy.value].label}」`;
      } else {
        reviewNotice.value = "策略未变化，未升版本";
      }
      await loadJobs();
      return;
    }
    if (isVersionConflict(res)) {
      // 保留用户的选择：只提示刷新，不把选择改回去
      conflict.value = true;
      saveError.value = res.error || "目标已被修改，请刷新后重试";
      return;
    }
    saveError.value = res.error || "策略保存失败";
  } catch (e) {
    saveError.value = e instanceof Error ? e.message : String(e);
  } finally {
    busy.value = false;
  }
}

/** 刷新：重读策略与版本（用户的选择仍在，可再点保存） */
async function refreshVersion() {
  const keep = strategy.value;
  await load();
  // 冲突后刷新只更新版本与已保存值；用户刚选的那一档必须保留，
  // 否则「选择已保留，刷新后可再保存」就成了空话。
  if (isStrategyName(keep)) strategy.value = keep;
  conflict.value = false;
  saveError.value = "";
}

watch(
  () => props.goalId,
  (next) => {
    if (next && next !== goalId.value) {
      goalId.value = next;
      strategy.value = "balanced";
      savedStrategy.value = "balanced";
      reviewNotice.value = "";
      void load();
    }
  },
);

async function refreshAfterGoalChange() {
  // 目标被建出来/改了版本：重读目标列表与策略，不能一直停在「还没有目标」。
  await loadGoals();
  await load();
}

onMounted(async () => {
  window.addEventListener("boss:goal-saved", refreshAfterGoalChange);
  await loadGoals();
  await load();
});
onBeforeUnmount(() => {
  window.removeEventListener("boss:goal-saved", refreshAfterGoalChange);
});
</script>

<template>
  <GlassCard class="strategy-panel" data-testid="strategy-panel">
    <div class="flex flex-col gap-3">
      <div class="flex items-baseline gap-2 flex-wrap">
        <h2 class="text-sm font-semibold text-fg">求职策略</h2>
        <span v-if="version !== null" class="text-xs text-fg-muted" data-testid="strategy-version">
          目标版本 v{{ version }}
        </span>
        <span class="text-xs text-fg-subtle">
          三档只改推荐范围与分析深度，不放宽硬条件、预算和权限。
        </span>
      </div>

      <p
        v-if="!goalId"
        class="text-xs text-fg-subtle"
        data-testid="strategy-no-goal"
      >
        还没有目标，策略随目标生效。先创建目标再选三档。
      </p>

      <p v-else-if="loadError" class="flex items-center gap-2 text-xs text-rose-500" role="alert" data-testid="strategy-error">
        <span>{{ loadError }}</span>
        <GlassButton size="sm" variant="ghost" data-testid="strategy-retry" @click="load">
          重试
        </GlassButton>
      </p>
      <p v-else-if="loading" class="text-xs text-fg-subtle" data-testid="strategy-loading">
        读取策略中…
      </p>

      <template v-if="goalId">
        <div class="grid gap-2 sm:grid-cols-3" role="radiogroup" aria-label="求职策略">
          <button
            v-for="name in STRATEGY_ORDER"
            :key="name"
            type="button"
            role="radio"
            class="strategy-option rounded-md px-3 py-2 text-left"
            :class="{ 'is-on': strategy === name }"
            :aria-checked="strategy === name"
            :data-testid="`strategy-option-${name}`"
            @click="selected(name)"
          >
            <div class="text-xs font-semibold text-fg">{{ STRATEGY_RANGES[name].label }}</div>
            <div class="text-[11px] text-fg-subtle">{{ STRATEGY_RANGES[name].hint }}</div>
            <div class="mt-1 text-[11px] text-fg-subtle">
              门槛 {{ STRATEGY_RANGES[name].minScore }} 分 · 覆盖
              {{ Math.round(STRATEGY_RANGES[name].coverage * 100) }}%
            </div>
          </button>
        </div>

        <!-- 影响预览：本地按当前版本评估分数估算，不调模型 -->
        <div class="flex flex-wrap items-baseline gap-3 text-xs" data-testid="strategy-impact">
          <span class="text-fg-muted">影响预览（估算）</span>
          <span data-testid="strategy-impact-candidate">候选 {{ impact.candidate }}</span>
          <span data-testid="strategy-impact-unknown" class="text-fg-subtle">
            待核实 {{ impact.unknown }}
          </span>
          <span data-testid="strategy-impact-excluded" class="text-fg-subtle">
            低于门槛 {{ impact.excluded }}
          </span>
          <span class="text-[11px] text-fg-subtle">
            共 {{ impact.total }} 个已评估岗位；硬性排除以后端排序为准
          </span>
        </div>

        <div class="flex flex-wrap items-center gap-2">
          <GlassButton
            size="sm"
            variant="solid"
            :disabled="busy || !dirty"
            data-testid="strategy-save"
            @click="save"
          >
            保存策略
          </GlassButton>
          <GlassButton
            v-if="conflict"
            size="sm"
            variant="ghost"
            data-testid="strategy-refresh"
            @click="refreshVersion"
          >
            刷新版本
          </GlassButton>
          <span v-if="conflict" class="text-xs text-amber-500" data-testid="strategy-conflict">
            {{ saveError }}（选择已保留，刷新后可再保存）
          </span>
          <span v-else-if="saveError" class="text-xs text-rose-500" data-testid="strategy-save-error">
            {{ saveError }}
          </span>
          <span v-else-if="reviewNotice" class="text-xs text-fg-subtle" data-testid="strategy-notice">
            {{ reviewNotice }}
          </span>
        </div>
      </template>
    </div>
  </GlassCard>
</template>

<style scoped>
.strategy-option {
  border: 1px solid var(--glass-border);
  background: var(--glass-bg);
  transition: border-color 0.15s ease, background 0.15s ease;
}
.strategy-option.is-on {
  border-color: var(--brand, #3b82f6);
  background: color-mix(in srgb, var(--brand, #3b82f6) 12%, transparent);
}
</style>
