<script setup lang="ts">
import { computed, ref, onMounted, onBeforeUnmount } from "vue";
import { useEngine } from "@/stores/engine";
import { useTheme } from "@/ui/theme";
import { api, runtimeApi, type AiConfig, type RuntimeState } from "@/api";
import { useNav } from "@/composables/useNav";
import NavRail from "@/components/NavRail.vue";
import HomePage from "@/pages/HomePage.vue";
import OperationPage from "@/pages/OperationPage.vue";
import JobsPage from "@/pages/JobsPage.vue";
import WorkbenchPage from "@/pages/WorkbenchPage.vue";
import ReviewPage from "@/pages/ReviewPage.vue";
import StatsPage from "@/pages/StatsPage.vue";
import SettingsPage from "@/pages/SettingsPage.vue";
import TaskTabs from "@/components/TaskTabs.vue";
import ActionDialog from "@/components/ActionDialog.vue";
import OnboardingTour from "@/components/OnboardingTour.vue";
import SettingsDialog from "@/components/SettingsDialog.vue";
import FirstRunWizard from "@/components/FirstRunWizard.vue";
import AiConfigBar from "@/components/AiConfigBar.vue";
import ConfigErrorBar from "@/components/ConfigErrorBar.vue";
import ConnectionIndicator from "@/components/ConnectionIndicator.vue";
import RiskNotice from "@/components/RiskNotice.vue";
import UpdateNotice from "@/components/UpdateNotice.vue";
import CloseDialog from "@/components/CloseDialog.vue";
import yunsunIcon from "@/assets/yunsun-icon.png";

const engine = useEngine();
const { activePage, setPage } = useNav();

// 标题跟着平台变：切到小红书就不该还写着「BOSS 直聘助手」
const currentPlatformName = computed(() => {
  const p = engine.platforms.find((x) => x.name === engine.params.site);
  return p?.display_name || "";
});
const { mode, toggle } = useTheme();
const showTour = ref(false);
// 设置弹窗：首次向导 / AI 提示条的「去配置」仍走弹窗；导航里的「设置」是整页
const showSettings = ref(false);
const settingsTab = ref<"model" | "resume" | "prompt">("model");
const showWizard = ref(false);
const firstNotice = ref(false);
// 使用边界弹窗的开关：入口在左侧导航「设置」上方（ADR-0023）
const riskOpen = ref(false);

function openSettingsAt(tab: "model" | "resume" | "prompt" = "model") {
  settingsTab.value = tab;
  showSettings.value = true;
}

function beginWizard() {
  firstNotice.value = false;
  showWizard.value = true;
}

function onWizardDone() {
  localStorage.setItem("boss-helper:onboarding-completed", "true");
  showWizard.value = false;
  setPage("operation");
}

// 生效中的 AI 凭据来源。null = 还没读到（或后端是老版本没这个端点），此时不提示
const aiSource = ref<AiConfig["source"] | null>(null);
// 手动关掉提示条只当次有效：不写 localStorage，下次启动还想提醒
const aiNoticeDismissed = ref(false);

// config.yaml 解析失败：拿不到配置时后端会给原因，直接摆到界面上
const configErrorDismissed = ref(false);
const configError = computed(() =>
  configErrorDismissed.value ? null : engine.config?.config_error || null,
);

const showAiNotice = computed(
  () => aiSource.value === "none" && !aiNoticeDismissed.value
);

async function refreshAiSource() {
  try {
    aiSource.value = (await api.getAiConfig()).source;
  } catch {
    // 读不到就闭嘴：提示条不该因为一次网络抖动就跳出来
    aiSource.value = null;
  }
}

function onKeydown(e: KeyboardEvent) {
  if (e.key === "Escape" && showSettings.value) {
    e.stopPropagation();
    showSettings.value = false;
  }
}

/** 导览里「去岗位列表」这类跳转：把旧 tab 事件映射到新页面（ADR-0018） */
function onTourTab(t: "logs" | "results") {
  setPage(t === "results" ? "jobs" : "operation");
}

