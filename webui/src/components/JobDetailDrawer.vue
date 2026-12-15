<script setup lang="ts">
/**
 * YS-26-A · 岗位详情（左列表 / 右详情，只读本地快照）
 *
 * 硬约束（工单 YS-26「前端交互」+「验收与回退」）：
 *
 * 1. **点行只读本地数据**：这里一个请求都不发。所有字段来自传进来的 `Job`，
 *    缺字段一律显示「本地快照没有这一项」，不拿相邻字段顶上、也不现编。
 * 2. **宽屏分栏 / 窄屏抽屉**：`mode` 只换外壳，内容只写一份 —— 两种形态
 *    不会各说各话。
 * 3. **切行不串详情**：`data-job-key` 跟着当前岗位走；换行时瞬态（已复制、
 *    迟到详情）全部重置，迟到响应按 key 丢弃（见 `receiveDetail`）。
 * 4. **「查看原文」只在 `can_open_original === true` 时出现**：这个布尔值由
 *    `GET /api/library/jobs/{id}/detail` 在服务端按平台白名单校验后给出，
 *    前端**不再**用 `encrypt_job_id` 自己拼地址。缺链接就明说「缺少原平台链接」，
 *    并给「复制岗位名」这条退路；绝不渲染 `#` / 空 href 的死链。
 * 5. 点「查看原文」先走桌面端桥 `pywebview.api.open_external(url)`（只调一次），
 *    开发浏览器没有桥时才退回 `window.open`；打开只跳转，不写复核 / 审批状态。
 */
import { computed, ref, watch } from "vue";
import { GlassTag } from "@/ui";
import ChatDrawer from "@/components/ChatDrawer.vue";
import {
  api,
  type Goal,
  type Job,
  type SkillReason,
  type SkillRunResult,
} from "@/api";

/** 缺字段的统一说法：不空格、不猜、不拿相邻字段冒充。 */
const MISSING = "本地快照没有这一项";

const props = withDefaults(
  defineProps<{
    job: Job | null;
    /** split = 宽屏右栏；drawer = 窄屏浮层（带遮罩，可关） */
    mode?: "split" | "drawer";
    /** 当前标签平台（boss / xhs…），用来校验原文链接的域名 */
    platform?: string;
    /** 这条岗位已不在当前列表里（刷新后消失）：快照仍是真的，但别当成还在列表里 */
    stale?: boolean;
    /** 当前任务号（可选）；匹配技能请求需要 taskId */
    taskId?: string;
    /** 已加载的目标列表（可选）；未传时点「查看匹配依据」才懒加载 */
    goals?: Goal[];
  }>(),
  { mode: "drawer", platform: "", stale: false, taskId: "" },
);

const emit = defineEmits<{
  (e: "close"): void;
  (e: "copy-title", title: string): void;
  /** 对话确认后的同步目标（只由确认回执合成，不补 GET）；调用方用来刷新自己的列表 */
  (e: "goal-saved", goal: Goal): void;
}>();

// ============================================================================
// 取值：只认本地快照里明确有的字段
// ============================================================================
function pick(j: Job, ...keys: string[]): string {
  for (const k of keys) {
    const v = (j as Record<string, unknown>)[k];
    if (typeof v === "string" && v.trim()) return v.trim();
    if (typeof v === "number" && Number.isFinite(v)) return String(v);
  }
  return "";
}

function pickList(j: Job, ...keys: string[]): string[] {
  for (const k of keys) {
    const v = (j as Record<string, unknown>)[k];
    if (Array.isArray(v)) return v.map((x) => String(x)).filter((x) => x.trim());
  }
  return [];
}

// 迟到响应的关口：调用方把「发起时的 jobKey」一起带回来，对不上就丢。
const discarded = ref(0);
const lateDetail = ref<Record<string, unknown> | null>(null);

/** 详情接口回包优先（它才是服务端快照 + 校验结果）；没有就用列表行传进来的本地字段。 */
const current = computed<Job>(() => ({
  ...(props.job ?? {}),
  ...(lateDetail.value ?? {}),
}) as Job);

const title = computed(() => pick(current.value, "title"));
const salary = computed(() => pick(current.value, "salary"));
const company = computed(() => pick(current.value, "company"));
const companyExtra = computed(() =>
  [pick(current.value, "company_stage"), pick(current.value, "company_scale")].filter(Boolean).join(" · "),
);
const location = computed(() => pick(current.value, "location", "city"));
const address = computed(() => pick(current.value, "address"));
const experience = computed(() => pick(current.value, "experience"));
const degree = computed(() => pick(current.value, "degree"));
const industry = computed(() => pick(current.value, "industry"));
const boss = computed(() =>
  [
    pick(current.value, "boss_name"),
    pick(current.value, "boss_title"),
    pick(current.value, "boss_active"),
  ].filter(Boolean).join(" · "),
);
const collectedAt = computed(() => pick(current.value, "collected_at", "snapshot_at"));
const source = computed(() => pick(current.value, "platform", "source") || props.platform);
const jd = computed(() => pick(current.value, "jd", "description"));
const skills = computed(() => pickList(current.value, "skills"));
const welfare = computed(() => pickList(current.value, "welfare"));
const labels = computed(() => pickList(current.value, "job_labels", "labels"));

