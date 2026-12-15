<!--
  上下文对话抽屉（YS-21 · ADR-0020 决策 08、16）。

  对话只做两件事：解释，以及**提出**目标变更建议。目标仍然只由 YS-10 的应用服务
  写库 —— 这里没有任何一条 SQL，也没有「绕过手动页字段校验」的口子。

  五条不许含糊的约束：

  1. **只带当前岗位**：请求体里的 `jobId` 只可能来自用户点「带入对话」的那一条。
     标签移除后下一次请求不带 `jobId`（不是传空串、也不是悄悄换一条）。
     没有岗位时照常能讨论目标，**不自动取列表首项**。
  2. **左已保存 / 右建议**：`before` 是服务端投影出来的已保存值，`patch` 是候选，
     两边分列展示。硬条件变更要明说「旧计划将停止」，不能只说「已更新」。
  3. **取消零请求**：取消只清内存草稿。后端没有 cancel 路由，这里也就不发请求。
  4. **确认只发一次**：点下去立刻锁按钮，`requestId` 生成一次并在重试时复用
     （后端按号幂等，换标识重试会变成第二次升版）。
  5. **过期 / 冲突保留编辑稿**：`PREVIEW_EXPIRED` / `PREVIEW_INVALID` /
     `PREVIEW_PATCH_MISMATCH` / `VERSION_CONFLICT` 都不是「重新输入」的理由，
     草稿原样留着，只给「重新校验」这条重试路径。

  成功之后只用 `confirm` 回的 `savedVersion` 就地同步（emits `saved`），
  **不再补一次 GET /api/goals** —— 补一次就可能把别人刚存的版本盖掉。
-->
<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { chatApi, type ChatPreviewResult, type Goal, type Job } from "@/api";

const props = withDefaults(
  defineProps<{
    open: boolean;
    /** 可讨论的目标；空列表 = 未选择目标，此时不允许发请求（也不自动取首项） */
    goals?: Goal[];
    /** 调用方显式指定的目标；空串表示让用户自己选 */
    goalId?: string;
    /** 「带入对话」的当前岗位；null = 没有岗位，只讨论目标 */
    job?: Job | null;
  }>(),
  { goals: () => [], goalId: "", job: null },
);

const emit = defineEmits<{
  (e: "close"): void;
  (e: "saved", goal: Goal): void;
}>();

// ============================================================================
// 状态机：edit → previewing → preview → confirming → saved | stale
// ============================================================================
type Phase = "edit" | "previewing" | "preview" | "confirming" | "saved" | "stale";

const phase = ref<Phase>("edit");
const message = ref("");
const targetGoalId = ref(props.goalId);
/** 岗位标签还在不在；移掉之后请求不带 jobId（工单「移除标签后下一次请求不含岗位」） */
const attached = ref(!!props.job);

const preview = ref<ChatPreviewResult | null>(null);
/** 逐字段文本草稿：键 = patch / before 里的字段名 */
const draft = ref<Record<string, string>>({});
const dirty = ref(false);

const requestId = ref("");
const savedVersion = ref<number | null>(null);
const errorText = ref("");
const errorCode = ref("");
/** 本次确认已经发出去过 = 按钮锁死（双击 / 断线重试都不再换标识） */
const locked = ref(false);

const STALE_CODES = [
  "PREVIEW_EXPIRED",
  "PREVIEW_INVALID",
  "PREVIEW_PATCH_MISMATCH",
  "PREVIEW_CONFLICT",
  "VERSION_CONFLICT",
];

let token = 0;
const discarded = ref(0);

const currentGoal = computed<Goal | null>(
  () => props.goals.find((g) => g.id === targetGoalId.value) || null,
);

const JOB_ID_KEYS = ["job_id", "id", "security_id", "encrypt_job_id"] as const;
const jobId = computed(() => {
  const j = props.job;
  if (!j) return "";
  for (const k of JOB_ID_KEYS) {
    const v = (j as Record<string, unknown>)[k];
    if (typeof v === "string" && v.trim()) return v.trim();
  }
  return "";
});
const jobTitle = computed(() =>
  props.job ? String((props.job as Record<string, unknown>).title || "当前岗位") : "",
);

