import type { PromptsPayload, ResumesPayload } from "./utils/aiContentConfig";
import type { StrategyName } from "./utils/homeWorkspace";

export type { StrategyName };

export interface EngineConfig {
  browser_path: string;
  profile_dir: string;
  output_dir: string;
  humanize: Record<string, any>;
  running: boolean;
  /** config.yaml 解析失败的原因；正常为 null */
  config_error?: string | null;
}

export interface PlatformInfo {
  name: string;
  display_name: string;
  /** 检索条件能力：false 表示这个平台没有对应筛选维度，界面上不该出现 */
  supports_city?: boolean;
  supports_salary?: boolean;
  supports_job_nature?: boolean;
  supports_degree?: boolean;
  supports_experience?: boolean;
  /** 发布时间范围筛选（小红书「筛选 → 发布时间」），不是 URL 参数 */
  supports_time_range?: boolean;
  /** 关键词搜索是唯一路线（小红书），关掉会停在首页干等 */
  requires_keyword_search?: boolean;
  /**
   * 推荐检索词（ADR-0012）：小红书这类笔记平台，检索词直接决定来的是招聘方
   * 还是求职者。后端下发实测有效的词，前端渲染成可点的标签。
   */
  suggested_queries?: string[];
}

export interface StartParams {
  count: number;
  site: string;
  browser_type: string;
  safe_mode: boolean;
  fast: boolean;
  speed: "slow" | "normal" | "fast";
  new_chrome: boolean;
  tag: string | null;
  keyword_search: boolean;
  query: string;
  city_code: string | null;
  city_name: string | null;
  salary_min: number | null;
  salary_max: number | null;
  tag_sync: boolean;
  onboarding_completed?: boolean;
  job_type: string;
  degrees: string[];
  experience: string[];
  salary_fuzzy: boolean;
  /** 发布时间范围（小红书）：day（默认当天）/ week / half_year / all */
  time_range?: string;
}

export interface City {
  label: string;
  value: string;
}

export interface Job {
  title?: string;
  company?: string;
  salary?: string;
  location?: string;
  address?: string;
  experience?: string;
  degree?: string;
  industry?: string;
  company_stage?: string;
  company_scale?: string;
  skills?: string[];
  welfare?: string[];
  job_labels?: string[];
  boss_name?: string;
  boss_title?: string;
  boss_active?: string;
  jd?: string;
  company_intro?: string;
  company_labels?: string[];
  collected_at?: string;
  [k: string]: any;
}

export interface ResultsResponse {
  read_error?: boolean;
  ok?: boolean;
  jobs: Job[];
  file: string | null;
  files: string[];
}

export interface AiConfig {
  provider: string;
  base_url: string;
  model: string;
  /** 只回有没有 key，绝不回 key 本身 */
  has_key: boolean;
  /** 生效来源：环境变量 / 加密存储 / config.yaml 明文 / 都没有 */
  source: "env" | "secrets" | "file" | "none";
  ack_privacy: boolean;
  secrets_path: string;
}

export interface AiConfigPayload {
  provider?: string;
  base_url?: string;
  model?: string;
  /** 空串 / 缺省 = 不修改；清空必须走 clear_key */
  api_key?: string;
  ack_privacy?: boolean;
  clear_key?: boolean;
}

export type AiTestErrorType = "auth" | "network" | "config" | "http";

/** 测试连接的结果。成功和失败都是 HTTP 200，靠 ok / error_type 区分。 */
export interface AiTestResult {
  ok: boolean;
  latency_ms?: number;
  model?: string;
  error_type?: AiTestErrorType;
  error?: string;
}

/** 拉模型列表。拉不到一律 `models: []`（HTTP 200），前端降级成手填。 */
export interface AiModelsResult {
  ok: boolean;
  models: string[];
  error?: string;
}

// ---- 简历库与提示词（设置弹窗的另外两组）----

/** 简历库的一行。`exists` 由服务端现查，false 说明路径失效，界面要能看出来。 */
export interface AiResumeRow {
  path: string;
  label: string;
  keywords: string[];
  is_default: boolean;
  exists: boolean;
}

export interface AiResumesResult {
  ok: boolean;
  resumes: AiResumeRow[];
  /** 生效的默认简历**标签**（不是下标、不是路径） */
  default_resume: string;
}

/** 提示词当前的生效状态。`system` / `user` 已含默认值，可直接填进编辑框。 */
export interface AiPromptsSnapshot {
  system: string;
  user: string;
  is_custom_system: boolean;
  is_custom_user: boolean;
  /** 代码里的默认值，「恢复默认」比对用 */
  defaults: { system: string; user: string };
  /** 用户模板里真实用到的占位符（`string.Formatter().parse()` 算出来的） */
  placeholders: string[];
  /** 进计划缓存键用；界面上只做展示，不参与判断 */
  fingerprint: string;
}

export type AiPromptPart = "system" | "user" | "all";

/** `POST /api/ai/pick-resume` 的结果：选中给路径，取消 / 超时给 `cancelled`。 */
export interface PickResumeResult {
  ok?: boolean;
  path?: string;
  exists?: boolean;
  cancelled?: boolean;
  error?: string;
}

/**
 * 后端一次返回多条校验错误（缺占位符、标签重复）时抛这个。
 *
 * `errors` 是后端数组原样，界面必须逐条列出来——只显示第一条的话，用户改完
 * `{resume}` 保存又失败，才知道还缺 `score` / `verdict`，来回好几轮。
 */
export class AiValidationError extends Error {
  errors: string[];

  constructor(errors: string[]) {
    super(errors[0] || "保存失败");
    this.name = "AiValidationError";
    this.errors = errors;
  }
}

/** 把响应里的错误文案收集成数组：后端自定义的 errors、FastAPI 的 detail、单个 error。 */
export function extractErrors(data: any): string[] {
  if (!data) return [];
  if (Array.isArray(data.errors)) {
    return data.errors.map((e: any) => String(e ?? "").trim()).filter(Boolean);
  }
  if (Array.isArray(data.detail)) {
    return data.detail
      .map((d: any) => String(d?.msg ?? d ?? "").trim())
      .filter(Boolean);
  }
  if (typeof data.error === "string" && data.error.trim()) return [data.error.trim()];
  if (typeof data.detail === "string" && data.detail.trim()) return [data.detail.trim()];
  return [];
}

/**
 * 同 `jsonFetchWithReason`，但 400 的 `errors` 数组**原样**挂到异常上再抛。
 * 保存简历 / 提示词走这条路：短信要一条不少地摆给用户看。
 */
async function jsonFetchErrors<T>(url: string, options?: RequestInit): Promise<T> {
  const res = await reachableFetch(url, options);
  const data = await res.json().catch(() => null);
  if (!res.ok) {
    const errors = extractErrors(data);
    if (errors.length) throw new AiValidationError(errors);
    throw new Error(`${res.status} ${res.statusText}`);
  }
  return data as T;
}

/**
 * 网络层可达性回调（R2 遗留：断网时顶栏仍写「已连接」）。
 *
 * `fetch` 在网络层抛错 = 连本地后端都没打通。顶栏连接指示靠这个回调及时改口，
 * 不再出现「页面说连接中断、顶栏说已连接」自相矛盾的一屏。
 * 由 store 注册；注册前 / 没有订阅者时什么也不做。
 */
let reachabilityHook: ((reachable: boolean) => void) | null = null;
export function onBackendReachability(fn: (reachable: boolean) => void): void {
  reachabilityHook = fn;
}
function noteReachability(reachable: boolean): void {
  try {
    reachabilityHook?.(reachable);
  } catch {
    /* 指示器自己的问题不该让请求连带失败 */
  }
}

/** 发请求并记一次可达性：抛错算不可达，拿到响应（哪怕 4xx）算可达。 */
async function reachableFetch(url: string, options?: RequestInit): Promise<Response> {
  let res: Response;
  try {
    res = await fetch(url, {
      headers: { "Content-Type": "application/json" },
      ...options,
    });
  } catch (e) {
    noteReachability(false);
    throw e;
  }
  noteReachability(true);
  return res;
}

async function jsonFetch<T>(url: string, options?: RequestInit): Promise<T> {
  const res = await reachableFetch(url, options);
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  return res.json() as Promise<T>;
}

/** FastAPI 校验失败只展示字段与原因，不回显 input / ctx。 */
function validationReason(detail: unknown): string {
  if (typeof detail === "string") return detail;
  if (!Array.isArray(detail)) return "";
  const labels: Record<string, string> = {
    experience: "经验", degrees: "学历", city: "城市", query: "关键词",
    min_monthly_cny: "最低月薪", platforms: "来源",
  };
  return detail.flatMap((issue) => {
    if (!Array.isArray(issue?.loc) || typeof issue.msg !== "string") return [];
    const field = issue.loc.filter((part: unknown) => part !== "body").join(".");
    const reason = issue.type === "list_type" ? "应为列表，请重新选择" : issue.msg;
    return [(labels[field] || field || "请求参数") + "：" + reason];
  }).join("；");
}

