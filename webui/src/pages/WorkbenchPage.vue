<script setup lang="ts">
/**
 * 批量工作台（YS-27 / ADR-0021）。
 *
 * 做什么：把「复核 / 收藏 / 准备草稿 / 加入待投」四个动作做成批量，**不批量授权发送**。
 * 列表沿用岗位库检索 `libraryApi.jobs`（100/页），只读本地快照；动作走
 * `POST /api/workbench/batches`，逐项回包写清成功 / 跳过 / 失败原因。
 *
 * 四条硬约束（改之前先看）：
 * 1. 「当前页全选」只选**已加载**的项，不偷偷去拉未加载的页；要覆盖全部匹配必须显式点
 *    「选择全部匹配」，那条路会按 `next_cursor` 走完所有页，上限 500 截断并明说截断。
 * 2. 全选走游标期间**岗位总数变了就中止**（首末 `total` 不一致）：此时选出来的集合不是
 *    用户看到的那批，宁可不选也不能选错，提示刷新后重新选择。
 * 3. 筛选一变，**未确认的选择立即清空**并提示「筛选已变化，请重新选择」——旧筛选下的
 *    勾选落到新列表上就会误操作。
 * 4. 点确认时**深拷贝 job_ids 并冻结**，之后改选择不影响已经发出去的这一批；
 *    请求中禁用重复提交（一次点击只发一个批次）。
 *
 * 结果汇总里的排除项（已投 / 待核实 / 已被占用）是从 skipped 项的 `reason` 归类的。
 * `reason` 口径以 `src/workbench_service.py` 为准（稳定短码，见 `REASON_TEXT`）：
 * `ALREADY_SUBMITTED` / `NEEDS_VERIFICATION` / `CLAIM_PENDING`；同时兼容旧写法的
 * 小写短码（already_submitted / unknown / occupied）与中文文案。
 *
 * request_id 在弹确认框时生成并存进 confirm（与 job_ids 一起冻结），失败重试复用
 * 同一个 request_id：后端按号幂等回放，不会因为「响应丢了再点一次」变出第二批。
 */
import { computed, onMounted, ref, watch } from "vue";
import { libraryApi, workbenchApi, type LibraryJob, type WorkbenchAction, type WorkbenchBatch } from "@/api";
import { useEngine } from "@/stores/engine";

const engine = useEngine();

/** 列表页大小：工作台一次读 100 条，比岗位页的 30 更适合批量勾选。 */
const PAGE_LIMIT = 100;
/** 「选择全部匹配」的硬上限：超过就截断并明写，不静默继续拉。 */
const SELECT_ALL_CAP = 500;

const STATUS_OPTIONS = [
  { value: "", label: "全部状态" },
  { value: "submitted", label: "已投递" },
  { value: "drafted", label: "草稿标记" },
  { value: "unknown", label: "待核实" },
];

const STATUS_TEXT: Record<string, string> = {
  submitted: "已投递",
  drafted: "草稿标记",
  unknown: "待核实",
  pending: "待复核（占用中）",
  new: "未投递",
};

const ACTIONS: { key: WorkbenchAction; label: string; hint: string }[] = [
  { key: "review", label: "复核", hint: "标记为已复核，不投递" },
  { key: "favorite", label: "收藏", hint: "加入收藏关系，不删岗位" },
  { key: "prepare", label: "准备草稿", hint: "本地模板，不发送；可查看已有正文或补生成" },
  { key: "enqueue", label: "加入待投", hint: "进待投队列，已投 / 待核实不可再次入队" },
];
/** 筛选变更后的固定提示语（测试按这句断言，别随手改字）。 */
const FILTER_NOTICE_TEXT = "筛选已变化，请重新选择";

const ACTION_LABEL: Record<WorkbenchAction, string> = {
  review: "复核",
  favorite: "收藏",
  prepare: "准备草稿",
  enqueue: "加入待投",
};

// ============================================================================
// 列表：筛选 + 游标（与岗位页同一套参数，只读本地快照）
// ============================================================================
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
/** 代际守卫：筛选变了就作废在途回包（含「全部匹配」的游标循环）。 */
let listSeq = 0;

