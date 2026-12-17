<script setup lang="ts">
import { computed, onMounted, watch } from "vue";
import { useNav, type PageKey } from "@/composables/useNav";
import { useEngine } from "@/stores/engine";
import { summarizeNavHints } from "@/utils/platformTabs";

const { activePage, setPage } = useNav();
const engine = useEngine();

// 任务提示（ADR-0022）：进「任务操作」页 = 看到了当前平台的提示
watch(activePage, (page) => {
  if (page === "operation") engine.clearHint(engine.params.site);
});
// 全屏退出后导航栏重新挂载时也一样（watch 不会补发当前值）
onMounted(() => {
  if (activePage.value === "operation") engine.clearHint(engine.params.site);
});

const hint = computed(() => {
  const labels: Record<string, string> = {};
  for (const platform of Object.keys(engine.navHints)) {
    labels[platform] = engine.platformLabel(platform);
  }
  return summarizeNavHints(engine.navHints, labels);
});

interface NavItem {
  key: PageKey;
  label: string;
  short: string;
  icon: string; // SVG path 串（stroke 风格，24×24 viewBox）
}

const items: NavItem[] = [
  {
    key: "home",
    label: "今日推荐",
    short: "推荐",
    icon: '<path d="M3 11.5 12 4l9 7.5"/><path d="M5.5 10.5V20h13v-9.5M10 20v-6h4v6"/>',
  },
  {
    key: "jobs",
    label: "发现岗位",
    short: "发现",
    icon: '<circle cx="10.5" cy="10.5" r="7.5"/><path d="m16 16 5 5"/>',
  },
  {
    key: "workbench",
    label: "投递工作台",
    short: "工作台",
    icon: '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>',
  },
  {
    key: "operation",
    label: "任务操作",
    short: "操作",
    icon: '<circle cx="12" cy="12" r="9"/><path d="M10 8.5 16 12l-6 3.5z"/>',
  },
  {
    key: "review",
    label: "复核队列",
    short: "复核",
    icon: '<path d="M9 11l3 3L22 4"/><path d="M21 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11"/>',
  },
  {
    key: "stats",
    label: "分析统计",
    short: "统计",
    icon: '<path d="M3 3v18h18M8 16v-4m5 4V8m5 8V4"/>',
  },
  {
    key: "settings",
    label: "设置",
    short: "设置",
    icon: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/>',
  },
];

const emit = defineEmits<{ "open-risk": [] }>();

const mainItems = items.filter((it) => it.key !== "settings");
const settingsItem = items.find((it) => it.key === "settings")!;

/** 「使用边界与风险」入口（ADR-0023）：盾牌线稿，和导航项同一套风格。 */
const RISK_ICON =
  '<path d="M12 3 4.5 6v5.5c0 4.3 3.1 7.9 7.5 9.5 4.4-1.6 7.5-5.2 7.5-9.5V6L12 3z"/><path d="m9 12 2 2 4-4"/>';
</script>

<template>
  <nav class="nav-rail" aria-label="主导航">
    <button
      v-for="it in mainItems"
      :key="it.key"
      type="button"
      class="nav-item"
      :class="{
        'is-on': activePage === it.key,
        'has-hint': it.key === 'operation' && !!hint,
      }"
      :data-nav-hint="it.key === 'operation' && hint ? hint.kind : undefined"
      :aria-current="activePage === it.key ? 'page' : undefined"
      :aria-label="it.key === 'operation' && hint ? `${it.label}：${hint.text}` : it.label"
      :title="it.key === 'operation' && hint ? `${it.label}：${hint.text}` : it.label"
      @click="setPage(it.key)"
    >
      <span class="nav-icon">
        <svg
          xmlns="http://www.w3.org/2000/svg"
          width="18"
          height="18"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          stroke-width="1.8"
          stroke-linecap="round"
          stroke-linejoin="round"
          aria-hidden="true"
          v-html="it.icon"
        />
      </span>
      <span class="nav-label">{{ it.label }}</span>
      <span class="nav-short">{{ it.short }}</span>
      <span
        v-if="it.key === 'operation' && hint"
        class="nav-hint"
        :class="`nav-hint--${hint.kind}`"
        data-nav-hint-badge
      >
        <span class="nav-hint-dot" aria-hidden="true"></span>
        <span class="nav-hint-text">{{ hint.text }}</span>
        <span class="nav-hint-count" aria-hidden="true">{{ hint.count }}</span>
      </span>
    </button>

    <!-- 使用边界与风险（ADR-0023）：不是页面，点击弹窗，不亮选中态 -->
    <button
      type="button"
      class="nav-item nav-risk"
      data-nav-risk
      aria-label="使用边界与风险"
      title="使用边界与风险"
      @click="emit('open-risk')"
    >
      <span class="nav-icon">
        <svg
          xmlns="http://www.w3.org/2000/svg"
          width="18"
          height="18"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          stroke-width="1.8"
          stroke-linecap="round"
          stroke-linejoin="round"
          aria-hidden="true"
          v-html="RISK_ICON"
        />
      </span>
      <span class="nav-label">使用边界与风险</span>
      <span class="nav-short">边界</span>
    </button>

    <button
      type="button"
      class="nav-item nav-settings"
      :class="{ 'is-on': activePage === settingsItem.key }"
      :aria-current="activePage === settingsItem.key ? 'page' : undefined"
      :aria-label="settingsItem.label"
      :title="settingsItem.label"
      @click="setPage(settingsItem.key)"
    >
      <span class="nav-icon">
        <svg
          xmlns="http://www.w3.org/2000/svg"
          width="18"
          height="18"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          stroke-width="1.8"
          stroke-linecap="round"
          stroke-linejoin="round"
          aria-hidden="true"
          v-html="settingsItem.icon"
        />
      </span>
      <span class="nav-label">{{ settingsItem.label }}</span>
      <span class="nav-short">{{ settingsItem.short }}</span>
    </button>
  </nav>
