<script setup lang="ts">
/**
 * 复核页（ADR-0018）：AI 打分 + 填招呼语 + 发邮件。
 *
 * 从 server/review.html（917 行原生 JS）整体重写而来。行为口径逐条对齐老页面：
 * - 主键是 encryptJobId，securityId 只做兜底；
 * - 「只看有邮箱」默认开启（ADR-0012）；
 * - 邮件平台只露「一键发送邮件 N」，站内沟通平台只露「批量填」；
 * - 发邮件前必须人工确认，闸门阈值不复制到前端。
 *
 * 平台跟随顶部的常驻标签栏（ADR-0013/0018）：页面读 engine.params.site，
 * 自己下拉框选平台也走 engine.selectPlatform，两处永远同步。
 */
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from "vue";
import {
  approvalApi,
  controlApi,
  emailApi,
  historyApi,
  type ApprovalRecord,
  type HistoryDiff,
  type HistoryFileRow,
  type HistoryInspectReport,
  type HistoryPlatformRow,
  type HistoryRoute,
  type HistoryWriter,
} from "@/api";
import { useEngine } from "@/stores/engine";
import { useNav } from "@/composables/useNav";
import { GlassSelect } from "@/ui";
import {
  reviewApi,
  type AiPlanItem,
  type EmailDraft,
  type ReviewJob,
  type ReviewPlatform,
  type ReviewStatus,
  type TrackingRecord,
} from "@/utils/reviewApi";
import ReviewList from "./review/ReviewList.vue";
import ReviewDetail from "./review/ReviewDetail.vue";
import {
  attachmentNames,
  emailOf,
  errText,
  idsOf,
  isPendingDispatch,
  keyOf,
  reasonText,
  salaryMin,
  statusOf,
  type ReviewFilter,
} from "./review/helpers";

const engine = useEngine();
const { activePage } = useNav();

// ── 列表 / 筛选状态（对齐老 state 对象）──────────────────────────────────
const jobs = ref<ReviewJob[]>([]);
const tracking = ref<Record<string, TrackingRecord>>({});
const filter = ref<ReviewFilter>("all");
const q = ref("");
const smin = ref<number | null>(null);
const excl = ref("");
const idx = ref(-1);
const files = ref<string[]>([]);
const file = ref<string | null>(null);
const onlyMail = ref(true);

// ── AI 计划 ─────────────────────────────────────────────────────────────
const aiItems = ref<Record<string, AiPlanItem>>({});
const aiExists = ref(false);
const aiBusy = ref(false);
const fillRunning = ref(false);
const fillDone = ref(0);
const fillTotal = ref(0);

// ── 邮件 ────────────────────────────────────────────────────────────────
const emailDraft = ref<EmailDraft | null>(null);
const emailBusy = ref(false);
const emailReady = ref(false);
const emailReadyChecked = ref(false);
const MAILBOX_URL = ref("https://mail.qq.com/");

interface EmailRow {
  ok: boolean;
  text: string;
}

interface EmailOverride {
  label: string;
  disabled: boolean;
  hint: string;
}

const emailModal = reactive({
  open: false,
  mode: "preview" as "preview" | "batch",
  title: "邮件草稿预览",
  sample: false,
  loading: false,
  bodyText: "",
  errorLabel: "",
  errorText: "",
  resultRows: [] as EmailRow[],
  resultTitle: "",
  mailboxSent: 0,
  override: null as EmailOverride | null,
});

// ── 历史迁移（YS-09）：检查 / 核对 / 切换 / 回退 ────────────────────────
//
// 折叠在页面顶部，不新增导航页。三条硬口径：
// - 「检查历史」只调 inspect，读源文件，不写库、不动列表；
// - 候选区写入（stage）期间旧记录只读，保存入口停下，避免又多出一份差异；
// - 切换按钮只听后端 `can_switch`，前端不自己推断。
const historyOpen = ref(false);
type HistoryPhase = "initial" | "checked" | "staged" | "switched";
const historyPhase = ref<HistoryPhase>("initial");
const historyBusy = ref<"" | "inspect" | "stage" | "activate" | "discard" | "rollback">("");
const historyReport = ref<HistoryInspectReport | null>(null);
const historyBatch = ref("");
const historyStaged = ref<{ files: number; jobs: number } | null>(null);
const historyRoute = ref<HistoryRoute | null>(null);
const historyError = ref<{ code: string; detail: string; action: string } | null>(null);
const historyConfirm = ref<"" | "activate" | "rollback">("");

/**
 * 迟到回包守卫。换平台、重新检查、取消都会自增；旧回包一律丢弃，
 * 免得把上一个平台/批次的清单盖到当前视图上（关标签、切平台都会触发）。
 */
let historyToken = 0;
let historyRouteToken = 0;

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
    showToast("已取消导入：只撤销候选数据，源文件没动", "ok");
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
    showToast("已切换到 SQLite 记录，旧客户端不能再写", "ok");
    void loadPlatformData();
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
    showToast("已回退到原记录（切换后的修改已保留）", "ok");
    void loadPlatformData();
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

// ── 待确认 / 逐项确认 / 全部暂停（YS-12）────────────────────────────────
//
// 三条硬口径：
// - 待确认只显示服务端真实记录（`GET /api/approvals`），本地不伪造状态；
// - 内容不全（服务没回邮件预览、缺收件人/正文/附件清单）就禁用确认，
//   宁可不发也不猜正文（工单：信息不全时禁用确认，提供返回编辑）；
// - 「打开沟通」会留下记录：先弹「确认打开沟通」，确认前一个请求都不发。
const approvals = ref<ApprovalRecord[]>([]);
const approvalsBusy = ref(false);
const approvalError = ref<{ code: string; detail: string; status: number } | null>(null);
const approvalBusy = ref<Record<string, boolean>>({});

interface ApprovalNotice {
  kind: "ok" | "err";
  text: string;
  /** 失败时的稳定错误码；界面必须原样显示，不许说成功 */
  code?: string;
}

const approvalNotice = ref<Record<string, ApprovalNotice>>({});
const approvalConfirm = ref<{ id: string; kind: "reject" | "chat" } | null>(null);
/** 发件账号（掩码）；待确认卡片上的「平台账号」用它，配置里没有就明说没确认 */
const approvalAccount = ref("");
const control = reactive({ paused: false, known: false, busy: false, confirm: false, error: "" });

const platformName = computed(() => {
  const found = (engine.platforms as ReviewPlatform[]).find((p) => p.name === engine.params.site);
  return found?.display_name || engine.params.site || "未知平台";
});

const pendingApprovals = computed(() => approvals.value.filter((a) => a.status === "pending"));

/** 按目标分组：目标就是任务的 task_id（审批记录里唯一稳定的目标标识）。 */
const approvalGroups = computed(() => {
  const groups: { target: string; items: ApprovalRecord[]; pending: number }[] = [];
  const index: Record<string, number> = {};
  approvals.value.forEach((rec) => {
    const target = rec.task_id || "（未标注目标）";
    if (index[target] === undefined) {
      index[target] = groups.length;
      groups.push({ target, items: [], pending: 0 });
    }
    const group = groups[index[target]];
    group.items.push(rec);
    if (rec.status === "pending") group.pending += 1;
  });
  return groups;
});

const approvalsSummary = computed(() => {
  if (!approvals.value.length) return "0 项";
  return `待确认 ${pendingApprovals.value.length} 项 · 共 ${approvals.value.length} 条`;
});

const controlText = computed(() => {
  if (!control.known) return control.error ? "暂停状态未知" : "暂停状态读取中…";
  return control.paused ? "已全部暂停" : "派发进行中";
});

const accountLabel = computed(
  () => `${platformName.value} · ${approvalAccount.value || "账号未确认"}`,
);

