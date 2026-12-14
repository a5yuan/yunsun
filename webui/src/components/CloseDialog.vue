<!--
  关窗三选（YS-14 · 需求 1/2/4）。

  第一次关窗时把「现在停下来会丢什么」摆清楚：正在执行几步、还有几项待确认，
  三个选择是「留在托盘」「彻底退出」「取消」。留在托盘要说明：已授权的计划仍可能运行。

  只做界面，不真关窗、不真调托盘——桌面外壳收到 `quit` 回执后自己走停止流程。
  数据：`GET /api/runtime/state`；动作：`POST /api/runtime/command`（旧 run_id → 409 STALE_RUN）。

  「记住我的选择」默认不勾：勾了并点确认才写 `close_behavior`；设置里能改回每次询问。
-->
<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { GlassCheckbox, GlassDialog } from "@/ui";
import { runtimeApi, type CloseBehavior, type RuntimeState } from "@/api";
import ExitProgress from "@/components/ExitProgress.vue";

const props = withDefaults(
  defineProps<{
    modelValue: boolean;
    /** 打开前由外壳读好的运行状态；读不到就如实说，不假装空闲 */
    state?: RuntimeState | null;
    /** 收尾等待上限，默认与后端一致：最多十秒 */
    timeoutMs?: number;
    /** 收尾轮询间隔 */
    pollMs?: number;
  }>(),
  { state: null, timeoutMs: 10000, pollMs: 400 }
);

const emit = defineEmits<{
  (e: "update:modelValue", v: boolean): void;
  /** 选择了「留在托盘」并且后端已接受 hide */
  (e: "stayed"): void;
  /** 停止流程走完（phase 到 stopped / interrupted） */
  (e: "quit-done", state: RuntimeState | null): void;
  /** 用户取消：页面与未提交输入都要原样保留，任务状态不变 */
  (e: "cancelled"): void;
  /** 运行编号过期：外壳需要重新读状态，界面不自己猜 */
  (e: "stale"): void;
}>();

const phase = ref<"ask" | "stopping">("ask");
const remember = ref(false);
const busy = ref(false);
const error = ref<{ code: string; detail: string; status?: number } | null>(null);
/** 记住选择写失败：本次动作照做，但要说明「下次还会问」 */
const rememberNote = ref("");
const progress = ref<RuntimeState | null>(null);
const timedOut = ref(false);

let pollTimer: ReturnType<typeof setTimeout> | null = null;
let deadline = 0;

const current = computed(() => progress.value || props.state || null);

const inflightText = computed(() => {
  const n = current.value?.inflight;
  return typeof n === "number" ? `${n} 步` : "数量未知（服务未回传）";
});

const pendingText = computed(() => {
  const n = current.value?.pending;
  return typeof n === "number" ? `${n} 项` : "数量未知（服务未回传）";
});

const pausedNote = computed(() =>
  current.value?.paused ? "当前是「全部暂停」状态：新动作本来就不会启动。" : ""
);

const trayUnavailable = computed(() => current.value?.tray_available === false);

function stopPolling() {
  if (pollTimer !== null) {
    clearTimeout(pollTimer);
    pollTimer = null;
  }
}

function reset() {
  stopPolling();
  phase.value = "ask";
  remember.value = false;
  busy.value = false;
  error.value = null;
  rememberNote.value = "";
  progress.value = null;
  timedOut.value = false;
  deadline = 0;
}

// 每次打开都是「第一次询问」：不继承上一次的勾选
watch(
  () => props.modelValue,
  (open) => {
    if (open) reset();
    else stopPolling();
  }
);

onBeforeUnmount(stopPolling);

async function poll() {
  const reply = await runtimeApi.state();
  if (reply && reply.ok === false) {
    error.value = { code: reply.code, detail: reply.detail, status: reply.status };
    // 读不到状态不等于退出失败：继续轮询到超时，超时按「待核实」呈现
  } else {
    progress.value = reply as RuntimeState;
    const done = reply.phase === "stopped" || reply.phase === "interrupted";
    if (done) {
      stopPolling();
      emit("quit-done", progress.value);
      return;
    }
  }
  if (Date.now() >= deadline) {
    stopPolling();
    timedOut.value = true;
    return;
  }
  pollTimer = setTimeout(() => void poll(), props.pollMs);
}

async function rememberChoice(behavior: CloseBehavior): Promise<boolean> {
  const reply = await runtimeApi.setCloseBehavior(behavior);
  if (reply && reply.ok === false) {
    rememberNote.value = `没能记住这次选择（${reply.code}）：${reply.detail}。` +
      "取消勾选「记住我的选择」可以仍然只做这一次。";
    return false;
  }
  rememberNote.value = "";
  return true;
}

