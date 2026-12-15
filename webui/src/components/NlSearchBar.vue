<!--
  一句话检索（YS-25 · ADR-0021）。

  解析只出**预览**，落地分成两步，两个按钮各管一件事：

  - 「搜索」= 把预览条件交给 YS-23 检索（父组件负责真的发起），只搜不存；
  - 「保存目标」= 走 YS-10 的创建流程，只存不搜，带一枚 `request_id` 防双击。

  其余三条硬约束：

  1. **解析不自动搜索、不自动保存**：点「解析」只发 `POST /api/discovery/parse`
     一条请求，之后什么都不做 —— 用户没点按钮就没有第二轮动作。
  2. **不确定的条件要高亮追问**：`unresolved` 里的字段逐项标出来（`data-unresolved`），
     薪资没单位就明说「请补单位」，不替用户猜 25 是千还是万。
  3. **取消不改当前表单**：取消只释放预览服务端的内存项（`DELETE`），
     左侧手填表单一个字段都不动；模型不可用时同样退回手填。
-->
<script setup lang="ts">
import { computed, ref } from "vue";
import { api, nlApi, type Goal, type NlParseResult } from "@/api";

const props = withDefaults(
  defineProps<{
    /** 当前选中的来源平台；保存目标时取它，不猜 */
    platforms?: string[];
    /** 默认平台（保存目标用）；空 = 未指定 */
    platform?: string;
  }>(),
  { platforms: () => [], platform: "" },
);

const emit = defineEmits<{
  /** 用户点了「搜索」：只把条件交出去，保存与否是另一件事 */
  (e: "search", conditions: {
    query: string;
    city: string;
    min_monthly_cny: number | null;
    exclusions: string[];
  }): void;
  (e: "saved-goal", goal: Goal): void;
}>();

function friendlyMessage(message: string, fallback: string) {
  return /\/api\/|Failed to fetch|\b[A-Z]+_[A-Z_]+\b|\b[45]\d{2} /i.test(message) ? fallback : message;
}

const text = ref("");
const parsing = ref(false);
const preview = ref<NlParseResult | null>(null);
const errorText = ref("");
/** manual_fallback：模型不可用 / 超时 / 超预算，退回手填，不生成预览 */
const fellBack = ref(false);

// 可编辑的预览条件（解析回来先落到这里，用户改的是这一份）
const query = ref("");
const city = ref("");
const salary = ref("");
const exclusions = ref("");

const saving = ref(false);
const savedGoal = ref<Goal | null>(null);
const saveError = ref("");
/** 保存目标的独立请求标识：双击只建一个目标 */
let saveRequestId = "";

const unresolved = computed(() => preview.value?.unresolved || []);

function unresolvedHint(field: string): string {
  if (field === "min_monthly_cny") return "薪资没给周期/单位（月薪还是年薪？）—— 请补上单位再检索";
  if (field === "city") return "地点没说清楚 —— 是具体城市还是「远程」？";
  if (field === "query") return "没说检索什么岗位 —— 请补一句职位名或技能";
  if (field === "exclusions") return "排除项没听懂 —— 请确认要排除什么";
  return `「${field}」没听懂 —— 请确认`;
}

const isUnresolved = (field: string) => unresolved.value.includes(field);

async function parse() {
  if (parsing.value) return;
  const raw = text.value.trim();
  if (!raw) {
    errorText.value = "先写一句话，例如「深圳 Python，月薪至少两万，不考虑外包」";
    return;
  }
  parsing.value = true;
  errorText.value = "";
  savedGoal.value = null;
  saveError.value = "";
  try {
    const res = await nlApi.parse(raw);
    // 模型不可用也是 ok:true —— 按 status 判定，不按 ok 判定
    if ([res?.reason, res?.error, res?.code].includes("UNAUTHORIZED")) {
      preview.value = null;
      fellBack.value = true;
      errorText.value = "一句话解析未获授权，不影响手填检索。";
      return;
    }
    if (!res || res.ok === false) {
      preview.value = null;
      fellBack.value = true;
      errorText.value = String(res?.error || "解析失败，退回手填条件");
      return;
    }
    if (res.status !== "parsed") {
      preview.value = null;
      fellBack.value = true;
      errorText.value = String(res.reason || res.code || "解析服务不可用") +
        "：退回手填条件（不影响已存目标）";
      return;
    }
    fellBack.value = false;
    preview.value = res;
    query.value = res.query || "";
    city.value = res.city || "";
    salary.value = res.min_monthly_cny == null ? "" : String(res.min_monthly_cny);
    exclusions.value = (res.exclusions || []).join("、");
    saveRequestId = "";
  } catch (e) {
    preview.value = null;
    fellBack.value = true;
    errorText.value = `解析失败，退回手填条件：${e instanceof Error ? e.message : String(e)}`;
  } finally {
    parsing.value = false;
  }
}