function stamp(ts?: number | null): string {
  if (!ts) return "—";
  const d = new Date(ts * 1000);
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function maskAccount(user: string): string {
  const text = String(user || "").trim();
  if (!text) return "";
  const at = text.indexOf("@");
  if (at <= 0) return text.slice(0, 2) + "***";
  return text.slice(0, Math.min(3, at)) + "***" + text.slice(at);
}

const STATUS_TEXT: Record<string, string> = {
  pending: "待确认",
  approved: "已确认，等待执行",
  rejected: "已拒绝，未执行",
  invalid: "已失效（内容改过）",
  expired: "已过期",
  consumed: "已执行",
};

function approvalStatusText(rec: ApprovalRecord): string {
  return STATUS_TEXT[rec.status] || rec.status;
}

/** 动作影响：服务给了 op 就说清楚；没给就明说「没有说明」，不编。 */
function approvalActionText(rec: ApprovalRecord): string {
  const op = typeof rec.op === "string" ? rec.op.trim() : "";
  if (op === "send_mail") return "发送邮件（外部动作，发出后不能撤回）";
  if (op) return `${op}（外部动作）`;
  return "外部动作（服务未返回动作说明）";
}

function approvalJobText(rec: ApprovalRecord): string {
  const row = rec as Record<string, unknown>;
  const title = row.job_title || row.target_title;
  return typeof title === "string" && title ? title : "服务未返回目标岗位";
}

function approvalExpiryText(rec: ApprovalRecord): string {
  const left = Math.ceil(rec.expires_at - Date.now() / 1000);
  if (rec.status !== "pending") return stamp(rec.expires_at);
  return left > 0
    ? `${stamp(rec.expires_at)} · 剩 ${Math.floor(left / 60)} 分 ${left % 60} 秒`
    : `${stamp(rec.expires_at)} · 已到期（需重新预览）`;
}

interface AttachmentView {
  name: string;
  size: string;
}

function attachmentView(item: unknown): AttachmentView {
  if (typeof item === "string") return { name: item, size: "大小未知" };
  const row = (item || {}) as Record<string, unknown>;
  const name = String(row.name || row.filename || "（未命名）");
  const size = typeof row.size === "number" ? `${row.size} 字节` : "大小未知";
  return { name, size };
}

function recipientText(value?: string[]): string {
  return Array.isArray(value) && value.length ? value.join("、") : "（无）";
}

/** 邮箱详情缺哪些字段：缺一个就禁用确认，并要求回去改稿重新申请。 */
function approvalMissing(rec: ApprovalRecord): string[] {
  const preview = rec.preview;
  if (!preview) return ["动作预览（服务未回传）"];
  const missing: string[] = [];
  if (!Array.isArray(preview.to) || !preview.to.length) missing.push("收件人");
  if (!Array.isArray(preview.cc)) missing.push("抄送");
  if (!Array.isArray(preview.bcc)) missing.push("密送");
  if (typeof preview.subject !== "string" || !preview.subject.trim()) missing.push("主题");
  if (typeof preview.body !== "string" || !preview.body.trim()) missing.push("正文");
  if (!Array.isArray(preview.attachments)) missing.push("附件清单");
  return missing;
}

function approvalAttachments(rec: ApprovalRecord): AttachmentView[] {
  const list = rec.preview?.attachments;
  return Array.isArray(list) ? list.map(attachmentView) : [];
}

/** 主按钮只在「待确认 + 内容完整 + 没在提交」时可点；不默认选中、不自动放行。 */
function canApprove(rec: ApprovalRecord): boolean {
  return (
    rec.status === "pending" && !approvalBusy.value[rec.id] && approvalMissing(rec).length === 0
  );
}

function approveHint(rec: ApprovalRecord): string {
  if (rec.status !== "pending") return "这条已经处理过，不能再决定";
  if (approvalBusy.value[rec.id]) return "正在提交，别重复点";
  const missing = approvalMissing(rec);
  if (missing.length) {
    return `信息不全（缺 ${missing.join("、")}），已禁用确认：请返回编辑后重新申请`;
  }
  return "确认后只表示已批准；收到执行回执才算已发送。发出后不能撤回。";
}

function rejectHint(rec: ApprovalRecord): string {
  if (rec.status !== "pending") return "这条已经处理过，不能再决定";
  return approvalBusy.value[rec.id] ? "正在提交" : "拒绝后不会执行这次动作";
}

function setApprovalBusy(id: string, busy: boolean) {
  const next = { ...approvalBusy.value };
  if (busy) next[id] = true;
  else delete next[id];
  approvalBusy.value = next;
}

function setApprovalNotice(id: string, notice: ApprovalNotice | null) {
  const next = { ...approvalNotice.value };
  if (notice) next[id] = notice;
  else delete next[id];
  approvalNotice.value = next;
}

let approvalToken = 0;

/** 读服务端审批列表；换平台/切页会作废在途回包，不覆盖当前视图。 */
async function loadApprovals() {
  const token = ++approvalToken;
  approvalsBusy.value = true;
  const res = await approvalApi.list();
  if (token !== approvalToken) return;
  approvalsBusy.value = false;
  if (!res.ok) {
    approvalError.value = { code: res.code, detail: res.detail, status: res.status };
    return;
  }
  approvalError.value = null;
  approvals.value = res.approvals || [];
}

/** 读全局暂停状态；读不到就写「未知」，不假装在派发。 */
async function loadControl() {
  const res = await controlApi.get();
  if (!res.ok) {
    control.known = false;
    control.error = `${res.code} ${res.detail}`.trim();
    return;
  }
  control.known = true;
  control.paused = !!res.paused;
  control.error = "";
}

async function refreshApprovals() {
  await Promise.all([loadApprovals(), loadControl()]);
}

/** 决定只发一次：提交中禁用按钮，避免双击批两次。 */
async function decideApproval(rec: ApprovalRecord, decision: "approve" | "reject") {
  if (approvalBusy.value[rec.id]) return;
  if (decision === "approve" && approvalMissing(rec).length) return;
  approvalConfirm.value = null;
  setApprovalBusy(rec.id, true);
  setApprovalNotice(rec.id, null);
  const res = await approvalApi.decide(rec.id, decision, rec.draft_rev);
  setApprovalBusy(rec.id, false);
  if (res.ok) {
    setApprovalNotice(rec.id, {
      kind: "ok",
      text:
        decision === "approve"
          ? "已确认，等待执行（收到执行回执才算已发送）"
          : "已拒绝，未执行",
    });
    await loadApprovals();
    return;
  }
  // 失败：详情与编辑稿都保留，显示错误码；已结束的状态刷新列表，不谎称成功
  setApprovalNotice(rec.id, { kind: "err", text: res.detail, code: res.code });
  if (["ALREADY_DECIDED", "EXPIRED", "NOT_FOUND", "DRAFT_CHANGED", "DIGEST_CHANGED"].includes(res.code)) {
    await loadApprovals();
  }
}

function approveApproval(rec: ApprovalRecord) {
  void decideApproval(rec, "approve");
}

function askReject(rec: ApprovalRecord) {
  if (rec.status !== "pending" || approvalBusy.value[rec.id]) return;
  approvalConfirm.value = { id: rec.id, kind: "reject" };
}

function askOpenChat(rec: ApprovalRecord) {
  if (rec.status !== "pending" || approvalBusy.value[rec.id]) return;
  approvalConfirm.value = { id: rec.id, kind: "chat" };
}

/** 确认之后才发请求：预览/渲染阶段绝不打开页面。 */
async function openChatFor(rec: ApprovalRecord) {
  approvalConfirm.value = null;
  const job = currentJob.value;
  if (!job) {
    setApprovalNotice(rec.id, { kind: "err", text: "先选一个岗位，再打开沟通", code: "NO_JOB" });
    return;
  }
  setApprovalBusy(rec.id, true);
  setApprovalNotice(rec.id, null);
  try {
    const res = await reviewApi.focus({ ...idsOf(job), platform: platform.value });
    if (res.ok) {
      setApprovalNotice(rec.id, {
        kind: "ok",
        text: res.chat?.ok ? "已打开沟通窗口（会留下沟通记录）" : "已定位岗位，未点到「立即沟通」",
      });
    } else {
      setApprovalNotice(rec.id, { kind: "err", text: String(res.error || "定位失败"), code: "FOCUS_FAILED" });
    }
  } catch (e) {
    setApprovalNotice(rec.id, { kind: "err", text: errText(e), code: "NETWORK" });
  }
  setApprovalBusy(rec.id, false);
}

async function pauseAll() {
  if (control.busy) return;
  control.busy = true;
  const res = await controlApi.pauseAll();
  control.busy = false;
  if (!res.ok) {
    control.error = `${res.code} ${res.detail}`.trim();
    showToast(`暂停失败：${res.code}`, "err");
    return;
  }
  control.known = true;
  control.paused = !!res.paused;
  control.error = "";
  showToast("已全部暂停：新的外部动作不再启动", "ok");
}

/** 恢复一律二次确认：暂停期间点过「确认」的也不会自动执行。 */
function askResume() {
  control.confirm = true;
}

async function resumeAll() {
  control.confirm = false;
  if (control.busy) return;
  control.busy = true;
  const res = await controlApi.resumeAll();
  control.busy = false;
  if (!res.ok) {
    control.error = `${res.code} ${res.detail}`.trim();
    showToast(`恢复失败：${res.code}`, "err");
    return;
  }
  control.known = true;
  control.paused = !!res.paused;
  control.error = "";
  showToast("已恢复派发：仍需单独处理的任务不会自动继续", "ok");
}

// ── 平台 ────────────────────────────────────────────────────────────────
const platform = computed(() => engine.params.site);
const platforms = computed(() => engine.platforms as ReviewPlatform[]);
const platformOptions = computed(() =>
  platforms.value.map((p) => ({ label: p.display_name || p.name, value: p.name })),
);
/** 投递渠道：后端随 /api/platforms 下发，取不到按站内沟通算。 */
const channel = computed(() => {
  const p = platforms.value.find((x) => x.name === platform.value);
  return p?.delivery_channel || "chat";
});
const fileOptions = computed(() => files.value.map((f) => ({ label: f, value: f })));

// ── 列表计算 ────────────────────────────────────────────────────────────
const list = computed(() => {
  const query = q.value.trim().toLowerCase();
  const ex = excl.value
    .split(/[,，\s]+/)
    .filter(Boolean)
    .map((s) => s.toLowerCase());
  return jobs.value.filter((j) => {
    // ADR-0012：无邮箱的笔记默认不进可投队列；开关打开时仍能看见
    if (onlyMail.value && !emailOf(j)) return false;
    const st = statusOf(j, tracking.value);
    if (filter.value !== "all" && st !== filter.value) return false;
    if (smin.value != null && salaryMin(j.salary) < smin.value) return false;
    const hay = [j.title, j.company, j.jd, j.skills].join(" ").toLowerCase();
    if (query && !hay.includes(query)) return false;
    if (ex.length && ex.some((w) => hay.includes(w))) return false;
    return true;
  });
});

const currentJob = computed(() => list.value[idx.value] ?? null);
const currentAi = computed(() =>
  currentJob.value ? aiItems.value[keyOf(currentJob.value)] || null : null,
);

watch(list, (l) => {
  if (idx.value >= l.length) idx.value = l.length - 1;
  else if (idx.value < 0 && l.length) idx.value = 0;
});

// 筛选条件一变就回到第一条（老页面同样处理）
watch([q, smin, excl, filter, onlyMail], () => {
  idx.value = 0;
});

const stats = computed(() => {
  const counts: Record<string, number> = { new: 0, shortlisted: 0, applied: 0, skipped: 0 };
  jobs.value.forEach((j) => {
    const st = statusOf(j, tracking.value);
    counts[st] = (counts[st] || 0) + 1;
  });
  return {
    total: jobs.value.length,
    mailable: jobs.value.filter((j) => emailOf(j)).length,
    new: counts.new || 0,
    shortlisted: counts.shortlisted || 0,
    applied: counts.applied || 0,
    skipped: counts.skipped || 0,
  };
});

const emptyListText = computed(() => {
  if (!jobs.value.length) return "还没有采集数据，先跑一次采集";
  if (onlyMail.value) {
    return "这批笔记里没有留邮箱的（切掉「只看有邮箱」可以看站内联系 / 无联系方式的那批）";
  }
  return "没有符合条件的岗位";
});

// ── 待投递 / 按钮状态 ────────────────────────────────────────────────────
const pendingEmailJobs = computed(() =>
  jobs.value.filter((j) => {
    const sid = keyOf(j);
    if (!sid || !emailOf(j)) return false;
    if (statusOf(j, tracking.value) === "applied") return false;
    return isPendingDispatch(aiItems.value[sid]);
  }),
);
const pendingCount = computed(() => pendingEmailJobs.value.length);

const pendingFillCount = computed(
  () => Object.values(aiItems.value).filter(isPendingDispatch).length,
);

const fillLabel = computed(() =>
  fillRunning.value ? `填充中 ${fillDone.value}/${fillTotal.value}…` : "批量填",
);
const sendAllLabel = computed(() =>
  pendingCount.value ? `一键发送邮件 ${pendingCount.value}` : "一键发送邮件",
);
const sendAllDisabled = computed(
  () => aiBusy.value || emailBusy.value || pendingCount.value === 0,
);
const sendAllTitle = computed(() =>
  pendingCount.value
    ? `把计划里这 ${pendingCount.value} 条带邮箱的岗位逐封发出（发送前确认，一封都不能撤回）`
    : "没有带邮箱的待发岗位：先跑 AI 筛选，或这批笔记没留邮箱",
);

// 发送按钮三态：无邮箱禁用、发送中禁用、其余可点
const sendState = computed<EmailOverride>(() => {
  if (emailModal.override) return emailModal.override;
  if (emailBusy.value) {
    return { label: "发送中…", disabled: true, hint: "正在发送，先别关页面。" };
  }
  const job = currentJob.value;
  if (!job) {
    return { label: "发送这封", disabled: true, hint: "先选一个岗位。" };
  }
  if (!emailOf(job)) {
    return { label: "这篇笔记没有邮箱", disabled: true, hint: "这篇笔记没有邮箱" };
  }
  if (emailDraft.value && emailDraft.value.ok === false) {
    return {
      label: "发送这封",
      disabled: true,
      hint: "草稿生成失败：" + (emailDraft.value.error || "未知原因"),
    };
  }
  if (emailReadyChecked.value && !emailReady.value) {
    return {
      label: "先配置发件邮箱",
      disabled: true,
      hint: "还没填发件邮箱和授权码。去 设置 → 邮件 填好再来。",
    };
  }
  return {
    label: "发送这封",
    disabled: false,
    hint: "发送前会先确认收件人、主题和附件。",
  };
});

const preview = computed(() => {
  const d = emailDraft.value;
  if (!d || d.ok === false) return null;
  const job = currentJob.value;
  const jobEmail = emailOf(job);
  const links = d.links || {};
  return {
    to: jobEmail || d.to || "无",
    toMissing: !jobEmail,
    subject: d.subject || "",
    body: d.body || "",
    attachments: attachmentNames(d.attachments),
    github: links.github || "无",
    video: links.video || "无",
    warnings: d.warnings || [],
  };
});

// ── 提示条 ──────────────────────────────────────────────────────────────
const toast = reactive({ msg: "", kind: "", visible: false });
let toastTimer: number | undefined;

function showToast(msg: string, kind: "" | "ok" | "err" = "") {
  toast.msg = msg;
  toast.kind = kind;
  toast.visible = true;
  if (toastTimer) window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => {
    toast.visible = false;
  }, 3200);
}