/** 匹配依据：分数 + 理由。没有任何评分 = 未评估（不写 0 分）。 */
const matchScore = computed(() => {
  const raw =
    (current.value as Record<string, unknown>).match_score ??
    (current.value as Record<string, unknown>).score;
  if (typeof raw === "number" && Number.isFinite(raw)) return raw;
  if (typeof raw === "string" && raw.trim() && Number.isFinite(Number(raw))) return Number(raw);
  return null;
});
const matchReason = computed(() => pick(current.value, "match_reason", "ai_reason", "reason"));
const matchText = computed(() => {
  if (matchScore.value == null) return "未评估";
  const n = Math.round(matchScore.value * 10) / 10;
  return matchReason.value ? `${n} 分 · ${matchReason.value}` : `${n} 分`;
});

/** 投递状态：只认快照里写进来的；没有就是没有，不默认成「未投递」。 */
const delivered = computed(() => {
  const explicit = pick(current.value, "delivered_status", "delivery_status");
  if (explicit) return explicit;
  const submitted = (current.value as Record<string, unknown>).submitted;
  if (submitted === true) return "已投递";
  if (submitted === false) return "未投递";
  return "";
});

// ============================================================================
// 岗位 key：迟到响应按它丢弃（工单第 3 条）
// ============================================================================
const jobKey = computed(() => {
  const j = props.job;
  if (!j) return "";
  const key = pick(j, "security_id", "encrypt_job_id", "job_id", "id");
  if (key) return key;
  // 三件套兜底：同一平台内基本不会撞
  return [j.title, j.company, j.salary].map((x) => String(x ?? "")).join("|");
});

// ============================================================================
// 查看原文：只认服务端详情回包校验过的那一条链接
// ============================================================================
const PLATFORM_HOSTS: Record<string, string[]> = {
  boss: ["zhipin.com"],
  zhipin: ["zhipin.com"],
  zhilian: ["zhaopin.com"],
  zhaopin: ["zhaopin.com"],
  xhs: ["xiaohongshu.com"],
  xiaohongshu: ["xiaohongshu.com"],
};

function allowedHost(platform: string, url: URL): boolean {
  const hosts = PLATFORM_HOSTS[platform.toLowerCase()];
  if (!hosts) return false;
  return hosts.some((h) => url.hostname === h || url.hostname.endsWith("." + h));
}

/**
 * 只认 `can_open_original === true` + 服务端给的 `original_url`，并且前端再核一遍
 * 「https + 平台白名单」。不自己用 encrypt_job_id 现拼，缺链接就返回空。
 */
const originalUrl = computed(() => {
  const d = (lateDetail.value ?? {}) as Record<string, unknown>;
  if (d.can_open_original !== true) return "";
  const raw = d.original_url;
  if (typeof raw !== "string" || !raw.trim()) return "";
  try {
    const u = new URL(raw.trim());
    if (u.protocol !== "https:") return "";
    const platform = (props.platform || pick(current.value, "platform", "source") || "").toLowerCase();
    if (!platform || !allowedHost(platform, u)) return "";
    return u.toString();
  } catch {
    return "";
  }
});

const canOpen = computed(() => !!originalUrl.value);
const hasEncryptId = computed(() =>
  !!pick(current.value, "encrypt_job_id", "encryptJobId"),
);

// 外壳：宽屏是内联右栏，窄屏是浮层。内容两种形态共用。
const rootClass = computed(() =>
  props.mode === "drawer"
    ? "fixed inset-0 z-40 flex justify-end bg-black/50"
    : "w-[380px] shrink-0 min-h-0 flex border-l border-bg-border bg-bg-panel",
);
const panelClass = computed(() =>
  props.mode === "drawer"
    ? "w-[520px] max-w-full h-full flex flex-col bg-bg-panel border-l border-bg-border animate-fade-in"
    : "flex-1 min-w-0 min-h-0 flex flex-col",
);

// ============================================================================
// 交互：打开原文 / 复制岗位名（都只用本地数据）
// ============================================================================
const copied = ref<"" | "ok" | "fail">("");

function openOriginal() {
  const url = originalUrl.value;
  if (!url) return;
  // 桌面端：走 run_gui.py 暴露的 open_external 桥（只调一次，不重复开）；
  // 开发浏览器没有 pywebview 才回退 window.open。打开只是跳转，不写任何状态。
  const bridge = (window as unknown as { pywebview?: { api?: { open_external?: (u: string) => void } } })
    .pywebview?.api?.open_external;
  if (typeof bridge === "function") {
    bridge(url);
    return;
  }
  window.open(url, "_blank", "noopener,noreferrer");
}

