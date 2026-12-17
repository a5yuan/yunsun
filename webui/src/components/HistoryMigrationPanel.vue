<script setup lang="ts">
/**
 * 历史记录迁移（YS-09）：检查 / 核对 / 切换 / 回退。
 *
 * 原来长在复核页顶部（ADR-0024 抽成独立组件），现在两处复用：
 * - 设置页「数据迁移」分组：`collapsible=false`，常驻展开；
 * - 复核页：只在**有可迁移的旧数据**时才显示（父组件按 `available` 决定）。
 *
 * 三条硬口径不变：
 * - 「检查历史」只调 inspect，读源文件，不写库、不动列表；
 * - 候选区写入（stage）期间旧记录只读，保存入口停下，避免又多出一份差异；
 * - 切换按钮只听后端 `can_switch`，前端不自己推断。
 *
 * 组件不直接改父组件的数据：切换/回退成功后 `emit('changed')`，只读锁定状态
 * 用 `emit('locked', boolean)` 通知复核页（`history-readonly` 与保存拦截）。
 */
import { computed, ref, watch } from "vue";
import {
  historyApi,
  type HistoryDiff,
  type HistoryFileRow,
  type HistoryInspectReport,
  type HistoryPlatformRow,
  type HistoryRoute,
  type HistoryWriter,
} from "@/api";
import { useEngine } from "@/stores/engine";

const props = withDefaults(
  defineProps<{
    /** false = 常驻展开、不显示折叠头（设置页「数据迁移」用） */
    collapsible?: boolean;
  }>(),
  { collapsible: true },
);

const emit = defineEmits<{
  /** 切换 / 回退成功：父组件据此重新加载岗位与投递状态 */
  (e: "changed"): void;
  /** 候选区已写入但还没切换：旧记录只读 */
  (e: "locked", locked: boolean): void;
  /** 有没有可迁移的旧数据（复核页据此决定显示还是隐藏这块） */
  (e: "available", available: boolean): void;
  /** 一句话结果（取消导入 / 已切换 / 已回退）：父组件自己决定用 toast 还是忽略 */
  (e: "notice", text: string): void;
}>();

const engine = useEngine();
const platform = computed(() => engine.params.site);

const historyOpen = ref(!props.collapsible);
type HistoryPhase = "initial" | "checked" | "staged" | "switched";
const historyPhase = ref<HistoryPhase>("initial");
const historyBusy = ref<"" | "inspect" | "stage" | "activate" | "discard" | "rollback">("");
const historyReport = ref<HistoryInspectReport | null>(null);
const historyBatch = ref("");
const historyStaged = ref<{ files: number; jobs: number } | null>(null);
const historyRoute = ref<HistoryRoute | null>(null);
const historyError = ref<{ code: string; detail: string; action: string } | null>(null);
const historyConfirm = ref<"" | "activate" | "rollback">("");

/** 折叠头点不开时（设置页）也要显示主体。 */
const historyBodyOpen = computed(() => !props.collapsible || historyOpen.value);

/**
 * 迟到回包守卫。换平台、重新检查、取消都会自增；旧回包一律丢弃，
 * 免得把上一个平台/批次的清单盖到当前视图上（关标签、切平台都会触发）。
 */
let historyToken = 0;
let historyRouteToken = 0;
/** 静默探测（判断有没有可迁移数据）单独一套 token，不干扰清单流程。 */
let probeToken = 0;

const historyWriter = computed<HistoryWriter | null>(
  () => historyRoute.value?.writer ?? historyReport.value?.writer ?? null,
);
/** 候选区已写入但还没切换：旧记录只读，保存入口暂停。 */
const historyLocked = computed(
  () => historyPhase.value === "staged" && historyWriter.value !== "sqlite",
);
/** 切换按钮只看后端的 `can_switch`，且必须已经确认导入（候选区就位）。 */
const historyCanSwitch = computed(
  () => historyPhase.value === "staged" && historyReport.value?.can_switch === true,
);
const historyStagedFiles = computed(() => historyStaged.value?.files ?? 0);
const historyRemaining = computed(() => {
  const report = historyReport.value;
  const staged = historyStaged.value;
  if (!report) return 0;
  const left = Math.max(0, (report.jobs || 0) - (staged?.jobs || 0));
  return left + (report.unrecognized?.length || 0);
});

