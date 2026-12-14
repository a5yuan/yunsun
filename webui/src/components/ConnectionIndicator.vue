<!--
  顶栏连接状态位。

  R2 遗留：断网截图里页面说「连接中断」，顶栏却写「已连接」——两个「连接」说的
  根本不是一件事，短标签「已连接」读起来像在反驳错误提示。这里把主语写全：
  **与本地后端**的实时连接。连不上招聘网站时本地后端照样连着，这是事实，
  但不能再让人以为是指站点。
-->
<script setup lang="ts">
import { computed } from "vue";
import { onBackendReachability } from "@/api";
import { useEngine } from "@/stores/engine";

const engine = useEngine();

// 断网时 WS 往往还挂着，只有 HTTP 请求失败/成功才说明「现在到底连不连得上」。
// 订阅放在这里：指示器是这份状态唯一的消费者，组件在就有人听。
onBackendReachability((reachable) => {
  engine._backendDown = !reachable;
});

const connected = computed(() => engine.backendConnected);
const label = computed(() => (connected.value ? "本地服务已连接" : "本地服务未连接"));
const hint =
  "与本地后端的实时连接；最近一次请求连不上就立刻改口，不等到 WS 断开。它不代表能连上招聘网站。";
</script>

<template>
  <span
    class="flex items-center gap-1.5 text-[11px] px-2.5 py-1 rounded-full shrink-0"
    :class="connected ? 'bg-emerald-500/15 text-emerald-600' : 'bg-bg-raised text-fg-subtle'"
    :title="hint"
    data-testid="connection-indicator"
  >
    <span
      class="w-1.5 h-1.5 rounded-full shrink-0"
      :class="connected ? 'bg-emerald-500' : 'bg-fg-subtle'"
    ></span>
    {{ label }}
  </span>
</template>
