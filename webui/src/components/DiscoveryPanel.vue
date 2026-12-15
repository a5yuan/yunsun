<script setup lang="ts">
/**
 * 「找新岗位」条件区（YS-23 · ADR-0021）。
 *
 * 一条铁律先写在前面：**每次检索是一个 search_id，回包必须对得上**。
 * 用户改了关键词 / 城市，或者又点了一次检索，旧 search_id 的回包（包括轮询
 * 迟到的那次）整包丢掉，不许混进当前结果 —— 混一次就等于把别人的岗位当成
 * 新结果给用户看。
 *
 * 两条路线分开说，不合并成一团：
 * - 平台筛选：关键词、城市 —— 交回给平台自己的搜索框；
 * - 本地过滤：薪资、经验、学历 —— 采集回来后在本地筛，平台没有这个维度。
 * 来源不支持的硬条件逐项列在该来源名下（`unsupported` / 能力位为 false），
 * 不静默丢弃；来源没声明能力位就标「待核实」，不替它猜「支持」。
 *
 * manual_required：仅由用户点击带入操作页，手动确认开始。
 */
import { computed, nextTick, onBeforeUnmount, ref, watch } from "vue";
import { discoveryApi, type DiscoveryConditions, type DiscoverySource, type DiscoveryStatus } from "@/api";
import { useEngine } from "@/stores/engine";
import NlSearchBar from "@/components/NlSearchBar.vue";
import { useNav } from "@/composables/useNav";
import { DEGREE_MAPPING, EXPERIENCE_MAPPING } from "@/utils/searchFilters";

const emit = defineEmits<{ (event: "editing"): void }>();
const engine = useEngine();
const { setPage } = useNav();

/** 条件归属：平台筛选取自平台自己的能力位，本地过滤是采集后本地做。 */
type ConditionKey = "query" | "city" | "min_monthly_cny" | "experience" | "degree";
type CapKey = "supports_city" | "supports_salary" | "supports_experience" | "supports_degree";

const HARD_CAPS: { key: ConditionKey; label: string; cap: CapKey }[] = [
  { key: "city", label: "城市", cap: "supports_city" },
  { key: "min_monthly_cny", label: "薪资", cap: "supports_salary" },
  { key: "experience", label: "经验", cap: "supports_experience" },
  { key: "degree", label: "学历", cap: "supports_degree" },
];

const DEGREES = ["不限", "大专", "本科", "硕士", "博士"];
const EXPERIENCES = ["不限", "应届生", "1-3年", "3-5年", "5-10年"];
const SALARY_STEPS = [
  { label: "不限", value: null },
  { label: "10K 以上", value: 10000 },
  { label: "15K 以上", value: 15000 },
  { label: "20K 以上", value: 20000 },
  { label: "30K 以上", value: 30000 },
];

const query = ref(engine.params.query || "");
const city = ref(engine.params.city_name || "");
const minMonthly = ref<number | null>(null);
const experience = ref("不限");
const degree = ref("不限");
const advancedOpen = ref(false);

function searchMessage(message?: string | null) {
  if (!message) return "";
  if (/\/api\/|Failed to fetch|^\d{3} /i.test(message)) return "\u6682\u65F6\u65E0\u6CD5\u68C0\u7D22\uFF0C\u8BF7\u7A0D\u540E\u91CD\u8BD5";
  return message.replace(/Input should be a valid list/i, "\u8BF7\u91CD\u65B0\u9009\u62E9");
}

const allPlatforms = computed(() => engine.platforms || []);
// 顶栏切换工作平台时重置来源；只有用户主动加选才跨平台检索。
const activeSource = computed(() =>
  allPlatforms.value.find(p => p.name === engine.params.site)?.name || allPlatforms.value[0]?.name,
);
const selected = ref<string[]>([]);
watch([activeSource, () => engine.params.query, () => engine.params.city_name],
  ([site, q, c], [prev, oldQ, oldC]) => {
    if (site !== prev) {
      // 表单主动切换的来源已经同步，保留本次手填条件。
      if (selected.value.length === 1 && selected.value[0] === site) return;
      selected.value = site ? [site] : [];
      minMonthly.value = null;
      experience.value = degree.value = "不限";
    }
    // 首次加载参数可能晚于平台列表，不能覆盖已编辑的草稿。
    if (site !== prev || query.value === (oldQ || "")) query.value = q || "";
    if (site !== prev || city.value === (oldC || "")) city.value = c || "";
  }, { immediate: true });

