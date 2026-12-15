<script setup lang="ts">
/**
 * 操作页（ADR-0018）：运行配置 + 开始助手 + 实时日志，三合一。
 *
 * 配置 → 启动 → 看日志是一条连续动作，所以不拆页。左侧配置面板可拖拽调宽、
 * 可折叠；右侧上方是运行控制条，下方是实时日志。
 */
import { useNav } from "@/composables/useNav";
import { onBeforeUnmount, ref, watch } from "vue";
import ConfigPanel from "@/components/ConfigPanel.vue";
import CollapsedConfigPanel from "@/components/CollapsedConfigPanel.vue";
import ControlBar from "@/components/ControlBar.vue";
import GoalCard from "@/components/GoalCard.vue";
import StrategyPanel from "@/components/StrategyPanel.vue";
import PlanCard from "@/components/PlanCard.vue";
import PreferencesPanel from "@/components/PreferencesPanel.vue";
import LogConsole from "@/components/LogConsole.vue";

const views = { manual: "手动操作", goal: "求职目标" };
const view = ref<keyof typeof views>("manual");
const configCollapsed = ref(false);
const { activePage } = useNav();

function showManual() {
  view.value = "manual";
  configCollapsed.value = false;
}

watch(activePage, (page, previous) => {
  if (page === "operation" && previous === "jobs") showManual();
});

// 默认比例由 CSS 在可见时计算，隐藏挂载不会把 0px 记成面板宽度。
const split = ref<HTMLElement | null>(null);
const leftPanelWidth = ref<number>();

let isDragging = false;
let dragStartX = 0;
let dragStartWidth = 0;

const onDragStart = (e: MouseEvent) => {
  const width = split.value?.offsetWidth;
  if (!width) return;
  isDragging = true;
  dragStartX = e.clientX;
  dragStartWidth = configPanel.value?.offsetWidth ?? 0;
  document.addEventListener("mousemove", onDragMove);
  document.addEventListener("mouseup", onDragEnd);
};

const onDragMove = (e: MouseEvent) => {
  const width = split.value?.clientWidth;
  if (!isDragging || !width) return;
  const ratio = (dragStartWidth + e.clientX - dragStartX) / width;
  leftPanelWidth.value = Math.max(10, Math.min(50, ratio * 100));
};

const onDragEnd = () => {
  isDragging = false;
  document.removeEventListener("mousemove", onDragMove);
  document.removeEventListener("mouseup", onDragEnd);
};

const configPanel = ref<HTMLElement | null>(null);
onBeforeUnmount(onDragEnd);
</script>

<template>
  <div class="flex h-full w-full flex-col min-h-0 overflow-hidden p-3 gap-2">
    <div class="flex shrink-0 items-center justify-between gap-2">
      <div role="group" aria-label="操作视图" class="flex rounded-lg bg-bg-raised p-1 gap-1">
        <button
          v-for="(label, key) in views"
          :key="key"
          type="button"
          :aria-pressed="view === key"
          class="rounded-md px-3 py-1 text-sm font-medium focus-visible:ring-2 focus-visible:ring-brand"
          :class="view === key ? 'bg-[#E5F7EF] text-[#26332F] dark:bg-[#23463C] dark:text-[#E5F7EF]' : 'text-fg-muted hover:text-fg'"
          @click="key === 'manual' ? showManual() : (view = key)"
        >
          {{ label }}
        </button>
      </div>
      <button
        v-if="view === 'goal'"
        type="button"
        class="rounded-md px-3 py-2 text-sm text-brand hover:bg-brand/10 focus-visible:ring-2 focus-visible:ring-brand"
        @click="showManual"
      >
        ← 返回手动操作
      </button>
    </div>

    <!-- 保持挂载：目标事件、编辑草稿和运行日志不随视图切换重置。 -->
    <section
      v-show="view === 'goal'"
      aria-label="求职目标"
      class="min-h-0 flex-1 overflow-y-auto overscroll-contain space-y-3 pb-2"
    >
      <GoalCard />
      <StrategyPanel />
      <PlanCard />
      <PreferencesPanel />
    </section>

    <div v-show="view === 'manual'" id="op-split-container" ref="split" class="flex flex-1 w-full gap-2 min-h-0">
      <!-- 左侧配置面板 -->
      <div
        ref="configPanel"
        :style="{ flexBasis: configCollapsed ? '4%' : leftPanelWidth ? leftPanelWidth + '%' : undefined }"
        class="flex flex-col shrink-0 basis-[38%] lg:basis-[32%] xl:basis-[28%] overflow-hidden min-h-0"
      >
        <ConfigPanel v-show="!configCollapsed" class="h-full" @collapse="configCollapsed = true" />
        <CollapsedConfigPanel v-show="configCollapsed" class="h-full" @expand="showManual" />
      </div>

      <!-- 拖拽手柄 -->
      <div
        v-if="!configCollapsed"
        class="group relative flex w-2 items-center justify-center hover:bg-brand/10 transition-colors cursor-col-resize shrink-0"
        @mousedown.prevent="onDragStart"
      >
        <div class="flex h-10 w-1 rounded-full bg-border group-hover:bg-brand/50 transition-colors" />
      </div>

      <!-- 右侧：运行控制条 + 实时日志 -->
      <div class="flex flex-1 flex-col overflow-hidden min-w-0 min-h-0 gap-2">
        <ControlBar />
        <div class="flex-1 min-h-0 flex flex-col">
          <LogConsole />
        </div>
      </div>
    </div>
  </div>
</template>