// ── 数据加载 ────────────────────────────────────────────────────────────
let loadToken = 0;

function applyAiItems(items?: AiPlanItem[]) {
  const map: Record<string, AiPlanItem> = {};
  (items || []).forEach((it) => {
    if (it.encrypt_job_id) map[it.encrypt_job_id] = it;
  });
  aiItems.value = map;
}

async function loadAiPlan() {
  try {
    const r = await reviewApi.aiPlan(file.value || "", platform.value);
    aiExists.value = !!r.exists;
    applyAiItems(r.items);
  } catch {
    /* 没跑过就忽略 */
  }
}

async function loadFile(name: string) {
  const token = ++loadToken;
  try {
    const res = await reviewApi.getResults(name, platform.value);
    if (token !== loadToken) return;
    jobs.value = (res.jobs || []) as ReviewJob[];
    file.value = res.file;
    files.value = res.files || [];
    idx.value = 0;
    await loadAiPlan();
  } catch (e) {
    showToast("加载文件失败: " + (e as Error).message, "err");
  }
}

/** 切平台后重拉该平台的岗位与投递状态。 */
async function loadPlatformData() {
  const p = platform.value;
  if (!p) return;
  const token = ++loadToken;
  try {
    const [res, tr] = await Promise.all([
      reviewApi.getResults(undefined, p),
      reviewApi.getTracking(p),
    ]);
    if (token !== loadToken) return;
    jobs.value = (res.jobs || []) as ReviewJob[];
    tracking.value = tr || {};
    file.value = res.file;
    files.value = res.files || [];
    idx.value = -1;
    if (!jobs.value.length) {
      aiExists.value = false;
      aiItems.value = {};
      return;
    }
    await loadAiPlan();
  } catch (e) {
    if (token === loadToken) showToast("切换平台失败: " + (e as Error).message, "err");
  }
}

