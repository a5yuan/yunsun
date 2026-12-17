<!--
  使用边界弹窗 —— 入口在左侧导航「设置」上方的「使用边界与风险」项（ADR-0023）。
  这里只负责弹窗：首次运行强制显示（first），平时由 open 控制。

  为什么不做成常驻黄条：一整条黄条太突兀、占顶部空间，还关不掉。
  但风险/边界又不能彻底藏起来（法律上要有知情入口），所以收成一个常驻入口：
  永远找得到，但平时不打扰。见 ADR-0017 / ADR-0023。
-->
<script setup lang="ts">
import { GlassDialog } from "@/ui/components/dialog";
import { GlassButton } from "@/ui/components/button";

const props = defineProps<{ first: boolean; open?: boolean }>();
const emit = defineEmits<{ accepted: []; "update:open": [boolean] }>();

function accept() {
  emit("update:open", false);
  if (props.first) emit("accepted");
}

// 半自动口径：先讲「工具只做前置、关键动作你来点」，再说风险低、可控。
// 这条主线必须和 OnboardingTour 的风险页一致（见 ADR-0017）。
const howItWorks = [
  "工具帮你采集岗位、AI 筛选、生成招呼语和邮件草稿，并把内容预填进输入框。",
  "真正的投递和发送由你本人在复核页点按钮完成 —— 工具不会替你点「发送」。",
];

const boundaries = [
  "个人求职辅助工具，仅供本人找工作使用，不用于商业代投。",
  "使用中请遵守各平台用户协议，控制操作频率，只使用本人真实登录的账号。",
  "因使用本工具产生的一切后果由使用者自行承担，作者不承担任何责任。",
  "不要用于群发骚扰、虚假简历或任何欺骗招聘方的场景。",
];
</script>

<template>
  <GlassDialog
    :model-value="first || !!open"
    @update:model-value="emit('update:open', $event)"
    title="使用边界与风险"
    icon="ⓘ"
    width="32rem"
  >
    <div class="flex flex-col gap-4 text-sm leading-relaxed">
      <!-- 先讲半自动 -->
      <section class="flex flex-col gap-1.5">
        <h4 class="text-xs font-semibold text-fg">这个工具是怎么工作的</h4>
        <p class="text-xs text-fg-muted">
          它是<strong class="text-fg">半自动</strong>的：帮你把重复的准备工作做完，最后一步交给你。
        </p>
        <ul class="flex flex-col gap-1 text-xs text-fg-muted">
          <li v-for="(point, i) in howItWorks" :key="i" class="flex gap-1.5">
            <span class="shrink-0 text-emerald-500" aria-hidden="true">✓</span>
            <span>{{ point }}</span>
          </li>
        </ul>
      </section>

      <!-- 再谈边界/风险 -->
      <section class="flex flex-col gap-1.5 rounded-xl border border-bg-border bg-bg-raised/50 px-3 py-2.5">
        <h4 class="text-xs font-semibold text-fg">使用边界</h4>
        <ul class="flex flex-col gap-1 text-xs text-fg-muted">
          <li v-for="(point, i) in boundaries" :key="i" class="flex gap-1.5">
            <span class="shrink-0" aria-hidden="true">·</span>
            <span>{{ point }}</span>
          </li>
        </ul>
      </section>

      <p class="text-[11px] text-fg-subtle">
        继续使用即表示你已知悉并接受上述边界，完整声明见
        <span class="font-medium text-fg-muted">LEGAL.md</span>。
      </p>
    </div>

    <template #footer>
      <GlassButton variant="solid" size="sm" @click="accept">
        我知道了
      </GlassButton>
    </template>
  </GlassDialog>
</template>