const platforms = computed(() => engine.platforms || []);
const platformName = (name: string) =>
  platforms.value.find((p) => p.name === name)?.display_name || name;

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
    const r = await libraryApi.jobs({
      ...queryParams(),
      limit: PAGE_LIMIT,
      ...(cursor ? { cursor } : {}),
    });
    if (gen !== listSeq) return; // 迟到回包：筛选已经变了，整包丢弃
    const incoming = r.items || [];
    if (reset) {
      items.value = incoming;
    } else {
      // 游标分页去重：同一个 job_id 不重复插进列表
      const seen = new Set(items.value.map((x) => x.job_id));
      items.value = [...items.value, ...incoming.filter((x) => !seen.has(x.job_id))];
    }
    total.value = typeof r.total === "number" ? r.total : items.value.length;
    nextCursor.value = r.next_cursor || null;
    loaded.value = true;
  } catch (e: any) {
    if (gen === listSeq) error.value = String(e?.message || e);
  } finally {
    if (gen === listSeq) {
      loading.value = false;
      loadingMore.value = false;
    }
  }
}

/** 筛选变更：作废选择 + 提示重选 + 从第一页重新读。 */
function applyFilterChange() {
  clearSelection();
  filterNotice.value = FILTER_NOTICE_TEXT;
  nextCursor.value = null;
  loadLibrary(true);
}

function clearFilters() {
  q.value = "";
  platform.value = "";
  status.value = "";
  applyFilterChange();
}

watch([platform, status], () => {
  if (!loaded.value && !loading.value) return; // 挂载后的首读由 onMounted 负责
  applyFilterChange();
});

onMounted(() => {
  loadLibrary(true);
});

// ============================================================================
// 选择：当前页全选 vs 全部匹配
// ============================================================================
/** 已选 job_id（可能包含尚未加载到的页：那是「选择全部匹配」选出来的）。 */
const selected = ref<Set<string>>(new Set());
const filterNotice = ref("");
const selectNote = ref("");
const selectingAll = ref(false);

const selectedCount = computed(() => selected.value.size);

function clearSelection() {
  selected.value = new Set();
  selectNote.value = "";
}

function toggleOne(jobId: string) {
  const next = new Set(selected.value);
  if (next.has(jobId)) next.delete(jobId);
  else next.add(jobId);
  selected.value = next;
}

/** 当前页全选：**只选已加载的项**（不发起任何额外请求）。 */
function selectLoaded() {
  selected.value = new Set(items.value.map((x) => x.job_id));
  selectNote.value = "";
}

/**
 * 选择全部匹配：按 next_cursor 走完所有页。
 * - 每页都核对 `total` 与首页一致，不一致立即中止并清空选择（提示刷新）；
 * - 累到 500 项就停，截断并明说；
 * - 在途期间筛选变了（代际不同）就整包丢弃。
 */
async function selectAllMatching() {
  if (selectingAll.value) return;
  selectingAll.value = true;
  selectNote.value = "";
  const gen = listSeq;
  try {
    const seen = new Set<string>();
    const ids: string[] = [];
    let baseline: number | null = null;
    let cursor: string | null = null;
    let truncated = false;
    for (;;) {
      const r = await libraryApi.jobs({
        ...queryParams(),
        limit: PAGE_LIMIT,
        ...(cursor ? { cursor } : {}),
      });
      if (gen !== listSeq) return; // 筛选已变，这次全选作废
      const pageTotal = typeof r.total === "number" ? r.total : null;
      if (baseline === null) {
        baseline = pageTotal;
      } else if (pageTotal !== null && baseline !== null && pageTotal !== baseline) {
        selected.value = new Set();
        selectNote.value = `岗位总数从 ${baseline} 变成 ${pageTotal}，已中止全选，请刷新后重新选择`;
        return;
      }
      for (const it of r.items || []) {
        if (seen.has(it.job_id)) continue;
        seen.add(it.job_id);
        ids.push(it.job_id);
        if (ids.length >= SELECT_ALL_CAP) {
          truncated = true;
          break;
        }
      }
      cursor = r.next_cursor || null;
      if (truncated || !cursor) break;
    }
    selected.value = new Set(ids);
    if (truncated) {
      selectNote.value = `匹配项超过 ${SELECT_ALL_CAP} 项，已截断到 ${SELECT_ALL_CAP} 项，剩余请缩小筛选后再选`;
    }
  } catch (e: any) {
    selectNote.value = `全选失败：${String(e?.message || e)}`;
  } finally {
    selectingAll.value = false;
  }
}