/**
 * 同 jsonFetch，但失败时把后端的 `error` / `detail` 原文当成异常消息抛出来。
 * 保存 AI 配置要用：400 的「请先确认隐私说明」得让用户看见，不能只剩 `400 Bad Request`。
 */
async function jsonFetchWithReason<T>(url: string, options?: RequestInit): Promise<T> {
  const res = await reachableFetch(url, options);
  const data = await res.json().catch(() => null);
  if (!res.ok) {
    const reason =
      (typeof data?.error === "string" && data.error) || validationReason(data?.detail) ||
      `${res.status} ${res.statusText}`;
    throw new Error(String(reason));
  }
  return data as T;
}

/** 给 stop / pause / resume / ack / status 拼上目标任务的 task_id。 */
function taskQuery(taskId?: string): string {
  return taskId ? `?task_id=${encodeURIComponent(taskId)}` : "";
}

/**
 * 运行参数按平台存之后，三件 `/api/start-params` 都要带平台。
 *
 * 后端还在升级的过渡期会忽略这个参数、返回全局那份 —— 前端仍按平台缓存，
 * 行为退化成「各平台初值一样」，不会互相覆盖用户已填的值。
 */
function platformQuery(platform?: string): string {
  return platform ? `?platform=${encodeURIComponent(platform)}` : "";
}

// ---- AI 筛选 / 填充（异常标签「重试」只重跑失败段）----

export interface AiScreenBody {
  /** 要筛选的采集结果文件名（jobs_*.json）；缺省取最新 */
  file?: string;
  limit?: number;
  /** 重试筛选时必须置 true，否则会复用上一次的失败缓存 */
  force?: boolean;
  platform?: string;
}

export interface AiScreenResult {
  ok: boolean;
  error?: string;
  file?: string;
  summary?: string;
  items?: any[];
  log?: string[];
}

export interface AiFillBody {
  file?: string;
  browser_type?: string;
  platform?: string;
  limit?: number;
  gap_min?: number;
  gap_max?: number;
}

export interface AiFillResult {
  ok: boolean;
  error?: string;
  total?: number;
  task_id?: string;
}

/** 注意：`ok` 在后端同时被用作「成功条数」，有状态时是数字。 */
export interface AiFillStatus {
  ok: number | boolean;
  task_id?: string;
  running: boolean;
  done: number;
  total: number;
  failed: number;
  log: string[];
  error: string | null;
  finished: boolean;
}

// ---- 自动更新（ADR-0014）----

export interface UpdateInfo {
  /** 这次检查本身是否完成；网络失败时为 false，但 HTTP 仍是 200 */
  ok: boolean;
  has_update: boolean;
  current_version: string;
  latest_version: string;
  download_url: string;
  /** 空串 = 发布缺少校验文件，界面不给「立即更新」 */
  sha256: string;
  notes: string;
  error: string;
}

export type UpdateStage =
  | "idle"
  | "checking"
  | "downloading"
  | "applying"
  | "restarting"
  | "error";

export interface UpdateStatus {
  running: boolean;
  stage: UpdateStage;
  done: number;
  total: number;
  version: string;
  error: string;
}

// ---- 投递统计（/stats 页）----
//
// 分桶在服务端做完，这里只描述形状（src/storage/stats.py:aggregate）。
// 注意 drafted 与 submitted 永远分开：BOSS 的草稿对方收不到，不能合并成「投递数」。

export type StatsRange = "today" | "24h" | "7d" | "30d" | "all";

export interface StatsBucket {
  /** 桶键：小时桶 `2026-11-25T14`，天桶 `2026-11-25` */
  key: string;
  label: string;
  submitted: number;
  drafted: number;
  skipped: number;
  ai_calls: number;
  ai_duration_ms: number;
  tokens_in: number;
  tokens_out: number;
  collects: number;
  screens: number;
  /** 该桶采集到的岗位条数（柱状图右侧那根柱） */
  collected_count: number;
  by_platform: Record<
    string,
    { submitted: number; drafted: number; skipped: number }
  >;
}

export interface StatsTotals {
  submitted: number;
  drafted: number;
  skipped: number;
  /** 真动过手但没成的次数（闸门拦下的不算） */
  failed: number;
  attempts: number;
  /** (submitted + drafted) / attempts；没有动作时为 null */
  success_rate: number | null;
  today_submitted: number;
  today_drafted: number;
  avg_duration_ms: number | null;
  ai_calls: number;
  collects: number;
  screens: number;
  tokens_in: number;
  tokens_out: number;
  /** 没配单价表时为 null —— 不编金额 */
  cost: number | null;
}

export interface StatsHeatCell {
  date: string;
  submitted: number;
  drafted: number;
  skipped: number;
  by_platform: Record<
    string,
    { submitted: number; drafted: number; skipped: number }
  >;
}

export interface StatsHeatmap {
  start: string;
  end: string;
  cells: StatsHeatCell[];
}

export interface StatsResponse {
  ok: boolean;
  error?: string;
  range: StatsRange;
  platform: string;
  granularity: "hour" | "day";
  /** 当前区间里出现过的平台（可能为空） */
  platforms: string[];
  buckets: StatsBucket[];
  totals: StatsTotals;
  heatmap: StatsHeatmap;
  event_count: number;
  /** 读取事件流时跳过的坏行数 */
  bad_lines?: number;
}

