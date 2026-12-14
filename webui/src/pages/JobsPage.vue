<script setup lang="ts">
/**
 * 岗位页（ADR-0018 / YS-26 / YS-23）：只负责浏览 / 筛选 / 导出岗位数据，不在这里投递。
 *
 * 顶部两个**同级**入口（YS-23）：
 * - 「找新岗位」→ DiscoveryPanel：条件快照 + 逐来源状态卡，失败来源可单独重试；
 * - 「查已有岗位」→ 先占位，R3 接 YS-24 的库检索；今天点它只说清「还没接线」，
 *   不偷偷退回全库冒充新结果。
 *
 * 结果区仍然复用现有 ResultTable —— 它本来就是「看数据」的组件（26 改过，别动它）。
 * 详情看本地快照：宽屏左列表右详情，窄屏浮层抽屉（YS-26-A）。
 *
 * blocked: `GET /api/library/jobs/{id}/detail` 还没做，点行不发任何请求；
 * 缺链接时说「缺少原平台链接」，不渲染死链。
 */
import { ref } from "vue";
import ResultTable from "@/components/ResultTable.vue";
import DiscoveryPanel from "@/components/DiscoveryPanel.vue";

const mode = ref<"new" | "existing">("new");

const ENTRY_CLASS =
  "rounded-lg border px-3 py-1.5 text-xs transition-colors disabled:opacity-50";
const entryClass = (target: "new" | "existing") =>
  mode.value === target
    ? `${ENTRY_CLASS} border-brand text-brand`
    : `${ENTRY_CLASS} border-bg-border text-fg-muted hover:text-fg`;
</script>

<template>
  <div class="h-full w-full p-4 min-h-0 flex flex-col gap-2">
    <!-- 两个同级入口：找新岗位 / 查已有岗位 -->
    <div class="flex items-center gap-2 shrink-0" role="tablist" data-testid="jobs-entries">
      <button
        type="button"
        role="tab"
        data-testid="entry-new"
        :aria-selected="mode === 'new'"
        :class="entryClass('new')"
        @click="mode = 'new'"
      >
        找新岗位
      </button>
      <button
        type="button"
        role="tab"
        data-testid="entry-existing"
        :aria-selected="mode === 'existing'"
        :class="entryClass('existing')"
        @click="mode = 'existing'"
      >
        查已有岗位
      </button>
      <p class="ml-auto text-[11px] text-fg-subtle">
        找新岗位走平台检索；查已有岗位只在本地库里查
      </p>
    </div>

    <DiscoveryPanel v-if="mode === 'new'" />

    <div
      v-else
      data-testid="existing-placeholder"
      class="shrink-0 rounded-xl border border-bg-border bg-bg-raised px-3 py-2 text-[11px] text-fg-muted"
    >
      查已有岗位（本地库检索）还没接线：R3 接 YS-24 的岗位检索与公司投影。
      这一版不拿全库充当新结果 —— 先用下面的结果表看已入库的岗位。
    </div>

    <p
      data-testid="jobs-detail-blocked"
      class="text-[11px] text-fg-subtle shrink-0"
    >
      详情为本地快照视图（点行不发请求）；原文跳转与后端详情接口 blocked：需 YS-15/23/24
    </p>
    <div class="flex-1 min-h-0 flex flex-col">
      <ResultTable />
    </div>
  </div>
</template>
