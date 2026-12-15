/**
 * YS-20 首页 / YS-28 策略面板的纯逻辑（可在 node --test 里直接跑，不经浏览器）。
 *
 * 三件事只在这里做，组件里不再各写一份：
 *
 * 1. **快照归一化**：工单契约写的是 `{ok, snapshot}`，而 Charlie R1 的真实
 *    后端（`src/workspace_service.py`）直接返回裸快照 `{goalId, version, ...}`。
 *    两种都认，避免「契约对不上就白屏」。这里不改后端，也不算前端契约优先。
 * 2. **迟到回包丢弃**：切目标 / 连续重试时只认最近一次请求的序号，
 *    旧回包到了直接扔（不然会出现「切到 B 却显示 A 的岗位」）。
 * 3. **策略影响预览**：只在本地按当前版本已有评估分数估算三档口径，
 *    不调模型、不发请求。真实硬性排除以后端 `strategy_service.rank_jobs`
 *    为准（目前没有 HTTP 排行端点），所以界面必须写明「估算」。
 */

export interface WorkspaceJob {
  jobId: string;
  source: "manual" | "assistant";
  title: string;
  platform?: string | null;
  company?: string | null;
  score?: number | null;
  reasons?: unknown[];
  status?: string | null;
  submitted?: boolean;
  drafted?: boolean;
  updatedAt?: number;
  evaluatedAt?: number | null;
}

export interface WorkspacePending {
  approvalId: string;
  taskId: string;
  reason: string;
  target?: string;
  action?: string;
  seq?: number;
  createdAt: number;
  expiresAt?: number;
  expired?: boolean;
}

export interface WorkspaceProgress {
  taskId: string;
  done: number;
  total: number;
  state: string;
  owner?: string | null;
  blockedReason?: string | null;
  updatedAt?: number;
}

export interface WorkspaceSectionError {
  section: string;
  code: string;
  retryable?: boolean;
  message?: string;
}

export interface WorkspaceSnapshot {
  goalId: string | null;
  version: number | null;
  asOf: number | null;
  assistant: boolean;
  jobs: WorkspaceJob[];
  pending: WorkspacePending[];
  progress: WorkspaceProgress[];
  errors: WorkspaceSectionError[];
  /** 后端返回了最新版本但请求版本已过期；界面据此提示「已刷新到 vN」 */
  versionStale: boolean;
}

const EMPTY_SNAPSHOT: WorkspaceSnapshot = {
  goalId: null,
  version: null,
  asOf: null,
  assistant: false,
  jobs: [],
  pending: [],
  progress: [],
  errors: [],
  versionStale: false,
};

function asArray<T>(value: unknown): T[] {
  return Array.isArray(value) ? (value as T[]) : [];
}

function asNumber(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  return null;
}

/**
 * 把后端回包整理成一份快照。
 *
 * - 裸快照（真实后端）和 `{ok, snapshot}`（工单契约）都收；
 * - `expectedVersion` 与回包 `version` 不同 = 目标已被别处改过，标 `versionStale`，
 *   让界面提示刷新，而不是把新旧版本的数据混着显示；
 * - 三个分区缺字段一律当空数组，不让一个坏字段拖垮整页。
 */
export function normalizeSnapshot(
  payload: unknown,
  expectedVersion?: number | null,
): WorkspaceSnapshot {
  if (!payload || typeof payload !== "object") return { ...EMPTY_SNAPSHOT };
  const outer = payload as Record<string, unknown>;
  const inner =
    outer.snapshot && typeof outer.snapshot === "object"
      ? (outer.snapshot as Record<string, unknown>)
      : outer;
  // 请求层错误（{ok:false, code, error}）不是快照：交给调用方走错误态。
  if (inner.ok === false && !("goalId" in inner) && !("jobs" in inner)) {
    return { ...EMPTY_SNAPSHOT };
  }
  const version = asNumber(inner.version);
  const errors = asArray<WorkspaceSectionError>(inner.errors).filter(
    (item) => item && typeof item === "object",
  );
  return {
    goalId: typeof inner.goalId === "string" && inner.goalId ? inner.goalId : null,
    version,
    asOf: asNumber(inner.asOf),
    assistant: inner.assistant === true,
    jobs: asArray<WorkspaceJob>(inner.jobs),
    pending: asArray<WorkspacePending>(inner.pending),
    progress: asArray<WorkspaceProgress>(inner.progress),
    errors,
    versionStale:
      typeof expectedVersion === "number" &&
      version !== null &&
      version !== expectedVersion,
  };
}

