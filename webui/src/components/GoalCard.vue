<!--
  目标卡片（ADR-0020 / YS-10）：当前目标、版本、暂停，以及改硬条件的确认。

  三条不许含糊的约束：

  1. **改硬条件先确认**。岗位 / 城市 / 平台 / 工作方式变了，先展示「旧值 → 新值」
     和「将产生版本 N+1」，用户点确认才发 `PATCH {confirm:true}`；取消不写库、
     也不吃掉已填的输入。
  2. **不谎称已保存**。保存或暂停失败时保留原状态与输入，摆出错误和重试；
     只有后端真的回了 goal 才更新卡片。
  3. **没有目标就明说手动模式**，不自动补建、不假装有目标（旧用户不强制补填）。

  成功只用返回的 goal 同步一次，不再补一次 GET/PATCH。
-->
<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { api, type Goal } from "@/api";
import { useEngine } from "@/stores/engine";
import { GlassButton, GlassDialog, GlassInput } from "@/ui";

const engine = useEngine();

const goal = ref<Goal | null>(null);
const loading = ref(false);
const loadError = ref("");
const busy = ref(false);
const error = ref("");

/** 硬条件：改这些必须逐项确认（YS-10「新增、放宽或删除硬条件均须确认」）。 */
const HARD_FIELDS = ["query", "city", "platform", "work_mode"] as const;
const LABELS: Record<string, string> = {
  query: "岗位",
  city: "城市",
  platform: "平台",
  work_mode: "工作方式",
};

const editing = ref(false);
const draft = ref({ query: "", city: "", platform: "", work_mode: "" });

/** 待确认的差异与版本；rows 非空 = 确认框开着，此时还没有任何写请求。 */
const rows = ref<{ label: string; from: string; to: string }[]>([]);
const nextVersion = ref(0);
const pendingPatch = ref<Record<string, unknown> | null>(null);
/** 失败后要重试的那个状态（暂停 / 继续），重试只重发这一条。 */
const retryStatus = ref<"active" | "paused" | null>(null);

const platformName = (name: string | null | undefined) =>
  engine.platforms.find((p) => p.name === name)?.display_name || name || "未指定平台";
const workModeLabel = (v: string | null | undefined) =>
  !v ? "未指定" : v === "keyword" || v === "关键词搜索" ? "关键词搜索" : "手动选页";
const statusLabel = (v: Goal["status"]) => (v === "paused" ? "已暂停" : "进行中");
const show = (v: unknown) => {
  const s = v === null || v === undefined ? "" : String(v).trim();
  return s ? s : "未指定";
};

const dirty = computed(() => {
  const g = goal.value;
  if (!g) return false;
  return (
    draft.value.query.trim() !== (g.query || "") ||
    (draft.value.city.trim() || "") !== (g.city || "") ||
    draft.value.platform !== g.platform ||
    draft.value.work_mode !== (g.work_mode || "")
  );
});

function applyGoal(next: Goal) {
  goal.value = next;
  draft.value = {
    query: next.query || next.title || "",
    city: next.city || "",
    platform: next.platform || "",
    work_mode: next.work_mode || "",
  };
}

async function load() {
  loading.value = true;
  loadError.value = "";
  try {
    const res = await api.getGoals();
    if (!res.ok) throw new Error(res.error || "目标读取失败");
    const list = res.goals || [];
    // 卡片只跟「当前目标」：有 active 就先用它，否则第一条；一条都没有 = 手动模式
    const current = list.find((g) => g.status === "active") || list[0] || null;
    if (current) applyGoal(current);
    else goal.value = null;
  } catch (e) {
    loadError.value = e instanceof Error ? e.message : String(e);
  } finally {
    loading.value = false;
  }
}

function startEdit() {
  if (!goal.value) return;
  error.value = "";
  editing.value = true;
  draft.value = {
    query: goal.value.query || goal.value.title || "",
    city: goal.value.city || "",
    platform: goal.value.platform || "",
    work_mode: goal.value.work_mode || "",
  };
}

function cancelEdit() {
  // 退出编辑：一个请求都不发，输入也不带走（下次进来是库里的值）
  editing.value = false;
  rows.value = [];
  pendingPatch.value = null;
}

