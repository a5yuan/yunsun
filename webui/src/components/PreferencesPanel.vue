<!--
  目标偏好面板（YS-17 / ADR-0020 决策 05、10）。

  偏好只是当前目标下的软排序倾向，不是事实、硬条件或投递授权：
  - 两栏分开「我确认的」与「根据反馈推测」；推测项显示初始可信度与衰减后权重，
    依据可展开（来源岗位 / 反馈时间 / 可信度），界面不展示简历路径或密钥；
  - 确认、纠正、撤销、删除都带乐观锁修订号；保存中锁定当前行，失败保留编辑稿
    并显示错误；撤销=复制上一版，界面只用回执同步；删除前说明不可撤销且不动
    原复核记录；
  - 学习开关失败保留原状态；关闭时明确提示「迟到反馈不会写入」；
  - 切换目标先清空上一目标的条目与编辑稿，并把迟到的旧目标回包丢弃。
-->
<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import { api, type Goal, type PreferenceEntry } from "@/api";
import { GlassButton, GlassCard, GlassInput, GlassToggle } from "@/ui";

const goals = ref<Goal[]>([]);
const goalsLoading = ref(false);
const goalsError = ref("");
const currentGoalId = ref("");

const entries = ref<PreferenceEntry[]>([]);
const learning = ref(false);
const learningBusy = ref(false);
const learningError = ref("");

const loading = ref(false);
const loadError = ref("");

const busyId = ref("");
const editingId = ref("");
const draft = ref("");
const pendingDeleteId = ref("");
const rowErrors = ref<Record<string, string>>({});
const expanded = ref<Record<string, boolean>>({});

let loadToken = 0;

const KEY_LABELS: Record<string, string> = {
  work_mode: "工作方式",
  job_type: "工作类型",
  company_size: "公司规模",
  company_stage: "融资阶段",
  industry: "行业",
  salary: "薪资",
  salary_range: "薪资区间",
  benefits: "福利",
  shift: "班次",
  overtime: "加班",
  travel: "出差",
  remote: "远程",
  team_size: "团队规模",
  management: "管理岗",
};

const BLOCKED_LABELS: Record<string, string> = {
  LEARNING_OFF: "学习已关闭",
  SOURCE_UNAVAILABLE: "来源岗位不可用",
  LOW_WEIGHT: "权重低于 0.1",
  CONFIRMED_PREFERENCE: "已有手动确认项",
  HARD_CONDITION: "硬条件只能在目标编辑页修改",
};

const currentGoal = computed(
  () => goals.value.find((g) => g.id === currentGoalId.value) || null,
);

const goalTitle = (g: Goal | null) => (g ? g.query || g.title || g.id : "");

const keyLabel = (key: string) => KEY_LABELS[key] || key;

/** 展示固定两位小数；避免浮点尾巴。 */
const score = (value: unknown) => {
  const n = Number(value);
  return Number.isFinite(n) ? n.toFixed(2) : "0.00";
};

const utcText = (sec: unknown) => {
  const n = Number(sec);
  if (!Number.isFinite(n) || n <= 0) return "未知";
  const d = new Date(n * 1000);
  const pad = (v: number) => String(v).padStart(2, "0");
  return (
    `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ` +
    `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())} UTC`
  );
};

const sourceAvailable = (entry: PreferenceEntry) =>
  entry.source?.available === true && Boolean(entry.source?.job_id);

const blockedText = (entry: PreferenceEntry) => {
  const codes = entry.blocked_by || [];
  if (!codes.length) return "";
  return codes.map((c) => BLOCKED_LABELS[c] || c).join("、");
};

/** 只显示当前目标的条目（后端已按目标隔离，这里再兜一层）。 */
const currentEntries = computed(() =>
  entries.value.filter((e) => !e.goal_id || e.goal_id === currentGoalId.value),
);

const confirmed = computed(() =>
  currentEntries.value
    .filter((e) => e.kind === "confirmed")
    .slice()
    .sort(
      (a, b) =>
        keyLabel(a.key).localeCompare(keyLabel(b.key), "zh") ||
        a.id.localeCompare(b.id),
    ),
);

