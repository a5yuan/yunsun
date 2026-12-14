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
import type { Job } from "@/api";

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
  }>(),
  { mode: "drawer", platform: "", stale: false },
);

const emit = defineEmits<{
  (e: "close"): void;
  (e: "copy-title", title: string): void;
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

function receiveDetail(key: string, payload: Record<string, unknown> | null) {
  if (!key || key !== jobKey.value) {
    discarded.value += 1;
    return false;
  }
  lateDetail.value = payload;
  return true;
}

// 换行 = 换一份瞬态：已复制提示、迟到详情都不沿用上一行
watch(jobKey, () => {
  copied.value = "";
  lateDetail.value = null;
});

defineExpose({ jobKey, receiveDetail, discarded, copied, originalUrl });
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
          <h3 class="text-base font-semibold text-fg break-words">
            {{ title || MISSING }}
          </h3>
          <p class="text-fg mt-0.5 text-sm font-medium">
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
    </div>
  </div>
</template>

<style scoped>
.detail-scroll {
  overflow-y: auto;
}
</style>