async function choose(action: "tray" | "quit" | "cancel") {
  if (busy.value) return; // 重复点击只有一次请求
  error.value = null;

  if (action === "cancel") {
    stopPolling();
    emit("update:modelValue", false);
    emit("cancelled");
    return;
  }

  const state = current.value;
  if (!state || !state.run_id) {
    error.value = { code: "NO_STATE", detail: "还没读到运行状态，请稍后重试", status: 0 };
    return;
  }

  busy.value = true;
  try {
    // 只有勾了「记住我的选择」才写偏好；写不进去就不往下走，
    // 否则用户会以为已经记住、下次却又被问一次
    if (remember.value) {
      const remembered = await rememberChoice(action === "tray" ? "tray" : "quit");
      if (!remembered) return;
    }

    const reply = await runtimeApi.command({
      request_id: `close-${action}-${Date.now()}`,
      action: action === "tray" ? "hide" : "quit",
      run_id: state.run_id,
    });

    if (reply && reply.ok === false) {
      error.value = { code: reply.code, detail: reply.detail, status: reply.status };
      if (reply.code === "STALE_RUN") emit("stale");
      return; // 旧 run 不推进任何状态，等外壳刷新
    }

    if (action === "tray") {
      emit("update:modelValue", false);
      emit("stayed");
      return;
    }

    // 彻底退出：切到进度页，等内核把进度保存完
    progress.value = reply as RuntimeState;
    phase.value = "stopping";
    timedOut.value = false;
    deadline = Date.now() + props.timeoutMs;
    pollTimer = setTimeout(() => void poll(), props.pollMs);
  } finally {
    busy.value = false;
  }
}

function recheck() {
  timedOut.value = false;
  deadline = Date.now() + props.timeoutMs;
  stopPolling();
  pollTimer = setTimeout(() => void poll(), props.pollMs);
}

/** 点遮罩等于取消：不发请求，也不要把它当成「留在托盘」 */
function onBackdrop(v: boolean) {
  if (v) return;
  emit("update:modelValue", false);
  emit("cancelled");
}
</script>

<template>
  <GlassDialog
    :model-value="props.modelValue"
    :title="phase === 'ask' ? '关闭云隼？' : '正在退出'"
    icon="🧷"
    width="30rem"
    @update:model-value="onBackdrop"
  >
    <!-- 一、三选 -->
    <div v-if="phase === 'ask'" class="space-y-3" data-testid="close-dialog">
      <div class="text-xs text-fg-muted leading-relaxed">
        现在有
        <strong class="text-fg" data-testid="close-inflight">{{ inflightText }}</strong>
        正在执行，
        <strong class="text-fg" data-testid="close-pending">{{ pendingText }}</strong>
        待确认。
      </div>

      <div class="rounded-lg bg-bg-raised/70 px-3 py-2 text-[11px] text-fg-muted leading-relaxed">
        留在托盘后，<strong class="text-fg">已经授权的计划仍可能在后台继续运行</strong>，
        只有「彻底退出」才会暂停计划。已发出的邮件和消息无法撤回。
        <span v-if="pausedNote" class="block mt-1">{{ pausedNote }}</span>
        <span v-if="trayUnavailable" class="block mt-1 text-amber-500">
          这台机器没有可用托盘：留在托盘不可靠，建议直接彻底退出。
        </span>
      </div>

      <div class="flex items-center gap-2">
        <GlassCheckbox v-model="remember" data-testid="close-remember" />
        <span class="text-xs text-fg-muted cursor-pointer" @click="remember = !remember">
          记住我的选择（下次关窗不再询问）
        </span>
      </div>
      <p class="text-[11px] text-fg-subtle" data-testid="close-remember-hint">
        默认为每次询问。记住之后可以在「设置 → 窗口」改回每次询问。
      </p>
      <p v-if="rememberNote" class="text-[11px] text-amber-500" data-testid="close-remember-note">
        {{ rememberNote }}
      </p>

      <div
        v-if="error"
        class="rounded-lg bg-rose-500/10 px-3 py-2 text-xs text-rose-500 space-y-1"
        role="alert"
        data-testid="close-error"
      >
        <div>错误码 {{ error.code }}</div>
        <div v-if="error.detail">{{ error.detail }}</div>
        <div class="text-[11px]">
          {{ error.code === "STALE_RUN"
            ? "运行编号已经过期：状态已重新读取，请确认后再选一次。"
            : "这一次关窗没有生效，任务状态没有改变。" }}
        </div>
      </div>
    </div>

    <!-- 二、退出进度 -->
    <ExitProgress
      v-else
      :state="progress"
      :timed-out="timedOut"
      :pending-verify="progress && typeof progress.pending === 'number' ? progress.pending : null"
      @recheck="recheck"
    />

    <p v-if="phase === 'stopping' && error" class="mt-2 text-xs text-rose-500" role="alert" data-testid="close-progress-error">
      读进度失败（{{ error.code }}）：{{ error.detail }}
    </p>

    <template #footer>
      <div v-if="phase === 'ask'" class="flex gap-2 flex-wrap">
        <button
          type="button"
          class="btn-ghost !py-1.5 !px-4 text-xs"
          data-testid="close-stay"
          :disabled="busy"
          @click="choose('tray')"
        >
          留在托盘
        </button>
        <button
          type="button"
          class="btn-ghost !py-1.5 !px-4 text-xs"
          data-testid="close-quit"
          :disabled="busy"
          @click="choose('quit')"
        >
          彻底退出
        </button>
        <button
          type="button"
          class="btn-ghost !py-1.5 !px-4 text-xs"
          data-testid="close-cancel"
          :disabled="busy"
          @click="choose('cancel')"
        >
          取消
        </button>
      </div>
      <div v-else class="flex gap-2">
        <button
          type="button"
          class="btn-ghost !py-1.5 !px-4 text-xs"
          data-testid="close-quit-again"
          disabled
          title="已在退出中，不能重复退出"
        >
          彻底退出
        </button>
      </div>
    </template>
  </GlassDialog>
</template>