function conditions() {
  const n = salary.value.trim() ? Number(salary.value) : null;
  return {
    query: query.value.trim(),
    city: city.value.trim(),
    min_monthly_cny: n !== null && Number.isFinite(n) ? n : null,
    exclusions: exclusions.value
      .split(/[、,，]/)
      .map((x) => x.trim())
      .filter(Boolean),
  };
}

/** 只搜不存：条件交给父组件的检索流程，这里不写目标。 */
function search() {
  const c = conditions();
  if (!c.query) {
    errorText.value = "关键词是空的：平台侧必须有检索词才会返回岗位";
    return;
  }
  emit("search", c);
}

/** 只存不搜：不触发检索，保存后明说「未检索」。 */
async function saveGoal() {
  if (saving.value) return;
  const c = conditions();
  if (!c.query) {
    saveError.value = "关键词是空的：先确认要检索的岗位名，再保存目标";
    return;
  }
  const platform = props.platform || props.platforms[0] || "";
  if (!platform) {
    saveError.value = "还没选来源平台：先在上面选一个平台再保存目标";
    return;
  }
  if (!saveRequestId) saveRequestId = newRequestId();
  saving.value = true;
  saveError.value = "";
  try {
    const res = await api.createGoal({
      request_id: saveRequestId,
      title: c.query,
      platform,
      city: c.city || null,
      query: c.query,
      hard_conditions: {
        min_monthly_cny: c.min_monthly_cny,
        exclusions: c.exclusions,
      },
    } as never);
    const goal = (res as { goal?: Goal })?.goal ?? null;
    if (!res || res.ok === false || !goal) {
      saveError.value = String((res as { error?: string })?.error || "目标没保存成功，条件仍在");
      return;
    }
    savedGoal.value = goal;
    emit("saved-goal", goal);
  } catch (e) {
    saveError.value = `目标没保存成功，条件仍在：${e instanceof Error ? e.message : String(e)}`;
  } finally {
    saving.value = false;
  }
}

function newRequestId(): string {
  const c = (globalThis as { crypto?: Crypto }).crypto;
  if (c && typeof c.randomUUID === "function") return `nl-${c.randomUUID()}`;
  return `nl-${Date.now()}-${Math.floor(Math.random() * 1e6)}`;
}

/** 取消预览：只释放服务端内存项；当前手填表单一个字段都不动。 */
async function cancel() {
  const id = preview.value?.preview_id;
  preview.value = null;
  fellBack.value = false;
  errorText.value = "";
  if (id) {
    try {
      await nlApi.cancelPreview(id);
    } catch {
      // 释放失败不影响本次取消：界面已经不再引用这份预览
    }
  }
}
</script>