const historySummary = computed(() => {
  if (historyWriter.value === "sqlite") {
    const batch = historyRoute.value?.batch_id;
    return "正在使用 SQLite 记录" + (batch ? `（批次 ${batch}）` : "");
  }
  const extra =
    historyPhase.value === "staged"
      ? `候选区已写入 ${historyStagedFiles.value} 个文件，尚未切换`
      : historyPhase.value === "checked"
        ? `已检查 ${historyBatch.value}，尚未写入`
        : "";
  const base =
    historyWriter.value === "legacy"
      ? "正在使用原记录（写入方 legacy）"
      : "正在使用原记录（写入方未确认）";
  return extra ? `${base} · ${extra}` : base;
});

// 只读锁定状态变化就通知父组件（复核页据此拦保存、加只读样式）
watch(historyLocked, (v) => emit("locked", v), { immediate: true });

function historyProblem(code?: string, detail?: string) {
  const c = String(code || "UNKNOWN");
  const actions: Record<string, string> = {
    SOURCE_CHANGED: "源文件在检查后变了：点「重新检查历史」重新生成批次后重试。",
    DIFF_BLOCKED: "仍使用原记录，请核对下面的差异，重新检查后再试；不提供忽略差异强制切换。",
    ALREADY_ACTIVE: "已经切到 SQLite，不用重复切换；要回去请用「回退到原记录」。",
    NO_SOURCE: "没有找到可导入的 jobs_*.json，先去采集页跑一次。",
    WORKSPACE_NOT_READY: "工作台库还没就绪，先完成备份恢复检查再导入。",
    INVALID_BATCH: "缺少批次号，请重新检查历史。",
    NETWORK: "连不上本地服务，这一步没有生效，稍后重试。",
    HTTP_404: "本地服务还没有这个历史接口（前后端版本不一致）：升级或重启后再试，现在仍是原记录。",
  };
  return {
    code: c,
    detail: String(detail || ""),
    action: actions[c] || "重试这一步；仍然失败请把错误码连同日志一起反馈。",
  };
}

/** 写入方走接口查；查不到（接口未实现 / 断连）按「未确认」显示，不谎称已切换。 */
async function loadHistoryRoute(name = platform.value) {
  if (!name) return;
  const token = ++historyRouteToken;
  try {
    const res = await historyApi.getRoute(name);
    if (token !== historyRouteToken || name !== platform.value) return;
    if (res.ok) historyRoute.value = res.route;
  } catch {
    if (token !== historyRouteToken || name !== platform.value) return;
    historyRoute.value = null;
  }
}

/**
 * 静默探测有没有可迁移的旧数据（只读一次 inspect，不写库、不动界面状态）。
 * 复核页据此决定要不要显示这块；失败按「没有」处理，宁可藏起来也不给假入口。
 */
async function probeAvailable(name = platform.value) {
  if (!name) return;
  const token = ++probeToken;
  try {
    const res = await historyApi.inspect();
    if (token !== probeToken || name !== platform.value) return;
    const report = res.ok ? res.report : null;
    emit("available", !!report && (report.jobs || 0) > 0 && report.writer !== "sqlite");
  } catch {
    if (token !== probeToken || name !== platform.value) return;
    emit("available", false);
  }
}

/** 作废在途回包并回到初始视图（不动源文件、不动候选区之外的任何东西）。 */
function resetHistoryView() {
  historyToken += 1;
  historyPhase.value = "initial";
  historyReport.value = null;
  historyBatch.value = "";
  historyStaged.value = null;
  historyError.value = null;
  historyConfirm.value = "";
}

