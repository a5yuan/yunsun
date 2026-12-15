<!--
  AI 预算与用量（YS-16）。

  数据源是契约里的三条接口（`gatewayApi.get` / `save` / `usage`），组件不自己记账：
  - 供应商授权**默认不勾选**：只有后端明确返回 authorized=true 才显示为已授权，
    未授权项逐行标「不会调用」；
  - 三档额度（日 / 月 / 目标累计）以「元」输入，提交时换算成**微元整数**；
    0 表示禁止付费；
  - 保存中禁用；保存失败**保留输入**并给「重试」；
  - 用量表分列 已结算 / 已预留 / 剩余，超限差额只按已结算算，
    **不把预留算成已花**；
  - `reset_at` 固定按 UTC 展示并注明时区（不是本地时区）。
-->
<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import {
  gatewayApi,
  type AiGatewaySnapshot,
  type AiUsageBucket,
  type AiUsageSnapshot,
} from "@/api";

const emit = defineEmits<{ (e: "saved"): void }>();

const MICRO_PER_YUAN = 1_000_000;

interface ProviderDraft {
  id: string;
  label: string;
  authorized: boolean;
}

const loading = ref(false);
const loadError = ref("");
const saving = ref(false);
const saveError = ref("");
const saveNote = ref("");

const providers = ref<ProviderDraft[]>([]);
const dayInput = ref("0");
const monthInput = ref("0");
const goalInput = ref("0");

const usage = ref<AiUsageSnapshot | null>(null);
const usageError = ref("");

/** 微元 → 输入框里的「元」文本（去掉多余的小数 0，最多 6 位小数）。 */
function microToYuanInput(micro: number): string {
  const n = Number(micro);
  if (!Number.isFinite(n) || n <= 0) return "0";
  return String(Number((n / MICRO_PER_YUAN).toFixed(6)));
}

/** 输入框「元」文本 → 微元整数；非法 / 空 / 负数返回 null（不提交）。 */
function yuanInputToMicro(text: string): number | null {
  const s = String(text ?? "").trim();
  if (s === "" || !/^\d+(\.\d{1,6})?$/.test(s)) return null;
  const n = Number(s);
  if (!Number.isFinite(n) || n < 0) return null;
  return Math.round(n * MICRO_PER_YUAN);
}

/** 微元 → 展示文本：至少两位小数，不足两位补 0，微小金额不吞成 0.00。 */
function formatYuan(micro: number): string {
  const n = Number(micro) || 0;
  const yuan = n / MICRO_PER_YUAN;
  const fixed = yuan.toFixed(6).replace(/0+$/, "");
  const decimals = (fixed.split(".")[1] || "").length;
  return `¥${decimals < 2 ? yuan.toFixed(2) : fixed}`;
}

function utcTextFromSeconds(sec: number): string {
  if (!Number.isFinite(sec) || sec <= 0) return "";
  const d = new Date(sec * 1000);
  const pad = (n: number) => String(n).padStart(2, "0");
  return (
    `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ` +
    `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())} UTC`
  );
}

function applyGateway(gw: AiGatewaySnapshot | null | undefined) {
  if (!gw) return;
  // 默认不选：只有明确的 true 才算授权，缺字段 / 假值一律按未授权
  providers.value = (gw.providers || []).map((p) => ({
    id: p.id,
    label: p.label || p.id,
    authorized: p.authorized === true,
  }));
  const b = gw.budgets || { day: 0, month: 0, goal: 0 };
  dayInput.value = microToYuanInput(b.day);
  monthInput.value = microToYuanInput(b.month);
  goalInput.value = microToYuanInput(b.goal);
}

async function loadGateway() {
  loading.value = true;
  loadError.value = "";
  try {
    const reply = await gatewayApi.get();
    if (!reply || reply.ok === false) throw new Error("后端未返回网关配置");
    applyGateway(reply.gateway);
    saveError.value = "";
    saveNote.value = "";
  } catch (e) {
    loadError.value = `读取网关配置失败：${(e as Error)?.message || "未知错误"}`;
  } finally {
    loading.value = false;
  }
}

async function loadUsage() {
  usageError.value = "";
  try {
    const reply = await gatewayApi.usage();
    if (!reply || reply.ok === false) throw new Error("后端未返回用量");
    usage.value = reply.usage || null;
  } catch (e) {
    usage.value = null;
    usageError.value = `读取用量失败：${(e as Error)?.message || "未知错误"}`;
  }
}

async function reload() {
  await Promise.all([loadGateway(), loadUsage()]);
}