function togglePlatform(name: string) {
  emit("editing");
  const next = selected.value.includes(name)
    ? selected.value.filter((n) => n !== name)
    : [...selected.value, name];
  // 从多来源收窄到另一个平台时同步顶栏，保留手填条件。
  if (next.length === 1 && next[0] !== engine.params.site) {
    engine.selectPlatform(next[0]);
  }
  selected.value = next;
}

const selectedMeta = computed(() => allPlatforms.value.filter((p) => selected.value.includes(p.name)));

function capOf(platform: string, cap: CapKey): boolean | null | undefined {
  return allPlatforms.value.find((x) => x.name === platform)?.[cap];
}

/** 能力位缺省：`undefined`（后端没这个键）和 `null`（JSON 显式空）都算没声明。 */
const capUnknown = (v: boolean | null | undefined) => v === undefined || v === null;

/** 提交前就能算出来的「来源不支持」：能力位明确 false 的才叫不支持。 */
const unsupportedPreview = computed(() =>
  selectedMeta.value.flatMap((p) =>
    HARD_CAPS.filter((c) => capOf(p.name, c.cap) === false).map((c) => ({
      platform: p.name,
      display: p.display_name,
      label: c.label,
      key: c.key,
    })),
  ),
);

/** 能力位缺省（undefined）= 来源没声明，标「待核实」，不替它猜支持。 */
const unknownPreview = computed(() =>
  selectedMeta.value.flatMap((p) =>
    HARD_CAPS.filter((c) => capUnknown(capOf(p.name, c.cap))).map((c) => ({
      platform: p.name,
      display: p.display_name,
      label: c.label,
    })),
  ),
);

/** 条件徽标：写了「平台筛选」就别在本地偷偷再筛一遍，反之亦然。 */
const conditionBadges = computed(() => {
  const map: Record<ConditionKey, string> = {
    query: "平台筛选",
    city: "平台筛选",
    min_monthly_cny: "本地过滤",
    experience: "本地过滤",
    degree: "本地过滤",
  };
  return {
    map,
    blocked: (key: ConditionKey) =>
      HARD_CAPS.filter((c) => c.key === key).some((c) => unsupportedPreview.value.some((u) => u.key === c.key)),
  };
});

// ── 检索状态 ──────────────────────────────────────────────────────────
const sources = ref<DiscoverySource[]>([]);
const searchId = ref<string | null>(null);
const busy = ref(false);
const retrying = ref("");
const error = ref("");
const notice = ref("");

/**
 * 代际守卫：`seq` 一变，之前所有在途回包（start / status / retry）全部作废。
 * 只靠 `search_id` 比对不够 —— 首次 start 还没回 `search_id` 时也要能作废。
 */
let seq = 0;
let timer: ReturnType<typeof setTimeout> | null = null;

const TERMINAL: DiscoveryStatus[] = ["ok", "failed", "login_required", "manual_required", "cancelled"];
const needsPoll = (list: DiscoverySource[]) => list.some((s) => !TERMINAL.includes(s.status));

function stopPoll() {
  if (timer) clearTimeout(timer);
  timer = null;
}

/** 条件变了 = 上一轮结果整体作废（清空 + 明说，不留下半截混着看）。 */
function invalidateFromConditions() {
  error.value = "";
  if (!searchId.value && !busy.value && !sources.value.length) return;
  seq += 1;
  stopPoll();
  searchId.value = null;
  sources.value = [];
  busy.value = false;
  retrying.value = "";
  notice.value = "条件已修改，上次搜索结果已作废，请重新搜索";
}

watch([query, city, minMonthly, experience, degree], invalidateFromConditions);
watch(selected, invalidateFromConditions, { deep: true });