watch(
  platform,
  (p) => {
    if (!p) return;
    // 换平台=换视图：旧的清单/批次/错误一律作废，在途回包也丢
    resetHistoryView();
    void loadHistoryRoute(p);
    void loadPlatformData();
    void refreshApprovals();
  },
  { immediate: true },
);

// 页面在 SPA 里是常驻的（v-show）：每次切回复核页都刷新一次，
// 否则在设置里刚配好发件邮箱、或采集刚跑完，看到的还是进来时的旧状态。
watch(activePage, (p) => {
  if (p !== "review") return;
  void checkEmailReady();
  void loadPlatformData();
  // 别的地方可能刚批准/暂停过；回页面就看服务端的当前事实
  void refreshApprovals();
});

// ── 列表 / 筛选交互 ─────────────────────────────────────────────────────
function selectJob(i: number) {
  idx.value = i;
}

function toggleOnlyMail() {
  onlyMail.value = !onlyMail.value;
}

function onSminInput(e: Event) {
  const v = (e.target as HTMLInputElement).value;
  smin.value = v ? parseFloat(v) : null;
}

function onPlatformSelect(v: string) {
  if (v && v !== platform.value) engine.selectPlatform(v);
}

// ── 状态 / 定位 / 招呼语 ────────────────────────────────────────────────
async function setStatus(status: ReviewStatus) {
  const job = currentJob.value;
  if (!job) return;
  if (historyLocked.value) {
    showToast("历史导入期间旧记录只读：先取消导入或完成切换再改状态", "err");
    return;
  }
  const sid = keyOf(job);
  if (!sid) {
    showToast("这条记录没有稳定 ID，无法保存状态", "err");
    return;
  }
  try {
    const r = await reviewApi.setTracking({
      ...idsOf(job),
      status,
      platform: platform.value,
    });
    if (r.ok === false) {
      showToast("保存失败: " + (r.error || "未知"), "err");
      return;
    }
    tracking.value = {
      ...tracking.value,
      [sid]: { ...(tracking.value[sid] || {}), status },
    };
    showToast(`已标记为「${status}」`, "ok");
    if (status === "skipped" || status === "applied") {
      idx.value = Math.min(idx.value, list.value.length - 1);
    }
  } catch (e) {
    showToast("保存失败: " + (e as Error).message, "err");
  }
}

async function focusJob() {
  const job = currentJob.value;
  if (!job) return;
  const sid = keyOf(job);
  if (!sid) {
    showToast("缺少岗位 ID", "err");
    return;
  }
  try {
    const r = await reviewApi.focus({ ...idsOf(job), platform: platform.value });
    if (!r.ok) {
      showToast("定位失败: " + (r.error || "未知"), "err");
      return;
    }
    if (r.chat && r.chat.ok) {
      showToast("已定位并点击「立即沟通」，聊天窗已打开", "ok");
    } else {
      showToast(
        "已定位，但没点到「立即沟通」" + (r.chat?.reason ? "：" + r.chat.reason : ""),
        "err",
      );
    }
  } catch (e) {
    showToast("定位失败: " + (e as Error).message, "err");
  }
}

async function greet() {
  const job = currentJob.value;
  if (!job) return;
  const sid = keyOf(job);
  if (!sid) {
    showToast("缺少岗位 ID", "err");
    return;
  }
  try {
    const r = await reviewApi.greet({ ...idsOf(job), platform: platform.value });
    showToast(
      r.ok ? "已填入输入框：" + (r.filled || "") : "填充失败: " + (r.error || "未知"),
      r.ok ? "ok" : "err",
    );
  } catch (e) {
    showToast("填充失败: " + (e as Error).message, "err");
  }
}

async function saveGreeting(id: string, text: string) {
  if (historyLocked.value) {
    showToast("历史导入期间旧记录只读：先取消导入或完成切换再保存招呼语", "err");
    return;
  }
  try {
    const r = await reviewApi.saveGreeting({
      file: file.value,
      encrypt_job_id: id,
      greeting: text,
      platform: platform.value,
    });
    if (r.ok) {
      const cur = aiItems.value[id];
      if (cur) {
        aiItems.value = {
          ...aiItems.value,
          [id]: { ...cur, greeting: r.item?.greeting ?? text },
        };
      }
      showToast("招呼语已保存", "ok");
    } else {
      showToast("保存失败: " + (r.error || ""), "err");
    }
  } catch (e) {
    showToast("保存失败: " + (e as Error).message, "err");
  }
}

// ── AI 筛选 / 批量填 ────────────────────────────────────────────────────
async function aiScreen() {
  if (aiBusy.value) return;
  if (!file.value) {
    showToast("先选一个采集文件", "err");
    return;
  }
  aiBusy.value = true;
  showToast("AI 筛选中，20 条大约 30 秒…");
  try {
    const r = await reviewApi.aiScreen({ file: file.value, platform: platform.value });
    if (!r.ok) {
      showToast("筛选失败: " + (r.error || ""), "err");
      return;
    }
    aiExists.value = true;
    applyAiItems(r.items);
    const sm = r.summary || {};
    showToast(`筛完：${sm.planned || 0} 条可投 / ${sm.skipped || 0} 条跳过`, "ok");
  } catch (e) {
    showToast("筛选失败: " + (e as Error).message, "err");
  } finally {
    aiBusy.value = false;
  }
}

let fillTimer: number | undefined;

function pollFill(taskId: string) {
  if (fillTimer) window.clearInterval(fillTimer);
  fillTimer = window.setInterval(async () => {
    try {
      const st = await reviewApi.aiFillStatus(taskId);
      fillDone.value = st.done || 0;
      fillTotal.value = st.total || fillTotal.value;
      if (!st.running && st.finished) {
        if (fillTimer) window.clearInterval(fillTimer);
        fillTimer = undefined;
        aiBusy.value = false;
        fillRunning.value = false;
        const okCount = typeof st.ok === "number" ? st.ok : st.done;
        showToast(
          `填充完成：成功 ${okCount} / 失败 ${st.failed}` + (st.error ? " · " + st.error : ""),
          st.failed ? "err" : "ok",
        );
        await loadAiPlan();
      }
    } catch {
      /* 忽略单次失败 */
    }
  }, 1500);
}

async function aiFill() {
  if (aiBusy.value) return;
  if (!file.value) {
    showToast("先选一个采集文件", "err");
    return;
  }
  const n = pendingFillCount.value;
  if (!n) {
    showToast("没有待填充的岗位，先跑 AI 筛选", "err");
    return;
  }
  if (
    !window.confirm(
      `将对 ${n} 条岗位点「立即沟通」并填入招呼语（不会发送）。\n会真实产生沟通记录，继续？`,
    )
  ) {
    return;
  }

  aiBusy.value = true;
  fillRunning.value = true;
  fillDone.value = 0;
  fillTotal.value = n;
  try {
    const r = await reviewApi.aiFill({ file: file.value, platform: platform.value });
    if (!r.ok) {
      showToast("启动失败: " + (r.error || ""), "err");
      aiBusy.value = false;
      fillRunning.value = false;
      return;
    }
    if (!r.task_id) {
      showToast("启动失败：服务端没有返回任务号", "err");
      aiBusy.value = false;
      fillRunning.value = false;
      return;
    }
    showToast(`开始填充 ${r.total ?? n} 条…`);
    pollFill(r.task_id);
  } catch (e) {
    showToast("启动失败: " + (e as Error).message, "err");
    aiBusy.value = false;
    fillRunning.value = false;
  }
}

// ── 邮件 ────────────────────────────────────────────────────────────────
async function checkEmailReady() {
  try {
    const cfg = await emailApi.settings();
    emailReady.value = Boolean(cfg.user && cfg.has_password);
    if (cfg.source === "none") emailReady.value = false;
    // 待确认卡片要显示「平台账号」：只显示掩码，永不回传授权码
    approvalAccount.value = maskAccount(cfg.user);
  } catch {
    // 读不到就当没配：宁可多提示一次，也别让人点了发送才发现
    emailReady.value = false;
    approvalAccount.value = "";
  }
  emailReadyChecked.value = true;
}

function openEmailPreview() {
  Object.assign(emailModal, {
    open: true,
    mode: "preview",
    title: "邮件草稿预览",
    sample: true,
    loading: true,
    bodyText: "",
    errorLabel: "",
    errorText: "",
    resultRows: [],
    resultTitle: "",
    mailboxSent: 0,
    override: null,
  });
  emailDraft.value = null;
  void loadEmailPreview();
}