const inferred = computed(() =>
  currentEntries.value
    .filter((e) => e.kind === "inferred")
    .slice()
    .sort(
      (a, b) =>
        Number(b.weight ?? 0) - Number(a.weight ?? 0) ||
        a.key.localeCompare(b.key) ||
        a.id.localeCompare(b.id),
    ),
);

const columns = computed(() => [
  {
    kind: "confirmed" as const,
    title: "我确认的",
    testid: "pref-col-confirmed",
    items: confirmed.value,
  },
  {
    kind: "inferred" as const,
    title: "根据反馈推测",
    testid: "pref-col-inferred",
    items: inferred.value,
  },
]);

function clearGoalScopedState() {
  entries.value = [];
  expanded.value = {};
  rowErrors.value = {};
  editingId.value = "";
  draft.value = "";
  pendingDeleteId.value = "";
  busyId.value = "";
  loadError.value = "";
  learningError.value = "";
}

function upsertEntry(entry: PreferenceEntry) {
  if (entry.goal_id && entry.goal_id !== currentGoalId.value) return;
  const list = entries.value.slice();
  const at = list.findIndex((e) => e.id === entry.id);
  if (at >= 0) list.splice(at, 1, { ...list[at], ...entry });
  else list.push({ ...entry, goal_id: entry.goal_id || currentGoalId.value });
  entries.value = list;
}

function removeEntry(entryId: string) {
  entries.value = entries.value.filter((e) => e.id !== entryId);
}

async function loadPreferences(goalId: string) {
  const token = ++loadToken;
  loading.value = true;
  loadError.value = "";
  try {
    const res = await api.getGoalPreferences(goalId);
    // 切目标后迟到的旧回包必须丢弃，不能把上一目标的条目画到新目标下。
    if (token !== loadToken || goalId !== currentGoalId.value) return;
    if (!res || res.ok === false) {
      throw new Error((res && res.error) || "偏好读取失败");
    }
    const list = res.preferences || res.entries || [];
    entries.value = list
      .filter((e) => !e.goal_id || e.goal_id === goalId)
      .map((e) => ({ ...e, goal_id: e.goal_id || goalId }));
    if (typeof res.learning === "boolean") learning.value = res.learning;
  } catch (e) {
    if (token !== loadToken || goalId !== currentGoalId.value) return;
    entries.value = [];
    loadError.value = `偏好读取失败：${e instanceof Error ? e.message : String(e)}`;
  } finally {
    if (token === loadToken && goalId === currentGoalId.value) loading.value = false;
  }
}

function selectGoal(id: string) {
  if (!id || id === currentGoalId.value) return;
  currentGoalId.value = id;
  // 先清空上一目标的列表、编辑框和错误，再按新目标请求。
  clearGoalScopedState();
  void loadPreferences(id);
}

async function loadGoals() {
  goalsLoading.value = true;
  goalsError.value = "";
  try {
    const res = await api.getGoals();
    if (!res.ok) throw new Error(res.error || "目标读取失败");
    goals.value = res.goals || [];
    const first =
      goals.value.find((g) => g.status === "active") || goals.value[0] || null;
    if (!first) {
      currentGoalId.value = "";
      clearGoalScopedState();
      return;
    }
    currentGoalId.value = first.id;
    clearGoalScopedState();
    await loadPreferences(first.id);
  } catch (e) {
    goalsError.value = `目标读取失败：${e instanceof Error ? e.message : String(e)}`;
  } finally {
    goalsLoading.value = false;
  }
}

async function retryLoad() {
  if (!currentGoalId.value) {
    await loadGoals();
    return;
  }
  await loadPreferences(currentGoalId.value);
}

function setRowError(id: string, message: string) {
  rowErrors.value = { ...rowErrors.value, [id]: message };
}

function clearRowError(id: string) {
  const next = { ...rowErrors.value };
  delete next[id];
  rowErrors.value = next;
}

function toggleEvidence(id: string) {
  expanded.value = { ...expanded.value, [id]: !expanded.value[id] };
}