function conditions(): DiscoveryConditions {
  return {
    query: query.value.trim(),
    city: city.value.trim() === "不限" ? "" : city.value.trim(),
    platforms: [...selected.value],
    min_monthly_cny: minMonthly.value,
    experience: experience.value === "不限" ? [] : [experience.value],
    degrees: degree.value === "不限" ? [] : [degree.value],
  };
}

/**
 * 一句话检索的「搜索」落地：把预览条件写进手填表单，**等 watcher 跑完**再发起检索。
 *
 * 顺序不能反：条件 watcher 会作废上一轮回包（`invalidateFromConditions` 里 seq++），
 * 如果先 start 再改条件，刚发出去的那一轮会满门被自己作废。
 */
async function applyAndSearch(c: {
  query: string;
  city: string;
  min_monthly_cny: number | null;
  exclusions: string[];
}) {
  query.value = c.query;
  city.value = c.city;
  minMonthly.value = c.min_monthly_cny;
  await nextTick();
  await start();
  if (c.exclusions.length && searchId.value) {
    notice.value = `排除项 ${c.exclusions.join("、")} 不会自动套用，请在结果里逐条核对`;
  }
}

// 只编辑被点击平台的运行参数。已有表单以 K/月、城市编码和多选编码为准。
function openOperation(source: DiscoverySource) {
  const site = source.platform;
  const platform = selectedMeta.value.find(p => p.name === site);
  if (!platform || !searchId.value || source.status !== "manual_required") return;
  if (engine.taskFor(site)?.running || engine.starting[site]) {
    error.value = `${platform.display_name} 正在运行，请结束后再带入条件`;
    return;
  }
  const c = conditions();
  const supports = (cap: CapKey, key: string) => platform[cap] !== false && !source.unsupported?.includes(key);
  const cityName = supports("supports_city", "city") ? c.city : "";
  const match = engine.cities.find(item => item.label === cityName);
  if (cityName && !match) {
    error.value = `城市列表中没有「${cityName}」，请核对城市名或清空城市再试`;
    return;
  }
  const salary = supports("supports_salary", "min_monthly_cny") ? c.min_monthly_cny : null;
  if (salary && salary % 1000 !== 0) {
    error.value = "操作页按整 K 填写薪资，请先在薪资筛选中选择档位";
    return;
  }
  engine.selectPlatform(site);
  Object.assign(engine.params, {
    keyword_search: true,
    query: c.query,
    city_name: match?.label ?? null,
    city_code: match?.value ?? null,
    salary_min: salary ? salary / 1000 : null,
    salary_max: null,
    salary_fuzzy: false,
    job_type: "",
    degrees: supports("supports_degree", "degrees") ? c.degrees.map(d => DEGREE_MAPPING[d]) : [],
    experience: supports("supports_experience", "experience") ? c.experience.map(e => EXPERIENCE_MAPPING[e]) : [],
  });
  setPage("operation");
}

async function start() {
  emit("editing");
  error.value = "";
  notice.value = "";
  if (!query.value.trim()) {
    error.value = "请先填写岗位关键词";
    return;
  }
  if (!selected.value.length) {
    error.value = "请至少选择一个来源";
    return;
  }
  seq += 1;
  const gen = seq;
  stopPoll();
  searchId.value = null;
  sources.value = [];
  busy.value = true;
  try {
    const r = await discoveryApi.start(conditions());
    if (gen !== seq) return; // 迟到回包：条件已改，整包丢弃
    searchId.value = r.search_id;
    sources.value = r.sources || [];
    if (needsPoll(sources.value)) poll(gen, r.search_id);
  } catch (e: any) {
    if (gen === seq) error.value = String(e?.message || e);
  } finally {
    if (gen === seq) busy.value = false;
  }
}

function poll(gen: number, id: string) {
  stopPoll();
  timer = setTimeout(async () => {
    timer = null;
    try {
      const r = await discoveryApi.status(id);
      if (gen !== seq || id !== searchId.value || r.search_id !== id) return; // 旧 search_id 的轮询回包：丢
      sources.value = r.sources || [];
      if (needsPoll(sources.value)) poll(gen, id);
    } catch (e) {
      if (gen === seq && id === searchId.value) {
        error.value = `读取检索进度失败：${e instanceof Error ? e.message : String(e)}`;
      }
    }
  }, 1200);
}