async function save() {
  if (saving.value) return;
  saveError.value = "";
  saveNote.value = "";
  const day = yuanInputToMicro(dayInput.value);
  const month = yuanInputToMicro(monthInput.value);
  const goal = yuanInputToMicro(goalInput.value);
  if (day === null || month === null || goal === null) {
    // 保存前校验三档额度；不合法不发请求、不丢输入
    saveError.value = "额度需为不小于 0 的数字（单位：元，最多 6 位小数）；0 表示禁止付费";
    return;
  }
  saving.value = true;
  try {
    const reply = await gatewayApi.save({
      providers: providers.value.map((p) => ({
        id: p.id,
        authorized: p.authorized === true,
      })),
      budgets: { day, month, goal },
    });
    if (!reply || reply.ok === false) throw new Error("后端拒绝保存");
    if (reply.gateway) applyGateway(reply.gateway);
    saveNote.value = "已保存";
    emit("saved");
  } catch (e) {
    // 失败保留用户输入，给「重试」
    saveError.value = `保存失败：${(e as Error)?.message || "未知错误"}`;
  } finally {
    saving.value = false;
  }
}

const usageRows = computed(() => {
  const u = usage.value;
  if (!u) return [];
  const defs: { key: "day" | "month" | "goal"; label: string }[] = [
    { key: "day", label: "日额度" },
    { key: "month", label: "月额度" },
    { key: "goal", label: "目标累计" },
  ];
  return defs.map((d) => {
    const b: AiUsageBucket = u[d.key] || { settled: 0, held: 0, limit: 0 };
    const limit = Number(b.limit) || 0;
    const settled = Number(b.settled) || 0;
    const held = Number(b.held) || 0;
    // 剩余可再用 = 上限 - 已结算 - 已预留（预留是占用，不是已花）
    const remaining = Math.max(0, limit - settled - held);
    // 超限差额只按已结算算：不把预留算成已花
    const shortfall = settled > limit ? settled - limit : 0;
    return {
      key: d.key,
      label: d.label,
      limit,
      settled,
      held,
      remaining,
      shortfall,
      settledText: formatYuan(settled),
      heldText: formatYuan(held),
      limitText: formatYuan(limit),
      remainingText: limit === 0 ? "禁止付费" : formatYuan(remaining),
      shortfallText: formatYuan(shortfall),
    };
  });
});

const resetAtText = computed(() => {
  const r = usage.value?.reset_at;
  if (typeof r === "number") return utcTextFromSeconds(r);
  if (r && typeof r === "object") {
    const parts: string[] = [];
    if (typeof r.day === "number") parts.push(`日额度 ${utcTextFromSeconds(r.day)}`);
    if (typeof r.month === "number") parts.push(`月额度 ${utcTextFromSeconds(r.month)}`);
    return parts.join(" · ");
  }
  return "";
});

onMounted(() => {
  void reload();
});

defineExpose({ reload, save });
</script>