function startCorrect(entry: PreferenceEntry) {
  if (busyId.value) return;
  editingId.value = entry.id;
  draft.value = entry.value;
  pendingDeleteId.value = "";
  clearRowError(entry.id);
}

function cancelCorrect(entry: PreferenceEntry) {
  if (busyId.value === entry.id) return;
  if (editingId.value === entry.id) {
    editingId.value = "";
    draft.value = "";
  }
  clearRowError(entry.id);
}

/** 统一处理变更回执：只有收到后端回执才更新列表与排序。 */
function applyMutation(
  entry: PreferenceEntry,
  res: { ok?: boolean; preference?: any; error?: string },
) {
  if (!res || res.ok === false) throw new Error((res && res.error) || "保存失败");
  const result = res.preference;
  if (!result) throw new Error("后端没有返回修改后的偏好");
  if (result.deleted || result.mode === "removed" || result.mode === "soft") {
    removeEntry(entry.id);
    return;
  }
  upsertEntry({ ...entry, ...result });
}

async function confirmEntry(entry: PreferenceEntry) {
  if (busyId.value) return;
  const goalId = currentGoalId.value;
  busyId.value = entry.id;
  clearRowError(entry.id);
  try {
    const res = await api.changeGoalPreference(goalId, {
      entry_id: entry.id,
      revision: entry.revision,
      op: "confirm",
    });
    if (goalId !== currentGoalId.value) return;
    applyMutation(entry, res);
  } catch (e) {
    if (goalId !== currentGoalId.value) return;
    setRowError(entry.id, `确认失败：${e instanceof Error ? e.message : String(e)}`);
  } finally {
    if (busyId.value === entry.id) busyId.value = "";
  }
}

async function saveCorrect(entry: PreferenceEntry) {
  if (busyId.value) return;
  const value = draft.value.trim();
  if (!value) {
    // 校验失败也保留编辑稿，不清空输入。
    setRowError(entry.id, "纠正后的偏好不能为空");
    return;
  }
  const goalId = currentGoalId.value;
  busyId.value = entry.id;
  clearRowError(entry.id);
  try {
    const res = await api.changeGoalPreference(goalId, {
      entry_id: entry.id,
      revision: entry.revision,
      op: "correct",
      value,
    });
    if (goalId !== currentGoalId.value) return;
    applyMutation(entry, res);
    editingId.value = "";
    draft.value = "";
  } catch (e) {
    if (goalId !== currentGoalId.value) return;
    // 失败保留编辑稿，用户可对照错误修改后重试。
    setRowError(entry.id, `纠正失败：${e instanceof Error ? e.message : String(e)}`);
  } finally {
    if (busyId.value === entry.id) busyId.value = "";
  }
}

async function revertEntry(entry: PreferenceEntry) {
  if (busyId.value) return;
  const goalId = currentGoalId.value;
  busyId.value = entry.id;
  clearRowError(entry.id);
  try {
    const res = await api.revertGoalPreference(goalId, {
      entry_id: entry.id,
      revision: entry.revision,
    });
    if (goalId !== currentGoalId.value) return;
    applyMutation(entry, res);
    if (editingId.value === entry.id) {
      editingId.value = "";
      draft.value = "";
    }
  } catch (e) {
    if (goalId !== currentGoalId.value) return;
    setRowError(entry.id, `撤销失败：${e instanceof Error ? e.message : String(e)}`);
  } finally {
    if (busyId.value === entry.id) busyId.value = "";
  }
}

function askDelete(entry: PreferenceEntry) {
  if (busyId.value) return;
  pendingDeleteId.value = entry.id;
  editingId.value = "";
}

function cancelDelete() {
  pendingDeleteId.value = "";
}

async function deleteEntry(entry: PreferenceEntry) {
  if (busyId.value) return;
  const goalId = currentGoalId.value;
  busyId.value = entry.id;
  clearRowError(entry.id);
  try {
    const res = await api.deleteGoalPreference(goalId, {
      entry_id: entry.id,
      revision: entry.revision,
    });
    if (goalId !== currentGoalId.value) return;
    applyMutation(entry, res);
    pendingDeleteId.value = "";
  } catch (e) {
    if (goalId !== currentGoalId.value) return;
    setRowError(entry.id, `删除失败：${e instanceof Error ? e.message : String(e)}`);
  } finally {
    if (busyId.value === entry.id) busyId.value = "";
  }
}