function toggleHistory() {
  if (!props.collapsible) return;
  historyOpen.value = !historyOpen.value;
  if (historyOpen.value) void loadHistoryRoute();
}

/** 只读复算清单：检查历史 / stage 之后核对 can_switch 都走这里。 */
async function refreshHistoryReport() {
  const token = ++historyToken;
  const atPlatform = platform.value;
  try {
    const res = await historyApi.inspect();
    if (token !== historyToken || atPlatform !== platform.value) return;
    if (!res.ok) {
      historyError.value = historyProblem(res.error, res.detail);
      return;
    }
    historyReport.value = res.report;
    historyBatch.value = res.report.batch_id;
  } catch (e) {
    if (token !== historyToken || atPlatform !== platform.value) return;
    historyError.value = historyProblem("NETWORK", (e as Error).message);
  }
}

async function historyInspect() {
  if (historyBusy.value) return;
  const token = ++historyToken;
  const atPlatform = platform.value;
  historyBusy.value = "inspect";
  historyError.value = null;
  try {
    const res = await historyApi.inspect();
    // 迟到回包：平台已换 / 已重新发起 → 丢弃，绝不覆盖当前视图
    if (token !== historyToken || atPlatform !== platform.value) return;
    if (!res.ok) {
      historyError.value = historyProblem(res.error, res.detail);
      return;
    }
    historyReport.value = res.report;
    historyBatch.value = res.report.batch_id;
    historyStaged.value = null;
    historyPhase.value = "checked";
  } catch (e) {
    if (token !== historyToken || atPlatform !== platform.value) return;
    historyError.value = historyProblem("NETWORK", (e as Error).message);
  } finally {
    if (historyBusy.value === "inspect") historyBusy.value = "";
  }
}

async function historyStage() {
  const report = historyReport.value;
  if (!report || historyBusy.value) return;
  const token = ++historyToken;
  const atPlatform = platform.value;
  historyBusy.value = "stage";
  historyError.value = null;
  try {
    const res = await historyApi.stage(report.batch_id);
    if (token !== historyToken || atPlatform !== platform.value) return;
    if (!res.ok) {
      historyError.value = historyProblem(res.error, res.detail);
      return;
    }
    const staged = Array.isArray(res.staged) ? res.staged.length : Number(res.staged || 0);
    historyStaged.value = { files: staged, jobs: Number(res.jobs || 0) };
    historyPhase.value = "staged";
    // 写库后再只读复算一遍：can_switch 由后端算，前端不自己推断
    await refreshHistoryReport();
  } catch (e) {
    if (token === historyToken && atPlatform === platform.value) {
      historyError.value = historyProblem("NETWORK", (e as Error).message);
    }
  } finally {
    if (historyBusy.value === "stage") historyBusy.value = "";
  }
}

async function historyDiscard() {
  const batch = historyBatch.value;
  if (!batch || historyBusy.value) return;
  historyBusy.value = "discard";
  historyError.value = null;
  try {
    const res = await historyApi.discard(batch);
    if (!res.ok) {
      historyError.value = historyProblem(res.error, res.detail);
      return;
    }
    // 只撤候选：源文件不动，界面回到初始
    resetHistoryView();
    emit("notice", "已取消导入：只撤销候选数据，源文件没动");
    void loadHistoryRoute();
  } catch (e) {
    historyError.value = historyProblem("NETWORK", (e as Error).message);
  } finally {
    historyBusy.value = "";
  }
}

function askHistorySwitch() {
  if (!historyCanSwitch.value) return;
  historyConfirm.value = "activate";
}