</template>

<style scoped>
.nav-rail {
  display: flex;
  flex-direction: column;
  flex: 0 0 172px;
  gap: 4px;
  padding: 16px 10px;
  overflow-y: auto;
  background: var(--nav-bg);
  border-right: 1px solid var(--bg-border);
}
.nav-item {
  position: relative;
  display: flex;
  align-items: center;
  flex: none;
  gap: 12px;
  min-height: 42px;
  padding: 0 14px;
  border-radius: var(--radius-sm);
  font-size: 14px;
  color: var(--fg-muted);
  white-space: nowrap;
}
.nav-item:hover {
  color: var(--fg);
  background: var(--glass-bg-hover);
}
.nav-item.is-on {
  color: var(--accent);
  background: var(--glass-bg-active);
  font-weight: 600;
}
.nav-item.is-on::before {
  content: "";
  position: absolute;
  left: 0;
  height: 20px;
  width: 3px;
  border-radius: var(--radius-pill);
  background: var(--mint);
}
/* 底部区：「使用边界与风险」在上、「设置」在下（ADR-0023） */
.nav-risk {
  margin-top: auto;
}
.nav-short {
  display: none;
}

/* 任务提示（ADR-0022）：有提示时导航项折成两行，提示在标签下面 */
.nav-item.has-hint {
  flex-wrap: wrap;
  row-gap: 2px;
  padding-top: 6px;
  padding-bottom: 6px;
}
.nav-hint {
  display: flex;
  align-items: center;
  gap: 5px;
  width: 100%;
  margin-left: 30px; /* 18 图标 + 12 gap，和文字标签对齐 */
  font-size: 11px;
  line-height: 14px;
  font-weight: 500;
  white-space: nowrap;
}
.nav-hint-dot {
  width: 6px;
  height: 6px;
  border-radius: 9999px;
  background: currentColor;
  flex: none;
}
.nav-hint-count {
  display: none;
}
.nav-hint--done {
  color: var(--notify-done);
}
.nav-hint--error {
  color: var(--danger);
}
.nav-hint--pending {
  color: var(--warning);
}

/* 小窗口保留原来的 60px 宽度；不用悬停也能辨认入口。 */
@media (max-width: 1151px) {
  .nav-rail {
    flex-basis: 60px;
    padding: 8px 4px;
  }
  .nav-item {
    flex-direction: column;
    justify-content: center;
    gap: 3px;
    min-height: 50px;
    padding: 0;
    font-size: 12px;
    line-height: 16px;
  }
  .nav-item.has-hint {
    flex-wrap: nowrap;
    padding: 0;
  }
  .nav-label {
    display: none;
  }
  .nav-short {
    display: block;
  }
  /* 窄栏只放圆点 + 数字角标，不挤文字 */
  .nav-hint {
    position: absolute;
    top: 4px;
    right: 5px;
    width: auto;
    margin: 0;
    gap: 2px;
    font-size: 10px;
    line-height: 12px;
    font-weight: 600;
  }
  .nav-hint-dot {
    width: 5px;
    height: 5px;
  }
  .nav-hint-text {
    display: none;
  }
  .nav-hint-count {
    display: inline;
  }
}
</style>