/** 展示顺序固定下来，避免左右两列随模型返回的键顺序抖动 */
const FIELD_ORDER = ["city", "query", "platform", "work_mode", "hard_conditions", "title"];
const FIELD_LABELS: Record<string, string> = {
  city: "城市",
  query: "岗位关键词",
  platform: "平台",
  work_mode: "工作方式",
  hard_conditions: "硬条件",
  title: "目标名",
};
/** 后端 `hard_conditions` 里这几项变化 = 硬条件变更（要确认、旧计划停） */
const HARD_FIELDS = new Set(["city", "platform", "work_mode", "hard_conditions"]);
/** 不是用户能改的：留着只读，别给输入框 */
const READONLY = new Set(["id", "version", "status"]);

const fields = computed<string[]>(() => {
  const keys = new Set<string>([
    ...Object.keys(preview.value?.before || {}),
    ...Object.keys(preview.value?.patch || {}),
  ]);
  const known = FIELD_ORDER.filter((k) => keys.has(k));
  const rest = [...keys].filter((k) => !FIELD_ORDER.includes(k) && !READONLY.has(k)).sort();
  return [...known, ...rest];
});

const label = (key: string) => FIELD_LABELS[key] || key;

/** 硬条件提示：以后端为准（`hardChange` / `stopsActivePlans`），不自己猜。 */
const hardWarning = computed(() => {
  const p = preview.value;
  if (!p) return "";
  if (!p.hardChange && !p.stopsActivePlans) return "";
  const changed = fields.value.filter((k) => HARD_FIELDS.has(k) && dirtyOrDifferent(k));
  const names = changed.length ? changed.map(label).join("、") : "硬条件";
  return `硬条件变更（${names}）：旧计划将停止，确认后需要重新生成计划`;
});

function dirtyOrDifferent(key: string) {
  const before = preview.value?.before?.[key];
  return text(before) !== (draft.value[key] ?? "");
}

// ---- 值的文本化与回读 ------------------------------------------------------
function text(value: unknown): string {
  if (value === null || value === undefined) return "";
  if (Array.isArray(value)) return value.map((v) => String(v)).join("、");
  if (typeof value === "object") {
    try {
      return JSON.stringify(value);
    } catch {
      return String(value);
    }
  }
  return String(value);
}

/** 回读成 patch 值：类型跟着原值走（数组按顿号 / 逗号切、数字转数字、对象按 JSON）。 */
function parseValue(key: string, raw: string): unknown {
  const original = preview.value?.patch?.[key] ?? preview.value?.before?.[key];
  const s = raw.trim();
  if (Array.isArray(original)) {
    return s ? s.split(/[、,，]/).map((x) => x.trim()).filter(Boolean) : [];
  }
  if (typeof original === "number") {
    if (!s) return null;
    const n = Number(s);
    if (!Number.isFinite(n)) throw new Error(`${label(key)} 需要数字`);
    return n;
  }
  if (original !== null && typeof original === "object") {
    if (!s) return {};
    try {
      return JSON.parse(s);
    } catch {
      throw new Error(`${label(key)} 不是合法 JSON`);
    }
  }
  return raw;
}

function buildPatch(): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const key of fields.value) {
    if (READONLY.has(key) || !(key in draft.value)) continue;
    // 未修改的字段不塞进 patch：后端按「最终内容」算摘要，多塞一个键就变一次内容
    if (!dirtyOrDifferent(key)) continue;
    out[key] = parseValue(key, draft.value[key]);
  }
  return out;
}

// ---- 请求守卫：切目标 / 切岗位后迟到的回包整包丢掉 --------------------------
function reset() {
  token += 1;
  phase.value = "edit";
  preview.value = null;
  draft.value = {};
  dirty.value = false;
  requestId.value = "";
  savedVersion.value = null;
  errorText.value = "";
  errorCode.value = "";
  locked.value = false;
  message.value = "";
}

function fillDraft(p: ChatPreviewResult) {
  const next: Record<string, string> = {};
  for (const key of fields.value) next[key] = text(p.patch?.[key] ?? p.before?.[key] ?? "");
  draft.value = next;
}

// ============================================================================
// 预览：只有用户点「发出去」才请求（打开抽屉不请求）
// ============================================================================
async function send() {
  if (!currentGoal.value || !message.value.trim() || phase.value === "previewing") return;
  const goal = currentGoal.value;
  const gen = ++token;
  phase.value = "previewing";
  errorText.value = "";
  errorCode.value = "";
  const body: Parameters<typeof chatApi.preview>[0] = {
    goalId: goal.id,
    version: goal.version,
    message: message.value.trim(),
  };
  // 只带当前岗位；标签被移除或压根没有岗位时，这个键**不出现**
  if (attached.value && jobId.value) body.jobId = jobId.value;
  try {
    const res = await chatApi.preview(body);
    if (gen !== token) {
      discarded.value += 1;
      return;
    }
    if (!res || res.ok === false) {
      phase.value = "edit";
      errorCode.value = String(res?.code || "");
      errorText.value = String(res?.error || "预览失败，请重试或转手动编辑");
      return;
    }
    preview.value = res;
    fillDraft(res);
    phase.value = "preview";
  } catch (e) {
    if (gen !== token) {
      discarded.value += 1;
      return;
    }
    phase.value = "edit";
    errorCode.value = "REQUEST_FAILED";
    errorText.value = `预览失败：${e instanceof Error ? e.message : String(e)}`;
  }
}