const RETRYABLE: DiscoveryStatus[] = ["failed", "login_required"];
const canRetry = (s: DiscoverySource) => RETRYABLE.includes(s.status);

/** 只重试这一张卡对应的来源；别把 ok 的来源再打一遍。 */
async function retry(s: DiscoverySource) {
  if (!searchId.value || !canRetry(s)) return;
  const id = searchId.value;
  const gen = seq;
  retrying.value = s.platform;
  error.value = "";
  try {
    const r = await discoveryApi.retry(id, [s.platform]);
    if (gen !== seq || id !== searchId.value) return;
    mergeSources(r.sources || []);
    if (needsPoll(sources.value)) poll(gen, id);
  } catch (e: any) {
    if (gen === seq) error.value = String(e?.message || e);
  } finally {
    if (gen === seq) retrying.value = "";
  }
}

function mergeSources(next: DiscoverySource[]) {
  const byPlatform = new Map(sources.value.map((s) => [s.platform, s]));
  next.forEach((s) => byPlatform.set(s.platform, s));
  sources.value = sources.value.map((s) => byPlatform.get(s.platform) || s);
  next
    .filter((s) => !sources.value.some((x) => x.platform === s.platform))
    .forEach((s) => sources.value.push(s));
}

async function cancelAll() {
  if (!searchId.value) return;
  const id = searchId.value;
  const gen = seq;
  try {
    await discoveryApi.cancel(id);
    if (gen !== seq) return;
    stopPoll();
    sources.value = sources.value.map((s) =>
      TERMINAL.includes(s.status) ? s : { ...s, status: "cancelled" as DiscoveryStatus },
    );
    notice.value = "已请求取消本次任务；已入库的记录不受影响";
  } catch (e: any) {
    if (gen === seq) error.value = String(e?.message || e);
  }
}

onBeforeUnmount(() => {
  seq += 1;
  stopPoll();
});

const STATUS_TEXT: Record<DiscoveryStatus, string> = {
  queued: "排队中",
  running: "运行中",
  ok: "成功",
  failed: "失败",
  login_required: "未登录",
  manual_required: "需手动",
  cancelled: "已取消",
};

const STATUS_TONE: Record<DiscoveryStatus, string> = {
  queued: "text-fg-subtle border-bg-border",
  running: "text-brand border-brand",
  ok: "text-emerald-500 border-emerald-500/40",
  failed: "text-red-500 border-red-500/40",
  login_required: "text-amber-500 border-amber-500/40",
  manual_required: "text-amber-500 border-amber-500/40",
  cancelled: "text-fg-subtle border-bg-border",
};

const displayName = (name: string) =>
  allPlatforms.value.find((p) => p.name === name)?.display_name || name;
const itemsCount = (s: DiscoverySource) => s.result_count ?? s.results?.length ?? null;
</script>

