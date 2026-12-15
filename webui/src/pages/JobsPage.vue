<script setup lang="ts">
/**
 * 岗位页（ADR-0018 / YS-23 / YS-24 / YS-26）：浏览 / 筛选 / 导出岗位数据，不在这里投递。
 *
 * 顶部两个**同级**入口：
 * - 「找新岗位」→ DiscoveryPanel：条件快照 + 逐来源状态卡，失败来源可单独重试；
 * - 「查已有岗位」→ 本地库检索（YS-24 `GET /api/library/jobs`）：q（职位/公司）、
 *   来源、状态（已投递 / 草稿 / 待核实），游标加载更多，筛选变更重置游标。
 *
 * 三条容易做错的硬约束：
 * 1. **展示的是岗位更新时间，不冒充投递时间**：列头写死「岗位更新时间」，
 *    样例数据里没有投递时间就不编一个。
 * 2. **清空筛选不清数据**：只把筛选条件归零再读一页全量，已经读到的列表在回包
 *    之前原样留着，不先清空成白屏。
 * 3. **空态分两种**：库里本来就没有岗位（引导去「找新岗位」）vs 当前筛选没命中
 *    （提示放宽条件）—— 两句话不能说成同一句。
 *
 * 详情（YS-26）：点行调 `GET /api/library/jobs/{id}/detail`，宽屏左列表右详情、
 * 窄屏浮层抽屉；回包按 `data-job-key` 丢弃迟到响应；「查看原文」只在服务端给出
 * `can_open_original=true` 时渲染，点击走 `pywebview.api.open_external(url)`。
 *
 * 「求职进展 · 已投递」带入 `status=submitted`：两条入口都支持 ——
 * URL 查询串 `?view=existing&status=submitted`，或运行期事件
 * `window.dispatchEvent(new CustomEvent('boss:library-filter', { detail: { status: 'submitted' } }))`。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import ResultTable from "@/components/ResultTable.vue";
import DiscoveryPanel from "@/components/DiscoveryPanel.vue";
import JobDetailDrawer from "@/components/JobDetailDrawer.vue";
import { libraryApi, type LibraryJob } from "@/api";
import { useEngine } from "@/stores/engine";

const engine = useEngine();

const mode = ref<"new" | "existing">("new");
// ResultTable 属于当前平台的采集文件，不属于 discovery 的 search_id。
// 编辑或发起检索后收起；用户仍可显式展开，保留文件、筛选和读取状态。
const showSnapshot = ref(true);

function readError(e: unknown) {
  const message = e instanceof Error ? e.message : String(e);
  return /\/api\/|Failed to fetch|^\d{3} /i.test(message) ? "暂时无法读取，请稍后重试" : message;
}

const ENTRY_CLASS =
  "rounded-lg border px-3 py-1.5 text-xs transition-colors disabled:opacity-50";
const entryClass = (target: "new" | "existing") =>
  mode.value === target
    ? `${ENTRY_CLASS} border-[#6BCBA6] bg-[#E5F7EF] text-[#26332F] dark:bg-[#23463C] dark:text-[#E5F7EF]`
    : `${ENTRY_CLASS} border-bg-border text-fg-muted hover:text-fg`;

// ============================================================================
// 查已有岗位：筛选 + 游标分页
// ============================================================================
/** 状态选项只列后端 `_FILTER_STATUSES` 支持的三个：多传会 400 BAD_STATUS。 */
const STATUS_OPTIONS = [
  { value: "", label: "全部状态" },
  { value: "submitted", label: "已投递" },
  { value: "drafted", label: "草稿" },
  { value: "unknown", label: "待核实" },
];

/** 列表徽标文案：`pending` 在列表里可见，但后端接口还不能按它筛（见下方提示）。 */
const STATUS_TEXT: Record<string, string> = {
  submitted: "已投递",
  drafted: "草稿",
  unknown: "待核实",
  pending: "待复核（占用中）",
  new: "未投递",
};
const STATUS_TONE: Record<string, string> = {
  submitted: "text-emerald-500 border-emerald-500/40",
  drafted: "text-brand border-brand",
  unknown: "text-amber-500 border-amber-500/40",
  pending: "text-amber-500 border-amber-500/40",
  new: "text-fg-subtle border-bg-border",
};

const q = ref("");
const platform = ref("");
const status = ref("");

const items = ref<LibraryJob[]>([]);
const total = ref(0);
const nextCursor = ref<string | null>(null);
const loading = ref(false);
const loadingMore = ref(false);
const loaded = ref(false);
const error = ref("");
/** 代际守卫：筛选变了就作废在途回包，避免旧筛选的页混进新结果。 */
let listSeq = 0;