/** 编辑后重新校验：服务端按 previewId + patch 重新签发，旧凭据立刻失效。 */
async function revalidate() {
  const goal = currentGoal.value;
  const p = preview.value;
  if (!goal || !p?.previewId) return;
  let patch: Record<string, unknown>;
  try {
    patch = buildPatch();
  } catch (e) {
    errorCode.value = "INVALID_PATCH";
    errorText.value = e instanceof Error ? e.message : String(e);
    return;
  }
  const gen = ++token;
  phase.value = "previewing";
  errorText.value = "";
  errorCode.value = "";
  try {
    const res = await chatApi.preview({
      goalId: goal.id,
      version: goal.version,
      ...(attached.value && jobId.value ? { jobId: jobId.value } : {}),
      previewId: p.previewId,
      patch,
    });
    if (gen !== token) {
      discarded.value += 1;
      return;
    }
    if (!res || res.ok === false) {
      phase.value = "preview";
      errorCode.value = String(res?.code || "");
      errorText.value = String(res?.error || "重新校验失败，编辑稿已保留");
      return;
    }
    preview.value = res;
    fillDraft(res);
    dirty.value = false;
    phase.value = "preview";
  } catch (e) {
    if (gen !== token) return;
    phase.value = "preview";
    errorCode.value = "REQUEST_FAILED";
    errorText.value = `重新校验失败，编辑稿已保留：${e instanceof Error ? e.message : String(e)}`;
  }
}

// ============================================================================
// 确认：只发一次，requestId 复用
// ============================================================================
function newRequestId(): string {
  const c = (globalThis as { crypto?: Crypto }).crypto;
  if (c && typeof c.randomUUID === "function") {
    return `chat-${c.randomUUID()}`;
  }
  return `chat-${Date.now()}-${Math.floor(Math.random() * 1e6)}`;
}

/** 合成同步后的目标：只用 patch + savedVersion，不补 GET。 */
function mergedGoal(goal: Goal, patch: Record<string, unknown>, version: number): Goal {
  const next = { ...goal, version } as Goal & Record<string, unknown>;
  for (const [k, v] of Object.entries(patch)) next[k] = v as never;
  return next;
}

async function confirm() {
  const goal = currentGoal.value;
  const p = preview.value;
  if (!goal || !p?.previewId) return;
  if (locked.value) return; // 双击 / 重复点击：一次确认只升一版
  const gen = token;
  let patch: Record<string, unknown>;
  try {
    patch = buildPatch();
  } catch (e) {
    errorCode.value = "INVALID_PATCH";
    errorText.value = e instanceof Error ? e.message : String(e);
    return;
  }
  locked.value = true;
  phase.value = "confirming";
  errorText.value = "";
  errorCode.value = "";
  // 标识只生成一次；重试沿用同一枚（换标识 = 第二次升版）
  if (!requestId.value) requestId.value = newRequestId();
  try {
    const res = await chatApi.confirm(goal.id, {
      previewId: p.previewId,
      requestId: requestId.value,
      goalId: goal.id,
      expectedVersion: goal.version,
      patch,
    });
    if (gen !== token) {
      discarded.value += 1;
      return;
    }
    if (res && res.ok && typeof res.savedVersion === "number") {
      savedVersion.value = res.savedVersion;
      phase.value = "saved";
      const savedGoal = mergedGoal(goal, { ...(p.patch || {}), ...patch }, res.savedVersion);
      emit("saved", savedGoal);
      // 页面是 v-show 常驻：首页/目标卡只在挂载时读过一次，确认后必须广播让它们重读。
      window.dispatchEvent(new CustomEvent("boss:goal-saved", { detail: savedGoal }));
      return;
    }
    locked.value = false;
    errorCode.value = String(res?.code || "INTERNAL");
    errorText.value = String(res?.error || "确认失败，编辑稿已保留");
    // 过期 / 冲突 / 摘要不一致：保留编辑稿，只给「重新校验」这条路
    phase.value = STALE_CODES.includes(errorCode.value) ? "stale" : "preview";
  } catch (e) {
    if (gen !== token) return;
    locked.value = false;
    phase.value = "stale";
    errorCode.value = "REQUEST_FAILED";
    errorText.value = `连接中断，编辑稿已保留：${e instanceof Error ? e.message : String(e)}`;
  }
}