// ── 关窗与退出（YS-14）──────────────────────────────────────────
//
// 窗口关闭不再由外壳直接决定：外壳（run_gui.py）只把「关窗请求」转给界面，
// 界面弹三选，用户选完再把结果回给外壳。外壳目前仍走旧的「直接缩托盘」分支，
// 接线属于 YS-14 另外一片（已记入 `docs/tickets/YS-14.md`）。
//
// 桥接入口有两个（外壳二选一即可）：
//   1. `window.__bossRequestClose()`；
//   2. `window.dispatchEvent(new Event('boss:close-requested'))`。
const showCloseDialog = ref(false);
const runtimeState = ref<RuntimeState | null>(null);

async function refreshRuntimeState() {
  try {
    const reply = await runtimeApi.state();
    runtimeState.value = reply && reply.ok === false ? null : (reply as RuntimeState);
  } catch {
    // 读不到就如实当「未知」，弹窗会明说数量未知，不把未知当成 0
    runtimeState.value = null;
  }
}

async function requestClose() {
  await refreshRuntimeState();
  showCloseDialog.value = true;
}

function onStayedInTray() {
  showCloseDialog.value = false;
  void refreshRuntimeState();
}

function onQuitDone() {
  // 停止流程已走完，这时候才真的让外壳结束窗口
  const bridge = (window as any).pywebview?.api;
  if (typeof bridge?.quit_app === "function") void bridge.quit_app();
}

function onCloseCancelled() {
  showCloseDialog.value = false;
  // 取消不发任何请求：任务状态、页面和未提交输入都保持原样
  void refreshRuntimeState();
}

onMounted(async () => {
  await engine.loadConfig();
  await engine.loadPlatforms();
  engine.connectWs();
  void refreshAiSource();

  const completed = localStorage.getItem("boss-helper:onboarding-completed");
  if (completed !== "true" && !engine.params.onboarding_completed) {
    firstNotice.value = true;
  }
  window.addEventListener("keydown", onKeydown);
  // 外壳请关窗时先问人（YS-14）；不接这个入口时行为与以前一致
  window.addEventListener("boss:close-requested", onCloseRequested);
  (window as any).__bossRequestClose = requestClose;
});

function onCloseRequested() {
  void requestClose();
}

onBeforeUnmount(() => {
  window.removeEventListener("keydown", onKeydown);
  window.removeEventListener("boss:close-requested", onCloseRequested);
  delete (window as any).__bossRequestClose;
});
</script>