/** 确认框里的「取消」：只关掉确认，用户刚填的值原样留在表单里，可再改。 */
function cancelConfirm() {
  rows.value = [];
  pendingPatch.value = null;
}

/** 逐项比出差异，同时区分硬条件与普通字段。 */
function buildPatch(g: Goal) {
  const patch: Record<string, unknown> = {};
  const hard: string[] = [];
  const query = draft.value.query.trim();
  const city = draft.value.city.trim();
  if (query !== (g.query || "")) {
    patch.query = query;
    hard.push("query");
  }
  if (city !== (g.city || "")) {
    (patch as any).city = city || null;
    hard.push("city");
  }
  if (draft.value.platform !== (g.platform || "")) {
    patch.platform = draft.value.platform;
    hard.push("platform");
  }
  if (draft.value.work_mode !== (g.work_mode || "")) {
    patch.work_mode = draft.value.work_mode;
    hard.push("work_mode");
  }
  return { patch, hard };
}

function confirmRows(g: Goal, patch: Record<string, unknown>) {
  return HARD_FIELDS.filter((f) => f in patch).map((f) => ({
    label: LABELS[f],
    from: f === "platform" ? platformName(g.platform) : f === "work_mode" ? workModeLabel(g.work_mode) : show(g[f as "query" | "city"]),
    to:
      f === "platform"
        ? platformName(String(patch[f]))
        : f === "work_mode"
          ? workModeLabel(String(patch[f]))
          : show(patch[f]),
  }));
}

async function save() {
  const g = goal.value;
  if (!g || busy.value) return;
  const { patch, hard } = buildPatch(g);
  if (!Object.keys(patch).length) {
    editing.value = false;
    return;
  }
  if (hard.length) {
    // 硬条件先摆差异，用户点确认才写；这一步一个请求都不发
    pendingPatch.value = { ...patch, hard_conditions: hardConditions(patch) };
    rows.value = confirmRows(g, patch);
    nextVersion.value = g.version + 1;
    return;
  }
  await submit(patch);
}

function hardConditions(patch: Record<string, unknown>) {
  const hard: Record<string, unknown> = {};
  for (const key of ["city", "platform", "work_mode"]) {
    if (key in patch) hard[key] = patch[key];
  }
  return hard;
}

async function submit(patch: Record<string, unknown>, confirmIt = false) {
  const g = goal.value;
  if (!g || busy.value) return;
  busy.value = true;
  error.value = "";
  try {
    const res = await api.patchGoal(g.id, confirmIt ? { ...patch, confirm: true } : patch);
    if (!res.ok) {
      if (res.code === "NEED_CONFIRM") {
        // 服务端认为要确认：拿它的差异和版本回到确认框，不当成失败
        pendingPatch.value = patch;
        rows.value = (res.changed && res.changed.length
          ? res.changed.map((f) => LABELS[f] || f)
          : hardFieldLabels(patch)
        ).map((label) => ({
          label,
          from: show(currentValue(goal.value, label)),
          to: show(draftValue(label)),
        }));
        nextVersion.value = res.next_version ?? g.version + 1;
        return;
      }
      throw new Error(res.error || "目标未保存");
    }
    if (!res.goal) throw new Error("后端没有返回保存后的目标");
    applyGoal(res.goal); // 成功只用返回的 goal 同步一次，不再补请求
    rows.value = [];
    pendingPatch.value = null;
    editing.value = false;
  } catch (e) {
    error.value = `目标未保存：${e instanceof Error ? e.message : String(e)}。输入仍在这里，可重试。`;
  } finally {
    busy.value = false;
  }
}

async function confirmSave() {
  const patch = pendingPatch.value;
  if (!patch) return;
  await submit(patch, true);
}

function hardFieldLabels(patch: Record<string, unknown>) {
  return HARD_FIELDS.filter((f) => f in patch).map((f) => LABELS[f]);
}
function currentValue(g: Goal | null, label: string) {
  if (!g) return "";
  if (label === "岗位") return g.query || g.title;
  if (label === "城市") return g.city;
  if (label === "平台") return platformName(g.platform);
  if (label === "工作方式") return workModeLabel(g.work_mode);
  return "";
}
function draftValue(label: string) {
  if (label === "岗位") return draft.value.query.trim();
  if (label === "城市") return draft.value.city.trim();
  if (label === "平台") return platformName(draft.value.platform);
  if (label === "工作方式") return workModeLabel(draft.value.work_mode);
  return "";
}