export const api = {
  getPlatforms: () =>
    jsonFetch<{ ok: boolean; platforms: PlatformInfo[] }>("/api/platforms"),

  getStats: (range: StatsRange, platform: string) =>
    jsonFetch<StatsResponse>(
      "/api/stats" +
        `?range=${encodeURIComponent(range)}` +
        `&platform=${encodeURIComponent(platform)}`
    ),

  getConfig: (browser = "chrome") =>
    jsonFetch<EngineConfig>(`/api/config?browser_type=${browser}`),
  start: (params: StartParams) =>
    jsonFetch<{ ok: boolean; error?: string; task_id?: string }>("/api/start", {
      method: "POST",
      body: JSON.stringify(params),
    }),
  stop: (taskId?: string) =>
    jsonFetch<{ ok: boolean }>("/api/stop" + taskQuery(taskId), { method: "POST" }),
  pause: (taskId?: string) =>
    jsonFetch<{ ok: boolean }>("/api/pause" + taskQuery(taskId), { method: "POST" }),
  resume: (taskId?: string) =>
    jsonFetch<{ ok: boolean }>("/api/resume" + taskQuery(taskId), { method: "POST" }),
  getStatus: (taskId?: string) =>
    jsonFetch<{
      running: boolean;
      state: string;
      progress: any;
      task_id?: string;
      pending_action: { kind: string; reason?: string } | null;
      /** 失败段（ADR-0013）；老后端没有这个字段 */
      failed_stage?: string;
    }>("/api/status" + taskQuery(taskId)),
  ack: (payload = "", taskId?: string) =>
    jsonFetch<{ ok: boolean }>("/api/ack" + taskQuery(taskId), {
      method: "POST",
      body: JSON.stringify({ payload }),
    }),
  getResults: (date?: string, outputDir?: string, platform?: string) => {
    const query = [
      date ? `date=${encodeURIComponent(date)}` : "",
      outputDir ? `output_dir=${encodeURIComponent(outputDir)}` : "",
      platform ? `platform=${encodeURIComponent(platform)}` : "",
    ]
      .filter(Boolean)
      .join("&");
    return jsonFetch<ResultsResponse>("/api/results" + (query ? "?" + query : ""));
  },
  getCities: () => jsonFetch<{ cities: City[] }>("/api/cities"),
  refreshCities: (browser = "chrome") =>
    jsonFetch<{ ok: boolean; error?: string; cities: City[] }>(
      `/api/cities/refresh?browser_type=${browser}`,
      { method: "POST" }
    ),
  saveConfig: (body: {
    browser_type: string;
    browser_path?: string | null;
    output_dir?: string | null;
  }) =>
    jsonFetch<{ ok: boolean; browser_path: string; output_dir: string }>(
      "/api/config",
      { method: "POST", body: JSON.stringify(body) }
    ),
  getStartParams: (platform?: string) =>
    jsonFetch<Partial<StartParams>>("/api/start-params" + platformQuery(platform)),
  /** 平台同时放 query 和 body：后端在哪一边读都能生效。 */
  saveStartParams: (params: Partial<StartParams>, platform?: string) =>
    jsonFetch<{ ok: boolean }>("/api/start-params" + platformQuery(platform), {
      method: "POST",
      body: JSON.stringify(platform ? { ...params, platform } : params),
    }),
  resetStartParams: (platform?: string) =>
    jsonFetch<{ ok: boolean }>("/api/start-params/reset" + platformQuery(platform), {
      method: "POST",
    }),

  // ---- 目标（ADR-0020 / YS-10）----

  getGoals: () =>
    goalFetch<{ ok: boolean; goals?: Goal[]; error?: string }>("/api/goals", "GET"),

  createGoal: (body: GoalDraft) =>
    goalFetch<{ ok: boolean; goal?: Goal; error?: string }>("/api/goals", "POST", body),

  patchGoal: (id: string, patch: GoalPatch) =>
    goalFetch<GoalPatchResult>(`/api/goals/${encodeURIComponent(id)}`, "PATCH", patch),

  getGoalVersions: (id: string) =>
    goalFetch<{ ok: boolean; versions: { version: number; hard_conditions: Record<string, unknown>; created_at: number }[] }>(
      `/api/goals/${encodeURIComponent(id)}/versions`,
      "GET",
    ),

  // ---- 目标偏好（YS-17）----

  getGoalPreferences: (id: string) =>
    goalFetch<PreferencesPayload>(
      `/api/goals/${encodeURIComponent(id)}/preferences`,
      "GET",
    ),

  changeGoalPreference: (
    id: string,
    body: { entry_id: string; revision: number; op: "confirm" | "correct"; value?: string },
  ) =>
    goalFetch<PreferenceMutationResult>(
      `/api/goals/${encodeURIComponent(id)}/preferences/change`,
      "POST",
      body,
    ),

  revertGoalPreference: (id: string, body: { entry_id: string; revision: number }) =>
    goalFetch<PreferenceMutationResult>(
      `/api/goals/${encodeURIComponent(id)}/preferences/revert`,
      "POST",
      body,
    ),

  deleteGoalPreference: (id: string, body: { entry_id: string; revision: number }) =>
    goalFetch<PreferenceMutationResult>(
      `/api/goals/${encodeURIComponent(id)}/preferences/delete`,
      "POST",
      body,
    ),

  setPreferencesLearning: (enabled: boolean) =>
    goalFetch<PreferencesLearningResult>("/api/preferences/learning", "POST", {
      learning: enabled,
    }),

  // ---- 目标计划（YS-19）----
  // 契约来自 work/legion/echo-ys19-ui.md；Charlie R3 后端未落地前界面按此桩接。

  getGoalPlans: (goalId: string) =>
    goalFetch<GoalPlansResult>(
      `/api/goals/${encodeURIComponent(goalId)}/plans`,
      "GET",
    ),

  getPlan: (planId: string) =>
    goalFetch<{ ok: boolean; plan?: GoalPlan; error?: string }>(
      `/api/plans/${encodeURIComponent(planId)}`,
      "GET",
    ),

  pausePlan: (planId: string) =>
    goalFetch<PlanMutationResult>(
      `/api/plans/${encodeURIComponent(planId)}/pause`,
      "POST",
    ),

  resumePlan: (planId: string) =>
    goalFetch<PlanMutationResult>(
      `/api/plans/${encodeURIComponent(planId)}/resume`,
      "POST",
    ),

  // ---- 首页快照（YS-20：只读，零模型调用、零平台访问）----
  //
  // 工单契约写 `{ok, snapshot}`，Charlie R1 的真实后端直接返回裸快照
  // （`src/workspace_service.py` 的 return 没有外层包装）。类型两者都收，
  // 归一化交给 `utils/homeWorkspace.normalizeSnapshot`，不在调用处各自猜。

  getWorkspaceSnapshot: (params: {
    goalId?: string;
    version?: number | null;
    limit?: number;
    jobsCursor?: string;
    pendingCursor?: string;
    progressCursor?: string;
  } = {}) => {
    const query = [
      params.goalId ? `goalId=${encodeURIComponent(params.goalId)}` : "",
      params.version ? `version=${encodeURIComponent(String(params.version))}` : "",
      params.limit ? `limit=${encodeURIComponent(String(params.limit))}` : "",
      params.jobsCursor ? `jobsCursor=${encodeURIComponent(params.jobsCursor)}` : "",
      params.pendingCursor
        ? `pendingCursor=${encodeURIComponent(params.pendingCursor)}`
        : "",
      params.progressCursor
        ? `progressCursor=${encodeURIComponent(params.progressCursor)}`
        : "",
    ]
      .filter(Boolean)
      .join("&");
    return goalFetch<WorkspaceSnapshotPayload>(
      "/api/workspace/snapshot" + (query ? "?" + query : ""),
      "GET",
    );
  },

  // ---- 求职策略三档（YS-28）----
  //
  // 失败不抛：后端把 `VERSION_CONFLICT` / `NOT_FOUND` 放在 4xx 的
  // `{ok:false, code}` 里，goalFetch 原样返回 body，界面据 `code` 分支。

  getGoalStrategy: (goalId: string, version?: number | null) =>
    goalFetch<GoalStrategyResult>(
      `/api/goals/${encodeURIComponent(goalId)}/strategy` +
        (version ? `?version=${encodeURIComponent(String(version))}` : ""),
      "GET",
    ),

  putGoalStrategy: (goalId: string, body: { expected_version: number; strategy: StrategyName }) =>
    goalFetch<GoalStrategySetResult>(
      `/api/goals/${encodeURIComponent(goalId)}/strategy`,
      "PUT",
      body,
    ),

  // ---- 技能运行（YS-18：岗位匹配依据，只读，不提交申请、不发起沟通）----

  runSkill: (body: SkillRunBody) =>
    goalFetch<SkillRunResult>("/api/skills/run", "POST", body),

  // ---- AI 筛选 / 填充 ----

  aiScreen: (body: AiScreenBody) =>
    jsonFetch<AiScreenResult>("/api/ai/screen", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  aiFill: (body: AiFillBody) =>
    jsonFetch<AiFillResult>("/api/ai/fill", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  aiFillStatus: (taskId: string) =>
    jsonFetch<AiFillStatus>(
      `/api/ai/fill/status?task_id=${encodeURIComponent(taskId)}`,
    ),

  // ---- AI 配置（设置弹窗）----

  /** 生效中的 AI 配置。没有 key 字段，只有 has_key。 */
  getAiConfig: () => jsonFetch<AiConfig>("/api/ai/config"),

  /** 保存到加密存储。空 api_key = 不修改；ack_privacy 没确认过时后端回 400。 */
  saveAiConfig: (payload: AiConfigPayload) =>
    jsonFetchWithReason<{ ok: boolean; source: string }>("/api/ai/config", {
      method: "PUT",
      body: JSON.stringify(payload),
    }),

  /**
   * 发一条 max_tokens=1 的 chat 探活。
   *
   * 缺省字段走后端当前生效配置，所以界面上留空的项不用自己补。
   * 401/403 → `error_type: "auth"`，连不上 / 超时 → `"network"`，两者都是 HTTP 200。
   */
  testAiConnection: (payload: {
    base_url?: string;
    api_key?: string;
    model?: string;
  } = {}) =>
    jsonFetch<AiTestResult>("/api/ai/test", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  /**
   * 拉模型列表。只能带 base_url（密钥不进 query string），用的是已保存的 key。
   * 失败时 `models: []`，界面据此降级成手填。
   */
  listAiModels: (baseUrl?: string) =>
    jsonFetch<AiModelsResult>(
      "/api/ai/models" +
        (baseUrl ? `?base_url=${encodeURIComponent(baseUrl)}` : "")
    ),

  // ---- 提示词（系统提示词 + 用户模板）----

  /** 当前**生效**的提示词（默认或覆盖），直接填编辑框。 */
  getAiPrompts: () => jsonFetch<AiPromptsSnapshot>("/api/ai/prompts"),

  /**
   * 保存提示词，只发改过的那一半（`undefined` = 这一半不动）。
   * 占位符校验不过时后端回 400 + `errors`，这里抛 `AiValidationError`，界面逐条显示。
   */
  saveAiPrompts: (payload: PromptsPayload) =>
    jsonFetchErrors<{ ok: boolean } & AiPromptsSnapshot>("/api/ai/prompts", {
      method: "PUT",
      body: JSON.stringify(payload),
    }),

  /** 恢复默认 = 让后端删掉覆盖文件（不是写一份默认文本进去）。 */
  resetAiPrompts: (part: AiPromptPart) =>
    jsonFetchErrors<{ ok: boolean; removed: string[] } & AiPromptsSnapshot>(
      "/api/ai/prompts/reset",
      { method: "POST", body: JSON.stringify({ part }) }
    ),

  // ---- 简历库（路径引用，不复制文件）----

  getAiResumes: () => jsonFetch<AiResumesResult>("/api/ai/resumes"),

  /** 整表覆盖。不存在的路径**允许保存**（用户常常先录进去再放文件），只是列表标 `exists:false`。 */
  saveAiResumes: (payload: ResumesPayload) =>
    jsonFetchErrors<AiResumesResult>("/api/ai/resumes", {
      method: "PUT",
      body: JSON.stringify(payload),
    }),

  // ---- 自动更新（ADR-0014）----

  /** 启动时查一次是否有新版本；失败也只是「这次没查到」，不提示。 */
  checkUpdate: (signal?: AbortSignal) =>
    jsonFetch<UpdateInfo>("/api/update/check", { signal }),

  /** 起后台下载；真正的换包与重启由后端完成。 */
  applyUpdate: () =>
    jsonFetch<{ ok: boolean; error?: string }>("/api/update/apply", {
      method: "POST",
    }),

  /** 下载进度轮询。stage 到 restarting 后主进程会退出。 */
  updateStatus: () => jsonFetch<UpdateStatus>("/api/update/status"),

  /**
   * 弹 Windows 系统文件对话框选简历，只回路径。
   *
   * 后端会**阻塞**到用户关掉对话框（硬超时 120 秒），所以客户端多留 5 秒兜底：
   * 请求要是永远不返回，按钮会一直卡在「等待选择…」。超时抛出明确文案，
   * 既不能静默当成取消，也不能让界面没反应。
   */
  pickResumeFile: async (): Promise<PickResumeResult> => {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), PICK_RESUME_TIMEOUT_MS);
    try {
      return await jsonFetchErrors<PickResumeResult>("/api/ai/pick-resume", {
        method: "POST",
        signal: controller.signal,
      });
    } catch (e) {
      if ((e as Error)?.name === "AbortError") {
        throw new Error(PICK_RESUME_TIMEOUT_HINT);
      }
      throw e;
    } finally {
      clearTimeout(timer);
    }
  },
};

/** 后端硬超时 120 秒，客户端等 125 秒再判死，正常情况下都是后端先回。 */
export const PICK_RESUME_TIMEOUT_MS = 125_000;

/** 超时提示：说清楚「等的是谁、等了多久、现在算什么结果」。 */
export const PICK_RESUME_TIMEOUT_HINT = "等了 120 秒没选，已取消";

// ── 邮件设置（ADR-0010）────────────────────────────────────────────────
export interface EmailAttachmentInfo {
  path: string;
  name: string;
  size: number;
  exists: boolean;
}

export interface EmailSettings {
  ok: boolean;
  user: string;
  sender_name: string;
  github: string;
  host: string;
  port: number;
  use_tls: boolean;
  /** 只回有没有授权码，绝不回授权码本身 */
  has_password: boolean;
  /** env / secrets / file / none */
  source: string;
  /** 环境变量覆盖时，界面上改的值不生效 */
  env_override: boolean;
  env_keys: string[];
  suggestion: {
    recognized: boolean;
    host: string;
    port: number;
    use_tls: boolean;
    help_text: string;
    help_url: string;
  };
  demo_video: EmailAttachmentInfo;
  showcase_image: EmailAttachmentInfo;
  limits: { video_mb: number; image_mb: number };
  secret_store_error: string;
}

export interface EmailTestResult {
  ok: boolean;
  reason: string;
  error?: string;
  elapsed?: number;
}

export interface EmailSavePayload {
  user?: string;
  sender_name?: string;
  github?: string;
  host?: string;
  port?: number;
  use_tls?: boolean;
  password?: string;
  test?: boolean;
}

export const emailApi = {
  settings: () => jsonFetch<EmailSettings>("/api/email/settings"),

  save: (payload: EmailSavePayload) =>
    jsonFetch<{ ok: boolean; error?: string; warnings: string[]; test?: EmailTestResult }>(
      "/api/email/settings",
      { method: "POST", body: JSON.stringify(payload) },
    ),

  test: (payload: EmailSavePayload = {}) =>
    jsonFetchWithReason<EmailTestResult>("/api/email/test", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  pick: (kind: "video" | "image") =>
    jsonFetchErrors<{ ok?: boolean; cancelled?: boolean; error?: string } & EmailAttachmentInfo>(
      "/api/email/attachment/pick",
      { method: "POST", body: JSON.stringify({ kind }) },
    ),

  remove: (kind: "video" | "image") =>
    jsonFetch<{ ok: boolean; deleted: boolean }>("/api/email/attachment/remove", {
      method: "POST",
      body: JSON.stringify({ kind }),
    }),
};

// ---- 目标（ADR-0020 / YS-10）----

/** 目标 = 用户想找的工作，不是一次采集。字段名对齐 charlie-ys10 的固定契约。 */
export interface Goal {
  id: string;
  title: string;
  platform: string;
  city: string | null;
  query: string;
  work_mode: string | null;
  resume_path: string | null;
  hard_conditions: Record<string, unknown>;
  status: "active" | "paused";
  version: number;
  created_at: number;
  updated_at: number;
}

export interface WorkspaceSnapshotPayload {
  ok?: boolean;
  code?: string;
  error?: string;
  /** 工单契约的包装层；真实后端没有这一层 */
  snapshot?: import("./utils/homeWorkspace").WorkspaceSnapshot;
  goalId?: string | null;
  version?: number | null;
  asOf?: number | null;
  assistant?: boolean;
  jobs?: import("./utils/homeWorkspace").WorkspaceJob[];
  pending?: import("./utils/homeWorkspace").WorkspacePending[];
  progress?: import("./utils/homeWorkspace").WorkspaceProgress[];
  errors?: import("./utils/homeWorkspace").WorkspaceSectionError[];
}

/** GET /api/goals/{id}/strategy：缺行按 balanced 读取，带当前版本号。 */
export interface GoalStrategyResult {
  ok: boolean;
  code?: string;
  error?: string;
  goal_id?: string;
  version?: number;
  strategy?: StrategyName;
  current_version?: number;
}

/** PUT /api/goals/{id}/strategy：成功升版 + 旧计划待复核，失败带 code。 */
export interface GoalStrategySetResult {
  ok: boolean;
  code?: string;
  error?: string;
  goal_id?: string;
  version?: number;
  previous_version?: number;
  strategy?: StrategyName;
  previous_strategy?: StrategyName;
  changed?: boolean;
  needs_review_plans?: string[];
  review_required?: boolean;
  current_version?: number;
}

export interface GoalDraft {
  /** 独立请求标识：双击 / 重放不重复建目标（YS-25，后端按号幂等） */
  request_id?: string;
  title: string;
  platform: string;
  city?: string | null;
  query?: string;
  work_mode?: string | null;
  resume_path?: string | null;
  hard_conditions?: Record<string, unknown>;
}

export interface GoalPatch extends Partial<GoalDraft> {
  status?: "active" | "paused";
  confirm?: boolean;
}

/**
 * PATCH 的三种结局都要读得懂：真的保存了 / 需要确认（不是失败）/ 真失败。
 * `NEED_CONFIRM` 不能当成异常抛掉，否则界面会把「请确认」说成「保存失败」。
 */
export interface GoalPatchResult {
  ok: boolean;
  goal?: Goal;
  code?: string;
  changed?: string[];
  current_version?: number;
  next_version?: number;
  error?: string;
}

/**
 * YS-17：目标下的结构化偏好。推测项带来源与衰减权重；确认项不衰减。
 * 后端读取返回 `preferences`（契约草图写 `entries`，组件两者都认）。
 */
export interface PreferenceSource {
  job_id?: string | null;
  feedback_id?: string | null;
  available?: boolean;
}

export interface PreferenceEntry {
  id: string;
  goal_id: string;
  revision: number;
  kind: "confirmed" | "inferred";
  key: string;
  pref_key?: string;
  value: string;
  pref_value?: string;
  source?: PreferenceSource | null;
  confidence: number;
  initial_confidence?: number;
  weight: number;
  current_confidence?: number;
  observed_at: number;
  usable?: boolean;
  blocked_by?: string[];
}

export interface PreferencesPayload {
  ok: boolean;
  goal_id?: string;
  learning?: boolean;
  learning_enabled_at?: number | null;
  preferences?: PreferenceEntry[];
  entries?: PreferenceEntry[];
  code?: string;
  error?: string;
}

export interface PreferenceMutationResult {
  ok: boolean;
  preference?: PreferenceEntry & {
    deleted?: boolean;
    mode?: string;
  };
  code?: string;
  error?: string;
  current_revision?: number;
}

export interface PreferencesLearningResult {
  ok: boolean;
  learning?: boolean;
  enabled_at?: number | null;
  code?: string;
  error?: string;
}

// ---- 目标计划（YS-19）----
// 形状以 `server/routes_plans.py` + `src/planner_service.py:_plan()` 为准：
// 计划 = {id, goalId, goalVersion, eventId, state, createdAt, dueAt, steps[], rationale, runs}
// 步骤 = {id, skill, skillVersion, jobId, after[]}；`runs` 是 步骤 id → 任务 id 的映射。
// 后端**没有** `cause` / `next` / `excluded_reasons`，前端不得编造。

export type PlanState =
  | "ready"
  | "running"
  | "paused"
  | "done"
  | "failed"
  | "obsolete";

export interface PlanStep {
  /** 步骤 ID；依赖（after）与 runs 映射都以它为准 */
  id: string;
  skill: string;
  skillVersion?: number;
  /** 步骤指向的候选岗位 */
  jobId?: string;
  /** 依赖的前置步骤 ID */
  after?: string[];
}

export interface GoalPlan {
  id: string;
  goalId: string;
  goalVersion: number;
  eventId?: string;
  state: PlanState;
  /** 步骤 id → 任务 id；有映射说明该步已启动（不等于成功） */
  runs: Record<string, string>;
  steps: PlanStep[];
  rationale?: string | null;
  createdAt: number;
  dueAt?: number;
  [k: string]: unknown;
}

export interface GoalPlansResult {
  ok: boolean;
  /** 路由回包里的目标 id 是 snake_case */
  goal_id?: string;
  plans?: GoalPlan[];
  code?: string;
  error?: string;
}

export interface PlanMutationResult {
  ok: boolean;
  plan?: GoalPlan;
  code?: string;
  error?: string;
}

// ---- 技能运行（YS-18）----

export interface SkillRunBody {
  skill: string;
  skillVersion: number;
  goalId: string;
  goalVersion: number;
  jobId: string;
  taskId?: string;
}

export interface SkillEvidence {
  field?: string;
  value?: unknown;
}

export interface SkillReason {
  text?: string;
  rule?: string;
  field?: string;
  value?: unknown;
  evidence?: SkillEvidence;
  matched?: boolean;
  eligible?: boolean;
  kind?: string;
  [k: string]: unknown;
}

export interface SkillRunResult {
  ok: boolean;
  code?: string;
  error?: string;
  stage?: string;
  path?: string;
  traceId?: string;
  fields?: string[];
  score?: number;
  reasons?: SkillReason[];
  mismatches?: SkillReason[];
  violations?: SkillReason[];
  conflicts?: SkillReason[];
  unknown?: Array<string | Record<string, unknown>>;
  skill?: string;
  skillVersion?: number;
  goalId?: string;
  goalVersion?: number;
  jobId?: string;
  taskId?: string;
  evaluation?: Record<string, unknown>;
  durationMs?: number;
  [k: string]: unknown;
}

/**
 * 生效的默认简历**路径**。`/api/ai/resumes` 只给标签（`default_resume` 是 label），
 * 目标要存的是路径，所以从行里挑。YS-10：目标建出来时把简历一起存下，
 * 两个目标才能是不同简历。
 *
 * 读不到就回 `null`：简历是选填，不因为它没配（或接口暂不可用）就拦下保存目标；
 * 结果是目标上「简历 未指定」，界面上看得见，不会冒充有简历。
 */
export async function defaultResumePath(): Promise<string | null> {
  try {
    const res = await api.getAiResumes();
    const rows = res.resumes || [];
    const row = rows.find((r) => r.is_default) || rows.find((r) => r.exists) || null;
    return row?.path || null;
  } catch {
    return null;
  }
}

/**
 * 目标相关的请求**不抛 HTTP 错误**：后端把 `NEED_CONFIRM` 和 404 都放在
 * `{ok:false,...}` 里，调用方要按 `ok`/`code` 分流，不能让 4xx 变成一句
 * “409 Conflict”。只有连不上时抛。
 */
async function goalFetch<T>(url: string, method: string, body?: unknown): Promise<T> {
  let res: Response;
  try {
    res = await reachableFetch(url, {
      method,
      headers: { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new Error("连接中断，目标未保存");
  }
  const data = await res.json().catch(() => null);
  if (data && typeof data === "object") return data as T;
  throw new Error(`${res.status} ${res.statusText}`);
}

/** 上传简历 PDF：后端复制进简历目录并抽文本（ADR-0010 的延伸）。 */
export interface ResumeUploadResult {
  ok: boolean;
  cancelled?: boolean;
  error?: string;
  entry?: { label: string; path: string; keywords: string[] };
  needs_text?: boolean;
  chars?: number;
}

export const resumeApi = {
  upload: () =>
    jsonFetchWithReason<ResumeUploadResult>("/api/ai/resume/upload", { method: "POST" }),

  saveText: (path: string, text: string) =>
    jsonFetchWithReason<{ ok: boolean; chars?: number; error?: string }>(
      "/api/ai/resume/text",
      { method: "POST", body: JSON.stringify({ path, text }) },
    ),
};

// ---- 岗位与复核历史：导入 / 核对 / 切换（YS-09，ADR-0020 决策 10、13）----
//
// 这些接口的失败**不抛 HTTP 异常**：后端把 `SOURCE_CHANGED` / `DIFF_BLOCKED`
// 这类错误码放在 4xx 的 `{ok:false, error, detail}` 里，界面必须原样显示错误码
// 和下一步，而不是一句「409 Conflict」。只有连不上本地服务时抛。

export type HistoryWriter = "legacy" | "sqlite";

/** 一条差异：按平台 + 稳定键定位，`source` 是源文件、`target` 是候选区。 */
export interface HistoryDiff {
  platform?: string;
  source_id?: string;
  file?: string;
  field?: string;
  source?: unknown;
  target?: unknown;
  [k: string]: unknown;
}

export interface HistoryFileRow {
  file?: string;
  kind?: string;
  platform?: string;
  /** 真接口扫描到的行数 / 键数 */
  rows?: number;
  /** 老桩用过的别名 */
  count?: number;
  sha256?: string;
  [k: string]: unknown;
}

/** `platforms` 的两种形状：真接口给对象（带文件/岗位数），旧契约给字符串。 */
export interface HistoryPlatformRow {
  platform?: string;
  name?: string;
  files?: number;
  jobs?: number;
  [k: string]: unknown;
}

/** `GET /api/history/inspect` 的只读清单。`can_switch` 由后端算，前端不自行推断。 */
export interface HistoryInspectReport {
  batch_id: string;
  writer: HistoryWriter;
  checked_at: number;
  can_switch: boolean;
  /** 真接口给 `{platform, files, jobs}`；旧契约给字符串，界面两种都渲染 */
  platforms: (HistoryPlatformRow | string)[];
  files: HistoryFileRow[];
  jobs: number;
  unrecognized: unknown[];
  diffs: HistoryDiff[];
  [k: string]: unknown;
}

export interface HistoryRoute {
  platform: string;
  writer: HistoryWriter;
  batch_id: string;
  activated_at: number;
}

export interface HistoryFailure {
  ok: false;
  error: string;
  detail?: string;
}

export type HistoryInspectResponse = { ok: true; report: HistoryInspectReport } | HistoryFailure;
/** `staged` 按契约是文件列表；老桩给数字也认，界面只显示条数。 */
export type HistoryStageResponse = { ok: true; staged: string[] | number; jobs: number } | HistoryFailure;
export type HistoryActivateResponse = { ok: true; route: HistoryRoute } | HistoryFailure;
export type HistoryRollbackResponse = { ok: true; route: HistoryRoute } | HistoryFailure;
export type HistoryDiscardResponse = { ok: true; discarded?: number | string[] } | HistoryFailure;
export type HistoryRouteResponse = { ok: true; route: HistoryRoute } | HistoryFailure;

async function historyFetch<T>(url: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await reachableFetch(url, init);
  } catch {
    throw new Error("连接中断，历史操作没有生效");
  }
  const data = await res.json().catch(() => null);
  if (data && typeof data === "object") {
    // 接口还没落地的老后端只给 FastAPI 的 `{"detail":"Not Found"}`：
    // 补一个显式错误码，别让界面显示「UNKNOWN」。
    if (!("ok" in data) && !("error" in data)) {
      const detail = (data as { detail?: unknown }).detail;
      return {
        ok: false,
        error: `HTTP_${res.status}`,
        detail: typeof detail === "string" ? detail : "",
      } as T;
    }
    return data as T;
  }
  return {
    ok: false,
    error: `HTTP_${res.status}`,
    detail: `${res.status} ${res.statusText}`,
  } as T;
}

export const historyApi = {
  inspect: () => historyFetch<HistoryInspectResponse>("/api/history/inspect"),
  stage: (batchId: string) =>
    historyFetch<HistoryStageResponse>("/api/history/stage", {
      method: "POST",
      body: JSON.stringify({ batch_id: batchId }),
    }),
  activate: (batchId: string) =>
    historyFetch<HistoryActivateResponse>("/api/history/activate", {
      method: "POST",
      body: JSON.stringify({ batch_id: batchId }),
    }),
  rollback: (platform: string) =>
    historyFetch<HistoryRollbackResponse>("/api/history/rollback", {
      method: "POST",
      body: JSON.stringify({ platform }),
    }),
  discard: (batchId: string) =>
    historyFetch<HistoryDiscardResponse>("/api/history/discard", {
      method: "POST",
      body: JSON.stringify({ batch_id: batchId }),
    }),
  getRoute: (platform: string) =>
    historyFetch<HistoryRouteResponse>(
      "/api/history/route?platform=" + encodeURIComponent(platform),
    ),
};

// ---- 审批与全局暂停（YS-12，ADR-0020 决策 12、15）--------------------
//
// 外部动作（发邮件、打开沟通）逐项确认：助手只能申请，批准/拒绝与解除暂停
// 只接受可信桌面入口（后端按 `actor` 判定，越权是 403 FORBIDDEN）。
//
// 失败语义与 historyApi 一致：**不抛 HTTP 异常**，把后端的稳定错误码
// （`code`，例如 `ALREADY_DECIDED` / `EXPIRED` / `PAUSED`）与文案一起回给界面；
// 只有连不上本地服务时才给 `NETWORK`。界面必须显示错误码，不能谎称成功。

export type ApprovalStatus =
  | "pending"
  | "approved"
  | "rejected"
  | "invalid"
  | "expired"
  | "consumed";

/** 附件：只要名字和字节数（服务端不落正文/文件内容）。 */
export interface ApprovalAttachment {
  name?: string;
  size?: number;
  [k: string]: unknown;
}

/**
 * 动作预览。契约里这是「权威草稿」的只读副本：
 * 邮件要齐 to / cc / bcc / subject / body / attachments 才算信息完整。
 */
export interface ApprovalPreview {
  to?: string[];
  cc?: string[];
  bcc?: string[];
  subject?: string;
  body?: string;
  attachments?: ApprovalAttachment[];
  [k: string]: unknown;
}

/**
 * 一条审批记录。字段名对齐 `src/approval_service.py` 的 `_public()`；
 * `preview` / `op` / `platform` / `account` 是可选的展示字段——当前后端还
 * 不回传动作内容，缺了就按「信息不全」禁用确认，不猜内容。
 */
export interface ApprovalRecord {
  id: string;
  task_id: string;
  seq: number;
  draft_rev: number;
  digest: string;
  status: ApprovalStatus;
  /** UTC 整数秒 */
  expires_at: number;
  decided_at?: number | null;
  decided_by?: string | null;
  consumed_at?: number | null;
  created_at?: number;
  /** 动作说明（例如 send_mail）；后端未回传时为空 */
  op?: string;
  platform?: string;
  account?: string;
  preview?: ApprovalPreview | null;
  [k: string]: unknown;
}

export interface ApprovalFailure {
  ok: false;
  /** 稳定错误码；连不上时是 `NETWORK`，老后端是 `HTTP_404` */
  code: string;
  detail: string;
  status: number;
}

export type ApprovalListResponse =
  | { ok: true; approvals: ApprovalRecord[] }
  | ApprovalFailure;
export type ApprovalOneResponse = { ok: true; approval: ApprovalRecord } | ApprovalFailure;
export type ControlStateResponse = { ok: true; paused: boolean } | ApprovalFailure;

async function approvalFetch<T>(url: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await reachableFetch(url, init);
  } catch {
    return {
      ok: false,
      code: "NETWORK",
      detail: "连不上本地服务，这一步没有生效，稍后重试",
      status: 0,
    } as T;
  }
  const data: any = await res.json().catch(() => null);
  if (data && typeof data === "object" && data.ok === true) return data as T;
  const rawCode = data && typeof data === "object" ? data.code : "";
  const rawDetail =
    (data && typeof data === "object" &&
      (data.error || (typeof data.detail === "string" ? data.detail : ""))) ||
    `${res.status} ${res.statusText}`;
  return {
    ok: false,
    // 老后端只给 FastAPI 的 `{"detail":"Not Found"}`：补显式状态码，别显示 UNKNOWN
    code: typeof rawCode === "string" && rawCode ? rawCode : `HTTP_${res.status}`,
    detail: String(rawDetail || ""),
    status: res.status,
  } as T;
}

function approvalBody(body: Record<string, unknown>): RequestInit {
  return { method: "POST", body: JSON.stringify(body) };
}

export const approvalApi = {
  /** 列出审批记录；`task_id` 可选，界面按目标分组用 `task_id`。 */
  list: (taskId?: string) =>
    approvalFetch<ApprovalListResponse>(
      "/api/approvals" + (taskId ? `?task_id=${encodeURIComponent(taskId)}` : ""),
    ),

  /** 申请审批（助手也走这条）；内容一变，旧的待审/已批记录立即作废。 */
  request: (body: Record<string, unknown>) =>
    approvalFetch<ApprovalOneResponse>("/api/approvals", approvalBody(body)),

  /** 人工批准 / 拒绝；只发一次，界面自己拦重复点击。 */
  decide: (id: string, decision: "approve" | "reject", draftRev: number) =>
    approvalFetch<ApprovalOneResponse>(
      `/api/approvals/${encodeURIComponent(id)}/decide`,
      approvalBody({ decision, draft_rev: draftRev }),
    ),
};

export const controlApi = {
  /** 全局暂停状态；控制行缺失时后端按暂停处理。 */
  get: () => approvalFetch<ControlStateResponse>("/api/control"),

  /** 全部暂停：暂停后新的外部动作一律等待（助手也允许紧急刹车）。 */
  pauseAll: () => approvalFetch<ControlStateResponse>("/api/control/pause_all", approvalBody({})),

  /** 解除暂停：助手调用 403，所以界面必须先二次确认再发。 */
  resumeAll: () =>
    approvalFetch<ControlStateResponse>("/api/control/resume_all", approvalBody({})),
};

// ── 运行状态 / 关窗与退出（YS-14）────────────────────────────────────
//
// 契约只在 UI 侧按 ADR-0020 与 YS-14 定义：自带 run_id 与 event_seq，旧 run_id 一律
// `409 STALE_RUN`。写 close_behavior 的端点契约里没写死，这里单独一个函数收口
// （`setCloseBehavior`），后端落定后只改这一处 URL。
export type RuntimePhase = "starting" | "active" | "stopping" | "stopped" | "interrupted";
export type CloseBehavior = "ask" | "tray" | "quit";
export type RuntimeWindowState = "visible" | "hidden";

export interface RuntimeState {
  ok: true;
  run_id: string;
  phase: RuntimePhase;
  window: RuntimeWindowState;
  paused: boolean;
  /** 待确认（审批）数 */
  pending: number;
  event_seq: number;
  /** 正在执行的步骤数；start / hide 之后才可能有值，缺了就说不知道 */
  inflight?: number;
  tray_available?: boolean;
  close_behavior?: CloseBehavior;
  /** UTC 整数秒：最后一次检查点写入时间 */
  last_saved_at?: number | null;
}

export type RuntimeStateResponse = RuntimeState | ApprovalFailure;
export type RuntimeCommandResponse = RuntimeState | ApprovalFailure;

export const runtimeApi = {
  /** 当前运行状态；关窗弹窗和设置页都读这一份。 */
  state: () => approvalFetch<RuntimeStateResponse>("/api/runtime/state"),

  /**
   * hide / show / quit。`request_id` 由界面生成并复用：同一请求重放不重复触发
   * 关闭流程（quit 只回当前进度）。`run_id` 是旧的就 409 STALE_RUN。
   */
  command: (body: {
    request_id: string;
    action: "hide" | "show" | "quit";
    run_id: string;
  }) => approvalFetch<RuntimeCommandResponse>("/api/runtime/command", approvalBody(body)),

  /** 记住关窗行为；只允许在用户勾选「记住我的选择」并确认后调用。 */
  setCloseBehavior: (behavior: CloseBehavior) =>
    approvalFetch<RuntimeStateResponse>("/api/runtime/close-behavior", approvalBody({ behavior })),
};


// ── 多平台岗位检索（YS-23）─────────────────────────────────────────
//
// 契约（work/legion/echo-ys23a-ui.md 抄自 YS-23 工单，Charlie R2 实现）：
//
//   POST /api/discovery/search              → {ok, search_id, sources}
//   GET  /api/discovery/search/{id}         → {ok, search_id, sources}
//   POST /api/discovery/search/{id}/retry   → {ok, sources}
//   POST /api/discovery/search/{id}/cancel  → {ok}
//
// 一条不变量写在类型上：**读回包必须带 search_id**。界面靠它丢弃迟到回包
// （切了关键词之后旧请求的响应必须整包扔掉，不能混进新结果）。
export type DiscoveryStatus =
  | "queued"
  | "running"
  | "ok"
  | "failed"
  | "login_required"
  | "manual_required"
  | "cancelled";

export interface DiscoverySource {
  platform: string;
  /** 该来源本次的任务号；来源没起来时可能缺 */
  task_id?: string | null;
  status: DiscoveryStatus;
  /** 来源不支持的硬条件（如小红书不支持学历），逐项列出，不静默丢弃 */
  unsupported?: string[];
  /** 失败 / 未登录的原因原文；成功时缺省 */
  error?: string | null;
  /** 手动路线提示（manual_required 时给用户看的那句话） */
  message?: string | null;
  /** POST 返回摘要；GET 另有本次来源明细。 */
  result_count?: number;
  results?: Job[];
}

export interface DiscoverySearchResponse {
  ok: boolean;
  search_id: string;
  sources: DiscoverySource[];
  error?: string;
}

export interface DiscoveryRetryResponse {
  ok: boolean;
  sources?: DiscoverySource[];
  error?: string;
}

export interface DiscoveryConditions {
  query: string;
  city: string;
  platforms: string[];
  /** 薪资下限，元/月；null / 缺省表示不限 */
  min_monthly_cny?: number | null;
  experience: string[];
  degrees: string[];
}

export const discoveryApi = {
  /** 发起一次检索；得到 search_id 后所有后续请求都按它走。 */
  start: (conditions: DiscoveryConditions) =>
    jsonFetchWithReason<DiscoverySearchResponse>("/api/discovery/search", {
      method: "POST",
      body: JSON.stringify(conditions),
    }),

  /** 读本次任务的逐来源状态（含 results）；换关键词后旧 id 的回包要丢掉。 */
  status: (searchId: string) =>
    jsonFetchWithReason<DiscoverySearchResponse>(
      `/api/discovery/search/${encodeURIComponent(searchId)}`
    ),

  /** 只重试这些来源（失败 / 未登录），其他来源不动。 */
  retry: (searchId: string, platforms: string[]) =>
    jsonFetchWithReason<DiscoveryRetryResponse>(
      `/api/discovery/search/${encodeURIComponent(searchId)}/retry`,
      { method: "POST", body: JSON.stringify({ platforms }) }
    ),

  /** 只停本次任务；带 platform 就只停该来源。 */
  cancel: (searchId: string, platform?: string) =>
    jsonFetchWithReason<{ ok: boolean }>(
      `/api/discovery/search/${encodeURIComponent(searchId)}/cancel`,
      { method: "POST", body: JSON.stringify(platform ? { platform } : {}) }
    ),
};

// ── 上下文对话与目标变更（YS-21）─────────────────────────────────
//
// 契约**照抄后端实现**（`server/routes_chat.py` + `src/chat_service.py`），不是工单
// 草图的 `PREVIEW_STALE`：
//
//   POST /api/chat/preview        → {ok, previewId, before, patch, expiresAt,
//                                    changed, hardChange, requiresConfirm, stopsActivePlans}
//   POST /api/goals/{id}/confirm  → {ok, goalId, savedVersion}
//   取消                          → **没有取消路由**，取消就是前端零请求丢掉草稿
//
// 错误按 code 分支，不解析文案。真实码是这四个（工单草图里的 PREVIEW_STALE 不存在）：
//   PREVIEW_INVALID / PREVIEW_EXPIRED / PREVIEW_PATCH_MISMATCH / VERSION_CONFLICT

export interface ChatPreview {
  previewId: string;
  /** 已保存值（只含目标公开字段，不含简历 / 其他岗位） */
  before: Record<string, unknown>;
  /** 候选变更；编辑后的重新签发会带回最终的 patch */
  patch: Record<string, unknown>;
  /** Unix 秒（UTC 整数） */
  expiresAt: number;
  changed?: boolean;
  hardChange?: boolean;
  requiresConfirm?: boolean;
  /** true = 这次变更会让在跑的旧计划停止，界面必须说出来 */
  stopsActivePlans?: boolean;
}

export interface ChatPreviewResult extends Partial<ChatPreview> {
  ok: boolean;
  code?: string;
  error?: string;
  expiresAt?: number;
}

export interface ChatConfirmResult {
  ok: boolean;
  code?: string;
  error?: string;
  goalId?: string;
  savedVersion?: number;
  /** 版本冲突时后端带回的当前版本 */
  current_version?: number;
}

export const chatApi = {
  /** 生成候选变更预览；带 previewId + patch 时由服务重新签发（旧凭据立刻失效）。 */
  preview: (body: {
    goalId: string;
    version: number;
    jobId?: string;
    message?: string;
    previewId?: string;
    patch?: Record<string, unknown>;
  }) => goalFetch<ChatPreviewResult>("/api/chat/preview", "POST", body),

  /** 只有用户点确认才走到这里；幂等靠 requestId（同请求重放不重复升版）。 */
  confirm: (
    goalId: string,
    body: {
      previewId: string;
      requestId: string;
      goalId: string;
      expectedVersion?: number;
      patch?: Record<string, unknown>;
    },
  ) =>
    goalFetch<ChatConfirmResult>(
      `/api/goals/${encodeURIComponent(goalId)}/confirm`,
      "POST",
      body,
    ),
};

// ── 一句话检索解析（YS-25）───────────────────────────────────────
//
//   POST   /api/discovery/parse              → {ok, status, preview_id, expires_at,
//                                               query, city, min_monthly_cny,
//                                               exclusions, unresolved}
//   DELETE /api/discovery/parse/{preview_id}  → {ok, cancelled}
//
// **模型不可用不是失败**：后端回 `ok:true` + `status:"manual_fallback"` +
// `code:"MANUAL_FALLBACK"`。界面按 status 判定，别看 ok。

export interface NlParsePreview {
  preview_id: string | null;
  expires_at: number | null;
  query: string;
  city: string;
  min_monthly_cny: number | null;
  exclusions: string[];
  /** 没听懂的条件名；界面要逐项追问（例如「25以上」缺单位） */
  unresolved: string[];
}

export interface NlParseResult extends NlParsePreview {
  ok: boolean;
  /** parsed | manual_fallback */
  status: string;
  fallback?: boolean;
  code?: string;
  reason?: string;
  error?: string;
}

export const nlApi = {
  /** 只解析用户输入，不搜索、不写目标、不发简历。 */
  parse: (text: string) =>
    goalFetch<NlParseResult>("/api/discovery/parse", "POST", { text }),

  /** 取消预览只释放服务端内存项；不写目标，也不代表一次保存。 */
  cancelPreview: (previewId: string) =>
    goalFetch<{ ok: boolean; cancelled?: boolean }>(
      `/api/discovery/parse/${encodeURIComponent(previewId)}`,
      "DELETE",
    ),
};

// ---- 岗位库检索（YS-24 / YS-26）：只读本地库，不连浏览器、不改复核状态 ----

/** 列表一行：`updated_at` 是岗位更新时间（Unix 秒），**不是**投递时间。 */
export interface LibraryJob {
  job_id: string;
  platform: string;
  source_id?: string | null;
  title: string;
  company: string;
  updated_at: number;
  submitted: boolean;
  drafted: boolean;
  claim_state?: string | null;
  /** submitted / drafted / unknown / pending / new */
  status: string;
}

export interface LibraryJobsResponse {
  ok: boolean;
  items: LibraryJob[];
  total: number;
  /** 空 = 没有下一页；过滤条件变了必须从空游标重新开始 */
  next_cursor: string | null;
}

export interface LibraryJobsQuery {
  q?: string;
  /** 只传后端支持的 submitted / drafted / unknown，空串 = 全部 */
  status?: string;
  platform?: string;
  limit?: number;
  cursor?: string | null;
}

/**
 * 详情（契约见 work/legion/charlie-ys26b.md）：
 * `can_open_original` 由服务端按平台白名单校验后才为 true，前端只认这个布尔值，
 * 不自己用 encrypt_job_id 拼链接。缺链接时 `original_url` 不返回。
 */
export interface LibraryJobDetail {
  job_id: string;
  platform: string;
  snapshot_at?: string | null;
  submitted?: boolean;
  can_open_original?: boolean;
  original_url?: string;
  [k: string]: any;
}

export interface LibraryDetailResponse {
  ok: boolean;
  detail: LibraryJobDetail;
}

export const libraryApi = {
  /** 历史岗位检索：同一只读快照算 total 与分页，`updated_at DESC, id DESC`。 */
  jobs: (params: LibraryJobsQuery = {}) => {
    const sp = new URLSearchParams();
    if (params.q && params.q.trim()) sp.set("q", params.q.trim());
    if (params.status) sp.set("status", params.status);
    if (params.platform) sp.set("platform", params.platform);
    if (typeof params.limit === "number") sp.set("limit", String(params.limit));
    if (params.cursor) sp.set("cursor", params.cursor);
    const qs = sp.toString();
    return jsonFetchWithReason<LibraryJobsResponse>(
      `/api/library/jobs${qs ? `?${qs}` : ""}`
    );
  },

  /** 岗位详情：只读本地快照；点行才调，切换行按 job_id 丢弃迟到回包。 */
  detail: (jobId: string) =>
    jsonFetchWithReason<LibraryDetailResponse>(
      `/api/library/jobs/${encodeURIComponent(jobId)}/detail`
    ),
};

// ============================================================================
// 批量工作台（YS-27 / ADR-0021）
// ============================================================================

/**
 * 四种批量动作。**没有**「批量授权发送」：站内只填不发、邮件逐份确认（ADR-0021），
 * 所以这里不提供任何会直接对外发送的动作。
 */
export type WorkbenchAction = "review" | "favorite" | "prepare" | "enqueue";

export interface WorkbenchBatchItem {
  job_id: string;
  /** done / skipped / failed；pending 是落库中间态，正常回包里不该出现 */
  result: string;
  /** 后端稳定短码：REVIEWED / ALREADY_SUBMITTED / CLAIM_PENDING / NEEDS_VERIFICATION ... */
  reason?: string | null;
  /** prepare 成功时存在；历史仅有 drafted 标记时缺失。 */
  draft_text?: string;
  updated_at?: number;
}

/** 由 counts 派生（server/src/workbench_service.py::_batch）。 */
export type WorkbenchBatchState =
  | "pending"
  | "done"
  | "skipped"
  | "failed"
  | "partial";

export interface WorkbenchBatch {
  request_id: string;
  action: WorkbenchAction;
  /** 冻结时的提交顺序，回放比较按顺序，前端不要重排 */
  job_ids?: string[];
  created_at?: number;
  state?: WorkbenchBatchState;
  counts?: { total?: number; done?: number; skipped?: number; failed?: number };
  items: WorkbenchBatchItem[];
}

export interface WorkbenchBatchResponse {
  ok: boolean;
  /** true = 同 request_id 命中上次结果，后端没有再跑一遍（幂等回放） */
  replayed?: boolean;
  batch: WorkbenchBatch;
}

export interface WorkbenchBoardQuery {
  bucket?: string;
  limit?: number;
  cursor?: string | null;
}

/**
 * 看板行（server/src/workbench_service.py::_board_item）。
 * 不是完整 `LibraryJob`：只带看板要展示的列加几个布尔标记。
 */
export interface WorkbenchBoardItem {
  job_id: string;
  platform: string;
  title: string;
  company: string;
  updated_at: number;
  submitted: boolean;
  drafted: boolean;
  claim_state: string | null;
  status: string;
  favorited: boolean;
  reviewed: boolean;
  enqueued: boolean;
  bucket: string;
}

export interface WorkbenchBoardResponse {
  ok: boolean;
  bucket: string;
  items: WorkbenchBoardItem[];
  total: number;
  next_cursor: string | null;
  /** 五桶计数（review / prepare / enqueue / verify / submitted）；空 bucket 也返回 */
  counts?: Record<string, number>;
}

export const workbenchApi = {
  /**
   * 建批次：request_id 由前端生成并冻结提交内容，后端按号幂等去重
   * （同号不同内容拒绝）。失败用 jsonFetchWithReason，好让 400 的原因露在界面上。
   */
  createBatch: (body: {
    request_id: string;
    action: WorkbenchAction;
    job_ids: string[];
  }) =>
    jsonFetchWithReason<WorkbenchBatchResponse>("/api/workbench/batches", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  /** 按 request_id 找回批次逐项结果（刷新后核对用）。 */
  batch: (requestId: string) =>
    jsonFetchWithReason<WorkbenchBatchResponse>(
      `/api/workbench/batches/${encodeURIComponent(requestId)}`
    ),

  /**
   * 桶视图（待复核 / 待准备 / 待投递 / 待核实 / 已投递）。
   * 本片列表仍走 `libraryApi.jobs`（交付要求），桶视图留给下一片接线。
   */
  board: (params: WorkbenchBoardQuery = {}) => {
    const sp = new URLSearchParams();
    if (params.bucket) sp.set("bucket", params.bucket);
    if (typeof params.limit === "number") sp.set("limit", String(params.limit));
    if (params.cursor) sp.set("cursor", params.cursor);
    const qs = sp.toString();
    return jsonFetchWithReason<WorkbenchBoardResponse>(
      `/api/workbench/board${qs ? `?${qs}` : ""}`
    );
  },

  /** 收藏用独立关系（不删岗位）：POST 加 / DELETE 取消。 */
  favorite: (jobId: string) =>
    jsonFetchWithReason<{ ok: boolean }>(
      `/api/workbench/favorites/${encodeURIComponent(jobId)}`,
      { method: "POST" }
    ),
  unfavorite: (jobId: string) =>
    jsonFetchWithReason<{ ok: boolean }>(
      `/api/workbench/favorites/${encodeURIComponent(jobId)}`,
      { method: "DELETE" }
    ),
};

// ---- AI 网关与预算账本（YS-16，金额单位：人民币微元整数）----
// 形状以 `server/routes_ai_gateway.py` + `src/model_gateway.py` 为准：
// GET /api/ai/gateway → {ok, gateway:{providers, routes, authorized, limits, goalLimits, frozen}, credentialsSource}
// GET /api/ai/usage   → {ok, usage:{utc, now, day, month, goals[]}}

export interface AiGatewayProvider {
  model: string;
  capabilities: string[];
  /** 每 1k token 输入 / 输出单价（微元） */
  inputMicroPer1k: number;
  outputMicroPer1k: number;
}

/** 三档全局额度（微元整数）；0 表示禁止付费。 */
export interface AiGatewayLimits {
  dailyMicro: number;
  monthlyMicro: number;
  goalMicro: number;
}

export interface AiGatewaySnapshot {
  /** 供应商按名字映射；授权在 authorized 里，缺键/非 true 一律按未授权 */
  providers: Record<string, AiGatewayProvider>;
  routes: Record<string, string>;
  authorized: Record<string, boolean>;
  limits: AiGatewayLimits;
  /** 每个目标单独的累计额度（目标 id → 微元）；缺省回落到 limits.goalMicro */
  goalLimits: Record<string, number>;
  frozen: string[];
}

export interface AiGatewayReply {
  ok: boolean;
  gateway: AiGatewaySnapshot;
  credentialsSource?: string;
  code?: string;
  error?: string;
}

/** PUT 只发后端接受的字段：`providers` / `authorized` 是**字典**，不是数组；额度是 `limits`。 */
export interface AiGatewaySavePayload {
  providers?: Record<string, Partial<AiGatewayProvider>>;
  authorized?: Record<string, boolean>;
  limits?: Partial<AiGatewayLimits>;
  goalLimits?: Record<string, number>;
  routes?: Record<string, string>;
  frozen?: string[];
}

export interface AiUsageBucket {
  /** 周期起点（UTC 整数秒；目标累计为 0） */
  start?: number;
  settledMicro: number;
  heldMicro: number;
  remainingMicro: number;
  limitMicro: number;
  /** 下次重置时间（UTC 整数秒）；仅日/月有，目标累计为 null */
  resetAt?: number | null;
}

export interface AiUsageGoal extends AiUsageBucket {
  goalId: string;
}

export interface AiUsageSnapshot {
  utc: boolean;
  now: number;
  day: AiUsageBucket;
  month: AiUsageBucket;
  goals: AiUsageGoal[];
}

export const gatewayApi = {
  get: () => jsonFetch<AiGatewayReply>("/api/ai/gateway"),

  /** 按传入字段合并保存（authorized / limits 为字典）；只发后端接受的键 */
  save: (payload: AiGatewaySavePayload) =>
    jsonFetchWithReason<AiGatewayReply>("/api/ai/gateway", {
      method: "PUT",
      body: JSON.stringify(payload),
    }),

  usage: () =>
    jsonFetch<{ ok: boolean; usage: AiUsageSnapshot; code?: string; error?: string }>(
      "/api/ai/usage"
    ),
};