<template>
  <div class="h-screen flex flex-col">
    <header
      v-if="!engine.isFullscreen"
      class="flex items-center gap-2 px-3 sm:px-4 sm:gap-3 h-[var(--header-h)] border-b border-bg-border bg-bg-panel shrink-0"
    >
      <img
        :src="yunsunIcon"
        alt=""
        class="w-8 h-8 rounded-xl shrink-0 select-none"
        draggable="false"
      />
      <div class="flex items-baseline gap-2 min-w-0">
        <h1 class="text-base font-semibold text-fg leading-tight shrink-0">云隼</h1>
        <span v-if="currentPlatformName" class="text-xs text-fg-muted truncate">
          {{ currentPlatformName }}
        </span>
      </div>
      <div class="flex-1"></div>
      <button
        class="w-8 h-8 rounded-lg text-fg-muted hover:text-fg hover:bg-bg-raised transition-colors flex items-center justify-center shrink-0"
        title="使用引导"
        aria-label="使用引导"
        @click="showTour = true"
      >
        <svg
          xmlns="http://www.w3.org/2000/svg"
          width="15"
          height="15"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          stroke-width="2.5"
          stroke-linecap="round"
          stroke-linejoin="round"
          aria-hidden="true"
        >
          <circle cx="12" cy="12" r="10" />
          <path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3" />
          <line x1="12" y1="17" x2="12.01" y2="17" />
        </svg>
      </button>
      <button
        class="flex items-center gap-1.5 text-xs px-2 h-8 rounded-lg text-fg-muted hover:text-fg hover:bg-bg-raised transition-colors shrink-0"
        :aria-label="mode === 'light' ? '切换到深色' : '切换到浅色'"
        :title="mode === 'light' ? '切换到深色' : '切换到浅色'"
        @click="toggle"
      >
        <svg
          v-if="mode === 'light'"
          xmlns="http://www.w3.org/2000/svg"
          width="13"
          height="13"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          stroke-width="2"
          stroke-linecap="round"
          stroke-linejoin="round"
          aria-hidden="true"
        >
          <path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z" />
        </svg>
        <svg
          v-else
          xmlns="http://www.w3.org/2000/svg"
          width="13"
          height="13"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          stroke-width="2"
          stroke-linecap="round"
          stroke-linejoin="round"
          aria-hidden="true"
        >
          <circle cx="12" cy="12" r="4.5" />
          <path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4" />
        </svg>
        <span class="hidden sm:inline">{{ mode === "light" ? "深色" : "浅色" }}</span>
      </button>
      <!-- 连接状态：状态位，不可点 -->
      <ConnectionIndicator />
    </header>

    <!-- 风险告知：入口在左侧导航「设置」上方；首次运行强制弹一次（ADR-0023） -->
    <RiskNotice
      v-if="firstNotice || !engine.isFullscreen"
      :first="firstNotice"
      :open="riskOpen"
      @update:open="riskOpen = $event"
      @accepted="beginWizard"
    />

    <!-- config.yaml 读不出来时会静默用默认值，必须让人知道 -->
    <ConfigErrorBar
      v-if="configError && !engine.isFullscreen"
      :error="configError"
      @dismiss="configErrorDismissed = true"
    />

    <!-- 未配置 AI（三层都没有）：采集照跑，但要让人知道这次没有筛选 -->
    <AiConfigBar
      v-if="showAiNotice && !engine.isFullscreen"
      @open-settings="openSettingsAt('model')"
      @dismiss="aiNoticeDismissed = true"
    />

    <!-- 有新版本才出现；查不到 / 失败时组件自己安静地不渲染 -->
    <UpdateNotice v-if="!engine.isFullscreen" />

    <main class="flex-1 min-h-0 overflow-hidden flex">
      <!-- 常驻导航：窄屏使用短标签，不改变内容区宽度 -->
      <NavRail v-if="!engine.isFullscreen" @open-risk="riskOpen = true" />

      <!-- 内容区：平台标签 + 当前页 -->
      <div class="flex-1 flex flex-col min-w-0 overflow-hidden">
        <div v-if="!engine.isFullscreen && activePage !== 'settings'" class="px-4 pt-2 shrink-0">
          <TaskTabs />
        </div>
        <div class="flex-1 min-h-0 overflow-hidden">
          <!-- 用 v-show 保活：日志/结果/配置状态切页不丢，导览也能定位到元素 -->
          <HomePage v-show="activePage === 'home'" />
          <OperationPage v-show="activePage === 'operation'" />
          <JobsPage v-show="activePage === 'jobs'" />
          <WorkbenchPage v-show="activePage === 'workbench'" />
          <ReviewPage v-show="activePage === 'review'" />
          <StatsPage v-show="activePage === 'stats'" />
          <SettingsPage v-show="activePage === 'settings'" />
        </div>
      </div>
    </main>

    <ActionDialog />
    <!-- 关窗三选 + 退出进度（YS-14）；数据来自 runtimeApi，不在这里停进程 -->
    <CloseDialog
      v-model="showCloseDialog"
      :state="runtimeState"
      @stayed="onStayedInTray"
      @quit-done="onQuitDone"
      @cancelled="onCloseCancelled"
      @stale="refreshRuntimeState"
    />
    <!-- 保存成功后重拉来源：三层都没配 → 配上了，提示条自动消失 -->
    <FirstRunWizard
      v-if="showWizard"
      :key="engine.params.site"
      @open-settings="openSettingsAt"
      @done="onWizardDone"
    />
    <SettingsDialog
      v-model="showSettings"
      :initial-tab="settingsTab"
      @saved="refreshAiSource"
    />
    <OnboardingTour v-model="showTour" @update:tab="onTourTab" />
  </div>
</template>