const hasFilters = computed(
  () => !!(q.value.trim() || platform.value || status.value),
);

const platforms = computed(() => engine.platforms || []);
const platformName = (name: string) =>
  platforms.value.find((p) => p.name === name)?.display_name || name;

function formatUpdated(ts: number | null | undefined): string {
  if (typeof ts !== "number" || !Number.isFinite(ts) || ts <= 0) return "暂无公司信息";
  const d = new Date(ts * 1000);
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

const queryParams = () => ({
  q: q.value.trim(),
  platform: platform.value,
  status: status.value,
});

async function loadLibrary(reset: boolean) {
  if (reset) {
    listSeq += 1;
    loading.value = true;
  } else {
    if (!nextCursor.value || loadingMore.value) return;
    loadingMore.value = true;
  }
  const gen = listSeq;
  const cursor = reset ? null : nextCursor.value;
  error.value = "";
  try {
    const r = await libraryApi.jobs({ ...queryParams(), ...(cursor ? { cursor } : {}) });
    if (gen !== listSeq) return; // 迟到回包：筛选已经变了，整包丢弃
    const incoming = r.items || [];
    if (reset) {
      items.value = incoming;
    } else {
      // 游标分页去重：同一 job_id 不重复插进列表
      const seen = new Set(items.value.map((x) => x.job_id));
      items.value = [...items.value, ...incoming.filter((x) => !seen.has(x.job_id))];
    }
    total.value = typeof r.total === "number" ? r.total : items.value.length;
    nextCursor.value = r.next_cursor || null;
    loaded.value = true;
  } catch (e: any) {
    if (gen === listSeq) error.value = readError(e);
  } finally {
    if (gen === listSeq) {
      loading.value = false;
      loadingMore.value = false;
    }
  }
}

/** 筛选变更：重置游标，从第一页重新读（旧列表在回包前不动）。 */
function reloadFromFilters() {
  nextCursor.value = null;
  loadLibrary(true);
}

function applyStatus(value: string) {
  status.value = value;
  mode.value = "existing";
  reloadFromFilters();
}

/** 清空筛选：条件归零再读全量，**不清**已经读到的数据（回包到了才替换）。 */
function clearFilters() {
  q.value = "";
  platform.value = "";
  status.value = "";
  reloadFromFilters();
}

watch([platform, status], () => {
  if (mode.value !== "existing") return;
  reloadFromFilters();
});

watch(mode, (m) => {
  if (m === "existing" && !loaded.value && !loading.value) reloadFromFilters();
});

/** 求职进展等入口带入筛选：URL 查询串 + 运行期事件都走这一条。 */
function applyIntent(detail: { q?: string; platform?: string; status?: string } | null | undefined) {
  if (!detail || typeof detail !== "object") return;
  if (typeof detail.q === "string") q.value = detail.q;
  if (typeof detail.platform === "string") platform.value = detail.platform;
  if (typeof detail.status === "string") status.value = detail.status;
  mode.value = "existing";
  reloadFromFilters();
}

function onLibraryFilterEvent(e: Event) {
  applyIntent((e as CustomEvent).detail);
}

function readLocationIntent() {
  try {
    const sp = new URLSearchParams(window.location.search || "");
    const wanted =
      sp.get("view") === "existing" ||
      sp.has("library_status") ||
      sp.get("status") === "submitted";
    if (!wanted) return;
    applyIntent({
      q: sp.get("q") || "",
      platform: sp.get("platform") || "",
      status: sp.get("library_status") || sp.get("status") || "",
    });
  } catch {
    /* 没有 location（非浏览器环境）就当没意图 */
  }
}

onMounted(() => {
  window.addEventListener("boss:library-filter", onLibraryFilterEvent);
  readLocationIntent();
});
onBeforeUnmount(() => {
  listSeq += 1;
  window.removeEventListener("boss:library-filter", onLibraryFilterEvent);
});

// ============================================================================
// 详情联调（YS-26）：点行读服务端详情，迟到回包按 data-job-key 丢弃
// ============================================================================
const selected = ref<LibraryJob | null>(null);
const drawerRef = ref<InstanceType<typeof JobDetailDrawer> | null>(null);
const detailError = ref("");
let detailSeq = 0;

async function selectRow(it: LibraryJob) {
  selected.value = it;
  detailError.value = "";
  const key = it.job_id;
  detailSeq += 1;
  const gen = detailSeq;
  try {
    const r = await libraryApi.detail(key);
    // 两道关：先看当前选中的还是不是这一行，再由 drawer 按 data-job-key 挡一次
    if (gen !== detailSeq || !selected.value || selected.value.job_id !== key) return;
    drawerRef.value?.receiveDetail(key, (r?.detail ?? null) as Record<string, unknown> | null);
  } catch (e: any) {
    if (gen === detailSeq && selected.value?.job_id === key) {
      detailError.value = readError(e);
    }
  }
}

const widescreen = ref(false);
function syncWide() {
  widescreen.value = typeof window !== "undefined" && window.innerWidth >= 1100;
}
onMounted(() => {
  syncWide();
  window.addEventListener("resize", syncWide);
});
onBeforeUnmount(() => window.removeEventListener("resize", syncWide));
</script>

<template>
  <div class="h-full w-full p-3 min-h-0 flex flex-col gap-2 overflow-y-auto">
    <!-- 两个同级入口：找新岗位 / 查已有岗位 -->
    <div class="flex items-center gap-2 shrink-0" role="tablist" data-testid="jobs-entries">
      <button
        type="button"
        role="tab"
        data-testid="entry-new"
        :aria-selected="mode === 'new'"
        :class="entryClass('new')"
        @click="mode = 'new'"
      >
        找新岗位
      </button>
      <button
        type="button"
        role="tab"
        data-testid="entry-existing"
        :aria-selected="mode === 'existing'"
        :class="entryClass('existing')"
        @click="mode = 'existing'"
      >
        查已有岗位
      </button>
      <p class="ml-auto text-[11px] text-fg-subtle">
        新岗位来自所选平台，已有岗位保存在本机
      </p>
    </div>

    <DiscoveryPanel v-if="mode === 'new'" @editing="showSnapshot = false" />

    <!-- 查已有岗位：本地库检索（YS-24）-->
    <section v-else data-testid="library-panel" class="flex-1 min-h-0 flex flex-col gap-2">
      <div class="flex flex-wrap items-end gap-2 shrink-0">
        <label class="flex flex-col gap-1">
          <span class="text-[11px] text-fg-subtle">职位 / 公司</span>
          <input
            v-model="q"
            data-testid="library-q"
            class="w-48 rounded-lg border border-bg-border bg-bg-raised px-2 py-1 text-sm text-fg outline-none focus:border-brand"
            placeholder="例如 后端 / 甲公司"
            @keyup.enter="reloadFromFilters"
          />
        </label>
        <label class="flex flex-col gap-1">
          <span class="text-[11px] text-fg-subtle">来源</span>
          <select
            v-model="platform"
            data-testid="library-platform"
            class="rounded-lg border border-bg-border bg-bg-raised px-2 py-1 text-sm text-fg"
          >
            <option value="">全部来源</option>
            <option v-for="p in platforms" :key="p.name" :value="p.name">
              {{ p.display_name }}
            </option>
          </select>
        </label>
        <label class="flex flex-col gap-1">
          <span class="text-[11px] text-fg-subtle">状态</span>
          <select
            v-model="status"
            data-testid="library-status"
            class="rounded-lg border border-bg-border bg-bg-raised px-2 py-1 text-sm text-fg"
          >
            <option v-for="o in STATUS_OPTIONS" :key="o.value" :value="o.value">
              {{ o.label }}
            </option>
          </select>
        </label>
        <button
          type="button"
          data-testid="library-search"
          class="rounded-lg bg-[#6BCBA6] px-4 py-1.5 text-sm font-semibold text-[#26332F] hover:brightness-95 disabled:opacity-50"
          :disabled="loading"
          @click="reloadFromFilters"
        >
          {{ loading ? "查询中…" : "查询" }}
        </button>
        <button
          type="button"
          data-testid="library-clear"
          class="rounded-lg border border-bg-border px-2 py-1 text-[11px] text-fg-muted hover:text-fg"
          @click="clearFilters"
        >
          清空筛选
        </button>
        <button
          type="button"
          data-testid="library-submitted-shortcut"
          class="rounded-lg border border-bg-border px-2 py-1 text-[11px] text-fg-muted hover:text-fg"
          @click="applyStatus('submitted')"
        >
          求职进展 · 已投递
        </button>
      </div>

      <p class="text-[11px] text-fg-subtle shrink-0" data-testid="library-hint">
        列表按岗位更新时间显示。待复核状态可在列表中查看。
      </p>

      <p v-if="error" data-testid="library-error" class="text-[11px] text-red-500 shrink-0">
        读取失败：{{ error }}
      </p>
      <p v-if="detailError" data-testid="library-detail-error" class="text-[11px] text-red-500 shrink-0">
        详情读取失败：{{ detailError }}
      </p>

      <div class="flex-1 min-h-0 flex gap-2">
        <div class="flex-1 min-w-0 min-h-0 flex flex-col gap-2">
          <p v-if="loaded && !items.length && !loading" class="text-xs text-fg-muted" data-testid="library-total">
            共 {{ total }} 条
          </p>
          <p v-else-if="loaded" class="text-xs text-fg-muted" data-testid="library-total">
            共 {{ total }} 条（已载入 {{ items.length }} 条）
          </p>

          <!-- 空态两种：库里本来没有 vs 当前筛选没命中 -->
          <div
            v-if="loaded && !items.length && !loading && !hasFilters"
            data-testid="library-empty-none"
            class="rounded-xl border border-bg-border bg-bg-raised px-3 py-2 text-xs text-fg-muted"
          >
            还没有岗位：本地库里还没有采集过的岗位，先去「找新岗位」采集一批。
          </div>
          <div
            v-else-if="loaded && !items.length && !loading && hasFilters"
            data-testid="library-empty-filtered"
            class="rounded-xl border border-bg-border bg-bg-raised px-3 py-2 text-xs text-fg-muted"
          >
            当前筛选没有结果，放宽条件（关键词 / 来源 / 状态）再试。
          </div>
          <div
            v-else-if="!loaded && loading"
            data-testid="library-loading"
            class="text-xs text-fg-subtle"
          >
            读取本地岗位库…
          </div>

          <div v-if="items.length" class="flex-1 min-h-0 overflow-y-auto" data-testid="library-list">
            <table class="w-full text-xs">
              <thead>
                <tr class="text-left text-fg-subtle">
                  <th class="py-1 pr-2">职位</th>
                  <th class="py-1 pr-2">公司</th>
                  <th class="py-1 pr-2">来源</th>
                  <th class="py-1 pr-2" title="岗位更新时间，不是投递时间">岗位更新时间</th>
                  <th class="py-1 pr-2">状态</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="it in items"
                  :key="it.job_id"
                  data-testid="library-row"
                  :data-job-id="it.job_id"
                  class="cursor-pointer border-b border-bg-border hover:bg-bg-raised"
                  :class="selected && selected.job_id === it.job_id ? 'bg-bg-raised' : ''"
                  @click="selectRow(it)"
                >
                  <td class="py-1.5 pr-2 text-fg">{{ it.title }}</td>
                  <td class="py-1.5 pr-2 text-fg-muted">{{ it.company || "暂无公司信息" }}</td>
                  <td class="py-1.5 pr-2 text-fg-muted">{{ platformName(it.platform) }}</td>
                  <td class="py-1.5 pr-2 text-fg-muted" data-field="updated-at">{{ formatUpdated(it.updated_at) }}</td>
                  <td class="py-1.5 pr-2">
                    <span
                      class="rounded-md border px-1.5 py-0.5 text-[10px]"
                      :class="STATUS_TONE[it.status] || STATUS_TONE.new"
                    >{{ STATUS_TEXT[it.status] || it.status }}</span>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>

          <div v-if="nextCursor" class="shrink-0">
            <button
              type="button"
              data-testid="library-load-more"
              class="rounded-lg border border-bg-border px-3 py-1 text-[11px] text-fg-muted hover:text-fg disabled:opacity-50"
              :disabled="loadingMore"
              @click="loadLibrary(false)"
            >
              {{ loadingMore ? "加载中…" : "加载更多" }}
            </button>
          </div>
        </div>

        <!-- 宽屏右栏：点行读服务端详情（YS-26） -->
        <JobDetailDrawer
          v-if="widescreen"
          ref="drawerRef"
          mode="split"
          :job="selected"
          :platform="selected?.platform || engine.params.site"
          @close="selected = null"
        />
        <aside
          v-if="widescreen && !selected"
          data-testid="library-detail-empty"
          class="w-[380px] shrink-0 border-l border-bg-border bg-bg-panel px-4 py-3 text-xs text-fg-subtle"
        >点左侧一行查看详情</aside>
      </div>

      <!-- 窄屏：浮层抽屉 -->
      <JobDetailDrawer
        v-if="!widescreen"
        ref="drawerRef"
        mode="drawer"
        :job="selected"
        :platform="selected?.platform || engine.params.site"
        @close="selected = null"
      />
    </section>

    <button
      v-if="mode === 'new'"
      type="button"
      data-testid="jobs-snapshot-toggle"
      class="shrink-0 border-t border-bg-border pt-2 text-left text-xs text-fg-muted"
      :aria-expanded="showSnapshot"
      @click="showSnapshot = !showSnapshot"
    >
      {{ showSnapshot ? '收起' : '查看' }} {{ platformName(engine.params.site) }} 的历史采集文件（不是本次检索结果）
    </button>
    <div v-show="mode === 'new' && showSnapshot" class="flex-1 min-h-0 flex flex-col">
      <ResultTable />
    </div>
  </div>
</template>