async function copyTitle() {
  const text = title.value;
  if (!text) {
    copied.value = "fail";
    return;
  }
  let ok = false;
  try {
    await navigator.clipboard.writeText(text);
    ok = true;
  } catch {
    // 剪贴板权限被拒（无头浏览器 / WebView2 安全上下文）：用隐藏 textarea 退一步
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      ok = document.execCommand("copy");
      document.body.removeChild(ta);
    } catch {
      ok = false;
    }
  }
  copied.value = ok ? "ok" : "fail";
  if (ok) emit("copy-title", text);
}

// ============================================================================
// YS-18：查看匹配依据（点击才请求；只读，不改评估、不发起沟通/申请）
// ============================================================================
const matchOpen = ref(false);
const matchGoals = ref<Goal[]>([]);
const matchGoalId = ref("");
const matchGoalsLoading = ref(false);
const matchGoalsError = ref("");
const matchRequesting = ref(false);
const matchResult = ref<SkillRunResult | null>(null);
const matchError = ref<Record<string, unknown> | null>(null);
const matchNotice = ref("");
const matchDiscarded = ref(0);

let matchToken = 0;
let matchGoalsToken = 0;

const matchGoalList = computed<Goal[]>(() =>
  props.goals && props.goals.length ? props.goals : matchGoals.value,
);
const matchGoal = computed<Goal | null>(
  () => matchGoalList.value.find((g) => g.id === matchGoalId.value) || null,
);
const matchGoalTitle = (g: Goal | null) => (g ? g.query || g.title || g.id : "未选择目标");
const matchJobId = computed(() =>
  pick(current.value, "job_id", "id", "security_id", "encrypt_job_id"),
);
const matchTaskId = computed(
  () => props.taskId || pick(current.value, "task_id", "taskId") || "manual",
);

function syncMatchGoalSelection() {
  const list = matchGoalList.value;
  if (!list.length) {
    matchGoalId.value = "";
    return;
  }
  if (!list.some((g) => g.id === matchGoalId.value)) {
    const first = list.find((g) => g.status === "active") || list[0];
    matchGoalId.value = first.id;
  }
}

async function loadMatchGoals() {
  const token = ++matchGoalsToken;
  matchGoalsLoading.value = true;
  matchGoalsError.value = "";
  try {
    const res = await api.getGoals();
    if (token !== matchGoalsToken) return;
    if (!res || res.ok === false) {
      throw new Error((res && res.error) || "目标读取失败");
    }
    matchGoals.value = res.goals || [];
    syncMatchGoalSelection();
    if (!matchGoals.value.length) {
      matchGoalsError.value = "还没有目标：先在操作页保存目标，再查看匹配依据。";
    }
  } catch (e) {
    if (token !== matchGoalsToken) return;
    matchGoalsError.value = `目标读取失败：${e instanceof Error ? e.message : String(e)}`;
  } finally {
    if (token === matchGoalsToken) matchGoalsLoading.value = false;
  }
}

async function openMatch() {
  if (matchOpen.value) return;
  matchOpen.value = true;
  matchError.value = null;
  matchResult.value = null;
  matchNotice.value = "";
  if (props.goals && props.goals.length) {
    syncMatchGoalSelection();
    return;
  }
  await loadMatchGoals();
}

function closeMatch() {
  if (matchRequesting.value) cancelMatch();
  matchOpen.value = false;
}

async function runMatch() {
  if (matchRequesting.value) return;
  const goal = matchGoal.value;
  if (!goal) {
    matchError.value = {
      ok: false,
      code: "MISSING_INPUT",
      error: "请先选择目标",
      fields: ["goalId"],
    };
    return;
  }
  if (!matchJobId.value) {
    matchError.value = {
      ok: false,
      code: "MISSING_INPUT",
      error: "岗位缺少可用标识",
      fields: ["jobId"],
    };
    return;
  }
  const token = ++matchToken;
  const keyAtStart = jobKey.value;
  matchRequesting.value = true;
  matchError.value = null;
  matchResult.value = null;
  matchNotice.value = "";
  const body: Record<string, unknown> = {
    skill: "job.match",
    skillVersion: 1,
    goalId: goal.id,
    goalVersion: goal.version,
    jobId: matchJobId.value,
    taskId: matchTaskId.value,
  };
  try {
    const res = await api.runSkill(body as any);
    // 取消 / 切行后迟到的回包必须丢弃，不能画到当前岗位上。
    if (token !== matchToken || keyAtStart !== jobKey.value) {
      matchDiscarded.value += 1;
      return;
    }
    if (!res || res.ok === false) {
      matchError.value = (res || { code: "INTERNAL", error: "匹配失败" }) as Record<
        string,
        unknown
      >;
      return;
    }
    matchResult.value = res;
  } catch (e) {
    if (token !== matchToken || keyAtStart !== jobKey.value) {
      matchDiscarded.value += 1;
      return;
    }
    matchError.value = {
      ok: false,
      code: "REQUEST_FAILED",
      error: e instanceof Error ? e.message : String(e),
    };
  } finally {
    if (token === matchToken) matchRequesting.value = false;
  }
}