function closeEmailPreview() {
  emailModal.open = false;
}

async function loadEmailPreview() {
  const job = currentJob.value;
  const params = new URLSearchParams();
  if (file.value) params.set("file", file.value);
  if (job && keyOf(job)) params.set("job_id", keyOf(job));
  params.set("platform", platform.value || "xhs");
  try {
    const r = await reviewApi.emailPreview(params);
    // 接口同时兼容 {draft:{...}} 与平铺的旧形状
    const d: EmailDraft = r.draft || (r as unknown as EmailDraft);
    if (r.mailbox_url) MAILBOX_URL.value = r.mailbox_url;
    emailDraft.value = d;
    emailModal.sample = !!r.sample;
    emailModal.loading = false;
    if (d.ok === false) {
      emailModal.errorLabel = "无法生成草稿";
      emailModal.errorText = d.error || "未知原因";
    }
  } catch (e) {
    emailDraft.value = null;
    emailModal.loading = false;
    const msg = (e as Error).message;
    emailModal.errorLabel = "错误";
    emailModal.errorText = /40[45]/.test(msg)
      ? "服务端未实现预览接口（" + msg + "）"
      : errText(e);
  }
}

/** 确认框把收件人、主题、附件名摆出来，避免发错。 */
function confirmSend(job: ReviewJob): boolean {
  const d = emailDraft.value || {};
  return window.confirm(
    `确认发送这封邮件？\n\n收件人：${emailOf(job)}\n主题：${d.subject || ""}\n附件：${attachmentNames(
      d.attachments,
    )}\n\n邮件发出去不能撤回。`,
  );
}

async function pollEmailTask(taskId: string, minutes = 5) {
  const deadline = Date.now() + minutes * 60 * 1000;
  while (Date.now() < deadline) {
    let st;
    try {
      st = await reviewApi.emailStatus(taskId);
    } catch (e) {
      emailModal.resultRows = [
        { ok: false, text: "查询发送状态失败：" + (e as Error).message },
      ];
      return;
    }
    const total = st.total || 1;
    const done = st.done || 0;
    const rows: EmailRow[] = (st.results || []).map((x) => ({
      ok: !!x.ok,
      text: x.ok ? "" : reasonText(x.reason),
    }));
    emailModal.resultTitle = `已发 ${done} / ${total}`;
    emailModal.resultRows = rows;
    if (st.running) {
      await new Promise((r) => setTimeout(r, 1200));
      continue;
    }
    emailModal.mailboxSent = st.sent || 0;
    return;
  }
  emailModal.resultRows = [{ ok: false, text: "等待超时，刷新页面查看发送结果" }];
}

async function sendEmail() {
  if (emailBusy.value) return;
  const job = currentJob.value;
  if (!job) {
    showToast("先选一个岗位", "err");
    return;
  }
  if (!emailOf(job)) {
    showToast("这篇笔记没有邮箱", "err");
    return;
  }
  if (!confirmSend(job)) return;

  emailBusy.value = true;
  emailModal.resultRows = [];
  emailModal.resultTitle = "";
  emailModal.mailboxSent = 0;
  try {
    const r = await reviewApi.emailSend({
      file: file.value,
      platform: platform.value,
      job_ids: [keyOf(job)],
    });
    if (!r.ok) {
      emailModal.resultRows = [{ ok: false, text: `发送失败：${r.error || "未知错误"}` }];
      return;
    }
    if (r.skipped?.length) {
      emailModal.resultRows = r.skipped.map((s) => ({
        ok: false,
        text: reasonText(s.reason),
      }));
      return;
    }
    if (!r.task_id) {
      emailModal.resultRows = [{ ok: false, text: "发送失败：服务端没有返回任务号" }];
      return;
    }
    await pollEmailTask(r.task_id);
  } catch (e) {
    const msg = (e as Error).message;
    emailModal.resultRows = [
      {
        ok: false,
        text: `发送失败：${
          /40[45]/.test(msg) ? `服务端还没有发送接口（${msg}）` : errText(e)
        }`,
      },
    ];
  } finally {
    emailBusy.value = false;
  }
}

/** 批量发送时把弹窗换成进度面板（进度由 pollEmailTask 往里填）。 */
function openBatchPanel(title: string) {
  emailDraft.value = null;
  Object.assign(emailModal, {
    open: true,
    mode: "batch",
    title,
    sample: false,
    loading: false,
    bodyText: "发送中…",
    errorLabel: "",
    errorText: "",
    resultRows: [],
    resultTitle: "",
    mailboxSent: 0,
    override: {
      label: "批量发送中…",
      disabled: true,
      hint: "发送期间别关页面。",
    },
  });
}

/**
 * 一键发送：邮件通道的「投递」就是这一下。
 * 发送闸门全在后端，前端只负责确认和展示，不复制一份阈值。
 */
async function sendAllEmails() {
  if (emailBusy.value) return;
  const jobsToSend = pendingEmailJobs.value;
  if (!jobsToSend.length) {
    showToast("没有带邮箱的待发岗位，先跑 AI 筛选", "err");
    return;
  }
  const head = jobsToSend
    .slice(0, 5)
    .map((j) => "· " + String(j.title || "").slice(0, 20) + " → " + emailOf(j))
    .join("\n");
  const more = jobsToSend.length > 5 ? "\n… 还有 " + (jobsToSend.length - 5) + " 封" : "";
  if (
    !window.confirm(
      `将逐封发送 ${jobsToSend.length} 封求职邮件（每封间隔约 60 秒）：\n\n${head}${more}\n\n邮件发出不能撤回。重复收件人、同公司当天第二封、超每日上限的会被闸门拦掉。继续？`,
    )
  ) {
    return;
  }

  emailBusy.value = true;
  openBatchPanel(`批量发送 0 / ${jobsToSend.length}`);
  try {
    const r = await reviewApi.emailSend({
      file: file.value,
      platform: platform.value,
      job_ids: jobsToSend.map(keyOf),
    });
    if (!r.ok) {
      emailModal.resultRows = [{ ok: false, text: `发送失败：${r.error || "未知错误"}` }];
      return;
    }
    const skipped = (r.skipped || []).filter((x) => x.reason !== "job_not_found");
    if (skipped.length) {
      emailModal.resultRows = skipped.map((x) => ({
        ok: false,
        text: reasonText(x.reason),
      }));
    }
    if (!r.task_id) {
      emailModal.resultRows = [{ ok: false, text: "发送失败：服务端没有返回任务号" }];
      return;
    }
    // 一封要等一个 min_interval（默认 60 秒），10 封就 10 分钟
    await pollEmailTask(r.task_id, Math.max(5, jobsToSend.length + 2));
  } catch (e) {
    emailModal.resultRows = [{ ok: false, text: `发送失败：${errText(e)}` }];
  } finally {
    emailBusy.value = false;
    void loadPlatformData();
  }
}

// ── 快捷键（老页面口径；只在本页可见时生效）─────────────────────────────
function onKeydown(e: KeyboardEvent) {
  if (activePage.value !== "review") return;

  const target = e.target as HTMLElement | null;
  if (
    target &&
    (["INPUT", "SELECT", "TEXTAREA"].includes(target.tagName) ||
      target.isContentEditable)
  ) {
    if (e.key === "Escape") target.blur();
    return;
  }

  if (emailModal.open) {
    if (e.key === "Escape") closeEmailPreview();
    return;
  }

  const k = e.key.toLowerCase();
  if (e.key === "ArrowDown" || k === "j") {
    e.preventDefault();
    if (idx.value < list.value.length - 1) idx.value++;
  } else if (e.key === "ArrowUp" || k === "k") {
    e.preventDefault();
    if (idx.value > 0) idx.value--;
  } else if (k === "a") {
    e.preventDefault();
    void setStatus("applied");
  } else if (k === "s") {
    e.preventDefault();
    void setStatus("skipped");
  } else if (k === "l") {
    e.preventDefault();
    void setStatus("shortlisted");
  } else if (k === "g") {
    e.preventDefault();
    void greet();
  } else if (e.key === "Enter") {
    e.preventDefault();
    void focusJob();
  }
}

onMounted(() => {
  void checkEmailReady();
  window.addEventListener("keydown", onKeydown);
});