/**
 * 请求序号守卫：只认最近一次发起的请求。
 *
 * `begin()` 返回序号，回包后用 `isLatest(seq)` 判断要不要落地。
 */
export function createRequestGuard() {
  let seq = 0;
  return {
    begin(): number {
      seq += 1;
      return seq;
    },
    isLatest(candidate: number): boolean {
      return candidate === seq;
    },
    get current(): number {
      return seq;
    },
  };
}

/**
 * 目标切换判定：回包里的 goalId 必须就是当前选中的那一个。
 * 空目标 = 手动视图，用空串表示，和三区查询口径一致。
 */
export function snapshotMatchesGoal(
  snapshot: WorkspaceSnapshot,
  goalId: string,
): boolean {
  return (snapshot.goalId || "") === (goalId || "");
}

// ---- YS-28 策略三档 ----

export type StrategyName = "broad" | "balanced" | "precise";

export interface StrategyRange {
  minScore: number;
  coverage: number;
  label: string;
  hint: string;
}

/**
 * 阈值与覆盖比例**照抄** `src/strategy_service.py` 的 `STRATEGY_RANGES`。
 * 后端改了这里也要改（tests/test_ys28_strategy_ui.py 会把两边对一遍）。
 */
export const STRATEGY_RANGES: Record<StrategyName, StrategyRange> = {
  broad: {
    minScore: 0,
    coverage: 1.0,
    label: "广泛探索",
    hint: "更多候选、基础分析、批量草拟",
  },
  balanced: {
    minScore: 50,
    coverage: 0.75,
    label: "均衡推荐",
    hint: "标准分析和个性化草拟",
  },
  precise: {
    minScore: 65,
    coverage: 0.5,
    label: "精准匹配",
    hint: "高匹配优先、深度分析和逐份定制",
  },
};

export const STRATEGY_ORDER: StrategyName[] = ["broad", "balanced", "precise"];

export function isStrategyName(value: unknown): value is StrategyName {
  return value === "broad" || value === "balanced" || value === "precise";
}

export interface StrategyImpact {
  /** 该档门槛（分） */
  minScore: number;
  total: number;
  candidate: number;
  unknown: number;
  excluded: number;
}

/**
 * 按当前版本已有评估分数估算某档的影响。
 *
 * - `unknown`：没有分数（尚未评估 / 资料不足），进「待核实」；
 * - `candidate`：分数达到该档门槛；
 * - `excluded`：有分数但低于门槛 —— **不是**硬性排除，界面文案必须说是估算。
 */
export function previewStrategyImpact(
  jobs: readonly WorkspaceJob[],
  strategy: StrategyName,
): StrategyImpact {
  const range = STRATEGY_RANGES[strategy];
  let candidate = 0;
  let unknown = 0;
  for (const job of jobs) {
    const score = typeof job?.score === "number" ? job.score : null;
    if (score === null) unknown += 1;
    else if (score >= range.minScore) candidate += 1;
  }
  const total = jobs.length;
  return {
    minScore: range.minScore,
    total,
    candidate,
    unknown,
    excluded: Math.max(0, total - candidate - unknown),
  };
}

/** 目标版本冲突（PUT 策略 409）判定：只认错误码，不解析中文文案。 */
export function isVersionConflict(payload: unknown): boolean {
  if (!payload || typeof payload !== "object") return false;
  const code = (payload as Record<string, unknown>).code;
  return code === "VERSION_CONFLICT";
}