function cancelMatch() {
  if (!matchRequesting.value) return;
  matchToken += 1;
  matchRequesting.value = false;
  matchNotice.value = "已取消本次匹配；迟到的结果不会展示。";
}

const skillScore = computed<number | null>(() => {
  const raw: unknown = matchResult.value?.score;
  if (typeof raw === "number" && Number.isFinite(raw)) return raw;
  if (typeof raw === "string" && raw.trim() && Number.isFinite(Number(raw))) {
    return Number(raw);
  }
  return null;
});

const matchIncomplete = computed(() => {
  if (!matchResult.value) return false;
  return skillScore.value == null || !Array.isArray(matchResult.value.reasons);
});

function reasonText(reason: unknown): string {
  if (reason === null || reason === undefined) return "";
  if (typeof reason === "string") return reason.trim();
  if (typeof reason !== "object") return String(reason);
  const obj = reason as SkillReason;
  const base = String(
    obj.text || obj.rule || (obj as any).reason || (obj as any).message || (obj as any).error || "",
  ).trim();
  const field = String(obj.evidence?.field || obj.field || "").trim();
  const value = obj.evidence?.value !== undefined ? obj.evidence.value : obj.value;
  const hasValue = value !== undefined && value !== null && String(value).trim() !== "";
  const detail = field
    ? `${field}${hasValue ? ` = ${String(value)}` : ""}`
    : hasValue
      ? String(value)
      : "";
  if (base && detail) return `${base}（${detail}）`;
  if (base) return base;
  if (detail) return detail;
  try {
    return JSON.stringify(reason);
  } catch {
    return String(reason);
  }
}

function reasonIsMismatch(reason: unknown): boolean {
  if (!reason || typeof reason !== "object") return false;
  const obj = reason as SkillReason & Record<string, unknown>;
  if (
    obj.matched === false ||
    obj.eligible === false ||
    obj.ok === false ||
    obj.pass === false
  ) {
    return true;
  }
  const kind = String(obj.kind || obj.type || obj.status || "").toLowerCase();
  return ["mismatch", "fail", "failed", "conflict", "violation", "disqualified", "ineligible"].includes(
    kind,
  );
}

function reasonIsInsufficient(reason: unknown): boolean {
  if (!reason || typeof reason !== "object") return false;
  const obj = reason as SkillReason & Record<string, unknown>;
  const kind = String(obj.kind || obj.type || obj.status || "").toLowerCase();
  return obj.matched === null || ["insufficient", "unknown", "missing"].includes(kind);
}

const matchReasons = computed<unknown[]>(() =>
  Array.isArray(matchResult.value?.reasons) ? (matchResult.value!.reasons as unknown[]) : [],
);

function explicitMismatches(result: SkillRunResult | null): unknown[] | null {
  if (!result) return null;
  for (const key of ["mismatches", "violations", "conflicts", "non_matches"]) {
    const value = (result as Record<string, unknown>)[key];
    if (Array.isArray(value)) return value;
  }
  return null;
}

const matchedReasons = computed<unknown[]>(() => {
  const keepMatch = (r: unknown) => !reasonIsMismatch(r) && !reasonIsInsufficient(r);
  const explicit = explicitMismatches(matchResult.value);
  if (explicit && explicit.length) {
    return matchReasons.value.filter(keepMatch);
  }
  const negative = matchReasons.value.filter(reasonIsMismatch);
  if (negative.length) {
    return matchReasons.value.filter(keepMatch);
  }
  // 硬条件不符时后端可能用 eligible=false 表示：理由不能当符合项，也不用高分覆盖。
  if (matchResult.value?.eligible === false) return [];
  return matchReasons.value.filter(keepMatch);
});

const mismatchedReasons = computed<unknown[]>(() => {
  const explicit = explicitMismatches(matchResult.value);
  if (explicit && explicit.length) return explicit;
  const negative = matchReasons.value.filter(reasonIsMismatch);
  if (negative.length) return negative;
  if (matchResult.value?.eligible === false) return matchReasons.value;
  return [];
});

const unknownReasons = computed<string[]>(() => {
  const out: string[] = [];
  const raw = matchResult.value?.unknown;
  if (raw) {
    const list = Array.isArray(raw) ? raw : [raw];
    for (const item of list) {
      const text = reasonText(item);
      if (text && !out.includes(text)) out.push(text);
    }
  }
  // 结构化理由里的「资料不足」也要进这一栏，不能落进符合项。
  for (const reason of matchReasons.value.filter(reasonIsInsufficient)) {
    const text = reasonText(reason);
    if (text && !out.includes(text)) out.push(text);
  }
  return out;
});

