<!--
  退出进度（YS-14 · 需求 4）。

  只负责显示：`stopping` 时写「正在保存进度并停止运行」，启动与重复退出都禁用；
  收尾超时后改说「待核实」，给出待核实任务数与最后保存时间——**不标成功**。
  真正的停止流程在本地 Runtime（内核），这里不发任何请求。
-->
<script setup lang="ts">
import { computed } from "vue";
import type { RuntimeState } from "@/api";

const props = withDefaults(
  defineProps<{
    state: RuntimeState | null;
    /** 收尾等待超时（10 秒上限用完后由 CloseDialog 置 true） */
    timedOut?: boolean;
    /** 待核实任务数：超时时显示，缺省就明说不知道 */
    pendingVerify?: number | null;
  }>(),
  { timedOut: false, pendingVerify: null }
);

const emit = defineEmits<{
  /** 超时后手动再核对一次进度（不是「重试退出」） */
  (e: "recheck"): void;
}>();

const phase = computed(() => props.state?.phase || "stopping");
const done = computed(() => phase.value === "stopped" || phase.value === "interrupted");

const headline = computed(() => {
  if (props.timedOut) return "收尾超时，进度未确认";
  if (done.value) return "已停止运行";
  return "正在保存进度并停止运行";
});

const subline = computed(() => {
  if (props.timedOut) {
    return "已超过等待上限，不把这次退出当成成功：仍有任务待核实，下次启动会先核对再恢复。";
  }
  if (done.value) return "执行进程已结束，托盘入口已移除。";
  return "退出后计划暂停运行；已经发生的外部动作（发出的邮件、发出的消息）无法撤回。";
});

/** UTC 整数秒 → 本地时间文案；没有就明说没有。 */
const lastSaved = computed(() => {
  const ts = props.state?.last_saved_at;
  if (!ts) return "最后一处检查点没有回传时间";
  const d = new Date(ts * 1000);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
    `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
});

const pendingVerifyText = computed(() => {
  if (props.pendingVerify === null || props.pendingVerify === undefined) {
    return "待核实任务：数量未知";
  }
  return `待核实任务：${props.pendingVerify} 项`;
});

const inflight = computed(() => {
  const n = props.state?.inflight;
  return typeof n === "number" ? n : null;
});
</script>

<template>
  <div class="space-y-3" data-testid="exit-progress">
    <div class="flex items-center gap-2">
      <span
        class="inline-block w-2 h-2 rounded-full"
        :class="timedOut ? 'bg-rose-500' : done ? 'bg-emerald-500' : 'bg-amber-400 animate-pulse'"
        aria-hidden="true"
      />
      <span class="text-sm font-semibold text-fg" data-testid="exit-headline" role="status">
        {{ headline }}
      </span>
    </div>

    <p class="text-xs text-fg-muted leading-relaxed">{{ subline }}</p>

    <dl class="text-xs text-fg-muted space-y-1">
      <div class="flex gap-2">
        <dt class="text-fg-subtle w-20 shrink-0">运行编号</dt>
        <dd data-testid="exit-run-id">{{ state?.run_id || "未知" }}</dd>
      </div>
      <div class="flex gap-2">
        <dt class="text-fg-subtle w-20 shrink-0">阶段</dt>
        <dd data-testid="exit-phase">{{ phase }}</dd>
      </div>
      <div class="flex gap-2">
        <dt class="text-fg-subtle w-20 shrink-0">仍在执行</dt>
        <dd data-testid="exit-inflight">
          {{ inflight === null ? "数量未知" : inflight + " 步" }}
        </dd>
      </div>
      <div class="flex gap-2">
        <dt class="text-fg-subtle w-20 shrink-0">最后保存</dt>
        <dd data-testid="exit-last-saved">{{ lastSaved }}</dd>
      </div>
    </dl>

    <div
      v-if="timedOut"
      class="rounded-lg bg-rose-500/10 px-3 py-2 text-xs text-rose-500 space-y-1"
      data-testid="exit-timeout"
      role="alert"
    >
      <div>{{ pendingVerifyText }}</div>
      <div>最后保存时间：{{ lastSaved }}</div>
      <div>这次退出没有确认成功；再次启动会先核对这几项，不会自动执行。</div>
    </div>

    <p v-if="!timedOut && !done" class="text-[11px] text-fg-subtle">
      收尾期间「启动」和「再次退出」都不可用，等提示结果再看。
    </p>

    <div class="flex gap-2">
      <button
        type="button"
        class="btn-ghost !py-1.5 text-xs"
        data-testid="exit-start"
        disabled
        title="收尾中不能启动新的采集"
      >
        启动
      </button>
      <button
        type="button"
        class="btn-ghost !py-1.5 text-xs"
        data-testid="exit-quit-again"
        :disabled="!timedOut"
        :title="timedOut ? '再核对一次进度，不会重复触发退出' : '已在退出中，不能重复退出'"
        @click="emit('recheck')"
      >
        重新核对进度
      </button>
    </div>
  </div>
</template>
