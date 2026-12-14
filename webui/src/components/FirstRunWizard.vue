<script setup lang="ts">
import { computed, onMounted, onBeforeUnmount, ref, nextTick } from "vue";
import type { StartParams } from "@/api";
import { api, defaultResumePath } from "@/api";
import { useEngine } from "@/stores/engine";
import { GlassDialog } from "@/ui";

const emit = defineEmits<{ done: []; 'open-settings': [tab: 'resume'] }>();
const engine = useEngine();
const site = engine.params.site;
const platform = computed(() => engine.platforms.find(p => p.name === site));
const supportsCity = computed(() => platform.value?.supports_city !== false);
const query = ref(engine.params.query || "");
const city = ref(engine.params.city_name || "");
const keyword = ref(platform.value?.requires_keyword_search || engine.params.keyword_search);
/**
 * 「只看这个城市」：默认**不勾**。自由文本里的城市只是普通筛选字段，
 * 只有用户明确勾了且城市非空，才写进 `hard_conditions.city`（本单 P0-2）。
 */
const onlyCity = ref(false);
const input = ref<HTMLInputElement>();
const skipped = ref(false);
const invalid = ref(false);
const snapshot = ref<StartParams>();
const busy = ref(false);
const saveFailed = ref(false);
const message = ref("");
/** 本次向导已经建成目标时的 id：重试只重跑启动，不再建第二个目标。 */
const createdGoalId = ref("");
const goalNote = ref("");
const ready = computed(() => !!platform.value && !engine.paramsReadFailed[site]);
let mounted = true;
onBeforeUnmount(() => { mounted = false; });
const current = () => mounted && engine.params.site === site;
onMounted(() => input.value?.focus());

async function reload() {
  if (busy.value) return;
  busy.value = true;
  try {
    if (!engine.initialized) await engine.loadConfig();
    if (!platform.value) await engine.loadPlatforms();
    else await engine.loadParamsForSite(site);
    if (!current() || !ready.value) return;
    query.value = engine.params.query || "";
    city.value = engine.params.city_name || "";
    keyword.value = platform.value?.requires_keyword_search || engine.params.keyword_search;
  } finally {
    busy.value = false;
    await nextTick();
    input.value?.focus();
  }
}

function confirm() {
  if (busy.value || !ready.value) return;
  invalid.value = !query.value.trim();
  if (invalid.value) {
    input.value?.focus();
    return;
  }
  const base = engine.params;
  const name = supportsCity.value ? city.value.trim() || null : null;
  snapshot.value = {
    ...base, site, query: query.value.trim(), keyword_search: keyword.value,
    degrees: [...base.degrees], experience: [...base.experience],
    city_name: name,
    city_code: !name ? null : name === base.city_name ? base.city_code
      : engine.cities.find(c => c.label === name)?.value ?? null,
  };
}

async function createGoal(params: StartParams) {
  // 硬条件只写用户明确要的：平台 / 工作方式是目标的范围，城市必须显式勾选；
  // 不能因为城市输入框里有字就自动变成「限制项」（否则每改一次都要确认并增版）。
  const hard: Record<string, unknown> = {
    platform: params.site,
    work_mode: params.keyword_search ? "keyword" : "manual",
  };
  if (onlyCity.value && (params.city_name || "").trim()) hard.city = params.city_name;
  try {
    const resumePath = await defaultResumePath();
    const res = await api.createGoal({
      title: params.query.trim(),
      platform: params.site,
      city: params.city_name || null,
      query: params.query.trim(),
      work_mode: params.keyword_search ? "keyword" : "manual",
      resume_path: resumePath,
      hard_conditions: hard,
    });
    if (!res.ok || !res.goal) throw new Error(res.error || "目标未保存");
    createdGoalId.value = res.goal.id;
  } catch (e) {
    // 目标没建成不阻断开始：本次仍按已确认的条件跑，提示留在确认页上
    goalNote.value = `目标未保存（${e instanceof Error ? e.message : String(e)}），本次仍可开始。`;
  }
}

function edit() {
  snapshot.value = undefined;
  message.value = "";
  saveFailed.value = false;
  nextTick(() => input.value?.focus());
}