// ============================================================================
// 动作条：确认 → 深拷贝冻结 → 提交（请求中禁止重复提交）
// ============================================================================
const confirm = ref<{
  open: boolean;
  action: WorkbenchAction | null;
  ids: string[];
  requestId: string;
}>({
  open: false,
  action: null,
  ids: [],
  requestId: "",
});
const submitting = ref(false);
const submitError = ref("");
const result = ref<WorkbenchBatch | null>(null);
const replayed = ref(false);

function openConfirm(action: WorkbenchAction) {
  if (!selected.value.size || submitting.value) return;
  submitError.value = "";
  // 弹窗里摆的是此刻的选择快照；request_id 一起冻结，重试沿用同一个号
  confirm.value = { open: true, action, ids: [...selected.value], requestId: newRequestId() };
}

function cancelConfirm() {
  if (submitting.value) return; // 请求在途不给取消，避免「界面说取消了、后端还在跑」
  confirm.value = { open: false, action: null, ids: [], requestId: "" };
}

function newRequestId(): string {
  const rnd = Math.random().toString(36).slice(2, 10);
  return `wb-${Date.now().toString(36)}-${rnd}`;
}

async function confirmSubmit() {
  // 重复点击只发一次：submitting 在第一个 await 之前就置位
  if (submitting.value) return;
  const action = confirm.value.action;
  if (!action) return;
  // 确认时深拷贝并冻结：之后无论界面怎么改选择，发出去的就是这一批
  const frozen: string[] = Object.freeze([...confirm.value.ids]) as string[];
  if (!frozen.length) return;
  const requestId = confirm.value.requestId || newRequestId();
  submitting.value = true;
  submitError.value = "";
  try {
    const r = await workbenchApi.createBatch({
      request_id: requestId,
      action,
      job_ids: frozen,
    });
    result.value = r.batch;
    replayed.value = !!r.replayed;
    confirm.value = { open: false, action: null, ids: [], requestId: "" };
  } catch (e: any) {
    submitError.value = String(e?.message || e);
  } finally {
    submitting.value = false;
  }
}

// ============================================================================
// 结果汇总：成功 / 跳过 / 失败 + 排除项（已投 / 待核实 / 已被占用）
// ============================================================================
const counts = computed(() => {
  const b = result.value;
  if (!b) return null;
  const list = b.items || [];
  const by = (r: string) => list.filter((x) => x.result === r).length;
  const c = b.counts || {};
  return {
    total: typeof c.total === "number" ? c.total : list.length,
    done: typeof c.done === "number" ? c.done : by("done"),
    skipped: typeof c.skipped === "number" ? c.skipped : by("skipped"),
    failed: typeof c.failed === "number" ? c.failed : by("failed"),
  };
});

const RESULT_TEXT: Record<string, string> = { done: "成功", skipped: "跳过", failed: "失败" };

/**
 * 后端 `reason` 的展示文案（口径 = `src/workbench_service.py` 的稳定短码）。
 * 只做翻译，不做判定；遇到未知短码原样显示，不隐藏。
 */
const REASON_TEXT: Record<string, string> = {
  REVIEWED: "已标记复核",
  FAVORITED: "已收藏",
  DRAFTED: "已准备草稿",
  ENQUEUED: "已加入待投",
  ALREADY_SUBMITTED: "已投递，不再入队",
  CLAIM_PENDING: "已被占用（投递中）",
  NEEDS_VERIFICATION: "待核实，需先核实结果",
  ALREADY_REVIEWED: "此前已复核",
  ALREADY_FAVORITE: "此前已收藏",
  ALREADY_DRAFTED: "此前已准备草稿",
  DRAFT_EMPTY: "未准备：岗位标题为空",
  ALREADY_ENQUEUED: "此前已加入待投",
  NOT_FOUND: "岗位不存在",
};

