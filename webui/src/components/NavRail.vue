<script setup lang="ts">
import { useNav, type PageKey } from "@/composables/useNav";

const { activePage, setPage } = useNav();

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
</script>

<template>
  <nav class="nav-rail" aria-label="主导航">
    <button
      v-for="it in items"
      :key="it.key"
      type="button"
      class="nav-item"
      :class="{ 'is-on': activePage === it.key, 'nav-settings': it.key === 'settings' }"
      :aria-current="activePage === it.key ? 'page' : undefined"
      :aria-label="it.label"
      :title="it.label"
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
.nav-settings {
  margin-top: auto;
}
.nav-short {
  display: none;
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
  .nav-label {
    display: none;
  }
  .nav-short {
    display: block;
  }
}
</style>