onBeforeUnmount(() => {
  window.removeEventListener("keydown", onKeydown);
  if (fillTimer) window.clearInterval(fillTimer);
  if (toastTimer) window.clearTimeout(toastTimer);
});

const TABS: { key: ReviewFilter; label: string }[] = [
  { key: "all", label: "全部" },
  { key: "new", label: "待看" },
  { key: "shortlisted", label: "收藏" },
  { key: "applied", label: "已投" },
  { key: "skipped", label: "跳过" },
];
</script>

<template>
  <div id="review-page" class="h-full w-full p-4 min-h-0 flex flex-col gap-3">
    <!-- 历史记录迁移（YS-09）：折叠区，不开新导航页 -->
    <div class="card history-panel shrink-0" data-testid="history-panel">
      <button
        type="button"
        class="history-head"
        :aria-expanded="historyOpen"
        @click="toggleHistory"
      >
        <span class="history-title">历史记录迁移</span>
        <span class="history-state" data-testid="history-summary">{{ historySummary }}</span>
        <span class="history-toggle">{{ historyOpen ? "收起" : "展开" }}</span>
      </button>

      <div v-if="historyOpen" class="history-body">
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

    <!-- 待确认（YS-12）：外部动作逐项确认 + 全部暂停 -->
    <div class="card approvals-panel shrink-0" data-testid="approvals-panel">
      <div class="approvals-head">
        <span class="approvals-title">待确认</span>
        <span class="approvals-state" data-testid="approvals-summary">{{ approvalsSummary }}</span>
        <span v-if="approvalsBusy" class="approvals-state">刷新中…</span>
        <div class="flex-1"></div>
        <span
          class="control-state"
          :class="{ 'is-paused': control.paused }"
          data-testid="control-state"
        >{{ controlText }}</span>
        <button
          v-if="!control.paused"
          type="button"
          class="btn-ghost !py-1.5 text-xs"
          data-testid="control-pause"
          :disabled="control.busy || !control.known"
          title="暂停后新的外部动作不再启动；仍在收尾的会跑完；已发出的内容无法撤回"
          @click="pauseAll"
        >全部暂停</button>
        <button
          v-else
          type="button"
          class="btn-ghost !py-1.5 text-xs"
          data-testid="control-resume"
          :disabled="control.busy"
          title="恢复只解除全局标记，不自动继续任何步骤"
          @click="askResume"
        >恢复派发</button>
        <button
          type="button"
          class="btn-ghost !py-1.5 text-xs"
          data-testid="approvals-refresh"
          :disabled="approvalsBusy"
          title="重新读服务端的待确认列表与暂停状态"
          @click="refreshApprovals"
        >刷新</button>
      </div>

      <div class="approvals-body">
        <div v-if="control.confirm" class="approvals-confirm" role="dialog" data-testid="control-confirm">
          <div class="approvals-sub">
            恢复只解除全部暂停：已停止的步骤不会自动继续，仍需单独处理的任务不会自己跑。
          </div>
          <div class="flex gap-2">
            <button type="button" class="btn-ghost !py-1.5 text-xs" data-testid="control-confirm-resume" @click="resumeAll">确认恢复</button>
            <button type="button" class="btn-ghost !py-1.5 text-xs" @click="control.confirm = false">取消恢复</button>
          </div>
        </div>

        <div v-if="control.paused" class="control-note" data-testid="control-note">
          已全部暂停：新的外部动作不会启动，仍在收尾的动作会跑完，已发出的内容无法撤回。
          <span v-if="pendingApprovals.length">
            暂停期间点「确认发送这封邮件」也会被拦下（PAUSED），要发就先恢复派发。
          </span>
        </div>
        <div v-if="control.error" class="approvals-error" role="alert">暂停状态：{{ control.error }}</div>

        <div v-if="approvalError" class="approvals-error" role="alert" data-testid="approvals-error">
          <div class="approvals-code">错误码 {{ approvalError.code }}</div>
          <div v-if="approvalError.detail">{{ approvalError.detail }}</div>
          <div class="approvals-sub">下一步：点「刷新」重试；仍然失败请把错误码连同日志一起反馈。</div>
        </div>

        <div
          v-if="!approvals.length && !approvalsBusy && !approvalError"
          class="empty"
          data-testid="approvals-empty"
        >没有需要确认的操作</div>

        <div v-for="group in approvalGroups" :key="group.target" class="approval-group">
          <div class="approval-group-head" :data-testid="'approval-group-' + group.target">
            <span class="approval-target">目标 {{ group.target }}</span>
            <span class="approvals-sub">
              {{ platformName }} · {{ group.items.length }} 项 · 待确认 {{ group.pending }}
            </span>
          </div>

          <div
            v-for="rec in group.items"
            :key="rec.id"
            class="approval-card"
            :data-testid="'approval-card-' + rec.id"
            :data-status="rec.status"
          >
            <div class="approval-row">
              <span class="k">平台账号</span>
              <span class="v">{{ accountLabel }}</span>
            </div>
            <div class="approval-row">
              <span class="k">岗位</span>
              <span class="v">{{ approvalJobText(rec) }}</span>
            </div>
            <div class="approval-row">
              <span class="k">动作影响</span>
              <span class="v">{{ approvalActionText(rec) }}</span>
            </div>
            <div class="approval-row">
              <span class="k">过期时间</span>
              <span class="v" :data-testid="'approval-expiry-' + rec.id">{{ approvalExpiryText(rec) }}</span>
            </div>
            <div class="approval-row">
              <span class="k">状态</span>
              <span class="v">
                {{ approvalStatusText(rec) }}
                · 步骤 {{ rec.seq }} · 草稿修订 {{ rec.draft_rev }}
                · 摘要 <code>{{ rec.digest.slice(0, 12) }}</code>
              </span>
            </div>

            <template v-if="rec.preview">
              <div class="approval-mail">
                <div class="approval-row">
                  <span class="k">收件人</span>
                  <span class="v">{{ recipientText(rec.preview.to) }}</span>
                </div>
                <div class="approval-row">
                  <span class="k">抄送</span>
                  <span class="v">{{ recipientText(rec.preview.cc) }}</span>
                </div>
                <div class="approval-row">
                  <span class="k">密送</span>
                  <span class="v">{{ recipientText(rec.preview.bcc) }}</span>
                </div>
                <div class="approval-row">
                  <span class="k">主题</span>
                  <span class="v">{{ rec.preview.subject || "（缺主题）" }}</span>
                </div>
                <div class="approval-row">
                  <span class="k">正文</span>
                  <span class="v"><pre class="approval-body">{{ rec.preview.body || "（缺正文）" }}</pre></span>
                </div>
                <div class="approval-row">
                  <span class="k">附件</span>
                  <span class="v">
                    <template v-if="approvalAttachments(rec).length">
                      <div v-for="(a, i) in approvalAttachments(rec)" :key="'att-' + i">
                        · {{ a.name }}（{{ a.size }}）
                      </div>
                    </template>
                    <template v-else>无附件</template>
                  </span>
                </div>
              </div>
            </template>

            <div v-if="approvalMissing(rec).length" class="approval-incomplete" :data-testid="'approval-incomplete-' + rec.id">
              信息不全：缺 {{ approvalMissing(rec).join("、") }}。已禁用确认，请返回编辑后重新申请。
            </div>

            <div class="approval-actions">
              <button
                type="button"
                class="btn-primary !py-1.5 text-xs"
                :data-testid="'approval-approve-' + rec.id"
                :disabled="!canApprove(rec)"
                :title="approveHint(rec)"
                @click="approveApproval(rec)"
              >确认发送这封邮件</button>
              <button
                type="button"
                class="btn-ghost !py-1.5 text-xs"
                :data-testid="'approval-reject-' + rec.id"
                :disabled="rec.status !== 'pending' || !!approvalBusy[rec.id]"
                :title="rejectHint(rec)"
                @click="askReject(rec)"
              >拒绝</button>
              <button
                v-if="channel !== 'email'"
                type="button"
                class="btn-ghost !py-1.5 text-xs"
                :data-testid="'approval-chat-' + rec.id"
                :disabled="rec.status !== 'pending' || !!approvalBusy[rec.id]"
                title="打开沟通会留下记录，先弹确认再发请求"
                @click="askOpenChat(rec)"
              >打开沟通</button>
              <span v-if="approvalBusy[rec.id]" class="approvals-sub">提交中…</span>
            </div>

            <div
              v-if="approvalConfirm && approvalConfirm.id === rec.id"
              class="approvals-confirm"
              role="dialog"
              :data-testid="'approval-confirm-' + rec.id"
            >
              <template v-if="approvalConfirm.kind === 'reject'">
                <div class="approvals-sub">拒绝后这次动作不会执行，状态记为「已拒绝，未执行」。</div>
                <div class="flex gap-2">
                  <button type="button" class="btn-ghost !py-1.5 text-xs" @click="decideApproval(rec, 'reject')">确认拒绝</button>
                  <button type="button" class="btn-ghost !py-1.5 text-xs" @click="approvalConfirm = null">取消</button>
                </div>
              </template>
              <template v-else>
                <div class="approvals-sub">
                  确认打开沟通：会真实点开聊天窗并留下沟通记录，不能撤回。
                </div>
                <div class="flex gap-2">
                  <button type="button" class="btn-ghost !py-1.5 text-xs" :data-testid="'approval-chat-confirm-' + rec.id" @click="openChatFor(rec)">确认打开沟通</button>
                  <button type="button" class="btn-ghost !py-1.5 text-xs" @click="approvalConfirm = null">取消</button>
                </div>
              </template>
            </div>

            <div
              v-if="approvalNotice[rec.id]"
              class="approval-notice"
              :class="approvalNotice[rec.id].kind === 'ok' ? 'is-ok' : 'is-err'"
              role="alert"
              :data-testid="'approval-notice-' + rec.id"
            >
              <span v-if="approvalNotice[rec.id].code" class="approvals-code">
                错误码 {{ approvalNotice[rec.id].code }}
              </span>
              {{ approvalNotice[rec.id].text }}
              <button
                v-if="approvalNotice[rec.id].code"
                type="button"
                class="btn-ghost !py-1 text-xs"
                @click="refreshApprovals"
              >重试</button>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- 顶部：统计 + 平台/文件 + 筛选 + 动作 -->
    <div class="card px-4 py-3 shrink-0 flex flex-col gap-3">
      <div class="flex flex-wrap items-center gap-x-4 gap-y-2">
        <h2 class="text-sm font-semibold text-fg shrink-0">岗位复核队列</h2>
        <div class="stats">
          <span>共 <b>{{ stats.total }}</b></span>
          <span>有邮箱 <b>{{ stats.mailable }}</b></span>
          <span>待看 <b>{{ stats.new }}</b></span>
          <span>收藏 <b>{{ stats.shortlisted }}</b></span>
          <span>已投 <b>{{ stats.applied }}</b></span>
          <span>跳过 <b>{{ stats.skipped }}</b></span>
        </div>

        <div class="flex-1"></div>

        <div class="w-36">
          <GlassSelect
            :model-value="platform"
            :options="platformOptions"
            placeholder="选择平台"
            @update:model-value="onPlatformSelect"
          />
        </div>
        <div v-if="files.length" class="w-56">
          <GlassSelect
            :model-value="file || ''"
            :options="fileOptions"
            placeholder="选择采集文件"
            @update:model-value="loadFile"
          />
        </div>
        <button
          type="button"
          class="mail-chip"
          :class="{ 'is-on': onlyMail }"
          title="只显示正文里留了邮箱的笔记（能一键发送的那批）"
          @click="toggleOnlyMail"
        >只看有邮箱</button>
        <button
          type="button"
          class="btn-ghost !py-1.5 text-xs"
          title="预览邮件草稿（只读示例）"
          @click="openEmailPreview"
        >邮件预览</button>
      </div>

      <div class="flex flex-wrap items-center gap-2">
        <input
          v-model="q"
          class="input !w-48 !py-1.5 text-xs"
          placeholder="搜岗位/公司/JD"
        />
        <input
          :value="smin ?? ''"
          type="number"
          class="input !w-24 !py-1.5 text-xs"
          placeholder="薪资≥K"
          @input="onSminInput"
        />
        <input
          v-model="excl"
          class="input !w-28 !py-1.5 text-xs"
          placeholder="排除词"
        />

        <div class="flex gap-1">
          <button
            v-for="t in TABS"
            :key="t.key"
            type="button"
            class="tab"
            :class="{ on: filter === t.key }"
            @click="filter = t.key"
          >{{ t.label }}</button>
        </div>

        <div class="flex-1"></div>

        <button
          type="button"
          class="btn-ghost !py-1.5 text-xs"
          title="按简历给这批岗位打分并生成招呼语"
          :disabled="aiBusy"
          @click="aiScreen"
        >AI 筛选</button>

        <button
          v-if="channel !== 'email'"
          type="button"
          class="btn-ghost !py-1.5 text-xs"
          title="逐条点沟通并把招呼语填进输入框（不发送）"
          :disabled="aiBusy"
          @click="aiFill"
        >{{ fillLabel }}</button>

        <button
          v-else
          type="button"
          class="btn-ghost !py-1.5 text-xs mail-send"
          :class="{ 'has-pending': pendingCount > 0 }"
          :title="sendAllTitle"
          :disabled="sendAllDisabled"
          @click="sendAllEmails"
        >{{ sendAllLabel }}</button>
      </div>
    </div>

    <!-- 列表 + 详情 -->
    <div
      class="card flex-1 min-h-0 grid grid-cols-[380px_1fr] overflow-hidden"
      :class="{ 'history-readonly': historyLocked }"
      :data-history-locked="historyLocked ? 'true' : 'false'"
    >
      <ReviewList
        class="border-r border-bg-border min-h-0"
        :jobs="list"
        :selected-index="idx"
        :tracking="tracking"
        :ai-items="aiItems"
        :empty-text="emptyListText"
        @select="selectJob"
      />
      <ReviewDetail
        class="overflow-y-auto p-6 min-h-0"
        :job="currentJob"
        :status="currentJob ? statusOf(currentJob, tracking) : 'new'"
        :ai="currentAi"
        :channel="channel"
        @set-status="setStatus"
        @focus="focusJob"
        @greet="greet"
        @save-greeting="saveGreeting"
      />
    </div>

    <!-- toast -->
    <Transition name="toast">
      <div v-if="toast.visible" class="toast" :class="toast.kind">{{ toast.msg }}</div>
    </Transition>

    <!-- 邮件预览 / 批量发送弹窗 -->
    <Teleport to="body">
      <div
        v-if="emailModal.open"
        class="email-overlay"
        @click.self="closeEmailPreview"
      >
        <div class="email-modal" role="dialog" aria-modal="true">
          <div class="email-modal-head">
            <h3>
              {{ emailModal.title }}
              <span v-if="emailModal.sample" class="email-badge">示例数据</span>
            </h3>
            <button
              type="button"
              class="btn-ghost !py-1.5 text-xs"
              title="关闭预览"
              @click="closeEmailPreview"
            >关闭</button>
          </div>

          <div class="email-modal-body">
            <template v-if="emailModal.mode === 'batch'">
              <div class="empty">{{ emailModal.bodyText }}</div>
            </template>
            <div v-else-if="emailModal.loading" class="empty">加载中…</div>
            <div v-else-if="emailModal.errorText" class="email-row">
              <div class="k">{{ emailModal.errorLabel }}</div>
              <div class="v danger">{{ emailModal.errorText }}</div>
            </div>
            <template v-else-if="preview">
              <div class="email-row">
                <div class="k">收件人</div>
                <div class="v" :class="{ danger: preview.toMissing }">
                  <template v-if="preview.toMissing">无（这篇笔记没有邮箱）</template>
                  <template v-else>{{ preview.to }}</template>
                </div>
              </div>
              <div class="email-row">
                <div class="k">主题</div>
                <div class="v">{{ preview.subject }}</div>
              </div>
              <div class="email-row">
                <div class="k">正文</div>
                <div class="v">{{ preview.body }}</div>
              </div>
              <div class="email-row">
                <div class="k">附件</div>
                <div class="v">{{ preview.attachments }}</div>
              </div>
              <div class="email-row">
                <div class="k">链接</div>
                <div class="v">
                  GitHub：{{ preview.github }}<br />作品演示：{{ preview.video }}
                </div>
              </div>
              <div v-if="preview.warnings.length" class="email-row">
                <div class="k">提示</div>
                <div class="v">
                  <div v-for="(w, i) in preview.warnings" :key="'w-' + i">· {{ w }}</div>
                </div>
              </div>
            </template>
            <div v-else class="empty">加载中…</div>
          </div>

          <div
            v-if="emailModal.resultTitle || emailModal.resultRows.length || emailModal.mailboxSent"
            class="email-result"
          >
            <div v-if="emailModal.resultTitle" class="result-line">
              {{ emailModal.resultTitle }}
            </div>
            <div
              v-for="(row, i) in emailModal.resultRows"
              :key="'res-' + i"
              class="result-line"
              :class="row.ok ? 'result-ok' : 'result-bad'"
            >
              {{ row.ok ? "✓ 已发送" : "✗ " + row.text }}
            </div>
            <a
              v-if="emailModal.mailboxSent > 0"
              :href="MAILBOX_URL"
              target="_blank"
              rel="noopener"
              class="btn-ghost !py-1.5 text-xs inline-flex"
            >打开邮箱查看（{{ emailModal.mailboxSent }} 封已发）</a>
          </div>

          <div class="email-modal-foot">
            <button
              type="button"
              class="btn-ghost !py-1.5 text-xs"
              :disabled="sendState.disabled"
              title="发送前会确认收件人、主题和附件"
              @click="sendEmail"
            >{{ sendState.label }}</button>
            <span class="hint">{{ sendState.hint }}</span>
          </div>
        </div>
      </div>
    </Teleport>
  </div>