/** 取消：零请求。后端没有 cancel 路由，取消就是丢掉内存草稿。 */
function cancel() {
  token += 1;
  preview.value = null;
  draft.value = {};
  dirty.value = false;
  requestId.value = "";
  locked.value = false;
  errorText.value = "";
  errorCode.value = "";
  phase.value = "edit";
  emit("close");
}

function removeJobTag() {
  attached.value = false;
  // 岗位换了上下文就作废：在途回包丢掉，草稿留着（用户还在改目标）
  token += 1;
  errorText.value = "已移除岗位标签：下一次请求不带岗位";
}

function onEdit() {
  dirty.value = true;
  if (phase.value === "stale") phase.value = "preview";
}

watch(
  () => props.job,
  (next) => {
    attached.value = !!next;
    token += 1;
    preview.value = null;
    phase.value = "edit";
    errorText.value = "";
    errorCode.value = "";
  },
);

watch(
  () => props.goalId,
  (next) => {
    if (next === targetGoalId.value) return;
    targetGoalId.value = next;
  },
);

// 切目标 = 换一份上下文：草稿、预览、在途请求全部作废
watch(targetGoalId, () => {
  reset();
});

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) {
      targetGoalId.value = props.goalId || targetGoalId.value;
      return;
    }
    reset();
  },
);
</script>

