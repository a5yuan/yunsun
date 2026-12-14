<script setup lang="ts">
/**
 * 岗位页（ADR-0018 / YS-26）：只负责浏览 / 筛选 / 导出岗位数据，不在这里投递。
 *
 * 直接复用现有 ResultTable —— 它本来就是「看数据」的组件。
 * 详情看本地快照：宽屏左列表右详情，窄屏浮层抽屉（YS-26-A）。
 *
 * blocked: 需 YS-15/23/24 —— 原文地址的平台侧校验与后端详情接口
 * （`GET /api/library/jobs/{id}/detail`）还没做，所以这里只展示本地快照，
 * 点行不发任何请求；缺链接时说「缺少原平台链接」，不渲染死链。
 */
import ResultTable from "@/components/ResultTable.vue";
</script>

<template>
  <div class="h-full w-full p-4 min-h-0 flex flex-col gap-2">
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