/** 短码 → `中文（CODE）`；不在表里的原样返回。 */
function reasonText(reason: string): string {
  const code = reason.trim();
  const label = REASON_TEXT[code.toUpperCase()];
  return label ? `${label}（${code}）` : reason;
}

/** 排除项归类：只看 skipped 项的 reason。顺序有意义——已投优先于占用。 */
const excluded = computed(() => {
  const out = { submitted: 0, unknown: 0, occupied: 0 };
  const list = result.value?.items || [];
  for (const it of list) {
    if (it.result !== "skipped") continue;
    const reason = String(it.reason || "").toLowerCase();
    if (/already_submitted|已投/.test(reason)) out.submitted += 1;
    else if (/needs_verification|unknown|待核实/.test(reason)) out.unknown += 1;
    else if (/claim_pending|occupied|pending|占用/.test(reason)) out.occupied += 1;
  }
  return out;
});

const resultItems = computed(() => result.value?.items || []);

const copyState = ref({ id: "", message: "" });
watch(result, () => { copyState.value = { id: "", message: "" }; });

async function copyDraft(id: string, text: string): Promise<void> {
  try {
    await navigator.clipboard.writeText(text);
    copyState.value = { id, message: "已复制" };
  } catch {
    copyState.value = { id, message: "无法访问剪贴板，请选中正文手动复制" };
  }
}

function formatUpdated(ts: number | null | undefined): string {
  if (typeof ts !== "number" || !Number.isFinite(ts) || ts <= 0) return "本地快照没有这一项";
  const d = new Date(ts * 1000);
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}
</script>

