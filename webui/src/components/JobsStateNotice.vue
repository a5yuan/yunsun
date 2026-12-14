<!--
  岗位页状态提示条（YS-04）：只说一件事 —— 哪一步停了、哪些内容还在、下一步点哪里。

  三种状态互斥，靠 `useJobsReadState` 的派生结果决定，组件自己**不许**猜文案：
  读失败绝不能渲染成「暂无岗位」，空列表也不能混进「读取失败」。
-->
<script setup lang="ts">
import NoticeBar from "@/components/NoticeBar.vue";
import type { JobsReadActionKey, JobsReadState } from "@/composables/useJobsReadState";

withDefaults(
  defineProps<{
    state: JobsReadState;
    /** 正在发请求：动作按钮置灰，防止连点出两次请求 */
    busy?: boolean;
  }>(),
  { busy: false }
);

const emit = defineEmits<{
  (e: "action", key: JobsReadActionKey): void;
}>();
</script>

<template>
  <NoticeBar :level="state.level" :dismissible="false">
    <div :role="state.role" class="text-sm">
      <p class="font-semibold" data-jobs-state>{{ state.title }}</p>
      <p class="mt-1 text-xs leading-relaxed opacity-90">{{ state.detail }}</p>
      <slot />
      <div v-if="state.action" class="mt-2">
        <button
          type="button"
          class="btn-ghost !py-1 !px-3 text-xs"
          :disabled="busy"
          @click="emit('action', state.action.key)"
        >{{ state.action.label }}</button>
      </div>
    </div>
  </NoticeBar>
</template>