async function setStatus(status: "active" | "paused") {
  const g = goal.value;
  if (!g || busy.value) return;
  busy.value = true;
  error.value = "";
  retryStatus.value = null;
  try {
    const res = await api.patchGoal(g.id, { status });
    if (!res.ok) throw new Error(res.error || "状态未保存");
    if (!res.goal) throw new Error("后端没有返回状态");
    applyGoal(res.goal); // 暂停不改内容版本：版本号按返回值为准
  } catch (e) {
    const reason = e instanceof Error ? e.message : String(e);
    // 保留原状态：卡片上仍然显示状态库里的事实，不提前改口
    error.value = `未能${status === "paused" ? "暂停" : "继续"}：${reason}。目标仍是「${statusLabel(g.status)}」。`;
    retryStatus.value = status;
  } finally {
    busy.value = false;
  }
}

async function saveCurrentAsGoal() {
  if (busy.value) return;
  const query = (engine.params.query || "").trim();
  if (!query) {
    error.value = "先填写岗位再保存为目标。";
    return;
  }
  busy.value = true;
  error.value = "";
  try {
    const res = await api.createGoal({
      title: query,
      platform: engine.params.site || "",
      city: engine.params.city_name || null,
      query,
      work_mode: engine.params.keyword_search ? "keyword" : "manual",
    });
    if (!res.ok || !res.goal) throw new Error(res.error || "目标未保存");
    applyGoal(res.goal);
  } catch (e) {
    error.value = `目标未保存：${e instanceof Error ? e.message : String(e)}。本次仍可手动开始。`;
  } finally {
    busy.value = false;
  }
}

onMounted(load);
</script>