<template>
  <section class="shrink-0 flex flex-col gap-2" data-testid="discovery-panel" @input="emit('editing')">
    <!-- 常用条件：关键词 / 城市 / 来源。剩下的折叠。 -->
    <div class="flex flex-wrap items-end gap-2">
      <label class="min-w-[180px] flex-1 flex flex-col gap-1">
        <span class="text-sm font-semibold text-fg">
          关键词
          <span class="text-xs font-normal text-fg-subtle" data-testid="badge-query">· 平台筛选</span>
        </span>
        <input
          v-model="query"
          data-testid="discovery-query"
          class="w-full h-10 rounded-lg border border-[#6BCBA6] bg-white dark:bg-bg-raised px-3 focus:ring-2 focus:ring-brand/25 text-sm text-fg outline-none focus:border-brand"
          placeholder="输入岗位关键词，例如 Python"
        />
      </label>
      <label class="flex flex-col gap-1">
        <span class="text-sm font-semibold text-fg">
          城市
          <span class="text-xs font-normal text-fg-subtle" data-testid="badge-city">· 平台筛选</span>
        </span>
        <input
          v-model="city"
          data-testid="discovery-city"
          class="w-36 h-10 rounded-lg border border-bg-border bg-bg-raised px-2 py-1 text-sm text-fg outline-none focus:border-brand"
          placeholder="不限"
        />
      </label>
      <button
        type="button"
        data-testid="discovery-start"
        class="rounded-lg h-10 bg-[#6BCBA6] px-5 text-sm font-semibold text-[#26332F] hover:brightness-95 disabled:opacity-50"
        :disabled="busy"
        @click="start"
      >
        {{ busy ? "检索中…" : "开始找新岗位" }}
      </button>
      <button
        v-if="searchId && needsPoll(sources)"
        type="button"
        data-testid="discovery-cancel"
        class="rounded-lg border border-bg-border px-2 py-1 text-[11px] text-fg-muted hover:text-fg"
        @click="cancelAll"
      >
        取消本次
      </button>
    </div>

    <div class="flex flex-wrap items-center gap-2">
      <div class="flex flex-wrap items-center gap-2">
        <span class="text-sm font-semibold text-fg">来源（可多选）</span>
        <div class="flex flex-wrap gap-1" data-testid="discovery-platforms">
          <button
            v-for="p in allPlatforms"
            :key="p.name"
            type="button"
            :data-platform="p.name"
            :aria-pressed="selected.includes(p.name)"
            class="rounded-lg border px-3 py-1.5 text-xs transition-colors"
            :class="selected.includes(p.name)
              ? 'border-[#6BCBA6] bg-[#E5F7EF] text-[#26332F] font-semibold dark:bg-[#23463C] dark:text-[#E5F7EF]'
              : 'border-bg-border text-fg-muted hover:text-fg'"
            @click="togglePlatform(p.name)"
          >
            {{ p.display_name }}
          </button>
        </div>
      </div>
      <button
        type="button"
        data-testid="discovery-advanced-toggle"
        :aria-expanded="advancedOpen"
        class="ml-auto rounded-lg border border-bg-border px-2 py-1 text-xs text-fg-muted hover:text-fg"
        @click="advancedOpen = !advancedOpen"
      >
        {{ advancedOpen ? "收起薪资/经验/学历" : "薪资 / 经验 / 学历 ▾" }}
        <span v-if="!advancedOpen && (minMonthly || experience !== '不限' || degree !== '不限')">（已选）</span>
      </button>
    </div>

    <!-- YS-25：一句话描述 → 可编辑预览 → 「搜索」/「保存目标」两个独立按钮 -->
    <NlSearchBar
      :key="activeSource"
      :platforms="selected"
      :platform="selected[0] || ''"
      @search="applyAndSearch"
    />

    <!-- 折叠区：本地过滤条件，逐项标注归属 -->
    <div v-if="advancedOpen" class="flex flex-wrap items-end gap-2" data-testid="discovery-advanced">
      <label class="flex flex-col gap-1">
        <span class="text-[11px] text-fg-subtle">
          薪资
          <span class="text-fg-subtle/70" data-testid="badge-salary">· 本地过滤</span>
        </span>
        <select
          v-model="minMonthly"
          data-testid="discovery-salary"
          class="rounded-lg border border-bg-border bg-bg-raised px-2 py-1 text-sm text-fg"
        >
          <option v-for="o in SALARY_STEPS" :key="String(o.value)" :value="o.value">{{ o.label }}</option>
        </select>
      </label>
      <label class="flex flex-col gap-1">
        <span class="text-[11px] text-fg-subtle">
          经验
          <span class="text-fg-subtle/70" data-testid="badge-experience">· 本地过滤</span>
        </span>
        <select
          v-model="experience"
          data-testid="discovery-experience"
          class="rounded-lg border border-bg-border bg-bg-raised px-2 py-1 text-sm text-fg"
        >
          <option v-for="o in EXPERIENCES" :key="o">{{ o }}</option>
        </select>
      </label>
      <label class="flex flex-col gap-1">
        <span class="text-[11px] text-fg-subtle">
          学历
          <span class="text-fg-subtle/70" data-testid="badge-degree">· 本地过滤</span>
        </span>
        <select
          v-model="degree"
          data-testid="discovery-degree"
          class="rounded-lg border border-bg-border bg-bg-raised px-2 py-1 text-sm text-fg"
        >
          <option v-for="o in DEGREES" :key="o">{{ o }}</option>
        </select>
      </label>
      <p class="text-[11px] text-fg-subtle">
        薪资 / 经验 / 学历是采集后在本地筛的，不改变平台侧搜索范围
      </p>
    </div>

    <!-- 来源不支持的硬条件：逐项摆出来，不静默丢弃 -->
    <ul
      v-if="unsupportedPreview.length || unknownPreview.length"
      data-testid="discovery-unsupported"
      class="flex flex-col gap-0.5 rounded-xl border border-bg-border bg-bg-raised px-3 py-2 text-[11px] text-fg-muted"
    >
      <li v-for="u in unsupportedPreview" :key="`u-${u.platform}-${u.key}`" :data-unsupported="`${u.platform}:${u.key}`">
        {{ u.display }} 不支持「{{ u.label }}」
      </li>
      <li v-for="u in unknownPreview" :key="`k-${u.platform}-${u.label}`" :data-unknown="`${u.platform}:${u.label}`">
        {{ u.display }} 的「{{ u.label }}」筛选功能待核实
      </li>
    </ul>

    <p v-if="notice" data-testid="discovery-notice" class="text-[11px] text-amber-500">{{ notice }}</p>
    <p v-if="error" data-testid="discovery-error" class="text-[11px] text-red-500">{{ searchMessage(error) }}</p>

    <!-- 逐来源状态卡 -->
    <div v-if="sources.length" data-testid="discovery-sources" class="flex flex-wrap gap-2">
      <div
        v-for="s in sources"
        :key="s.platform"
        :data-source="s.platform"
        :data-status="s.status"
        class="min-w-[180px] flex-1 rounded-xl border border-bg-border bg-bg-panel px-3 py-2"
      >
        <div class="flex items-center justify-between gap-2">
          <span class="text-xs font-medium text-fg">{{ displayName(s.platform) }}</span>
          <span class="rounded-md border px-1.5 py-0.5 text-[10px]" :class="STATUS_TONE[s.status]">
            {{ STATUS_TEXT[s.status] }}
          </span>
        </div>
        <p v-if="s.status === 'ok'" data-field="count" class="mt-1 text-[11px] text-fg-subtle">
          {{ itemsCount(s) === null ? "本次检索已完成" : `本次 ${itemsCount(s)} 条` }}
        </p>
        <div v-else-if="s.status === 'manual_required'" data-field="manual" class="mt-1 text-[11px] text-fg-muted">
          <p>尚未开始。可将支持的条件带到操作页，核对后再点「启动助手」。</p>
          <button
            type="button"
            :data-manual="s.platform"
            class="mt-2 rounded-lg border border-brand px-2 py-1 text-brand"
            @click="openOperation(s)"
          >去操作页确认 · {{ displayName(s.platform) }} 关键词搜索</button>
        </div>
        <p v-else-if="s.status === 'failed' || s.status === 'login_required'" data-field="reason" class="mt-1 text-[11px] text-fg-muted">
          {{ searchMessage(s.error) || (s.status === "login_required" ? "这个来源还没登录，其他来源不受影响" : "这个来源失败了，其他来源不受影响") }}
        </p>
        <p v-else-if="s.status === 'cancelled'" class="mt-1 text-[11px] text-fg-subtle">已取消，未入库的不再写入</p>
        <p v-else class="mt-1 text-[11px] text-fg-subtle">等待结果…</p>
        <ul v-if="s.unsupported && s.unsupported.length" data-field="unsupported" class="mt-1 flex flex-col gap-0.5 text-[10px] text-fg-subtle">
          <li v-for="u in s.unsupported" :key="u">该来源不支持：{{ HARD_CAPS.find(c => c.key === u)?.label || (u === "degrees" ? "学历" : u) }}</li>
        </ul>
        <button
          v-if="canRetry(s)"
          type="button"
          :data-retry="s.platform"
          class="mt-1 rounded-lg border border-bg-border px-2 py-0.5 text-[10px] text-fg-muted hover:text-fg disabled:opacity-50"
          :disabled="retrying === s.platform"
          @click="retry(s)"
        >
          {{ retrying === s.platform ? "重试中…" : "只重试这个来源" }}
        </button>
      </div>
    </div>
  </section>
</template>