async function historyActivate() {
  const batch = historyBatch.value;
  if (!batch || historyBusy.value) return;
  historyConfirm.value = "";
  historyBusy.value = "activate";
  historyError.value = null;
  try {
    const res = await historyApi.activate(batch);
    if (!res.ok) {
      // 失败保留候选区：不清 staged，用户还能取消或重新检查
      historyError.value = historyProblem(res.error, res.detail);
      if (res.error === "DIFF_BLOCKED") await refreshHistoryReport();
      return;
    }
    historyRoute.value = res.route;
    historyPhase.value = "switched";
    historyStaged.value = null;
    emit("notice", "已切换到 SQLite 记录，旧客户端不能再写");
    emit("changed");
  } catch (e) {
    historyError.value = historyProblem("NETWORK", (e as Error).message);
  } finally {
    if (historyBusy.value === "activate") historyBusy.value = "";
  }
}

function askHistoryRollback() {
  if (historyWriter.value !== "sqlite") return;
  historyConfirm.value = "rollback";
}

async function historyRollback() {
  if (historyBusy.value) return;
  historyConfirm.value = "";
  historyBusy.value = "rollback";
  historyError.value = null;
  try {
    const res = await historyApi.rollback(platform.value);
    if (!res.ok) {
      historyError.value = historyProblem(res.error, res.detail);
      return;
    }
    historyRoute.value = res.route;
    resetHistoryView();
    await loadHistoryRoute();
    emit("notice", "已回退到原记录（切换后的修改已保留）");
    emit("changed");
  } catch (e) {
    historyError.value = historyProblem("NETWORK", (e as Error).message);
  } finally {
    historyBusy.value = "";
  }
}