<template>
  <div
    v-if="open"
    class="fixed inset-0 z-50 flex justify-end bg-black/50"
    data-testid="chat-drawer"
    @click.self="cancel"
  >
    <aside
      class="flex h-full w-[460px] max-w-full flex-col border-l border-bg-border bg-bg-panel"
      aria-label="对话"
    >
      <header class="flex items-start justify-between gap-3 border-b border-bg-border px-4 py-3">
        <div class="min-w-0">
          <h3 class="text-sm font-semibold text-fg">对话 · 目标变更建议</h3>
          <p class="mt-0.5 text-[11px] text-fg-subtle">
            对话只提建议；目标仍由目标服务写入，确认前不改任何数据
          </p>
        </div>
        <button class="btn-ghost !p-2" aria-label="关闭对话" data-testid="chat-close" @click="cancel">
          ✕
        </button>
      </header>

      <!-- 当前目标 + 岗位标签 -->
      <div class="flex flex-col gap-2 border-b border-bg-border px-4 py-3">
        <label class="flex flex-col gap-1">
          <span class="text-[11px] text-fg-subtle">当前目标</span>
          <select
            v-model="targetGoalId"
            data-testid="chat-goal-select"
            class="goal-field"
            :disabled="phase === 'confirming'"
          >
            <option value="">（先选一个目标）</option>
            <option v-for="g in goals" :key="g.id" :value="g.id">
              {{ g.title || g.query || g.id }}（v{{ g.version }}）
            </option>
          </select>
        </label>

        <p v-if="!currentGoal" class="text-[11px] text-amber-600" data-testid="chat-no-goal">
          未选择目标：不会自动挑列表里的第一个，请先选一个再讨论
        </p>

        <div v-if="props.job" class="flex items-center gap-2">
          <span
            v-if="attached"
            data-testid="chat-job-tag"
            class="rounded-lg border border-brand/50 px-2 py-0.5 text-[11px] text-brand"
          >
            岗位：{{ jobTitle }}
            <button
              data-testid="chat-job-remove"
              class="ml-1 text-fg-subtle hover:text-fg"
              aria-label="移除岗位标签"
              @click="removeJobTag"
            >✕</button>
          </span>
          <span v-else data-testid="chat-job-detached" class="text-[11px] text-fg-subtle">
            已移除岗位：只讨论目标
          </span>
        </div>
        <p v-else data-testid="chat-no-job" class="text-[11px] text-fg-subtle">
          没有岗位上下文：只讨论目标
        </p>
      </div>

      <div class="flex-1 overflow-y-auto px-4 py-3 flex flex-col gap-3">
        <label class="flex flex-col gap-1">
          <span class="text-[11px] text-fg-subtle">说什么</span>
          <input
            v-model="message"
            data-testid="chat-input"
            class="goal-field"
            placeholder="例如 只看杭州"
            :disabled="phase === 'confirming'"
          />
        </label>
        <div class="flex items-center gap-2">
          <button
            data-testid="chat-send"
            class="btn-primary !py-1.5 text-xs"
            :disabled="!currentGoal || !message.trim() || phase === 'previewing' || phase === 'confirming'"
            @click="send"
          >
            {{ phase === "previewing" && !preview ? "生成建议中…" : "看看建议" }}
          </button>
          <span class="text-[11px] text-fg-subtle">
            数据去向：只发所选目标、所选岗位允许字段和这句原话，不发简历
          </span>
        </div>

        <p v-if="errorText" data-testid="chat-error" class="text-[11px] text-rose-500">
          {{ errorCode ? `[${errorCode}] ` : "" }}{{ errorText }}
        </p>

        <!-- 左右分列：左已保存 / 右建议（可编辑） -->
        <section v-if="preview" data-testid="chat-diff" class="flex flex-col gap-2">
          <p v-if="hardWarning" data-testid="chat-hard-warning" class="text-[11px] text-amber-600">
            {{ hardWarning }}
          </p>

          <div
            v-for="key in fields"
            :key="key"
            :data-field="key"
            :data-hard="HARD_FIELDS.has(key) ? '1' : '0'"
            class="grid grid-cols-[4.5rem_1fr] gap-x-2 gap-y-1 text-[11px]"
          >
            <span class="text-fg-subtle">{{ label(key) }}</span>
            <div class="grid grid-cols-2 gap-2">
              <span class="text-fg-muted" :data-testid="`chat-before-${key}`">
                已保存：{{ text(preview.before?.[key]) || "（空）" }}
              </span>
              <input
                v-if="!READONLY.has(key)"
                v-model="draft[key]"
                :data-testid="`chat-field-${key}`"
                :data-changed="dirtyOrDifferent(key) ? '1' : '0'"
                class="rounded-lg border border-bg-border bg-bg-raised px-2 py-1 text-fg outline-none focus:border-brand"
                @input="onEdit"
              />
              <span v-else class="text-fg-subtle">{{ text(preview.patch?.[key]) }}</span>
            </div>
          </div>

          <div class="flex flex-wrap items-center gap-2">
            <button
              data-testid="chat-revalidate"
              class="btn-ghost !py-1 text-xs"
              :disabled="phase === 'previewing' || phase === 'confirming' || !dirty"
              @click="revalidate"
            >重新校验修改</button>
            <span v-if="dirty" class="text-[11px] text-amber-600" data-testid="chat-dirty">
              改动还没校验：确认前先点「重新校验修改」
            </span>
          </div>

          <div class="mt-1 flex items-center gap-2 border-t border-bg-border pt-2">
            <button
              data-testid="chat-confirm"
              class="btn-primary !py-1.5 text-xs"
              :disabled="locked || phase === 'confirming' || phase === 'previewing'"
              @click="confirm"
            >{{ phase === "confirming" ? "提交中…" : "确认写入目标" }}</button>
            <button data-testid="chat-cancel" class="btn-ghost !py-1.5 text-xs" @click="cancel">
              取消
            </button>
            <span class="text-[11px] text-fg-subtle">取消只清草稿，不发请求、不写目标</span>
          </div>
        </section>

        <p
          v-if="errorText && STALE_CODES.includes(errorCode)"
          data-testid="chat-stale"
          class="text-[11px] text-amber-600"
        >
          预览凭据已失效或目标已被修改：编辑稿保留在下面，点「重新校验修改」重新签发后再确认
        </p>
        <div v-if="errorText && STALE_CODES.includes(errorCode)" class="flex gap-2">
          <button data-testid="chat-retry" class="btn-ghost !py-1 text-xs" @click="revalidate">
            重新校验修改
          </button>
        </div>

        <p v-if="phase === 'saved'" data-testid="chat-saved" class="text-[11px] text-emerald-500">
          已保存：目标版本 v{{ savedVersion }}（按确认回执同步，未额外读取）
        </p>
      </div>
    </aside>
  </div>
</template>

<style scoped>
.goal-field {
  width: 100%;
  padding: 0.4rem 0.6rem;
  border-radius: var(--radius-md);
  border: 1px solid var(--glass-border);
  background: var(--glass-bg);
  color: var(--fg);
  font-size: 0.78rem;
}
</style>