</template>

<style scoped>
/* ── 历史迁移折叠区（YS-09）── */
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
/* 候选区写入期间：旧记录只读可看的视觉降级（行为上另有一层守卫） */
.history-readonly :deep(button) {
  pointer-events: none;
  opacity: 0.55;
}

.stats {
  color: var(--fg-subtle);
  font-size: 12px;
  display: flex;
  gap: 12px;
  flex-wrap: wrap;
}
.stats b {
  color: var(--fg);
  font-weight: 600;
}
.mail-chip {
  font-size: 12px;
  padding: 4px 10px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--glass-border);
  background: var(--glass-bg);
  color: var(--fg-muted);
  cursor: pointer;
  transition: all 0.15s ease;
  white-space: nowrap;
}
.mail-chip:hover {
  border-color: var(--glass-border-hover);
  color: var(--fg);
}
.mail-chip.is-on {
  border-color: rgba(47, 158, 99, 0.5);
  color: var(--success);
  background: rgba(47, 158, 99, 0.1);
}
.mail-send.has-pending {
  color: var(--success);
  border-color: rgba(47, 158, 99, 0.45);
}
.tab {
  padding: 4px 10px;
  border-radius: 6px;
  cursor: pointer;
  color: var(--fg-subtle);
  font-size: 12px;
  user-select: none;
  background: transparent;
  border: 1px solid transparent;
  transition: background 0.12s ease, color 0.12s ease;
}
.tab:hover {
  background: var(--glass-bg-hover);
  color: var(--fg);
}
.tab.on {
  background: var(--accent);
  color: var(--accent-fg);
}
.toast {
  position: fixed;
  right: 18px;
  bottom: 18px;
  z-index: 60;
  background: var(--bg-panel);
  border: 1px solid var(--glass-border);
  border-radius: 8px;
  padding: 10px 16px;
  font-size: 13px;
  box-shadow: var(--glass-shadow);
  max-width: 420px;
  pointer-events: none;
}
.toast.ok {
  border-color: rgba(47, 158, 99, 0.5);
  color: var(--success);
}
.toast.err {
  border-color: rgba(229, 72, 77, 0.5);
  color: var(--danger);
}
.toast-enter-active,
.toast-leave-active {
  transition: opacity 0.2s ease;
}
.toast-enter-from,
.toast-leave-to {
  opacity: 0;
}