async function start(once = false) {
  const params = snapshot.value;
  if (busy.value || !params || !current()) return;
  busy.value = true;
  message.value = "";
  goalNote.value = "";
  try {
    if (!once) {
      try {
        await engine.saveConfirmed(params);
        saveFailed.value = false;
      } catch {
        saveFailed.value = true;
        message.value = "参数未保存，条件仍在这里。请重试或仅本次使用。";
        return;
      }
      // 首次引导确认条件后建目标（YS-10）。失败不阻断开始：只摆一条可见提示。
      if (!createdGoalId.value) await createGoal(params);
    }
    if (!current()) return;
    const id = await engine.start(params);
    if (!current()) return;
    if (id) emit("done");
    else if (createdGoalId.value) {
      // 目标已经建成：只能说「尚未开始」，不能说「参数已保存」就完事（P0-4）
      message.value = `目标已保存，尚未开始。${engine._startError || '请检查当前任务后重试。'}`;
    } else {
      message.value = `${once ? '参数未保存' : '参数已保存'}，启动失败。${engine._startError || '请检查当前任务后重试。'}`;
    }
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <GlassDialog :model-value="true" width="32rem" :title="snapshot ? '确认条件' : '想找什么岗位'">
    <div class="intent">
      <div v-if="!ready" role="alert">
        未能读取平台或原有参数，尚未更改条件。
        <button :disabled="busy" @click="reload">重新读取</button>
      </div>
      <form v-else-if="!snapshot" class="grid gap-4" @submit.prevent="confirm">
        <label>岗位（必填）
          <input ref="input" v-model="query" placeholder="例如：产品助理" :aria-invalid="invalid" @input="invalid = false" />
          <span v-if="invalid" role="alert">请输入想找的岗位，不能只填空格。</span>
        </label>
        <label v-if="supportsCity">城市（选填）
          <input v-model="city" list="intent-cities" placeholder="例如：杭州" />
          <datalist id="intent-cities"><option v-for="c in engine.cities" :key="c.value" :value="c.label" /></datalist>
        </label>
        <label v-if="supportsCity">
          <input v-model="onlyCity" type="checkbox" /> 只看这个城市（作为限制项，以后改城市要确认）
        </label>
        <div>简历（选填）
          <button type="button" @click="emit('open-settings', 'resume')">设置简历</button>
          <button v-if="!skipped" type="button" @click="skipped = true">暂时跳过</button>
          <span v-else>已跳过，可稍后设置</span>
        </div>
        <label v-if="!platform?.requires_keyword_search">
          <input v-model="keyword" type="checkbox" /> 按关键词搜索（关闭后手动选页）
        </label>
        <div class="flex justify-between flex-wrap">
          <button type="button" @click="emit('done')">直接进入操作面板</button>
          <button type="submit" class="primary">确认条件</button>
        </div>
      </form>
      <template v-else>
        <dl>
          <dt>岗位</dt><dd>{{ snapshot.query }}</dd>
          <dt>城市</dt><dd>{{ supportsCity ? snapshot.city_name || '未指定' : '平台不支持' }}<span v-if="onlyCity && snapshot.city_name">（只看这个城市）</span></dd>
          <dt>平台</dt><dd>{{ platform?.display_name || site }}</dd>
          <dt>工作方式</dt><dd>{{ snapshot.keyword_search ? '关键词搜索' : '手动选页' }}</dd>
        </dl>
        <p v-if="!snapshot.keyword_search" class="mt-3">请先在浏览器选好岗位列表，本次只读取当前页</p>
        <p v-if="message" role="alert">{{ message }}</p>
        <p v-if="goalNote" role="status" class="mt-2 text-xs">{{ goalNote }}</p>
        <div class="flex flex-wrap justify-end gap-2 mt-4">
          <button :disabled="busy" @click="edit">返回修改</button>
          <button v-if="saveFailed" :disabled="busy" @click="start(true)">仅本次使用</button>
          <button class="primary" :disabled="busy" @click="start()">{{ busy ? '正在处理…' : saveFailed ? '重试保存并开始' : '开始找岗位' }}</button>
        </div>
      </template>
    </div>
  </GlassDialog>
</template>

<style scoped>
.intent { background: white; color: #173f37; padding: 1rem; border-radius: 12px; font-size: 14px; }
input:not([type=checkbox]) { display: block; width: 100%; margin-top: 6px; border: 1px solid #abcfc4; padding: 10px; border-radius: 8px; background: white; }
input { accent-color: #096953; }
button { padding: 8px 10px; color: #096953; border-radius: 8px; }
button:hover, dl { background: #edfbf5; }
button.primary { background: #096953; color: white; padding-inline: 18px; }
button:disabled { opacity: .55; cursor: wait; }
:focus-visible { outline: 2px solid #168367; outline-offset: 2px; }
dl { display: grid; grid-template-columns: 5rem 1fr; gap: 10px; padding: 16px; }
dd { overflow-wrap: anywhere; font-weight: 600; }
[role=alert] { display: block; color: #9c371d; margin-top: 8px; }
</style>