<template>
  <div class="h-full w-full p-4 min-h-0 flex flex-col gap-2" data-testid="workbench-panel">
    <div class="flex flex-wrap items-end gap-2 shrink-0">
      <label class="flex flex-col gap-1">
        <span class="text-[11px] text-fg-subtle">职位 / 公司</span>
        <input
          v-model="q"
          data-testid="workbench-q"
          class="w-44 rounded-lg border border-bg-border bg-bg-raised px-2 py-1 text-sm text-fg outline-none focus:border-brand"
          placeholder="例如 后端 / 甲公司"
          @keyup.enter="applyFilterChange"
        />
      </label>
      <label class="flex flex-col gap-1">
        <span class="text-[11px] text-fg-subtle">来源</span>
        <select
          v-model="platform"
          data-testid="workbench-platform"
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
          data-testid="workbench-status"
          class="rounded-lg border border-bg-border bg-bg-raised px-2 py-1 text-sm text-fg"
        >
          <option v-for="o in STATUS_OPTIONS" :key="o.value" :value="o.value">
            {{ o.label }}
          </option>
        </select>
      </label>
      <button
        type="button"
        data-testid="workbench-search"
        class="rounded-lg bg-brand px-3 py-1.5 text-xs font-medium text-white disabled:opacity-50"
        :disabled="loading"
        @click="applyFilterChange"
      >
        {{ loading ? "查询中…" : "查询" }}
      </button>
      <button
        type="button"
        data-testid="workbench-clear"
        class="rounded-lg border border-bg-border px-2 py-1 text-[11px] text-fg-muted hover:text-fg"
        @click="clearFilters"
      >
        清空筛选
      </button>
      <p class="ml-auto text-[11px] text-fg-subtle">
        批量只做复核 / 收藏 / 准备草稿 / 加入待投，不批量授权发送
      </p>
    </div>

    <p v-if="filterNotice" data-testid="workbench-filter-notice" class="text-[11px] text-amber-500 shrink-0">
      {{ filterNotice }}
    </p>
    <p v-if="error" data-testid="workbench-error" class="text-[11px] text-red-500 shrink-0">
      读取失败：{{ error }}
    </p>

    <!-- 选择工具条 -->
    <div class="flex flex-wrap items-center gap-2 shrink-0">
      <button
        type="button"
        data-testid="workbench-select-page"
        class="rounded-lg border border-bg-border px-2 py-1 text-[11px] text-fg-muted hover:text-fg disabled:opacity-50"
        :disabled="!items.length"
        @click="selectLoaded"
      >
        当前页全选
      </button>
      <button
        type="button"
        data-testid="workbench-select-all"
        class="rounded-lg border border-bg-border px-2 py-1 text-[11px] text-fg-muted hover:text-fg disabled:opacity-50"
        :disabled="selectingAll || loading"
        @click="selectAllMatching"
      >
        {{ selectingAll ? "正在匹配…" : "选择全部匹配" }}
      </button>
      <button
        type="button"
        data-testid="workbench-clear-select"
        class="rounded-lg border border-bg-border px-2 py-1 text-[11px] text-fg-muted hover:text-fg"
        @click="clearSelection"
      >
        取消选择
      </button>
      <span data-testid="workbench-selected-count" class="text-[11px] text-fg-muted">
        已选 {{ selectedCount }} / 已载入 {{ items.length }} / 全部匹配 {{ total }}
      </span>
      <span class="text-[11px] text-fg-subtle">
        「当前页全选」只选已加载的 {{ items.length }} 项；要覆盖全部匹配请点「选择全部匹配」（上限 {{ SELECT_ALL_CAP }}）
      </span>
    </div>
    <p v-if="selectNote" data-testid="workbench-select-note" class="text-[11px] text-amber-500 shrink-0">
      {{ selectNote }}
    </p>

    <!-- 动作条 -->
    <div class="flex flex-wrap items-center gap-2 shrink-0" data-testid="workbench-actions">
      <button
        v-for="a in ACTIONS"
        :key="a.key"
        type="button"
        :data-testid="`workbench-action-${a.key}`"
        :title="a.hint"
        class="rounded-lg bg-brand px-3 py-1.5 text-xs font-medium text-white disabled:opacity-50"
        :disabled="!selectedCount || submitting"
        @click="openConfirm(a.key)"
      >
        {{ a.label }}
      </button>
      <p v-if="submitError" data-testid="workbench-submit-error" class="text-[11px] text-red-500">
        提交失败：{{ submitError }}
      </p>
    </div>

    <!-- 列表 -->
    <div v-if="items.length" class="flex-1 min-h-0 overflow-y-auto" data-testid="workbench-list">
      <table class="w-full text-xs">
        <thead>
          <tr class="text-left text-fg-subtle">
            <th class="py-1 pr-2 w-8">选</th>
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
            data-testid="workbench-row"
            :data-job-id="it.job_id"
            class="border-t border-bg-border"
          >
            <td class="py-1 pr-2">
              <input
                type="checkbox"
                data-testid="workbench-check"
                :data-job-id="it.job_id"
                :checked="selected.has(it.job_id)"
                @change="toggleOne(it.job_id)"
              />
            </td>
            <td class="py-1 pr-2 text-fg">{{ it.title }}</td>
            <td class="py-1 pr-2 text-fg-muted">{{ it.company }}</td>
            <td class="py-1 pr-2 text-fg-muted">{{ platformName(it.platform) }}</td>
            <td class="py-1 pr-2 text-fg-muted">{{ formatUpdated(it.updated_at) }}</td>
            <td class="py-1 pr-2 text-fg-muted">{{ STATUS_TEXT[it.status] || it.status }}</td>
          </tr>
        </tbody>
      </table>

      <div v-if="nextCursor" class="py-2">
        <button
          type="button"
          data-testid="workbench-load-more"
          class="rounded-lg border border-bg-border px-2 py-1 text-[11px] text-fg-muted hover:text-fg disabled:opacity-50"
          :disabled="loadingMore"
          @click="loadLibrary(false)"
        >
          {{ loadingMore ? "加载中…" : "加载更多" }}
        </button>
      </div>
    </div>
    <div
      v-else-if="loaded && !loading"
      data-testid="workbench-empty"
      class="rounded-xl border border-bg-border bg-bg-raised px-3 py-2 text-xs text-fg-muted"
    >
      当前筛选没有岗位，放宽条件再试。
    </div>
    <div v-else-if="loading" data-testid="workbench-loading" class="text-xs text-fg-subtle">
      读取本地岗位库…
    </div>

    <!-- 结果汇总 -->
    <section
      v-if="result && counts"
      data-testid="workbench-result"
      class="shrink-0 rounded-xl border border-bg-border bg-bg-raised px-3 py-2 flex flex-col gap-1"
    >
      <p data-testid="workbench-summary" class="text-xs text-fg">
        {{ ACTION_LABEL[result.action] || result.action }}：成功 {{ counts.done }} / 跳过
        {{ counts.skipped }} / 失败 {{ counts.failed }}（共 {{ counts.total }} 项）
        <span v-if="replayed" data-testid="workbench-replayed" class="text-fg-subtle">
          · 同一请求号，回放上次结果
        </span>
      </p>
      <p data-testid="workbench-summary-excluded" class="text-[11px] text-fg-muted">
        排除汇总：已投 {{ excluded.submitted }}、待核实 {{ excluded.unknown }}、已被占用
        {{ excluded.occupied }}
      </p>
      <ul class="max-h-32 overflow-y-auto text-[11px] text-fg-muted">
        <li
          v-for="it in resultItems"
          :key="it.job_id"
          data-testid="workbench-result-item"
          :data-job-id="it.job_id"
          :data-result="it.result"
        >
          {{ it.job_id }} ·
          <span v-if="(it.reason === 'DRAFT_MISSING' || it.reason === 'DRAFTED' || it.reason === 'ALREADY_DRAFTED') && !it.draft_text?.trim()">
            仅有历史标记，无正文，请重新准备草稿
          </span>
          <template v-else>
            {{ RESULT_TEXT[it.result] || it.result }}
            <span v-if="it.reason" data-testid="workbench-result-reason">· {{ reasonText(it.reason) }}</span>
          </template>
          <div v-if="it.draft_text?.trim()">
            <label class="block">本地模板（未发送）
              <textarea readonly rows="2" class="block w-full select-text text-fg bg-bg-raised"
                :aria-label="it.job_id + ' 草稿正文'" :value="it.draft_text" />
            </label>
            <button type="button" class="underline" :aria-label="'复制 ' + it.job_id + ' 草稿'"
              @click="copyDraft(it.job_id, it.draft_text || '')">复制正文</button>
            <span role="status">{{ copyState.id === it.job_id ? copyState.message : '' }}</span>
          </div>
        </li>
      </ul>
    </section>

    <!-- 确认框：确认时深拷贝冻结 job_ids -->
    <div
      v-if="confirm.open"
      data-testid="workbench-confirm"
      class="fixed inset-0 z-50 flex items-center justify-center bg-black/40"
    >
      <div class="w-96 rounded-xl border border-bg-border bg-bg-panel p-4 flex flex-col gap-2">
        <p class="text-sm text-fg">
          确认对 {{ confirm.ids.length }} 个岗位执行「{{
            confirm.action ? ACTION_LABEL[confirm.action] : ""
          }}」？
        </p>
        <p class="text-[11px] text-fg-muted">
          确认后按此刻的选择提交并冻结，之后改动勾选不影响这一批。站内动作只填不发。
        </p>
        <p v-if="submitError" data-testid="workbench-confirm-error" class="text-[11px] text-red-500">
          提交失败：{{ submitError }}
        </p>
        <div class="flex justify-end gap-2">
          <button
            type="button"
            data-testid="workbench-confirm-cancel"
            class="rounded-lg border border-bg-border px-3 py-1 text-xs text-fg-muted hover:text-fg disabled:opacity-50"
            :disabled="submitting"
            @click="cancelConfirm"
          >
            取消
          </button>
          <button
            type="button"
            data-testid="workbench-confirm-ok"
            class="rounded-lg bg-brand px-3 py-1 text-xs font-medium text-white disabled:opacity-50"
            :disabled="submitting"
            @click="confirmSubmit"
          >
            {{ submitting ? "提交中…" : "确认" }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