const matchErrorCode = computed(() => String(matchError.value?.code || ""));
const matchErrorStage = computed(() => String(matchError.value?.stage || ""));
const matchErrorPath = computed(() => String(matchError.value?.path || ""));
const matchErrorTrace = computed(() => String(matchError.value?.traceId || ""));
const matchErrorText = computed(() =>
  String(
    matchError.value?.error ||
      matchError.value?.message ||
      "匹配失败，请稍后重试或返回手动复核。",
  ),
);
const fixableFields = computed<string[]>(() => {
  const raw = matchError.value?.fields;
  if (!Array.isArray(raw)) return [];
  return raw.map((x) => String(x)).filter(Boolean);
});
const matchResumeNote = computed(() => {
  const goal = matchGoal.value;
  if (!goal) return "";
  return goal.resume_path
    ? ""
    : "目标未指定简历：仅按岗位条件判断，未比较经历。";
});

function locateField(field: string | undefined | null) {
  if (!field) return;
  const raw = String(field).replace(/^job\./, "");
  const map: Record<string, string> = {
    city: "location",
    location: "location",
    title: "title",
    salary: "salary",
    company: "company",
    degree: "requirement",
    experience: "requirement",
    industry: "industry",
    skills: "skills",
    welfare: "welfare",
    labels: "labels",
    job_labels: "labels",
    jd: "jd",
    description: "jd",
  };
  const key = map[raw] || raw;
  const root = document.querySelector('[data-testid="job-detail"]');
  const target =
    root?.querySelector(`[data-field="${key}"]`) ||
    root?.querySelector(`[data-evidence-field="${raw}"]`);
  (target as HTMLElement | null)?.scrollIntoView?.({
    block: "center",
    behavior: "smooth",
  });
}

function receiveDetail(key: string, payload: Record<string, unknown> | null) {
  if (!key || key !== jobKey.value) {
    discarded.value += 1;
    return false;
  }
  lateDetail.value = payload;
  return true;
}

// 换行 = 换一份瞬态：已复制提示、迟到详情、匹配依据都不沿用上一行
watch(jobKey, () => {
  copied.value = "";
  lateDetail.value = null;
  matchToken += 1;
  matchGoalsToken += 1;
  matchOpen.value = false;
  matchResult.value = null;
  matchError.value = null;
  matchNotice.value = "";
  matchRequesting.value = false;
  matchGoalsLoading.value = false;
  matchGoalsError.value = "";
});

watch(
  () => props.goals,
  () => {
    if (matchOpen.value) syncMatchGoalSelection();
  },
);

// ============================================================================
// YS-21：带入对话（只带当前这一条岗位；目标列表只读，不自动选首项）
// ============================================================================
const chatOpen = ref(false);
const chatGoals = ref<Goal[]>([]);
const chatGoalsNotice = ref("");
let chatGoalsToken = 0;

async function openChat() {
  if (!props.job) return;
  chatGoalsNotice.value = "";
  if (props.goals && props.goals.length) {
    chatGoals.value = props.goals;
  } else if (!chatGoals.value.length) {
    const token = ++chatGoalsToken;
    try {
      const res = await api.getGoals();
      if (token !== chatGoalsToken) return;
      chatGoals.value = (res && res.ok !== false && res.goals) || [];
      if (!chatGoals.value.length) chatGoalsNotice.value = "还没有目标：先在操作页保存一个目标再讨论";
    } catch {
      if (token !== chatGoalsToken) return;
      chatGoalsNotice.value = "目标列表读取失败：可以先选目标后重试，手动页不受影响";
    }
  }
  if (chatGoals.value.length) chatOpen.value = true;
}

function closeChat() {
  chatOpen.value = false;
}

function onGoalSaved(goal: Goal) {
  const idx = chatGoals.value.findIndex((g) => g.id === goal.id);
  if (idx >= 0) chatGoals.value = chatGoals.value.map((g, i) => (i === idx ? goal : g));
  emit("goal-saved", goal);
}

defineExpose({
  jobKey,
  receiveDetail,
  discarded,
  copied,
  originalUrl,
  openMatch,
  runMatch,
  cancelMatch,
  closeMatch,
  matchOpen,
  matchResult,
  matchError,
  matchDiscarded,
  matchJobId,
  chatOpen,
  chatGoals,
  chatGoalsNotice,
  openChat,
  closeChat,
  onGoalSaved,
});
</script>