<template>
  <section
    class="card px-4 py-3 shrink-0"
    aria-label="当前目标"
    data-testid="goal-card"
  >
    <div v-if="loadError" class="flex items-center gap-2 text-xs text-amber-600" role="alert">
      <span>目标读取失败：{{ loadError }}。不影响手动开始。</span>
      <GlassButton size="sm" variant="ghost" :disabled="loading" @click="load">重新读取</GlassButton>
    </div>

    <!-- 无目标：明说这是手动模式，不自动补建 -->
    <div v-else-if="!goal" class="flex items-center gap-3 flex-wrap text-xs">
      <span class="font-medium text-fg">本次为手动模式，可保存为目标</span>
      <span class="text-fg-subtle">没有目标也能开始；保存后才有版本和暂停。</span>
      <GlassButton size="sm" variant="ghost" :disabled="busy || loading" @click="saveCurrentAsGoal">
        将当前条件保存为目标
      </GlassButton>
    </div>

    <template v-else>
      <div class="flex items-center gap-3 flex-wrap">
        <span class="text-[11px] uppercase tracking-wide text-fg-subtle">当前目标</span>
        <span class="font-medium text-sm text-fg">{{ show(goal.query || goal.title) }}</span>
        <span class="text-xs px-2 py-0.5 rounded-full bg-bg-raised text-fg-muted">
          {{ statusLabel(goal.status) }}
        </span>
        <span class="text-xs px-2 py-0.5 rounded-full bg-bg-raised text-fg-muted">
          版本 {{ goal.version }}
        </span>
        <span class="text-xs text-fg-subtle">城市 {{ show(goal.city) }}</span>
        <span class="text-xs text-fg-subtle">平台 {{ platformName(goal.platform) }}</span>
        <span class="text-xs text-fg-subtle">工作方式 {{ workModeLabel(goal.work_mode) }}</span>

        <span class="flex-1" />
        <GlassButton v-if="!editing" size="sm" variant="ghost" :disabled="busy" @click="startEdit">
          编辑
        </GlassButton>
        <GlassButton
          v-if="!editing && goal.status === 'active'"
          size="sm"
          variant="ghost"
          :disabled="busy"
          @click="setStatus('paused')"
        >
          {{ busy ? "处理中…" : "暂停" }}
        </GlassButton>
        <GlassButton
          v-if="!editing && goal.status === 'paused'"
          size="sm"
          variant="ghost"
          :disabled="busy"
          @click="setStatus('active')"
        >
          {{ busy ? "处理中…" : "继续" }}
        </GlassButton>
      </div>

      <div v-if="editing" class="mt-3 grid gap-2 sm:grid-cols-2">
        <label class="text-xs text-fg-muted">
          岗位
          <GlassInput v-model="draft.query" placeholder="例如：前端开发" />
        </label>
        <label class="text-xs text-fg-muted">
          城市
          <GlassInput v-model="draft.city" placeholder="例如：杭州（留空 = 不限）" />
        </label>
        <label class="text-xs text-fg-muted">
          平台
          <select v-model="draft.platform" class="goal-field" aria-label="平台">
            <option v-for="p in engine.platforms" :key="p.name" :value="p.name">
              {{ p.display_name || p.name }}
            </option>
          </select>
        </label>
        <label class="text-xs text-fg-muted">
          工作方式
          <select v-model="draft.work_mode" class="goal-field" aria-label="工作方式">
            <option value="keyword">关键词搜索</option>
            <option value="manual">手动选页</option>
          </select>
        </label>
        <div class="flex items-center gap-2 sm:col-span-2">
          <GlassButton size="sm" variant="solid" :disabled="busy || !dirty" @click="save">
            {{ busy ? "保存中…" : "保存" }}
          </GlassButton>
          <GlassButton size="sm" variant="ghost" :disabled="busy" @click="cancelEdit">取消</GlassButton>
          <span v-if="dirty" class="text-[11px] text-fg-subtle">改硬条件会先列出差异并确认</span>
        </div>
      </div>
    </template>

    <p v-if="error" class="mt-2 text-xs text-rose-500" role="alert">{{ error }}</p>
    <GlassButton
      v-if="retryStatus"
      class="mt-1"
      size="sm"
      variant="ghost"
      :disabled="busy"
      @click="setStatus(retryStatus)"
    >
      {{ retryStatus === "paused" ? "重试暂停" : "重试继续" }}
    </GlassButton>

    <!-- 改硬条件：旧值 → 新值 + 将产生版本 N+1；这时还没有任何写请求 -->
    <GlassDialog
      :model-value="rows.length > 0"
      title="确认修改硬条件"
      width="30rem"
      @update:model-value="(v: boolean) => { if (!v) { rows = []; pendingPatch = null; } }"
    >
      <p class="text-sm text-fg-muted">以下限制项会变，保存后产生新版本，旧版本留档。</p>
      <ul class="mt-3 grid gap-1.5" data-testid="goal-diff">
        <li v-for="row in rows" :key="row.label" class="flex items-baseline gap-2 text-sm">
          <span class="w-16 shrink-0 text-xs text-fg-subtle">{{ row.label }}</span>
          <span class="text-fg-muted line-through">{{ row.from }}</span>
          <span class="text-fg-subtle">→</span>
          <span class="font-medium text-fg">{{ row.to }}</span>
        </li>
      </ul>
      <p class="mt-3 text-xs text-fg-muted">将产生版本 {{ nextVersion }}（当前 {{ goal?.version }}）。取消不写库。</p>
      <template #footer>
        <div class="flex gap-2 justify-end">
          <GlassButton size="sm" variant="ghost" :disabled="busy" @click="cancelConfirm">取消</GlassButton>
          <GlassButton size="sm" variant="solid" :disabled="busy" @click="confirmSave">
            {{ busy ? "保存中…" : `确认并保存为版本 ${nextVersion}` }}
          </GlassButton>
        </div>
      </template>
    </GlassDialog>
  </section>
</template>

<style scoped>
.goal-field {
  width: 100%;
  margin-top: 4px;
  padding: 0.55rem 0.75rem;
  border-radius: var(--radius-md);
  border: 1px solid var(--glass-border);
  background: var(--glass-bg);
  color: var(--fg);
  font-size: 0.8rem;
}
</style>