<template>
  <div class="space-y-4 pt-4 border-t border-bg-border" data-testid="budget-panel">
    <div>
      <h3 class="text-sm font-semibold text-fg">AI 预算</h3>
      <p class="text-[11px] text-fg-subtle mt-1 leading-relaxed">
        只向已授权的供应商发请求。授权与三档额度一起保存，默认都不勾选。
      </p>
    </div>

    <p v-if="loadError" class="text-xs text-rose-500" role="alert" data-testid="budget-load-error">
      {{ loadError }}
    </p>
    <p v-else-if="loading" class="text-xs text-fg-subtle">读取中…</p>

    <!-- 供应商授权：默认不选；未授权逐行标「不会调用」 -->
    <div class="space-y-1.5">
      <label class="field-label">供应商授权</label>
      <p v-if="!providers.length" class="text-[11px] text-fg-subtle" data-testid="budget-no-providers">
        还没有配置供应商；未授权时不会产生任何模型调用。
      </p>
      <div
        v-for="p in providers"
        :key="p.id"
        class="flex items-center gap-2 text-xs"
        :data-testid="'budget-provider-' + p.id"
      >
        <label class="flex items-center gap-2 cursor-pointer">
          <input
            v-model="p.authorized"
            type="checkbox"
            class="accent-brand"
            :disabled="saving"
            :data-testid="'budget-provider-toggle-' + p.id"
          />
          <span class="text-fg">{{ p.label }}</span>
        </label>
        <span
          v-if="!p.authorized"
          class="text-[11px] text-fg-subtle"
          :data-testid="'budget-provider-off-' + p.id"
        >不会调用</span>
      </div>
    </div>

    <!-- 三档额度（元输入，提交时换算微元整数） -->
    <div class="space-y-1.5">
      <label class="field-label">额度上限（元）</label>
      <div class="grid grid-cols-3 gap-2">
        <label class="flex flex-col gap-1 text-[11px] text-fg-subtle">
          日额度
          <input
            v-model="dayInput"
            type="text"
            inputmode="decimal"
            class="input"
            :disabled="saving"
            data-testid="budget-day-input"
          />
        </label>
        <label class="flex flex-col gap-1 text-[11px] text-fg-subtle">
          月额度
          <input
            v-model="monthInput"
            type="text"
            inputmode="decimal"
            class="input"
            :disabled="saving"
            data-testid="budget-month-input"
          />
        </label>
        <label class="flex flex-col gap-1 text-[11px] text-fg-subtle">
          目标累计
          <input
            v-model="goalInput"
            type="text"
            inputmode="decimal"
            class="input"
            :disabled="saving"
            data-testid="budget-goal-input"
          />
        </label>
      </div>
      <p class="text-[11px] text-fg-subtle leading-relaxed">
        填 0 表示禁止付费。保存前会校验三档额度；日 / 月额度按 UTC 自然周期重置，
        目标累计额度不自动重置，可手动调整后继续原任务。
      </p>
    </div>

    <!-- 用量表：已结算 / 已预留 / 剩余 -->
    <div class="space-y-1.5">
      <label class="field-label">用量（按 UTC 换日换月）</label>
      <p v-if="usageError" class="text-xs text-rose-500" role="alert" data-testid="budget-usage-error">
        {{ usageError }}
      </p>
      <div v-else-if="!usage" class="text-[11px] text-fg-subtle">暂无用量数据</div>
      <div v-else class="overflow-x-auto">
        <table class="w-full text-xs" data-testid="budget-usage-table">
          <thead>
            <tr class="text-fg-subtle text-left">
              <th class="py-1 pr-2 font-normal">档位</th>
              <th class="py-1 pr-2 font-normal">已结算</th>
              <th class="py-1 pr-2 font-normal">已预留</th>
              <th class="py-1 pr-2 font-normal">剩余</th>
              <th class="py-1 font-normal">上限</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in usageRows" :key="row.key" :data-testid="'budget-usage-' + row.key">
              <td class="py-1 pr-2 text-fg">{{ row.label }}</td>
              <td class="py-1 pr-2" :data-testid="'budget-settled-' + row.key">{{ row.settledText }}</td>
              <td class="py-1 pr-2" :data-testid="'budget-held-' + row.key">{{ row.heldText }}</td>
              <td class="py-1 pr-2" :data-testid="'budget-remaining-' + row.key">{{ row.remainingText }}</td>
              <td class="py-1 text-fg-muted" :data-testid="'budget-limit-' + row.key">{{ row.limitText }}</td>
            </tr>
          </tbody>
        </table>
        <p
          v-for="row in usageRows.filter((r) => r.shortfall > 0)"
          :key="'over-' + row.key"
          class="text-xs text-rose-500 mt-1"
          :data-testid="'budget-over-' + row.key"
        >
          {{ row.label }}超限：还差 {{ row.shortfallText }}（只按已结算计，不含已预留）
        </p>
        <p class="text-[11px] text-fg-subtle mt-1" data-testid="budget-reset-note">
          <template v-if="resetAtText">下次重置：{{ resetAtText }}（按 UTC 换日换月，不是本地时区）。</template>
          <template v-else>按 UTC 换日换月，不是本地时区。</template>
          目标累计额度不自动重置。
        </p>
      </div>
    </div>

    <!-- 保存 / 重试 -->
    <div class="flex flex-wrap items-center gap-2">
      <button
        type="button"
        class="btn-primary !py-1.5 !px-4 text-xs"
        data-testid="budget-save"
        :disabled="saving || loading"
        @click="save"
      >
        {{ saving ? "保存中…" : "保存预算" }}
      </button>
      <button
        v-if="saveError"
        type="button"
        class="text-xs px-3 py-1.5 rounded-full border border-bg-border text-fg-muted hover:text-fg"
        data-testid="budget-retry"
        :disabled="saving"
        @click="save"
      >
        重试
      </button>
      <span v-if="saveError" class="text-xs text-rose-500" role="alert" data-testid="budget-save-error">
        {{ saveError }}
      </span>
      <span v-else-if="saveNote" class="text-[11px] text-fg-muted" data-testid="budget-save-note">
        {{ saveNote }}
      </span>
    </div>
  </div>
</template>