<template>
  <div v-if="job" :class="rootClass" @click.self="mode === 'drawer' && emit('close')">
    <div
      data-testid="job-detail"
      :data-job-key="jobKey"
      :class="panelClass"
      class="overflow-y-auto"
    >
      <!-- 头部：岗位名 / 薪资 / 关闭 -->
      <div class="flex items-start justify-between gap-3 px-4 py-3 border-b border-bg-border">
        <div class="min-w-0">
          <h3 class="text-base font-semibold text-fg break-words" data-field="title">
            {{ title || MISSING }}
          </h3>
          <p class="text-fg mt-0.5 text-sm font-medium" data-field="salary">
            {{ salary || MISSING }}
          </p>
        </div>
        <button
          v-if="mode === 'drawer'"
          class="btn-ghost !p-2 shrink-0"
          aria-label="关闭详情"
          title="关闭详情"
          @click="emit('close')"
        >✕</button>
      </div>

      <!-- 刷新后这条已不在列表：快照还是真的，但别说成在列表里 -->
      <p
        v-if="stale"
        role="status"
        data-testid="job-detail-stale"
        class="mx-4 mt-3 rounded-xl border border-bg-border bg-bg-raised px-3 py-2 text-xs text-fg-muted"
      >
        这条岗位已不在当前列表（本地快照仍是采集时的那份，未重新读取）
      </p>

      <!-- 字段表：缺什么就写「本地快照没有这一项」 -->
      <dl class="px-4 py-3 grid grid-cols-[4.5rem_1fr] gap-y-2 gap-x-3 text-sm">
        <dt class="text-fg-subtle">来源</dt>
        <dd class="text-fg-muted" data-field="source">{{ source || MISSING }}</dd>

        <dt class="text-fg-subtle">采集时间</dt>
        <dd class="text-fg-muted" data-field="snapshot_at">{{ collectedAt || MISSING }}</dd>

        <dt class="text-fg-subtle">公司</dt>
        <dd class="text-fg-muted" data-field="company">
          {{ company || MISSING }}
          <span v-if="companyExtra" class="text-fg-subtle">（{{ companyExtra }}）</span>
        </dd>

        <dt class="text-fg-subtle">城市</dt>
        <dd class="text-fg-muted" data-field="location">
          {{ location || MISSING }}
          <span v-if="address" class="text-fg-subtle"> · {{ address }}</span>
        </dd>

        <dt class="text-fg-subtle">要求</dt>
        <dd class="text-fg-muted" data-field="requirement">
          {{ experience || MISSING }} / {{ degree || MISSING }}
        </dd>

        <dt class="text-fg-subtle">行业</dt>
        <dd class="text-fg-muted" data-field="industry">{{ industry || MISSING }}</dd>

        <dt class="text-fg-subtle">招聘者</dt>
        <dd class="text-fg-muted" data-field="boss">{{ boss || MISSING }}</dd>

        <dt class="text-fg-subtle">匹配依据</dt>
        <dd class="text-fg-muted" data-field="match">{{ matchText }}</dd>

        <dt class="text-fg-subtle">投递状态</dt>
        <dd class="text-fg-muted" data-field="delivered">{{ delivered || MISSING }}</dd>

        <dt class="text-fg-subtle">技能</dt>
        <dd data-field="skills">
          <span v-if="!skills.length" class="text-fg-muted">{{ MISSING }}</span>
          <span v-else class="flex flex-wrap gap-1">
            <GlassTag v-for="s in skills" :key="'sk-' + s" variant="brand">{{ s }}</GlassTag>
          </span>
        </dd>

        <dt class="text-fg-subtle">福利</dt>
        <dd data-field="welfare">
          <span v-if="!welfare.length" class="text-fg-muted">{{ MISSING }}</span>
          <span v-else class="flex flex-wrap gap-1">
            <GlassTag v-for="s in welfare" :key="'wf-' + s" variant="success">{{ s }}</GlassTag>
          </span>
        </dd>

        <dt class="text-fg-subtle">标签</dt>
        <dd data-field="labels">
          <span v-if="!labels.length" class="text-fg-muted">{{ MISSING }}</span>
          <span v-else class="flex flex-wrap gap-1">
            <GlassTag v-for="s in labels" :key="'tg-' + s">{{ s }}</GlassTag>
          </span>
        </dd>
      </dl>

      <!-- 匹配依据（YS-18）：点开才请求，只读，不改评估 / 不发起沟通 -->
      <div
        class="px-4 py-3 border-t border-bg-border"
        data-testid="match-evidence"
      >
        <div class="flex items-center gap-2 flex-wrap">
          <h4 class="text-sm font-semibold text-fg">查看匹配依据</h4>
          <span class="text-[11px] text-fg-subtle">
            只读：不改评估，不发起沟通或申请
          </span>
          <span class="flex-1" />
          <button
            v-if="!matchOpen"
            class="btn-ghost !py-1.5 text-xs"
            data-testid="match-open"
            @click="openMatch"
          >查看匹配依据</button>
          <button
            v-else
            class="btn-ghost !py-1.5 text-xs"
            data-testid="match-close"
            @click="closeMatch"
          >收起</button>
        </div>

        <template v-if="matchOpen">
          <p
            v-if="matchGoalsLoading"
            class="mt-2 text-xs text-fg-subtle"
            data-testid="match-goals-loading"
          >
            读取可核对的目标中…
          </p>
          <p
            v-else-if="matchGoalsError"
            class="mt-2 text-xs text-rose-500"
            role="alert"
            data-testid="match-goals-error"
          >
            {{ matchGoalsError }}
          </p>

          <template v-else>
            <div class="mt-2 flex items-center gap-2 flex-wrap">
              <label class="text-xs text-fg-muted">
                核对目标
                <select
                  v-model="matchGoalId"
                  class="goal-field"
                  aria-label="核对目标"
                  data-testid="match-goal-select"
                  :disabled="matchRequesting"
                >
                  <option v-for="g in matchGoalList" :key="g.id" :value="g.id">
                    {{ matchGoalTitle(g) }}（v{{ g.version }}）
                  </option>
                </select>
              </label>
              <button
                class="btn-ghost !py-1.5 text-xs"
                data-testid="match-run"
                :disabled="matchRequesting || !matchGoal"
                @click="runMatch"
              >
                {{ matchRequesting ? "核对中…" : "开始核对" }}
              </button>
              <button
                v-if="matchRequesting"
                class="btn-ghost !py-1.5 text-xs"
                data-testid="match-cancel"
                @click="cancelMatch"
              >取消</button>
            </div>

            <p
              v-if="matchResumeNote"
              class="mt-1.5 text-[11px] text-amber-600"
              data-testid="match-resume-note"
            >
              {{ matchResumeNote }}
            </p>

            <p
              v-if="matchRequesting"
              class="mt-2 text-xs text-fg-muted"
              role="status"
              data-testid="match-pending"
            >
              正在核对「{{ title || MISSING }}」×「{{ matchGoalTitle(matchGoal) }}」…
            </p>
            <p
              v-if="matchNotice"
              class="mt-2 text-xs text-fg-subtle"
              role="status"
              data-testid="match-notice"
            >
              {{ matchNotice }}
            </p>

            <div
              v-if="matchError"
              class="mt-2 rounded-xl border border-rose-500/40 bg-bg-raised/50 p-3 text-xs"
              role="alert"
              data-testid="match-error"
            >
              <p class="text-rose-500 font-medium">匹配失败：{{ matchErrorText }}</p>
              <p v-if="matchErrorCode" class="mt-1 text-fg-muted" data-testid="match-error-code">
                错误码：{{ matchErrorCode }}
              </p>
              <p v-if="matchErrorStage" class="mt-1 text-fg-muted" data-testid="match-error-stage">
                出错环节：{{ matchErrorStage }}
              </p>
              <p v-if="matchErrorPath" class="mt-1 text-fg-muted" data-testid="match-error-path">
                位置：{{ matchErrorPath }}
              </p>
              <p v-if="matchErrorTrace" class="mt-1 text-fg-subtle" data-testid="match-error-trace">
                追踪号：{{ matchErrorTrace }}
              </p>
              <p
                v-if="fixableFields.length"
                class="mt-1 text-fg-muted"
                data-testid="match-error-fields"
              >
                可修正字段：{{ fixableFields.join("、") }}
              </p>
              <div class="mt-2 flex flex-wrap gap-2">
                <button
                  class="btn-ghost !py-1 text-xs"
                  data-testid="match-retry"
                  :disabled="matchRequesting"
                  @click="runMatch"
                >重试</button>
                <button
                  class="btn-ghost !py-1 text-xs"
                  data-testid="match-manual"
                  @click="emit('close')"
                >返回手动复核</button>
              </div>
            </div>

            <div
              v-else-if="matchResult && matchIncomplete"
              class="mt-2 rounded-xl border border-amber-500/40 bg-bg-raised/50 p-3 text-xs"
              role="alert"
              data-testid="match-incomplete"
            >
              <p class="text-amber-600 font-medium">
                匹配结果不完整（缺少分数或依据），不展示半成品分数。
              </p>
              <button
                class="mt-2 btn-ghost !py-1 text-xs"
                data-testid="match-retry"
                :disabled="matchRequesting"
                @click="runMatch"
              >重新核对</button>
            </div>

            <div
              v-else-if="matchResult"
              class="mt-3 flex flex-col gap-2"
              data-testid="match-result"
            >
              <div class="flex items-baseline gap-2 flex-wrap">
                <span class="text-sm font-semibold text-fg" data-testid="match-score">
                  {{ skillScore }} 分
                </span>
                <span
                  v-if="mismatchedReasons.length"
                  class="text-[11px] text-amber-600"
                  data-testid="match-mismatch-warning"
                >
                  存在不符合项：硬条件差异见下方，不能用分数覆盖。
                </span>
              </div>

              <div class="grid gap-2 md:grid-cols-3">
                <section
                  class="rounded-xl border border-border bg-bg-raised/40 p-2.5 flex flex-col gap-1"
                  data-testid="match-col-match"
                >
                  <h5 class="text-xs font-semibold text-fg-muted">符合项</h5>
                  <p v-if="!matchedReasons.length" class="text-[11px] text-fg-subtle">暂无符合项</p>
                  <ul v-else class="text-[11px] text-fg-muted grid gap-1 list-disc pl-3">
                    <li
                      v-for="(r, idx) in matchedReasons"
                      :key="`match-${idx}`"
                      :data-evidence-field="(r as any)?.evidence?.field || (r as any)?.field || ''"
                      @click="locateField((r as any)?.evidence?.field || (r as any)?.field)"
                    >
                      {{ reasonText(r) }}
                    </li>
                  </ul>
                </section>

                <section
                  class="rounded-xl border border-border bg-bg-raised/40 p-2.5 flex flex-col gap-1"
                  data-testid="match-col-mismatch"
                >
                  <h5 class="text-xs font-semibold text-fg-muted">不符合项</h5>
                  <p v-if="!mismatchedReasons.length" class="text-[11px] text-fg-subtle">暂无不符合项</p>
                  <ul v-else class="text-[11px] text-fg-muted grid gap-1 list-disc pl-3">
                    <li
                      v-for="(r, idx) in mismatchedReasons"
                      :key="`mismatch-${idx}`"
                      :data-evidence-field="(r as any)?.evidence?.field || (r as any)?.field || ''"
                      @click="locateField((r as any)?.evidence?.field || (r as any)?.field)"
                    >
                      {{ reasonText(r) }}
                    </li>
                  </ul>
                </section>

                <section
                  class="rounded-xl border border-border bg-bg-raised/40 p-2.5 flex flex-col gap-1"
                  data-testid="match-col-unknown"
                >
                  <h5 class="text-xs font-semibold text-fg-muted">资料不足项</h5>
                  <p v-if="!unknownReasons.length" class="text-[11px] text-fg-subtle">暂无资料不足项</p>
                  <ul v-else class="text-[11px] text-fg-muted grid gap-1 list-disc pl-3">
                    <li v-for="(u, idx) in unknownReasons" :key="`unknown-${idx}`">
                      {{ u }}
                    </li>
                  </ul>
                </section>
              </div>
            </div>
          </template>
        </template>
      </div>

      <!-- 职责 -->
      <div class="px-4 pb-3">
        <h4 class="text-sm font-semibold text-fg mb-1.5">职位描述</h4>
        <pre
          v-if="jd"
          data-field="jd"
          class="text-xs text-fg-muted whitespace-pre-wrap font-sans leading-relaxed bg-bg-raised rounded-xl p-3 m-0"
        >{{ jd }}</pre>
        <p v-else class="text-xs text-fg-muted" data-field="jd">{{ MISSING }}</p>
      </div>

      <!-- 原文：有链接才给按钮；没有就说缺什么，并给复制岗位名这条退路 -->
      <div class="mt-auto px-4 py-3 border-t border-bg-border flex flex-wrap items-center gap-2">
        <a
          v-if="canOpen"
          data-testid="job-detail-original"
          class="btn-primary !py-1.5 text-xs"
          :href="originalUrl"
          :title="`打开原平台详情页（服务端已按平台白名单校验）：${originalUrl}`"
          target="_blank"
          rel="noopener noreferrer"
          @click.prevent="openOriginal"
        >查看原文</a>

        <template v-else>
          <span data-testid="job-detail-no-original" class="text-xs text-fg-muted">
            缺少原平台链接
            <template v-if="hasEncryptId">（只有岗位 ID，没有经过校验的公开地址）</template>
          </span>
          <button
            data-testid="job-detail-copy-title"
            class="btn-ghost !py-1.5 text-xs"
            :disabled="!title"
            @click="copyTitle"
          >复制岗位名</button>
          <span v-if="copied === 'ok'" role="status" class="text-xs text-fg-muted">已复制岗位名</span>
          <span v-else-if="copied === 'fail'" role="alert" class="text-xs text-fg-muted">
            复制失败，请手动选中岗位名
          </span>
        </template>

        <span class="text-[11px] text-fg-subtle ml-auto">
          查看原文只在服务端校验通过后出现；打开只跳转，不改投递状态
        </span>
      </div>

      <!-- YS-21：带入对话（只带当前岗位） -->
      <div class="px-4 py-3 border-t border-bg-border flex flex-wrap items-center gap-2">
        <button
          data-testid="job-detail-chat"
          class="btn-ghost !py-1.5 text-xs"
          :disabled="!jobKey"
          :title="`带入对话（只带当前岗位${title ? '：' + title : ''}，不带其他岗位或简历）`"
          @click="openChat"
        >带入对话</button>
        <span class="text-[11px] text-fg-subtle">只带当前岗位；对话只提建议，确认前不写入</span>
        <span
          v-if="chatGoalsNotice"
          data-testid="job-detail-chat-notice"
          role="status"
          class="text-[11px] text-amber-600"
        >{{ chatGoalsNotice }}</span>
      </div>

      <ChatDrawer
        :open="chatOpen"
        :goals="chatGoals"
        :job="job"
        @close="closeChat"
        @saved="onGoalSaved"
      />
    </div>
  </div>
</template>

<style scoped>
.detail-scroll {
  overflow-y: auto;
}
.goal-field {
  margin-top: 4px;
  padding: 0.4rem 0.6rem;
  border-radius: var(--radius-md);
  border: 1px solid var(--glass-border);
  background: var(--glass-bg);
  color: var(--fg);
  font-size: 0.78rem;
}
</style>