function historyCheckedAt(ts?: number) {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function historyDiffLine(d: HistoryDiff) {
  const where = [d.platform, d.source_id || d.file].filter(Boolean).join(" / ") || "未知位置";
  const field = d.field || "字段";
  return `${where} · ${field}：源 ${JSON.stringify(d.source ?? null)} → 候选 ${JSON.stringify(d.target ?? null)}`;
}

function historyUnrecognizedLine(item: unknown) {
  if (item && typeof item === "object") {
    const row = item as Record<string, unknown>;
    const label = row.reason || row.detail || row.why || JSON.stringify(row);
    const where = [row.platform, row.file, row.source_id].filter(Boolean).join(" / ");
    return where ? `${where}：${String(label)}` : String(label);
  }
  return String(item);
}

function historyFileLine(row: HistoryFileRow) {
  const name = row.file || "（未命名）";
  // 真接口给 `rows`（扫描到的行数/键数），老桩给 `count`；两个都认
  const rows = typeof row.rows === "number" ? row.rows : row.count;
  const bits = [row.platform, typeof rows === "number" ? `${rows} 行` : ""];
  const rest = bits.filter(Boolean).join(" · ");
  return rest ? `${name}（${rest}）` : name;
}

/**
 * 平台清单：真接口给 `{platform, files, jobs}`，老桩/早期契约给字符串数组。
 * 两种都渲染，避免把对象直接 join 成 `[object Object]`（YS-09 联调复核发现的）。
 */
function historyPlatformLine(row: HistoryPlatformRow | string): string {
  if (typeof row === "string") return row;
  const name = String(row.platform || row.name || "") || "未识别到平台";
  const bits = [
    typeof row.files === "number" ? `${row.files} 个文件` : "",
    typeof row.jobs === "number" ? `${row.jobs} 个岗位` : "",
  ].filter(Boolean);
  return bits.length ? `${name}（${bits.join(" · ")}）` : name;
}

watch(
  platform,
  (p) => {
    if (!p) return;
    // 换平台=换视图：旧的清单/批次/错误一律作废，在途回包也丢
    resetHistoryView();
    void loadHistoryRoute(p);
    void probeAvailable(p);
  },
  { immediate: true },
);
</script>

<template>
  <div class="card history-panel" data-testid="history-panel">
    <button
      v-if="collapsible"
      type="button"
      class="history-head"
      :aria-expanded="historyOpen"
      @click="toggleHistory"
    >
      <span class="history-title">历史记录迁移</span>
      <span class="history-state" data-testid="history-summary">{{ historySummary }}</span>
      <span class="history-toggle">{{ historyOpen ? "收起" : "展开" }}</span>
    </button>
    <div v-else class="history-head is-static">
      <span class="history-title">历史记录迁移</span>
      <span class="history-state" data-testid="history-summary">{{ historySummary }}</span>
    </div>

    <div v-if="historyBodyOpen" class="history-body">
      <p class="history-hint">
        检查历史只读源文件，不写库；核对期间旧记录只读可看，保存按钮暂停。
      </p>

      <div class="history-actions">
        <button
          type="button"
          class="btn-ghost !py-1.5 text-xs"
          :disabled="!!historyBusy"
          title="只扫描旧 jobs/tracking，列出平台、文件、岗位与差异"
          @click="historyInspect"
        >检查历史</button>

        <button
          v-if="historyPhase === 'checked'"
          type="button"
          class="btn-ghost !py-1.5 text-xs"
          :disabled="!!historyBusy"
          title="把该批次写入候选区，不切换、不删源文件"
          @click="historyStage"
        >确认导入</button>

        <button
          v-if="historyPhase === 'staged'"
          type="button"
          class="btn-ghost !py-1.5 text-xs"
          :disabled="!!historyBusy"
          title="只撤销候选数据，不删源文件"
          @click="historyDiscard"
        >取消导入</button>

        <button
          v-if="historyPhase === 'staged'"
          type="button"
          class="btn-ghost !py-1.5 text-xs"
          data-testid="history-switch"
          :disabled="!historyCanSwitch || !!historyBusy"
          :title="historyCanSwitch
            ? '切换到 SQLite 记录，切换后旧客户端不能再写'
            : '还有差异或待核实项，不能切换；请先核对差异'
          "
          @click="askHistorySwitch"
        >切换</button>

        <button
          v-if="historyWriter === 'sqlite'"
          type="button"
          class="btn-ghost !py-1.5 text-xs"
          data-testid="history-rollback"
          :disabled="!!historyBusy"
          title="备份当前库并导出修改，再用「原记录」接管写入"
          @click="askHistoryRollback"
        >回退到原记录</button>

        <span v-if="historyBusy" class="history-busy">处理中…</span>
      </div>

      <div v-if="historyReport" class="history-report">
        <div class="history-line">
          批次 <b>{{ historyReport.batch_id }}</b>
          <span v-if="historyCheckedAt(historyReport.checked_at)">
            · 检查时间 {{ historyCheckedAt(historyReport.checked_at) }}</span>
        </div>
        <div class="history-line">
          平台：{{ historyReport.platforms.length
            ? historyReport.platforms.map(historyPlatformLine).join("、")
            : "未识别到平台" }}
        </div>
        <div class="history-line">
          文件 {{ historyReport.files.length }} 个 · 岗位 {{ historyReport.jobs }} 个 ·
          无法识别 {{ historyReport.unrecognized.length }} 条
        </div>
        <ul v-if="historyReport.files.length" class="history-list">
          <li v-for="(f, i) in historyReport.files" :key="'hf' + i">{{ historyFileLine(f) }}</li>
        </ul>

        <div v-if="historyReport.unrecognized.length" class="history-block">
          <div class="history-sub">无法识别（只有易变 security_id 的条目）</div>
          <ul class="history-list">
            <li v-for="(u, i) in historyReport.unrecognized" :key="'hu' + i">
              {{ historyUnrecognizedLine(u) }}
            </li>
          </ul>
        </div>

        <div v-if="historyReport.diffs.length" class="history-block">
          <div class="history-sub">
            差异 {{ historyReport.diffs.length }} 条 · 仍使用原记录，请核对后重试
          </div>
          <ul class="history-list">
            <li v-for="(d, i) in historyReport.diffs" :key="'hd' + i">{{ historyDiffLine(d) }}</li>
          </ul>
          <div class="history-line">不提供忽略差异强制切换。</div>
        </div>
      </div>

      <div v-if="historyStaged" class="history-line">
        已处理文件 {{ historyStaged.files }} 个 · 候选区岗位 {{ historyStaged.jobs }} 个 ·
        剩余待核对 {{ historyRemaining }}
      </div>
      <div v-if="historyLocked" class="history-lock" data-testid="history-lock">
        候选区已写入：旧记录只读可看，保存入口已暂停（取消导入即可恢复）
      </div>

      <div v-if="historyError" class="history-error" role="alert" data-testid="history-error">
        <div class="history-code">错误码 {{ historyError.code }}</div>
        <div v-if="historyError.detail">{{ historyError.detail }}</div>
        <div class="history-next">下一步：{{ historyError.action }}</div>
        <button
          v-if="historyError.code === 'SOURCE_CHANGED'"
          type="button"
          class="btn-ghost !py-1.5 text-xs"
          :disabled="!!historyBusy"
          @click="historyInspect"
        >重新检查历史</button>
      </div>

      <div v-if="historyConfirm" class="history-confirm" role="dialog">
        <template v-if="historyConfirm === 'activate'">
          <div class="history-sub">切换后旧客户端不能再写（源文件只留作只读备份）</div>
          <div class="flex gap-2">
            <button
              type="button"
              class="btn-ghost !py-1.5 text-xs"
              @click="historyActivate"
            >确认切换</button>
            <button
              type="button"
              class="btn-ghost !py-1.5 text-xs"
              @click="historyConfirm = ''"
            >取消切换</button>
          </div>
        </template>
        <template v-else>
          <div class="history-sub">
            回退会先备份当前库，把切换后的修改导出回原记录；未完成前不会显示已恢复。
          </div>
          <div class="flex gap-2">
            <button
              type="button"
              class="btn-ghost !py-1.5 text-xs"
              @click="historyRollback"
            >确认回退</button>
            <button
              type="button"
              class="btn-ghost !py-1.5 text-xs"
              @click="historyConfirm = ''"
            >取消回退</button>
          </div>
        </template>
      </div>
    </div>
  </div>
</template>

<style scoped>
.history-panel {
  padding: 0;
  overflow: hidden;
}
.history-head {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 14px;
  background: transparent;
  border: 0;
  cursor: pointer;
  text-align: left;
}
.history-head.is-static {
  cursor: default;
}
.history-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--fg);
  flex-shrink: 0;
}
.history-state {
  font-size: 12px;
  color: var(--fg-subtle);
}
.history-toggle {
  margin-left: auto;
  font-size: 12px;
  color: var(--fg-subtle);
}
.history-body {
  padding: 0 14px 12px;
  display: flex;
  flex-direction: column;
  gap: 8px;
  border-top: 1px solid var(--glass-border);
  padding-top: 10px;
}
.history-hint {
  font-size: 12px;
  color: var(--fg-subtle);
}
.history-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.history-busy {
  font-size: 12px;
  color: var(--fg-subtle);
}
.history-report {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 12px;
  color: var(--fg);
}
.history-line {
  font-size: 12px;
  color: var(--fg-subtle);
}
.history-line b {
  color: var(--fg);
  font-weight: 600;
}
.history-block {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.history-sub {
  font-size: 12px;
  font-weight: 600;
  color: var(--fg);
}
.history-list {
  margin: 0;
  padding-left: 18px;
  font-size: 12px;
  color: var(--fg-subtle);
  max-height: 132px;
  overflow-y: auto;
}
.history-lock {
  font-size: 12px;
  color: var(--warn, #b7791f);
}
.history-error {
  border: 1px solid var(--danger-border, rgba(200, 60, 60, 0.5));
  border-radius: var(--radius-md, 8px);
  padding: 8px 10px;
  font-size: 12px;
  color: var(--fg);
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.history-code {
  font-weight: 600;
}
.history-next {
  color: var(--fg-subtle);
}
.history-confirm {
  border: 1px dashed var(--glass-border);
  border-radius: var(--radius-md, 8px);
  padding: 8px 10px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
</style>