async function toggleLearning(next: boolean) {
  if (learningBusy.value) return;
  const previous = learning.value;
  learningBusy.value = true;
  learningError.value = "";
  try {
    const res = await api.setPreferencesLearning(next);
    if (!res || res.ok === false) {
      throw new Error((res && res.error) || "学习开关未保存");
    }
    // 只在收到成功回执后改开关；失败保持原状态。
    learning.value = typeof res.learning === "boolean" ? res.learning : next;
  } catch (e) {
    learning.value = previous;
    learningError.value = `学习开关未保存：${e instanceof Error ? e.message : String(e)}`;
  } finally {
    learningBusy.value = false;
  }
}

function onGoalSavedElsewhere() {
  // 目标被建出来/改了：重读目标与偏好，不能一直停在「还没有目标」。
  void loadGoals();
}

onMounted(() => {
  window.addEventListener("boss:goal-saved", onGoalSavedElsewhere);
  void loadGoals();
});
onBeforeUnmount(() => {
  window.removeEventListener("boss:goal-saved", onGoalSavedElsewhere);
});
</script>

<template>
  <GlassCard class="pref-panel" data-testid="preferences-panel">
    <div class="flex flex-col gap-3">
      <div class="flex items-baseline gap-2 flex-wrap">
        <h2 class="text-sm font-semibold text-fg">目标偏好</h2>
        <span class="text-xs text-fg-subtle">
          软排序倾向，不能排除岗位、改简历或触发投递；硬条件仍在目标编辑页修改。
        </span>
      </div>

      <p
        v-if="goalsError"
        class="text-xs text-rose-500"
        role="alert"
        data-testid="preferences-goals-error"
      >
        {{ goalsError }}
      </p>

      <p v-else-if="goalsLoading" class="text-xs text-fg-subtle">读取目标中…</p>

      <p
        v-else-if="!currentGoalId"
        class="text-xs text-fg-muted"
        data-testid="preferences-no-goal"
      >
        还没有目标：偏好只在目标下生效，先在上方保存目标。
      </p>

      <template v-else>
        <div class="flex items-center gap-2 flex-wrap" data-testid="preferences-goal-bar">
          <span class="text-xs text-fg-muted">当前目标</span>
          <span
            class="text-sm font-medium text-fg"
            data-testid="preference-goal-name"
          >
            {{ goalTitle(currentGoal) }}
          </span>
          <span class="flex-1" />
          <div v-if="goals.length > 1" class="flex items-center gap-1 flex-wrap">
            <GlassButton
              v-for="g in goals"
              :key="g.id"
              size="sm"
              :variant="g.id === currentGoalId ? 'solid' : 'ghost'"
              :data-testid="`preference-goal-${g.id}`"
              @click="selectGoal(g.id)"
            >
              {{ goalTitle(g) }}
            </GlassButton>
          </div>
        </div>

        <div class="flex items-center gap-3 flex-wrap">
          <GlassToggle
            :model-value="learning"
            :disabled="learningBusy"
            data-testid="preference-learning-toggle"
            @update:model-value="toggleLearning"
          />
          <span class="text-xs text-fg-muted">
            {{
              learning
                ? "学习反馈已开启：只接收开启后的新反馈"
                : "学习反馈已关闭"
            }}
          </span>
          <span
            v-if="!learning"
            class="text-xs text-amber-600"
            data-testid="preference-learning-note"
          >
            关闭期间迟到反馈不会写入；已确认的手动项仍保留。
          </span>
          <span
            v-else
            class="text-xs text-fg-subtle"
            data-testid="preference-learning-note"
          >
            只接收开启时间之后的反馈，不回放关闭期间的行为。
          </span>
          <span v-if="learningBusy" class="text-xs text-fg-subtle">保存中…</span>
        </div>
        <p
          v-if="learningError"
          class="text-xs text-rose-500"
          role="alert"
          data-testid="preference-learning-error"
        >
          {{ learningError }}
        </p>

        <div
          v-if="loadError"
          class="flex items-center gap-2 text-xs text-rose-500"
          role="alert"
          data-testid="preferences-load-error"
        >
          <span>{{ loadError }}；硬条件仍生效，偏好暂未生效。</span>
          <GlassButton
            size="sm"
            variant="ghost"
            :disabled="loading"
            @click="retryLoad"
          >
            重试
          </GlassButton>
        </div>

        <p
          v-else-if="loading"
          class="text-xs text-fg-subtle"
          data-testid="preferences-loading"
        >
          读取偏好中…
        </p>

        <template v-else>
          <p
            v-if="currentEntries.length === 0"
            class="text-xs text-fg-muted"
            data-testid="preference-empty"
          >
            还没有偏好记录：首次为空可以直接排序，无需积累反馈。
          </p>

          <div class="grid gap-3 md:grid-cols-2">
            <section
              v-for="col in columns"
              :key="col.kind"
              class="rounded-xl border border-border bg-bg-raised/40 p-3 flex flex-col gap-2"
              :data-testid="col.testid"
            >
              <h3 class="text-xs font-semibold text-fg-muted">
                {{ col.title }}（{{ col.items.length }}）
              </h3>
              <p v-if="col.items.length === 0" class="text-[11px] text-fg-subtle">
                {{ col.kind === "confirmed" ? "暂无确认项" : "暂无推测项" }}
              </p>

              <article
                v-for="entry in col.items"
                :key="entry.id"
                class="rounded-lg border border-border bg-bg-panel/60 p-2.5 flex flex-col gap-1.5"
                :data-testid="`pref-item-${entry.id}`"
                :data-kind="entry.kind"
              >
                <div class="flex items-start gap-2 flex-wrap">
                  <span class="text-sm font-medium text-fg">{{ entry.value }}</span>
                  <span class="text-[11px] px-1.5 py-0.5 rounded-full bg-bg-raised text-fg-muted">
                    {{ keyLabel(entry.key) }}
                  </span>
                  <span class="text-[11px] text-fg-subtle">修订 {{ entry.revision }}</span>
                </div>

                <template v-if="col.kind === 'inferred'">
                  <div class="flex items-center gap-2 flex-wrap text-[11px] text-fg-muted">
                    <span data-testid="pref-confidence">可信度 {{ score(entry.confidence) }}</span>
                    <span data-testid="pref-weight">衰减后权重 {{ score(entry.weight) }}</span>
                  </div>
                  <p
                    v-if="!sourceAvailable(entry)"
                    class="text-[11px] text-amber-600"
                    data-testid="pref-source-unavailable"
                  >
                    来源不可用（来源岗位已移除），停止采用这条推测。
                  </p>
                  <p
                    v-if="entry.usable === false && blockedText(entry)"
                    class="text-[11px] text-amber-600"
                    data-testid="pref-blocked"
                  >
                    当前不参与排序：{{ blockedText(entry) }}
                  </p>
                  <div>
                    <GlassButton
                      size="sm"
                      variant="ghost"
                      :data-testid="`pref-evidence-toggle-${entry.id}`"
                      @click="toggleEvidence(entry.id)"
                    >
                      {{ expanded[entry.id] ? "收起依据" : "查看依据" }}
                    </GlassButton>
                  </div>
                  <dl
                    v-if="expanded[entry.id]"
                    class="grid grid-cols-[auto_1fr] gap-x-2 gap-y-1 text-[11px] text-fg-muted rounded-md bg-bg-raised/50 p-2"
                    :data-testid="`pref-evidence-${entry.id}`"
                  >
                    <dt class="text-fg-subtle">来源岗位</dt>
                    <dd data-testid="pref-evidence-job">
                      {{ entry.source?.job_id || "未知" }}
                      {{ sourceAvailable(entry) ? "" : "（来源不可用）" }}
                    </dd>
                    <dt class="text-fg-subtle">反馈时间</dt>
                    <dd data-testid="pref-evidence-time">{{ utcText(entry.observed_at) }}</dd>
                    <dt class="text-fg-subtle">初始可信度</dt>
                    <dd data-testid="pref-evidence-confidence">{{ score(entry.confidence) }}</dd>
                    <dt class="text-fg-subtle">当前权重</dt>
                    <dd data-testid="pref-evidence-weight">{{ score(entry.weight) }}</dd>
                  </dl>
                </template>

                <div
                  v-if="editingId === entry.id"
                  class="flex flex-col gap-1.5 mt-1"
                >
                  <label class="text-[11px] text-fg-muted">
                    纠正为
                    <GlassInput
                      v-model="draft"
                      :data-testid="`pref-correct-input-${entry.id}`"
                      placeholder="输入纠正后的偏好"
                    />
                  </label>
                  <div class="flex items-center gap-1.5">
                    <GlassButton
                      size="sm"
                      variant="solid"
                      :disabled="busyId === entry.id"
                      :data-testid="`pref-correct-save-${entry.id}`"
                      @click="saveCorrect(entry)"
                    >
                      {{ busyId === entry.id ? "保存中…" : "保存纠正" }}
                    </GlassButton>
                    <GlassButton
                      size="sm"
                      variant="ghost"
                      :disabled="busyId === entry.id"
                      :data-testid="`pref-correct-cancel-${entry.id}`"
                      @click="cancelCorrect(entry)"
                    >
                      取消
                    </GlassButton>
                  </div>
                </div>

                <div
                  v-else-if="pendingDeleteId === entry.id"
                  class="flex flex-col gap-1.5 mt-1"
                  :data-testid="`pref-delete-confirm-${entry.id}`"
                >
                  <p class="text-[11px] text-amber-600">
                    删除会清除该条全部版本且不可撤销；不删除原复核记录。
                  </p>
                  <div class="flex items-center gap-1.5">
                    <GlassButton
                      size="sm"
                      variant="danger"
                      :disabled="busyId === entry.id"
                      :data-testid="`pref-delete-yes-${entry.id}`"
                      @click="deleteEntry(entry)"
                    >
                      {{ busyId === entry.id ? "删除中…" : "确认删除" }}
                    </GlassButton>
                    <GlassButton
                      size="sm"
                      variant="ghost"
                      :disabled="busyId === entry.id"
                      :data-testid="`pref-delete-cancel-${entry.id}`"
                      @click="cancelDelete"
                    >
                      取消
                    </GlassButton>
                  </div>
                </div>

                <div v-else class="flex items-center gap-1.5 flex-wrap mt-1">
                  <GlassButton
                    v-if="col.kind === 'inferred'"
                    size="sm"
                    variant="solid"
                    :disabled="busyId === entry.id"
                    :data-testid="`pref-confirm-${entry.id}`"
                    @click="confirmEntry(entry)"
                  >
                    {{ busyId === entry.id ? "保存中…" : "确认" }}
                  </GlassButton>
                  <GlassButton
                    size="sm"
                    variant="ghost"
                    :disabled="busyId === entry.id"
                    :data-testid="`pref-correct-${entry.id}`"
                    @click="startCorrect(entry)"
                  >
                    纠正
                  </GlassButton>
                  <GlassButton
                    v-if="entry.revision > 1"
                    size="sm"
                    variant="ghost"
                    :disabled="busyId === entry.id"
                    :data-testid="`pref-revert-${entry.id}`"
                    @click="revertEntry(entry)"
                  >
                    {{ busyId === entry.id ? "保存中…" : "撤销上一版" }}
                  </GlassButton>
                  <GlassButton
                    size="sm"
                    variant="ghost"
                    :disabled="busyId === entry.id"
                    :data-testid="`pref-delete-${entry.id}`"
                    @click="askDelete(entry)"
                  >
                    删除
                  </GlassButton>
                </div>

                <p
                  v-if="rowErrors[entry.id]"
                  class="text-[11px] text-rose-500"
                  role="alert"
                  :data-testid="`pref-error-${entry.id}`"
                >
                  {{ rowErrors[entry.id] }}
                </p>
              </article>
            </section>
          </div>
        </template>
      </template>
    </div>
  </GlassCard>
</template>