<template>
  <div class="flex flex-col gap-2 border-t border-bg-border pt-2" data-testid="nl-bar">
    <div class="flex flex-wrap items-center gap-2">
      <label class="flex flex-1 min-w-[220px] items-center gap-2">
        <span class="text-[11px] text-fg-subtle">一句话找岗位（可选）</span>
        <input
          v-model="text"
          data-testid="nl-input"
          class="min-w-0 flex-1 rounded-lg border border-bg-border bg-bg-raised px-2 py-1 text-xs text-fg outline-none focus:border-brand"
          placeholder="例如 深圳 Python，月薪至少两万，不考虑外包"
        />
      </label>
      <button
        type="button"
        data-testid="nl-parse"
        class="rounded-lg border border-bg-border px-2 py-1 text-[11px] text-fg-muted hover:text-fg disabled:opacity-50"
        :disabled="parsing"
        @click="parse"
      >{{ parsing ? "解析中…" : "解析条件" }}</button>
      <span class="text-[11px] text-fg-subtle">仅预览，不自动搜索或保存</span>
    </div>

    <p v-if="errorText" data-testid="nl-error" class="text-[11px] text-amber-600">{{ friendlyMessage(errorText, "暂时无法解析，请手填关键词") }}</p>
    <p v-if="fellBack" data-testid="nl-fallback" class="text-[11px] text-fg-muted">
      请在上方手填关键词，直接点「开始找新岗位」（已存目标不受影响）
    </p>

    <div v-if="preview && !fellBack" data-testid="nl-preview" class="flex flex-col gap-2">
      <div class="flex flex-wrap items-end gap-2">
        <label class="flex flex-col gap-1">
          <span class="text-[11px]" :class="isUnresolved('query') ? 'text-amber-600' : 'text-fg-subtle'">
            关键词
          </span>
          <input
            v-model="query"
            data-testid="nl-query"
            :data-unresolved="isUnresolved('query') ? '1' : '0'"
            class="w-44 rounded-lg border px-2 py-1 text-sm text-fg outline-none"
            :class="isUnresolved('query') ? 'border-amber-500 bg-amber-500/10' : 'border-bg-border bg-bg-raised'"
          />
        </label>
        <label class="flex flex-col gap-1">
          <span class="text-[11px]" :class="isUnresolved('city') ? 'text-amber-600' : 'text-fg-subtle'">
            城市
          </span>
          <input
            v-model="city"
            data-testid="nl-city"
            :data-unresolved="isUnresolved('city') ? '1' : '0'"
            class="w-28 rounded-lg border px-2 py-1 text-sm text-fg outline-none"
            :class="isUnresolved('city') ? 'border-amber-500 bg-amber-500/10' : 'border-bg-border bg-bg-raised'"
          />
        </label>
        <label class="flex flex-col gap-1">
          <span class="text-[11px]" :class="isUnresolved('min_monthly_cny') ? 'text-amber-600' : 'text-fg-subtle'">
            月薪下限（元）
          </span>
          <input
            v-model="salary"
            data-testid="nl-salary"
            :data-unresolved="isUnresolved('min_monthly_cny') ? '1' : '0'"
            class="w-28 rounded-lg border px-2 py-1 text-sm text-fg outline-none"
            :class="isUnresolved('min_monthly_cny') ? 'border-amber-500 bg-amber-500/10' : 'border-bg-border bg-bg-raised'"
            placeholder="不确定就留空"
          />
        </label>
        <label class="flex flex-col gap-1">
          <span class="text-[11px]" :class="isUnresolved('exclusions') ? 'text-amber-600' : 'text-fg-subtle'">
            排除项
          </span>
          <input
            v-model="exclusions"
            data-testid="nl-exclusions"
            :data-unresolved="isUnresolved('exclusions') ? '1' : '0'"
            class="w-40 rounded-lg border px-2 py-1 text-sm text-fg outline-none"
            :class="isUnresolved('exclusions') ? 'border-amber-500 bg-amber-500/10' : 'border-bg-border bg-bg-raised'"
            placeholder="例如 外包"
          />
        </label>
      </div>

      <ul v-if="unresolved.length" data-testid="nl-unresolved" class="flex flex-col gap-0.5 text-[11px] text-amber-600">
        <li v-for="f in unresolved" :key="f" :data-unresolved="f">
          {{ unresolvedHint(f) }}
        </li>
      </ul>

      <div class="flex flex-wrap items-center gap-2">
        <button
          type="button"
          data-testid="nl-search"
          class="rounded-lg bg-[#6BCBA6] px-3 py-1.5 text-xs font-semibold text-[#26332F] disabled:opacity-50"
          @click="search"
        >用这些条件搜索</button>
        <button
          type="button"
          data-testid="nl-save-goal"
          class="rounded-lg border border-bg-border px-3 py-1.5 text-xs text-fg-muted hover:text-fg disabled:opacity-50"
          :disabled="saving"
          @click="saveGoal"
        >{{ saving ? "保存中…" : "保存为目标" }}</button>
        <button
          type="button"
          data-testid="nl-cancel"
          class="rounded-lg border border-bg-border px-2 py-1 text-[11px] text-fg-muted hover:text-fg"
          @click="cancel"
        >取消预览</button>
        <span class="text-[11px] text-fg-subtle">搜索与保存是两件事：只搜不存、只存不自动搜</span>
      </div>

      <p v-if="saveError" data-testid="nl-save-error" class="text-[11px] text-rose-500">{{ friendlyMessage(saveError, "目标未保存，请稍后重试") }}</p>
      <p v-if="savedGoal" data-testid="nl-saved-goal" class="text-[11px] text-emerald-500">
        已保存目标「{{ savedGoal.title || savedGoal.query }}」（{{ savedGoal.status === "active" ? "启用中" : "已暂停" }}）；本次没有发起检索
      </p>
    </div>
  </div>
</template>