/* ── 待确认 / 全部暂停（YS-12）── */
.approvals-panel {
  padding: 0;
  overflow: hidden;
}
.approvals-head {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 14px;
}
.approvals-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--fg);
  flex-shrink: 0;
}
.approvals-state {
  font-size: 12px;
  color: var(--fg-subtle);
}
.control-state {
  font-size: 12px;
  color: var(--success);
}
.control-state.is-paused {
  color: var(--danger);
  font-weight: 600;
}
.approvals-body {
  padding: 0 14px 12px;
  display: flex;
  flex-direction: column;
  gap: 8px;
  border-top: 1px solid var(--glass-border);
  padding-top: 10px;
  max-height: 420px;
  overflow-y: auto;
}
.approvals-sub {
  font-size: 12px;
  color: var(--fg-subtle);
}
.control-note {
  border: 1px solid var(--warn, #b7791f);
  border-radius: var(--radius-md, 8px);
  padding: 6px 10px;
  font-size: 12px;
  color: var(--fg);
}
.approvals-error {
  border: 1px solid var(--danger-border, rgba(200, 60, 60, 0.5));
  border-radius: var(--radius-md, 8px);
  padding: 8px 10px;
  font-size: 12px;
  color: var(--fg);
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.approvals-code {
  font-weight: 600;
  color: var(--danger);
  margin-right: 6px;
}
.approvals-confirm {
  border: 1px dashed var(--glass-border);
  border-radius: var(--radius-md, 8px);
  padding: 8px 10px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.approval-group {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.approval-group-head {
  display: flex;
  align-items: baseline;
  gap: 8px;
  border-bottom: 1px solid var(--glass-border);
  padding-bottom: 4px;
}
.approval-target {
  font-size: 12px;
  font-weight: 600;
  color: var(--fg);
}
.approval-card {
  border: 1px solid var(--glass-border);
  border-radius: var(--radius-md, 8px);
  padding: 8px 10px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.approval-card[data-status="pending"] {
  border-color: var(--accent);
}
.approval-row {
  display: flex;
  gap: 8px;
  font-size: 12px;
  line-height: 1.55;
}
.approval-row .k {
  flex: 0 0 64px;
  color: var(--fg-subtle);
}
.approval-row .v {
  color: var(--fg);
  word-break: break-word;
  min-width: 0;
}
.approval-mail {
  display: flex;
  flex-direction: column;
  gap: 2px;
  border-top: 1px dashed var(--glass-border);
  padding-top: 6px;
  margin-top: 2px;
}
.approval-body {
  margin: 0;
  font-family: inherit;
  font-size: 12px;
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 160px;
  overflow-y: auto;
}
.approval-incomplete {
  font-size: 12px;
  color: var(--warn, #b7791f);
}
.approval-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-top: 4px;
}
.approval-notice {
  font-size: 12px;
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.approval-notice.is-ok {
  color: var(--success);
}
.approval-notice.is-err {
  color: var(--danger);
}

/* 邮件弹窗 */
.email-overlay {
  position: fixed;
  inset: 0;
  z-index: 50;
  background: rgba(0, 0, 0, 0.55);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 20px;
}
.email-modal {
  background: var(--bg-panel);
  border: 1px solid var(--glass-border);
  border-radius: 10px;
  width: min(760px, 100%);
  max-height: 88vh;
  display: flex;
  flex-direction: column;
  box-shadow: 0 12px 40px rgba(0, 0, 0, 0.5);
}
.email-modal-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 12px 16px;
  border-bottom: 1px solid var(--bg-border);
}
.email-modal-head h3 {
  margin: 0;
  font-size: 15px;
  color: var(--fg);
}
.email-badge {
  font-size: 11px;
  color: var(--warning);
  border: 1px solid var(--warning);
  border-radius: 4px;
  padding: 1px 6px;
  margin-left: 8px;
}
.email-modal-body {
  padding: 14px 16px;
  overflow-y: auto;
}
.empty {
  padding: 40px 20px;
  color: var(--fg-subtle);
  text-align: center;
  font-size: 13px;
}
.email-row {
  margin-bottom: 12px;
}
.email-row .k {
  font-size: 12px;
  color: var(--fg-subtle);
  letter-spacing: 0.5px;
  margin-bottom: 4px;
}
.email-row .v {
  white-space: pre-wrap;
  word-break: break-word;
  color: var(--fg-muted);
  font-size: 13px;
  line-height: 1.65;
}
.email-row .v.danger,
.danger {
  color: var(--danger);
}
.email-result {
  padding: 0 16px;
}
.email-result:empty {
  display: none;
}
.result-line {
  padding: 6px 0;
  font-size: 13px;
  color: var(--fg-muted);
}
.result-ok {
  color: var(--success);
}
.result-bad {
  color: var(--danger);
}
.email-result a {
  margin: 4px 0 10px;
}
.email-modal-foot {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 12px 16px;
  border-top: 1px solid var(--bg-border);
}
.hint {
  color: var(--fg-subtle);
  font-size: 12px;
}
</style>
