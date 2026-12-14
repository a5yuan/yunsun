<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { api } from "@/api";
import { useEngine } from "@/stores/engine";
import { GlassDialog } from "@/ui";
import GlassButton from "@/ui/components/button/GlassButton.vue";

const engine = useEngine();

const isLogin = computed(() => engine.pendingAction?.kind === "login");
const checking = ref(false);
const hint = ref("");
watch(() => engine.pendingAction, () => { hint.value = ""; });

async function continueLogin() {
  const task = engine.activeTask;
  const action = task?.pendingAction;
  if (!task || action?.kind !== "login" || checking.value) return;
  const current = () => engine.activeTask === task && task.pendingAction === action &&
    task.running && !task.stopping && !["done", "error", "stopped"].includes(task.state);
  if (!current()) return;
  checking.value = true;
  hint.value = "正在核对任务状态…";
  try {
    for (const afterAck of [false, true]) {
      const status = await api.getStatus(task.taskId);
      if (!current()) return;
      if (status.task_id && status.task_id !== task.taskId) throw new Error("任务不匹配");
      if (["done", "stopped", "error", "idle"].includes(status.state)) {
        task.pendingAction = null;
        task.running = false;
        return;
      }
      if (status.pending_action?.kind !== "login") {
        if (status.pending_action) throw new Error("待办已变更");
        task.pendingAction = null;
        if (status.state === "running") task.state = "running";
        return;
      }
      if (afterAck) {
        hint.value = "任务仍在等待。请在浏览器确认登录后再继续。";
        return;
      }
      if (!status.running || !(await api.ack("", task.taskId)).ok) throw new Error("未确认");
      if (!current()) return;
    }
  } catch {
    if (current()) hint.value = "未能确认任务状态，条件仍在。请重试。";
  } finally {
    checking.value = false;
  }
}

const meta = computed(() => {
  const kind = engine.pendingAction?.kind || "confirm";
  return (
    {
      captcha: { icon: "🛡️", title: "需要完成验证码", accent: "text-amber-400" },
      login: { icon: "🔑", title: "当前平台还没登录，采集正在等待", accent: "text-rose-400" },
      page_check: { icon: "🧭", title: "请确认页面状态", accent: "" },
      page_confirm: { icon: "🧭", title: "请确认页面状态", accent: "" },
      confirm: { icon: "❓", title: "需要确认", accent: "" },
    } as Record<string, { icon: string; title: string; accent: string }>
  )[kind];
});

const isPageCheck = computed(() => engine.pendingAction?.kind === "page_check");
const isPageConfirm = computed(() => engine.pendingAction?.kind === "page_confirm");
</script>

<template>
  <GlassDialog
    :model-value="!!engine.pendingAction"
    :icon="meta.icon"
    :title="meta.title"
    :accent="meta.accent"
    width="26rem"
  >
    <p class="text-sm text-fg-muted whitespace-pre-wrap leading-relaxed">
      {{ engine.pendingAction?.reason }}
    </p>
    <p class="mt-3 text-xs text-fg-subtle">
      请切换到浏览器窗口完成操作，处理好后点击下方按钮继续。
    </p>

    <p v-if="isLogin" role="status" class="mt-3 rounded-lg bg-[#edfbf5] p-3 text-sm text-[#174e40]">{{ hint || '条件已保留，请在浏览器中登录。' }}</p>
    <template #footer>
      <div class="flex gap-2 flex-wrap">
        <GlassButton v-if="isPageCheck" variant="ghost" size="sm" @click="engine.ack('manual_scroll', engine.activeTask?.taskId)">
          已手动滚动/翻页
        </GlassButton>
        <GlassButton v-if="isPageCheck || isPageConfirm" variant="ghost" size="sm" @click="engine.ack('wait', engine.activeTask?.taskId)">
          我要先手动操作
        </GlassButton>
        <GlassButton v-if="isLogin" variant="solid" size="sm" :disabled="checking" @click="continueLogin">已登录，继续</GlassButton>
        <GlassButton v-else variant="solid" size="sm" @click="engine.ack('', engine.activeTask?.taskId)">
          我已完成，继续
        </GlassButton>
      </div>
    </template>
  </GlassDialog>
</template>
